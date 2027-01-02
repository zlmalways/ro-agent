"""Real PostgreSQL, production Resources/transport, explicitly simulated connections/model."""
import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio

from robot_agent.adapters.dlv0 import Dlv0Robot
from robot_agent.application.resources import Resources
from robot_agent.domain.models import CandidatePlan, ConflictError, DependencyUnavailable, PlanError, TaskInput, TrustedContext
from tests.fixtures.minimal import build_service
from tests.fixtures.submission import dispatch_ready, submit_and_plan


pytestmark = pytest.mark.integration
USER = TrustedContext("test-customer", "user", "test-user")
ADMIN = replace(USER, roles=frozenset({"maintainer"}))
INPUT = TaskInput("request", "web", "移动到桌边", "")


@pytest_asyncio.fixture
async def fleet(postgres_store):
    service, _, _ = build_service()
    service.store = postgres_store
    robot = Dlv0Robot(service=service, write_gate=service.ownership, max_frame_bytes=8192)
    resources = Resources(postgres_store, freshness_seconds=60, max_entries=100,
                          connected_robots=robot.connected_robots, reported_state=robot.reported_state)
    service.resources, service.robot = resources, robot
    bindings, sessions, frames = {}, {}, {}
    seeded_customers = set()
    for label, customer, identifier in [('A', USER.customer_id, 'test-binding'),
                                        ('B', USER.customer_id, 'binding-b'),
                                        ('C', 'other-customer', 'binding-c')]:
        binding = dict(customer_id=customer, binding_id=identifier, wire_robot_id='robot-' + label,
                       allowed_actions=['move_to', 'vla_skill'], token_env='TEST_' + label)
        if label == 'A':
            binding['wire_robot_id'] = 'test-robot'
        async with postgres_store.system_unit_of_work() as tx:
            await tx.provision_binding(binding)
        admin = replace(ADMIN, customer_id=customer)
        await resources.put(admin, identifier, 'environment', {'test-table': '桌边 ' + label}, ('fixture:map',))
        if customer not in seeded_customers:
            await resources.create_skill(admin, 'test-pick', '拿水')
            seeded_customers.add(customer)
        bindings[label], frames[label] = binding, []

    async def connect(label):
        binding = bindings[label]
        async def send(frame):
            frames[label].append(frame)
        session = await robot.register(binding, {'type': 'hello', 'robot_id': binding['wire_robot_id'],
                                                 'skills': ['move_to', 'vla_skill']}, send)
        await robot.handle(session, {'type': 'readiness', 'waypoint_names': ['test-table'],
                                    'brain_skills': [{'skill_id': 'test-pick'}], 'busy': False,
                                    'nav_server_ready': True, 'brain_server_ready': True, 'brain_engine': 'ready'})
        sessions[label] = session
        return session
    try:
        yield service, robot, resources, bindings, sessions, frames, connect
    finally:
        await service.close_work()


