"""Ordinary reports update evidence; only a new dispatch needs preflight checks."""
# ruff: noqa: F811
import asyncio
from dataclasses import asdict
import json

import pytest

from tests.fixtures.submission import submit_and_plan
from tests.integration.test_scheduling import USER, INPUT, fleet  # noqa: F401

pytestmark = pytest.mark.integration


async def start(fleet, receipt='running'):
    service, robot, _, _, sessions, frames, connect = fleet
    await connect('A')
    task = await submit_and_plan(service, USER, INPUT, 'ordinary-report')
    await service._dispatch_pending(wait_for_send=True)
    command = frames['A'][0]
    if receipt:
        await robot.handle(sessions['A'], dict(type='cmd_status', cmd_id=command['cmd_id'], state=receipt))
    assert (await service.get(USER, task.task_id)).state == 'RUNNING'
    return task, command


@pytest.mark.parametrize("detail,code", [
    ("T1 执行异常：Loop gap exceeds 100 ms", 5),
    ("T1 执行异常：Exclusive lease not verified", 5),
    ("VLA 控制权交接失败:本机导航交接接口未就绪", "DEVICE_BUSY"),
    ("新错误 <axis>\n  motor=3 & gap=122ms", 0),
    ("控制循环异常\ntoken=expired，未收到反馈", "E_TIMEOUT"),
    ("", 0),
    ("   ", None),
    (None, None),
])
async def test_failure_preserves_robot_message(fleet, postgres_store, detail, code):
    service, robot, _, _, sessions, frames, _ = fleet
    task, first = await start(fleet)
    await robot.handle(sessions["A"], dict(type="cmd_status", cmd_id=first["cmd_id"], state="succeeded"))
    await service._dispatch_pending(wait_for_send=True)
    second = frames["A"][1]["cmd_id"]
    receipt = dict(type="cmd_status", cmd_id=second, state="failed")
    if detail is not None:
        receipt.update(detail=detail, error_code=code)
    await robot.handle(sessions["A"], receipt)
    original = await service.get(USER, task.task_id)
    error = original.error
    assert error["code"] == "ACTION_FAILED" and error["command_id"] == second
    assert error["robot_id"] == "test-robot" and error["skill_id"] == "test-pick"
    assert error["action_description"] == "调用技能：拿水 A"
    assert error["elapsed_ms"] >= 0
    assert original.allocation_robot_binding_id is None
    if detail and detail.strip():
        assert error["message"] == detail
        assert all(detail not in msg["content"] for msg in original.messages)
        assert any("「调用技能：拿水 A」执行失败。" in msg["content"] for msg in original.messages)
    else:
        assert error["message"] == "机器人报告本条动作执行失败。"
    assert error.get("robot_error_code") == code
    stored = json.loads(await postgres_store.pool.fetchval(
        "SELECT error FROM ra_tasks WHERE task_id=$1", task.turn_id))
    assert stored == {key: value for key, value in error.items() if key != "execution_status"}
    raw = json.loads(await postgres_store.pool.fetchval(
        "SELECT payload FROM ra_robot_events WHERE cmd_id=$1 AND payload->>'state'='failed'", second))
    assert raw.get("detail") == detail and raw.get("error_code") == code
    await robot.handle(sessions["A"], dict(receipt, detail="duplicate", error_code=99))
    await robot.unregister(sessions["A"])
    assert (await service.get(USER, task.task_id)).error == error


async def test_busy_reports_match_live_execution_without_task_or_command_queries(fleet, postgres_store):
    service, robot, _, _, sessions, frames, _ = fleet
    task, first = await start(fleet)
    async with postgres_store.pool.acquire() as conn, conn.transaction():
        # A normal busy report must not need either table, even if both are locked.
        await conn.execute("LOCK TABLE ra_tasks, ra_commands IN ACCESS EXCLUSIVE MODE")
        async with asyncio.timeout(3):
            for extra in ({}, {"busy_cmd_id": first["cmd_id"]}):
                await robot.handle(sessions["A"], {"type": "readiness", "busy": True, **extra})
    assert (await service.get(USER, task.task_id)).state == "RUNNING"
    assert len(frames["A"]) == 1