async def test_manual_choice_plans_for_busy_b_without_claiming_it(fleet, postgres_store):
    service, robot, resources, _, sessions, frames, connect = fleet
    await connect('A')
    await connect('B')
    choice = replace(INPUT, requested_robot_binding_id='binding-b')
    service.policy.result = 'require_confirmation'
    first = await submit_and_plan(service, USER, choice, 'first')
    assert first.state == 'WAITING_APPROVAL'
    await service.decide(USER, first.task_id, first.version, 'approve', 'approve-first', expected_turn_id=first.turn_id, plan_id=first.plan_id)
    await dispatch_ready(service)
    cmd = frames['B'][0]
    await robot.handle(sessions['B'], dict(type='readiness', busy=True, busy_cmd_id=cmd['cmd_id']))
    with (patch.object(resources, 'online_robot_details', wraps=resources.online_robot_details) as read_all,
          patch.object(service.planner, 'plan', wraps=service.planner.plan) as plan):
        second = await submit_and_plan(service, USER, choice, 'second')
        read_all.assert_not_awaited()
        snapshot = plan.await_args.args[-1]
        assert snapshot.environment_labels == {'test-table': '桌边 B'}
        assert snapshot.capability_labels == {'test-pick': '拿水'}
    assert second.state == 'WAITING_APPROVAL' and second.allocation_robot_binding_id is None
    assert second.plan_robot_binding_id == second.requested_robot_binding_id == 'binding-b'
    assert await postgres_store.pool.fetchval('SELECT task_id FROM ra_execution_guard') == first.turn_id
    await service.decide(USER, second.task_id, second.version, 'approve', 'approve', expected_turn_id=second.turn_id, plan_id=second.plan_id)
    await dispatch_ready(service)
    assert (await service.get(USER, second.task_id)).state == 'QUEUED'
    for index in (0, 1):
        await robot.handle(sessions['B'], dict(type='cmd_status', cmd_id=frames['B'][index]['cmd_id'], state='succeeded'))
        await dispatch_ready(service)
    assert len(frames['B']) == 2 and not frames['A']
    await robot.handle(sessions['B'], dict(type='readiness', busy=False))
    await dispatch_ready(service)
    assert len(frames['B']) == 3 and not frames['A']
    assert await postgres_store.pool.fetchval('SELECT task_id FROM ra_execution_guard') == second.turn_id


async def test_target_is_per_turn_and_request_replays_check_the_robot(fleet):
    service, _, _, _, _, _, connect = fleet
    await connect('A')
    await connect('B')
    service.policy.result = 'require_confirmation'
    chat = await service.create_conversation(USER, 'new')
    choice = replace(INPUT, requested_robot_binding_id='binding-b')
    first = await service.message(USER, chat.task_id, choice, 'one')
    await service.schedule_pending('test-deployment', task_id=first.turn_id)
    same = await service.message(USER, chat.task_id, choice, 'one')
    assert same.turn_id == first.turn_id and same.requested_robot_binding_id == 'binding-b'
    with pytest.raises(ConflictError):
        await service.message(USER, chat.task_id, INPUT, 'one')
    await service.cancel(USER, chat.task_id, same.version, 'cancel', expected_turn_id=first.turn_id)
    second = await service.message(USER, chat.task_id, INPUT, 'two')
    await service.schedule_pending('test-deployment', task_id=second.turn_id)
    latest = await service.get(USER, chat.task_id)
    assert latest.requested_robot_binding_id is None
    assert latest.reason_code == 'MULTI_ROBOT_SCHEDULING_NOT_IMPLEMENTED'
    assert [m['requested_robot_binding_id'] for m in latest.messages if m['message_kind'] == 'user_text'] == ['binding-b', None]


@pytest.mark.parametrize('target', ['binding-b', 'binding-c', 'unknown'])
async def test_unavailable_requested_robot_does_not_fall_back_to_online_a(fleet, postgres_store, target):
    service, _, _, _, _, frames, connect = fleet
    await connect('A')
    await connect('C')
    with pytest.raises(PlanError, match='REQUESTED_ROBOT_UNAVAILABLE'):
        await service.submit(USER, replace(INPUT, requested_robot_binding_id=target), 'unavailable')
    assert await postgres_store.pool.fetchval('SELECT count(*) FROM ra_tasks') == 0
    assert not any(frames.values())


async def test_submitted_target_disconnect_cancels_before_planning_even_if_it_reconnects(fleet):
    service, robot, _, _, sessions, frames, connect = fleet
    await connect('A')
    await connect('B')
    task = await service.submit(USER, replace(INPUT, requested_robot_binding_id='binding-b'), 'before-disconnect')
    await robot.unregister(sessions['B'])
    await connect('B')
    with patch.object(service.planner, 'plan', wraps=service.planner.plan) as plan:
        await service.schedule_pending('test-deployment', task_id=task.turn_id)
        plan.assert_not_awaited()
    ended = await service.get(USER, task.task_id)
    assert (ended.state, ended.reason_code) == ('CANCELLED', 'COMMAND_CONNECTION_LOST')
    assert not any(frames.values())


async def test_connections_return_customer_ids_and_generations_only(fleet):
    _, robot, _, bindings, sessions, _, connect = fleet
    await connect('A')
    await connect('C')
    result = robot.connected_robots(USER.customer_id)
    assert result == {'test-binding': sessions['A'].generation}
    result.clear()
    assert robot.connected_robots(USER.customer_id)
    old = sessions['A']
    await connect('A')
    await robot.unregister(old)
    assert robot.connected_robots(USER.customer_id) == {'test-binding': sessions['A'].generation}
    await robot.unregister(sessions['A'])
    assert robot.connected_robots(USER.customer_id) == {}


async def test_offline_registration_and_other_customer_not_candidates(fleet):
    _, _, resources, _, _, _, connect = fleet
    await connect('A')
    await connect('C')
    details = await resources.online_robot_details(USER)
    assert [s.robot_binding_id for s in details] == ['test-binding']
    assert details[0].environment_labels == {'test-table': '桌边 A'}
    assert details[0].capability_labels == {'test-pick': '拿水'}
    assert (await resources.snapshot(USER, 'binding-b')).robot_binding_id == 'binding-b'
    with pytest.raises(DependencyUnavailable):
        await resources.snapshot(USER, 'binding-c')


@pytest.mark.parametrize('excluded', ['disabled', 'isolated', 'old_generation', 'db_only'])
async def test_unusable_or_stale_binding_excluded(fleet, postgres_store, excluded):
    service, robot, resources, _, _, frames, connect = fleet
    await connect('A')
    if excluded == 'disabled':
        await postgres_store.pool.execute("UPDATE ra_robot_bindings SET enabled=false WHERE binding_id='test-binding'")
    elif excluded == 'isolated':
        await postgres_store.pool.execute("UPDATE ra_robot_bindings SET isolation_reason='EVIDENCE_CONFLICT' WHERE binding_id='test-binding'")
    elif excluded == 'old_generation':
        await postgres_store.pool.execute("UPDATE ra_robot_bindings SET connection_generation=connection_generation+1 WHERE binding_id='test-binding'")
    else:
        robot.sessions.clear()  # Stored connected=true survives, but there is no current WS.
    if excluded in {'disabled', 'isolated'}:
        reason = 'ROBOT_DISABLED' if excluded == 'disabled' else 'ROBOT_ISOLATED'
        with pytest.raises(DependencyUnavailable, match=reason):
            await resources.online_robot_details(USER)
        view = await submit_and_plan(service, USER, INPUT, excluded)
        assert view.state == 'BLOCKED' and view.error['code'] == reason
        await connect('B')
        assert [s.robot_binding_id for s in await resources.online_robot_details(USER)] == ['binding-b']
        assert not any(frames.values())
    else:
        assert await resources.online_robot_details(USER) == []


@pytest.mark.parametrize('change', ['disconnect', 'reconnect'])
async def test_connection_change_during_read_does_not_return_old_candidate(fleet, monkeypatch, change):
    _, robot, resources, _, sessions, _, connect = fleet
    await connect('A')
    original = resources.snapshot
    async def racing_read(context, binding_id=None):
        snapshot = await original(context, binding_id)
        if change == 'disconnect':
            await robot.unregister(sessions['A'])
        else:
            await connect('A')
        return snapshot
    monkeypatch.setattr(resources, 'snapshot', racing_read)
    assert await resources.online_robot_details(USER) == []


async def test_stale_navigation_is_not_made_ready_by_selection(fleet, postgres_store):
    service, _, _, _, sessions, frames, connect = fleet
    await connect('A')
    sessions['A'].observations['nav_server_ready']['received_at'] = '2000-01-01T00:00:00+00:00'
    view = await submit_and_plan(service, USER, INPUT, 'stale-nav')
    assert view.state == 'BLOCKED' and view.reason_code == 'READINESS_UNKNOWN'
    assert not any(frames.values())