async def test_busy_report_only_accepts_matching_unresolved_command_after_disconnect(fleet, postgres_store):
    service, robot, _, bindings, sessions, _, connect = fleet
    task, first = await start(fleet)
    await robot.unregister(sessions["A"])
    session = await connect("A")
    cmd_id = first["cmd_id"]
    assert (await service.get(USER, task.task_id)).state == "CANCELLED"
    async with postgres_store.system_unit_of_work() as tx:
        assert await tx.has_inflight_command(bindings["A"], cmd_id)
        assert await tx.has_inflight_command(bindings["A"], "")
        assert not await tx.has_inflight_command(bindings["B"], cmd_id)
        assert not await tx.has_inflight_command(dict(bindings["A"], customer_id="other-customer"), cmd_id)
        assert not await tx.has_inflight_command(bindings["A"], "another")
        assert not tx.loaded_versions
    for extra in ({}, {"busy_cmd_id": cmd_id}):
        await robot.handle(session, {"type": "readiness", "busy": True, **extra})
    assert not await postgres_store.pool.fetchval("SELECT isolation_reason FROM ra_robot_bindings WHERE binding_id='test-binding'")
    await robot.handle(session, {"type": "cmd_status", "cmd_id": cmd_id, "state": "succeeded"})
    async with postgres_store.system_unit_of_work() as tx:
        assert not await tx.has_inflight_command(bindings["A"], cmd_id)
        assert not await tx.has_inflight_command(bindings["A"], "")


@pytest.mark.parametrize('kind', ['readiness', 'telemetry'])
@pytest.mark.parametrize('receipt', [None, 'running'])
async def test_identical_periodic_reports_preserve_running_and_next_step_once(
        fleet, postgres_store, monkeypatch, tmp_path, kind, receipt):
    service, robot, resources, _, sessions, frames, _ = fleet
    task, first = await start(fleet, receipt)
    frame = (dict(type='readiness', busy=True, nav_server_ready=True,
                  brain_server_ready=True, brain_engine='ready') if kind == 'readiness'
             else dict(type='telemetry', battery=85, location='test-table', observed_at='fixture-time'))
    field = 'busy' if kind == 'readiness' else 'location'
    await robot.handle(sessions['A'], frame)
    before = await service.get(USER, task.task_id)
    old_version = await postgres_store.pool.fetchrow(
        "SELECT version,xmin::text FROM ra_robot_bindings WHERE binding_id='test-binding'")
    read = resources.snapshot
    async def report_between_snapshot_and_validation(*args, **kwargs):
        snapshot = await read(*args, **kwargs)
        # Reproduce the old race if dispatch still reads resources while awaiting
        # a receipt. All reported values are identical to the already stored ones.
        await robot.handle(sessions['A'], frame)
        return snapshot
    with monkeypatch.context() as patch:
        patch.setattr(resources, 'snapshot', report_between_snapshot_and_validation)
        for _ in range(10):
            await robot.handle(sessions['A'], frame)
            await service._dispatch_pending(wait_for_send=True)
            assert await service.get(USER, task.task_id) == before
            assert len(frames['A']) == 1
    row = await postgres_store.pool.fetchrow(
        "SELECT version,xmin::text,observations FROM ra_robot_bindings WHERE binding_id='test-binding'")
    assert json.loads(row['observations']) == {}
    observations = sessions['A'].observations
    assert (row['version'], row['xmin']) == tuple(old_version)
    assert observations[field]['value'] == frame[field]
    assert observations[field]['connection_generation'] == sessions['A'].generation
    await robot.handle(sessions['A'], dict(type='cmd_status', cmd_id=first['cmd_id'], state='succeeded'))
    await robot.handle(sessions['A'], dict(type='readiness', busy=False))
    await asyncio.gather(*(service._dispatch_pending(wait_for_send=True) for _ in range(3)))
    assert len(frames['A']) == 2 and frames['A'][1]['skill'] == 'vla_skill'
    assert frames['A'][1]['cmd_id'] != first['cmd_id']
    await robot.handle(sessions['A'], dict(type='cmd_status', cmd_id=frames['A'][1]['cmd_id'], state='succeeded'))
    completed = await service.get(USER, task.task_id)
    assert completed.state == 'SUCCEEDED' and completed.allocation_robot_binding_id is None
    (tmp_path / 'ordinary-report-flow.json').write_text(json.dumps(
        dict(report=frame, before=asdict(before), completed=asdict(completed),
             commands=frames['A'], saved_observation=observations[field]),
        ensure_ascii=False, indent=2, default=str), encoding='utf-8')


@pytest.mark.parametrize('restriction', ['navigation', 'brain', 'place', 'skill', 'expired', 'authorization'])
async def test_newest_state_is_checked_after_current_command_finishes(fleet, postgres_store, restriction):
    service, robot, _, _, sessions, frames, _ = fleet
    task, first = await start(fleet)
    if restriction == 'authorization':
        service.policy.result = 'deny'
    elif restriction == 'expired':
        sessions['A'].observations['brain_server_ready']['received_at'] = '2000-01-01T00:00:00+00:00'
    else:
        values = {'navigation': {'nav_server_ready': False}, 'brain': {'brain_server_ready': False},
                  'place': {'waypoint_names': ['different']}, 'skill': {'brain_skills': []}}
        await robot.handle(sessions['A'], dict(type='readiness', **values[restriction]))
    await service._dispatch_pending(wait_for_send=True)
    assert (await service.get(USER, task.task_id)).state == 'RUNNING'
    await robot.handle(sessions['A'], dict(type='cmd_status', cmd_id=first['cmd_id'], state='succeeded'))
    await service._dispatch_pending(wait_for_send=True)
    blocked = await service.get(USER, task.task_id)
    assert blocked.state == 'BLOCKED' and blocked.reason_code
    if restriction in {'navigation', 'brain', 'expired'}:
        assert blocked.reason_code == 'READINESS_UNKNOWN'
    elif restriction == 'authorization':
        assert blocked.reason_code == 'AUTHORIZATION_DENY'
    assert len(frames['A']) == 1
    assert blocked.result_summary[0]['outcome'] == 'SUCCEEDED'


@pytest.mark.parametrize('fault', ['cancel', 'disconnect', 'disabled', 'unknown_command', 'wrong_busy_id'])
async def test_waiting_for_receipt_does_not_hide_real_control_events(fleet, postgres_store, fault):
    service, robot, _, _, sessions, frames, _ = fleet
    task, first = await start(fleet)
    await robot.handle(sessions['A'], dict(type='readiness', busy=True))
    await service._dispatch_pending(wait_for_send=True)
    if fault == 'cancel':
        current = await service.get(USER, task.task_id)
        await service.cancel(USER, task.task_id, current.version, 'stop')
        assert frames['A'][-1] == {'type': 'cancel', 'cmd_id': first['cmd_id']}
        assert (await service.get(USER, task.task_id)).state == 'CANCEL_REQUESTED'
        await robot.handle(sessions['A'], dict(type='cmd_status', cmd_id=first['cmd_id'], state='failed'))
    elif fault == 'disconnect':
        await robot.unregister(sessions['A'])
    elif fault == 'disabled':
        await postgres_store.pool.execute(
            "UPDATE ra_robot_bindings SET enabled=false,version=version+1 WHERE binding_id='test-binding'")
    elif fault == 'wrong_busy_id':
        await robot.handle(sessions['A'], dict(type='readiness', busy=True, busy_cmd_id='wrong-id'))
    else:
        await robot.handle(sessions['A'], dict(type='hello', robot_id='test-robot', busy_cmd_id='unknown-command'))
    await service.schedule_and_dispatch(postgres_store.deployment_id)
    result = await service.get(USER, task.task_id)
    expected = {'cancel': ('CANCELLED', ''), 'disconnect': ('CANCELLED', 'COMMAND_CONNECTION_LOST'),
                'disabled': ('CANCELLED', 'ROBOT_DISABLED'), 'unknown_command': ('BLOCKED', 'UNTRACKED_EXECUTION'),
                'wrong_busy_id': ('BLOCKED', 'UNTRACKED_EXECUTION')}
    assert (result.state, result.reason_code) == expected[fault]
    if fault == 'disconnect':
        assert result.result_summary[0]['outcome'] == 'RESULT_UNKNOWN'
        assert result.allocation_robot_binding_id is None
    assert len([frame for frame in frames['A'] if frame['type'] == 'command']) == 1


async def test_old_scan_cannot_recheck_a_command_already_sent(fleet, monkeypatch):
    from contextlib import asynccontextmanager
    service, robot, resources, _, sessions, frames, connect = fleet
    await connect('A')
    task = await submit_and_plan(service, USER, INPUT, 'old-scan')
    entered, resume = asyncio.Event(), asyncio.Event()
    original_uow = service.store.system_unit_of_work

    @asynccontextmanager
    async def pause_old_scan():
        scanned = False
        async with original_uow() as tx:
            original_list = tx.list_dispatch_tasks
            async def listing():
                nonlocal scanned
                result = await original_list()
                scanned = True
                return result
            tx.list_dispatch_tasks = listing
            yield tx
        if scanned and asyncio.current_task().get_name() == 'old-report-scan':
            entered.set()
            await resume.wait()

    read = resources.snapshot
    async def report_during_read(*args, **kwargs):
        value = await read(*args, **kwargs)
        await robot.handle(sessions['A'], dict(type='readiness', busy=True))
        return value

    with monkeypatch.context() as patch:
        patch.setattr(service.store, 'system_unit_of_work', pause_old_scan)
        old = asyncio.create_task(service._dispatch_pending(wait_for_send=True), name='old-report-scan')
        try:
            await asyncio.wait_for(entered.wait(), 3)
            await service._dispatch_pending(wait_for_send=True)
            assert len(frames['A']) == 1
            before = await service.get(USER, task.task_id)
            assert before.state == 'RUNNING'
            patch.setattr(resources, 'snapshot', report_during_read)
            resume.set()
            await asyncio.wait_for(old, 3)
            assert await service.get(USER, task.task_id) == before
            assert len(frames['A']) == 1
        finally:
            resume.set()
            await old