@pytest.mark.parametrize('online,reason', [((), 'NO_ONLINE_ROBOT'), (('A', 'B'), 'MULTI_ROBOT_SCHEDULING_NOT_IMPLEMENTED')])
async def test_no_choice_is_saved_without_model_call_and_duplicate_does_not_retry(fleet, online, reason):
    service, _, _, _, _, frames, connect = fleet
    for label in online:
        await connect(label)
    service.planner.plan = AsyncMock(side_effect=AssertionError('must not plan'))
    first = await submit_and_plan(service, USER, INPUT, 'same')
    if not online:
        await connect('A')
    duplicate = await submit_and_plan(service, USER, INPUT, 'same')
    assert first == duplicate and first.state == 'BLOCKED' and first.reason_code == reason
    service.planner.plan.assert_not_called()
    assert not any(frames.values())


async def test_new_tasks_select_current_robot_independently(fleet, postgres_store):
    service, robot, _, _, sessions, _, connect = fleet
    await connect('A')
    first = await submit_and_plan(service, USER, INPUT, 'first')
    await service.cancel(USER, first.task_id, first.version, 'cancel-first')
    await robot.unregister(sessions['A'])
    await connect('B')
    second = await submit_and_plan(service, USER, INPUT, 'second')
    async with postgres_store.system_unit_of_work() as tx:
        a, b = await tx.load_task(first.task_id), await tx.load_task(second.task_id)
    assert a.snapshot.robot_binding_id == 'test-binding'
    assert b.snapshot.robot_binding_id == 'binding-b'


@pytest.mark.parametrize('answer_online', ['B', 'none', 'both'])
async def test_clarification_reselects_and_saves_answer_once(fleet, postgres_store, answer_online):
    service, robot, _, _, sessions, _, connect = fleet
    await connect('A')
    original = service.planner.plan
    service.planner.plan = AsyncMock(return_value=CandidatePlan('reply', text='去哪里？'))
    asked = await submit_and_plan(service, USER, INPUT, 'ask')
    await robot.unregister(sessions['A'])
    if answer_online != 'none':
        await connect('B')
    if answer_online == 'both':
        await connect('A')
    service.planner.plan = AsyncMock(wraps=original)
    assert asked.state == 'REPLIED'
    answer = replace(INPUT, text='桌边')
    accepted = await service.message(USER, asked.task_id, answer, 'answer')
    await service.schedule_pending('test-deployment', task_id=accepted.turn_id)
    repeated = await service.message(USER, asked.task_id, answer, 'answer')
    assert repeated.task_id == asked.task_id and repeated.turn_id == accepted.turn_id != asked.turn_id
    assert [m['content'] for m in repeated.messages if m['role'] == 'user'] == [INPUT.text, '桌边']
    async with postgres_store.system_unit_of_work() as tx:
        stored = await tx.load_task(repeated.turn_id)
    if answer_online == 'B':
        assert stored.snapshot.robot_binding_id == 'binding-b' and stored.state == 'RUNNING'
        assert service.planner.plan.call_args.args[0] == '桌边'
        assert service.planner.plan.await_count == 1
    else:
        assert stored.state == 'BLOCKED' and not stored.plan
        service.planner.plan.assert_not_called()


@pytest.mark.parametrize("bypass", [False, True], ids=["approved", "approval-bypass"])
async def test_approved_plan_and_both_steps_remain_on_a_when_b_connects(fleet, bypass):
    service, robot, resources, _, sessions, frames, connect = fleet
    service.policy.result = 'require_confirmation'
    await connect('A')
    if bypass:
        approver = replace(USER, roles=frozenset({'approver'}))
        await resources.set_approval_bypass(approver, 'test-binding', True, expected_version=1)
    task = await submit_and_plan(service, USER, INPUT, 'approve')
    assert task.state == ('RUNNING' if bypass else 'WAITING_APPROVAL')
    assert len(frames['A']) == int(bypass)
    await connect('B')
    if not bypass:
        ready = await service.decide(USER, task.task_id, task.version, 'approve', 'decision', expected_turn_id=task.turn_id, plan_id=task.plan_id)
        assert ready.state == 'RUNNING'
        assert ready.result_summary[0]['command_id'] == frames['A'][0]['cmd_id']
    for index in (0, 1):
        await service.schedule_pending('test-deployment')
        await dispatch_ready(service)
        assert len(frames['A']) == index + 1 and not frames['B']
        command = frames['A'][index]
        await robot.handle(sessions['A'], dict(type='cmd_status', cmd_id=command['cmd_id'], state='succeeded'))
    completed = await service.get(USER, task.task_id)
    assert completed.state == 'SUCCEEDED'
    assert {c['robot_binding_id'] for c in completed.result_summary} == {'test-binding'}


@pytest.mark.parametrize('change', ['disconnect', 'navigation'])
async def test_a_unavailable_after_planning_is_not_replaced_by_b(fleet, change):
    service, robot, _, _, sessions, frames, connect = fleet
    await connect('A')
    service.policy.result = 'require_confirmation'
    task = await submit_and_plan(service, USER, INPUT, 'blocked')
    await connect('B')
    if change == 'disconnect':
        await robot.unregister(sessions['A'])
    else:
        await robot.handle(sessions['A'], dict(type='readiness', nav_server_ready=False))
        await service.decide(USER, task.task_id, task.version, 'approve', 'approve',
                             expected_turn_id=task.turn_id, plan_id=task.plan_id)
    await dispatch_ready(service)
    assert not any(frames.values())
    result = await service.get(USER, task.task_id)
    if change == 'disconnect':
        assert (result.state, result.reason_code) == ('CANCELLED', 'COMMAND_CONNECTION_LOST')
    else:
        assert result.state == 'BLOCKED'


async def test_missing_reader_fails_closed_and_database_failure_is_not_no_candidate(postgres_store):
    resources = Resources(postgres_store, freshness_seconds=60, max_entries=100)
    assert await resources.online_robot_details(USER) == []
    resources.connected_robots = lambda customer: {'test-binding': 1}
    resources.snapshot = AsyncMock(side_effect=RuntimeError('storage failed'))
    with pytest.raises(RuntimeError, match='storage failed'):
        await resources.online_robot_details(USER)


async def test_dispatch_waits_for_approved_target_and_sends_once_after_release(fleet, postgres_store):
    service, robot, _, _, sessions, frames, connect = fleet
    service.policy.result = 'require_confirmation'
    await connect('A')
    first, second, pending = [
        await submit_and_plan(service, USER, INPUT, key)
        for key in ('first-plan', 'second-plan', 'pending-plan')
    ]
    for task in (first, second):
        ready = await service.decide(USER, task.task_id, task.version, 'approve', task.task_id, expected_turn_id=task.turn_id, plan_id=task.plan_id)
        assert ready.state == ('RUNNING' if task == first else 'QUEUED')
        assert len(frames['A']) == 1
    await connect('B')

    async def dispatch():
        await dispatch_ready(service)

    async def succeed(frame):
        await robot.handle(sessions['A'], dict(type='cmd_status', cmd_id=frame['cmd_id'], state='succeeded'))

    await dispatch()
    await robot.handle(sessions['A'], dict(type='readiness', busy=True, busy_cmd_id=frames['A'][0]['cmd_id']))
    await dispatch()
    waiting = await service.get(USER, second.task_id)
    assert (waiting.state, waiting.reason_code) == ('QUEUED', 'EXECUTION_CAPACITY_BUSY')
    await service.schedule_pending('test-deployment')
    await dispatch()
    assert (await service.get(USER, second.task_id)).version == waiting.version
    assert len(frames['A']) == 1
    await succeed(frames['A'][0])
    await dispatch()
    await succeed(frames['A'][1])
    assert (await service.get(USER, first.task_id)).state == 'SUCCEEDED'

    # The first task has released A, but A's latest report still says busy.
    await dispatch()
    waiting = await service.get(USER, second.task_id)
    assert (waiting.state, waiting.reason_code) == ('QUEUED', 'ROBOT_BUSY')
    assert len(frames['A']) == 2
    assert not await postgres_store.pool.fetchval('SELECT count(*) FROM ra_execution_guard')

    await robot.handle(sessions['A'], dict(type='readiness', busy=False))
    await asyncio.gather(dispatch(), dispatch())
    running = await service.get(USER, second.task_id)
    assert (running.state, running.reason_code) == ('RUNNING', '')
    assert len(frames['A']) == 3 and running.result_summary[0]['command_id'] == frames['A'][2]['cmd_id']
    assert await postgres_store.pool.fetchval('SELECT task_id FROM ra_execution_guard') == second.task_id
    await succeed(frames['A'][2])
    await dispatch()
    await succeed(frames['A'][3])
    await dispatch()
    assert (await service.get(USER, pending.task_id)).state == 'WAITING_APPROVAL'
    assert len(frames['A']) == 4 and not frames['B']


async def test_later_approval_cannot_take_ahead_of_waiting_plan(fleet):
    service, robot, _, _, sessions, frames, connect = fleet
    await connect("A")
    service.policy.result = "require_confirmation"
    holder, first, second = [await submit_and_plan(service, USER, INPUT, key)
                             for key in ("holder", "first", "second")]

    async def approve(task):
        return await service.decide(USER, task.task_id, task.version, "approve", task.task_id,
                                    expected_turn_id=task.turn_id, plan_id=task.plan_id)

    assert (await approve(holder)).state == "RUNNING"
    assert (await approve(first)).state == "QUEUED"
    for index in (0, 1):
        await robot.handle(sessions["A"], {"type": "cmd_status", "cmd_id": frames["A"][index]["cmd_id"],
                                          "state": "succeeded"})
        if index == 0:
            await dispatch_ready(service)
    assert sessions["A"].allocation is None
    assert (await approve(second)).state == "QUEUED"
    assert [frame["plan_id"] for frame in frames["A"]] == [holder.plan_id, holder.plan_id]
    await asyncio.gather(dispatch_ready(service), dispatch_ready(service))
    assert [frame["plan_id"] for frame in frames["A"]] == [holder.plan_id, holder.plan_id, first.plan_id]


async def test_rotation_workflow_rechecks_navigation_before_saving_and_starting(fleet, postgres_store):
    service, robot, resources, _, sessions, frames, connect = fleet
    await connect("A")
    context = replace(USER, roles=frozenset({"approver", "maintainer"}))
    binding = "test-binding"
    steps = [{"action": "move_to", "args": {"motion": "rotate_counterclockwise_90"}}]
    await robot.handle(sessions["A"], {"type": "readiness", "waypoint_names": [], "nav_server_ready": True})
    flow = await resources.save_workflow(context, binding, None, "rotate", steps, None)
    held = await service.reserve_workflow(context, binding, flow["workflow_id"], flow["version"], "select")
    task = await service.get(context, held["task_id"])
    await robot.handle(sessions["A"], {"type": "readiness", "nav_server_ready": False})
    with pytest.raises(PlanError, match="原地旋转暂不可用"):
        await resources.save_workflow(context, binding, None, "another rotation", steps, None)
    await service.start_workflow(context, binding, task.turn_id, task.version, "start")
    blocked = await service.get(context, held["task_id"])
    assert blocked.reason_code == "READINESS_UNKNOWN" and not frames["A"]
    assert not await postgres_store.pool.fetchval("SELECT count(*) FROM ra_execution_guard")


async def test_workflow_start_and_resume_use_reserved_robot_without_a_poll(fleet, postgres_store):
    service, robot, resources, _, sessions, frames, connect = fleet
    await connect("A")
    await connect("B")
    binding = "test-binding"
    context = replace(USER, roles=frozenset({"approver", "maintainer"}))
    steps = [{"action": "move_to", "args": {"location": "test-table"}},
             {"action": "vla_skill", "args": {"skill_id": "test-pick"}}]
    flow = await resources.save_workflow(context, binding, None, "two actions", steps, None)
    held = await service.reserve_workflow(context, binding, flow["workflow_id"], flow["version"], "select")
    task = await service.get(context, held["task_id"])
    allocation = sessions["A"].allocation
    assert allocation.task_id == task.turn_id and not frames["A"]
    start = (context, binding, task.turn_id, task.version, "start")
    assert (await service.start_workflow(*start))["state"] == "RUNNING"
    await service.start_workflow(*start)
    assert [f["skill"] for f in frames["A"]] == ["move_to"]
    for index in (0, 1):
        task = await service.get(context, task.task_id)
        command_id = task.result_summary[index]["command_id"]
        target = dict(expected_turn_id=task.turn_id, plan_id=task.plan_id, expected_command_id=command_id)
        await service.pause_execution(context, task.task_id, task.version, f"stop-{index}", **target)
        await robot.handle(sessions["A"], {"type": "cmd_status", "cmd_id": command_id, "state": "failed"})
        paused = await service.get(context, task.task_id)
        if index == 0:
            assert paused.state == "PAUSED" and sessions["A"].allocation is allocation
            assert paused.interaction["can_end_execution"] and paused.interaction["can_resume_execution"]
            resume = (context, task.task_id, paused.version, "resume")
            result = await service.resume_execution(*resume, **target)
            await service.resume_execution(*resume, **target)
            assert result.state == "RUNNING" and sessions["A"].allocation is allocation
        else:
            assert paused.state == "CANCELLED" and paused.allocation_robot_binding_id is None
            assert paused.interaction["can_message"] and not paused.interaction["can_end_execution"]
            assert not paused.interaction["can_resume_execution"]
        sent = [frame["skill"] for frame in frames["A"] if frame["type"] == "command"]
        assert sent == ["move_to", "vla_skill"] and not frames["B"]
    assert not await postgres_store.pool.fetchval("SELECT EXISTS (SELECT 1 FROM ra_execution_guard)")


@pytest.mark.parametrize("receipt", ["failed", "succeeded"])
async def test_last_action_stop_waits_for_definitive_receipt_and_releases_once(fleet, postgres_store, receipt):
    service, robot, _, _, sessions, frames, connect = fleet
    await connect("A")
    first = await submit_and_plan(service, USER, INPUT, "stop-last")
    await robot.handle(sessions["A"], {"type": "cmd_status", "cmd_id": frames["A"][0]["cmd_id"], "state": "succeeded"})
    await dispatch_ready(service)
    task = await service.get(USER, first.task_id)
    command_id = task.result_summary[-1]["command_id"]
    target = dict(expected_turn_id=task.turn_id, plan_id=task.plan_id, expected_command_id=command_id)
    request = (USER, task.task_id, task.version, "stop-last-action")
    waiting = await service.pause_execution(*request, **target)
    assert waiting.state == "PAUSE_REQUESTED" and not waiting.interaction["can_resume_execution"]
    assert waiting.interaction["resume_next_step_id"] is None
    service.command_timeout_seconds = 0
    await service.expire_commands("test-deployment")
    waiting = await service.get(USER, first.task_id)
    assert waiting.result_summary[-1]["outcome"] == "RESULT_UNKNOWN"
    assert waiting.state == "PAUSE_REQUESTED" and waiting.allocation_robot_binding_id == "test-binding"
    assert not waiting.skipped_steps

    event = {"type": "cmd_status", "cmd_id": command_id, "state": receipt}
    await robot.handle(sessions["A"], event)
    await robot.handle(sessions["A"], event)
    final = await service.pause_execution(*request, **target)
    assert final.state == ("SUCCEEDED" if receipt == "succeeded" else "CANCELLED")
    assert [item["outcome"] for item in final.result_summary] == ["SUCCEEDED", receipt.upper()]
    assert not final.allocation_robot_binding_id
    assert final.interaction["can_message"] and not final.interaction["can_resume_execution"]
    assert not final.interaction["can_end_execution"]
    assert [frame["type"] for frame in frames["A"]] == ["command", "command", "cancel"]
    with pytest.raises(ConflictError, match="EXECUTION_NOT_RESUMABLE"):
        await service.resume_execution(USER, task.task_id, final.version, "stale-resume",
                                       **dict(target, expected_command_id=""))


async def test_last_action_failure_arriving_before_stop_keeps_failed_state(fleet):
    service, robot, _, _, sessions, frames, connect = fleet
    await connect("A")
    first = await submit_and_plan(service, USER, INPUT, "fail-before-stop")
    await robot.handle(sessions["A"], {"type": "cmd_status", "cmd_id": frames["A"][0]["cmd_id"], "state": "succeeded"})
    await service.schedule_and_dispatch("test-deployment")
    await asyncio.sleep(0.05)
    task = await service.get(USER, first.task_id)
    command_id = task.result_summary[-1]["command_id"]
    await robot.handle(sessions["A"], {"type": "cmd_status", "cmd_id": command_id, "state": "failed", "message": "obstacle"})
    failed = await service.get(USER, first.task_id)
    assert failed.state == "BLOCKED" and failed.reason_code == "ACTION_FAILED"
    assert not failed.allocation_robot_binding_id
    with pytest.raises(ConflictError):
        await service.pause_execution(
            USER, task.task_id, task.version, "late-stop-after-failure",
            expected_turn_id=task.turn_id, plan_id=task.plan_id, expected_command_id=command_id,
        )


async def test_busy_sole_robot_keeps_second_task_waiting_until_first_finishes(fleet, postgres_store):
    service, robot, _, _, sessions, frames, connect = fleet
    await connect('A')
    first = await submit_and_plan(service, USER, INPUT, 'first-busy')
    await dispatch_ready(service)
    command = frames['A'][0]
    await robot.handle(sessions['A'], dict(type='readiness', busy=True, busy_cmd_id=command['cmd_id']))
    second = await submit_and_plan(service, USER, INPUT, 'second-busy')
    assert second.state == 'QUEUED' and second.plan_id is None
    await dispatch_ready(service)
    assert len(frames['A']) == 1
    assert (await service.get(USER, second.task_id)).result_summary == ()
    await robot.handle(sessions['A'], dict(type='cmd_status', cmd_id=command['cmd_id'], state='succeeded'))
    await dispatch_ready(service)
    assert frames['A'][1]['skill'] == 'vla_skill'
    await robot.handle(sessions['A'], dict(type='cmd_status', cmd_id=frames['A'][1]['cmd_id'], state='succeeded'))
    assert (await service.get(USER, first.task_id)).state == 'SUCCEEDED'
    await robot.handle(sessions['A'], dict(type='readiness', busy=False))
    await service.schedule_pending('test-deployment')
    await dispatch_ready(service)
    assert len(frames['A']) == 3 and not frames['B']
    assert (await service.get(USER, second.task_id)).result_summary[0]['command_id'] == frames['A'][2]['cmd_id']
    assert await postgres_store.pool.fetchval('SELECT task_id FROM ra_execution_guard') == second.task_id


@pytest.mark.parametrize('count', [0, 1, 2])
async def test_legacy_resource_endpoints_keep_unique_registered_binding_rule(postgres_store, count):
    resources = Resources(postgres_store, freshness_seconds=60, max_entries=100)
    if count == 0:
        await postgres_store.pool.execute("UPDATE ra_robot_bindings SET enabled=false")
    elif count == 2:
        async with postgres_store.system_unit_of_work() as tx:
            await tx.provision_binding(dict(customer_id=USER.customer_id, binding_id='b', wire_robot_id='b',
                                           allowed_actions=['move_to'], token_env='TEST_B'))
    for call in (lambda: resources.read(USER, 'environment'), lambda: resources.binding_for(USER),
                 lambda: resources.snapshot(USER)):
        if count == 1:
            await call()
        else:
            with pytest.raises(DependencyUnavailable, match='ROBOT_BINDING_UNAVAILABLE'):
                await call()
