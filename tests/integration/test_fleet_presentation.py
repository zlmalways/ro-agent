# ruff: noqa: F811 -- imported pytest fixture
from dataclasses import replace
import json
from unittest.mock import AsyncMock
import pytest
from robot_agent.domain.models import ConflictError, DependencyUnavailable, PlanError
from tests.integration.test_scheduling import fleet, USER, ADMIN, INPUT  # noqa: F401
from tests.fixtures.submission import submit_and_plan

pytestmark = pytest.mark.integration


async def test_list_includes_offline_disabled_and_keeps_customer_scope(fleet, postgres_store):
    _, _, resources, _, _, _, connect = fleet
    await connect("A")
    await postgres_store.pool.execute(
        "UPDATE ra_robot_bindings SET enabled=false WHERE binding_id='binding-b'"
    )
    rows = await resources.list_robots(USER)
    assert {r.binding_id for r in rows} == {"test-binding", "binding-b"}
    assert next(r for r in rows if r.binding_id == "test-binding").connected
    b = await resources.robot_detail(USER, "binding-b")
    assert not b.robot.enabled and b.snapshot is None
    with pytest.raises(PermissionError):
        await resources.robot_detail(USER, "binding-c")
    assert await resources.list_robots(replace(USER, customer_id="empty")) == []


async def test_bad_new_report_never_overwrites_or_refreshes_good_data(fleet, postgres_store):
    _, robot, resources, _, sessions, _, connect = fleet
    await connect("A")
    await connect("B")
    generation = sessions["B"].generation
    before = robot.reported_state(USER.customer_id, "binding-b", generation)
    assert before["nav_server_ready"]["value"] is True
    with pytest.raises(PlanError):
        await robot.handle(sessions["B"], {"type": "readiness", "brain_skills": 7, "nav_server_ready": True})
    assert robot.reported_state(USER.customer_id, "binding-b", generation) == before
    assert json.loads(await postgres_store.pool.fetchval(
        "SELECT observations FROM ra_robot_bindings WHERE binding_id='binding-b'")) == {}
    assert (await resources.snapshot(USER, "test-binding")).brain_skills


@pytest.mark.parametrize(
    "path,value",
    [
        ("{brain_skills,value}", "7"),
        ("{nav_server_ready,value}", '"yes"'),
        ("{nav_server_ready,received_at}", '"bad-time"'),
        ("{busy,connection_generation}", '"wrong"'),
    ],
)
async def test_corrupt_database_copy_does_not_change_live_state(fleet, postgres_store, path, value):
    _, robot, resources, _, sessions, _, connect = fleet
    await connect("A")
    await connect("B")
    original = robot.reported_state(USER.customer_id, "binding-b", sessions["B"].generation)
    keys = path.strip("{}").split(",")
    legacy = await postgres_store.pool.fetchval(
        "UPDATE ra_robot_bindings SET observations=jsonb_set($1::jsonb,$2::text[],$3::jsonb) "
        "WHERE binding_id='binding-b' RETURNING observations", json.dumps(original), keys, value)
    assert json.loads(legacy)[keys[0]][keys[1]] == json.loads(value)
    details = await resources.online_robot_details(USER)
    assert {snap.robot_binding_id for snap in details} == {"test-binding", "binding-b"}
    assert (await resources.robot_detail(USER, "binding-b")).robot.issues == ()
    assert (await resources.snapshot(USER, "binding-b")).readiness["nav_server_ready"] is True


async def test_null_is_unknown_and_disconnect_removes_live_report(fleet):
    _, robot, resources, _, sessions, _, connect = fleet
    await connect("A")
    await robot.handle(sessions["A"], {"type": "readiness", "nav_server_ready": None})
    detail = await resources.robot_detail(USER, "test-binding")
    assert "nav_server_ready" not in detail.snapshot.readiness
    await robot.unregister(sessions["A"])
    detail = await resources.robot_detail(USER, "test-binding")
    assert not detail.robot.connected and detail.snapshot is None
    assert detail.last_report == {}


@pytest.mark.parametrize(
    "error", [RuntimeError("database offline"), TypeError("program bug"), ValueError("program bug")]
)
async def test_database_and_program_errors_are_not_swallowed(fleet, monkeypatch, error):
    _, _, resources, _, _, _, connect = fleet
    await connect("A")
    monkeypatch.setattr(resources, "_snapshot", AsyncMock(side_effect=error))
    with pytest.raises(type(error), match=str(error)):
        await resources.online_robot_details(USER)
    with pytest.raises(type(error), match=str(error)):
        await resources.robot_detail(USER, "test-binding")


async def test_credential_and_bad_data_reasons_coexist_and_repair_is_narrow(fleet, postgres_store):
    _, robot, resources, _, sessions, _, connect = fleet
    await connect("B")
    resources.missing_credentials = frozenset({(USER.customer_id, "binding-b")})
    await postgres_store.pool.execute(
        "UPDATE ra_robot_bindings SET isolation_reason='EVIDENCE_CONFLICT',enabled=false,observations=jsonb_set(observations,'{brain_skills,value}','7') WHERE binding_id='binding-b'"
    )
    before = await resources.robot_detail(USER, "binding-b")
    assert {"CREDENTIAL_MISSING", "DISABLED", "ISOLATED"} <= set(before.robot.issues)
    resources.missing_credentials = frozenset()
    after = await resources.robot_detail(USER, "binding-b")
    assert "CREDENTIAL_MISSING" not in after.robot.issues
    assert {"DISABLED", "ISOLATED"} <= set(after.robot.issues)
    assert after.snapshot is None


async def test_resource_read_and_write_target_exact_robot(fleet):
    _, _, resources, _, _, _, _ = fleet
    await resources.put(
        ADMIN, "test-binding", "environment", {"other": "A新地点"}, ("test:source",), base_version=1
    )
    assert (await resources.read(ADMIN, "environment", "binding-b"))["entries"] == {"test-table": "桌边 B"}
    assert (await resources.read(ADMIN, "environment", "test-binding"))["revision"] == 2
    with pytest.raises(PermissionError):
        await resources.read(USER, "environment", "binding-c")
    with pytest.raises(DependencyUnavailable):
        await resources.read(USER, "environment")


async def test_task_allocation_plan_and_command_have_distinct_lifetimes(fleet):
    service, _, _, _, _, _, connect = fleet
    await connect("A")
    service.policy.result = "require_confirmation"
    view = await submit_and_plan(service, USER, INPUT, "waiting")
    assert view.allocation_robot_binding_id is None
    assert view.plan_robot_binding_id == "test-binding"
    approved = await service.decide(
        ADMIN, view.task_id, view.version, "approve", "approve", expected_turn_id=view.turn_id, plan_id=view.plan_id
    )
    assert approved.state == "RUNNING" and approved.allocation_robot_binding_id == "test-binding"
    history = await service.history(USER, limit=10, before=None)
    home = await service.home_tasks(USER)
    for controls in (approved.interaction, history["tasks"][0]["interaction"], home[0]["interaction"]):
        assert controls["can_stop_execution"]
    await service._dispatch_pending(wait_for_send=True)
    running = await service.get(USER, view.task_id)
    assert running.allocation_robot_binding_id == "test-binding"
    assert running.result_summary[0]["robot_binding_id"] == running.allocation_robot_binding_id
    await connect("B")
    history = await service.history(USER, limit=10, before=None)
    assert history["tasks"][0]["plan_robot_binding_id"] == "test-binding"
    assert history["tasks"][0]["allocation_robot_binding_id"] == "test-binding"
    home = await service.home_tasks(USER)
    for controls in (running.interaction, history["tasks"][0]["interaction"], home[0]["interaction"]):
        assert controls["can_stop_execution"]
    paused = await service.pause_execution(
        USER, running.task_id, running.version, "pause", expected_turn_id=running.turn_id,
        plan_id=running.plan_id, expected_command_id=running.result_summary[0]["command_id"])
    assert paused.state == "PAUSE_REQUESTED"


async def test_unallocated_plan_can_only_cancel_whole_turn(fleet):
    service, _, _, _, _, frames, connect = fleet
    await connect("A")
    service.policy.result = "require_confirmation"
    first = await submit_and_plan(service, USER, INPUT, "first")
    pending = await submit_and_plan(service, USER, INPUT, "new")
    for plan in (first, pending):
        task = await service.decide(USER, plan.task_id, plan.version, "approve", plan.task_id,
                                    expected_turn_id=plan.turn_id, plan_id=plan.plan_id)
    assert task.state == "QUEUED" and task.allocation_robot_binding_id is None
    assert task.interaction["can_stop"] and not task.interaction["can_stop_execution"]
    with pytest.raises(ConflictError, match="EXECUTION_NOT_PAUSABLE"):
        await service.pause_execution(USER, task.task_id, task.version, "pause", expected_turn_id=task.turn_id,
                                      plan_id=task.plan_id, expected_command_id="")
    ended = await service.cancel(USER, task.task_id, task.version, "cancel", expected_turn_id=task.turn_id)
    await service._dispatch_pending(wait_for_send=True)
    assert ended.state == "CANCELLED" and len(frames["A"]) == 1
    assert frames["A"][0]["plan_id"] == first.plan_id


async def test_actual_robot_catalog_is_grounded_in_registered_capability(fleet):
    _, robot, resources, _, sessions, _, connect = fleet
    await connect("A")
    await robot.handle(
        sessions["A"],
        {
            "type": "readiness",
            "brain_skills": [
                {"id": "test-pick", "name": "拿水", "description": "拿瓶水", "status": "ready"},
                {"id": "unregistered", "name": "未登记", "description": "不可采用", "status": "ready"},
            ],
        },
    )
    assert set((await resources.snapshot(USER, "test-binding")).brain_skills) == {"test-pick"}


async def test_clarification_and_cancel_display_no_current_allocation(fleet):
    service, _, _, _, _, _, connect = fleet
    await connect("A")
    plan = service.planner.value
    service.planner.value = {"outcome": "reply", "text": "去哪？"}
    view = await submit_and_plan(service, USER, replace(INPUT, text="移动一下"), "ask")
    assert view.state == "REPLIED" and view.interaction["can_message"]
    assert view.allocation_robot_binding_id is None and view.plan_robot_binding_id is None
    assert any(m["role"] == "assistant" and m["content"] == "去哪？" for m in view.messages)

    service.planner.value = plan
    service.policy.result = "require_confirmation"
    answer = await service.message(USER, view.task_id, INPUT, "answer")
    await service.schedule_pending(service.store.deployment_id, task_id=answer.turn_id)
    planned = await service.get(USER, view.task_id)
    assert planned.task_id == view.task_id and planned.turn_id == answer.turn_id != view.turn_id
    assert [m["content"] for m in planned.messages if m["role"] == "user"] == ["移动一下", INPUT.text]
    assert planned.state == "WAITING_APPROVAL" and planned.plan_robot_binding_id == "test-binding"
    cancelled = await service.cancel(USER, planned.task_id, planned.version, "cancel-follow-up", expected_turn_id=planned.turn_id)
    assert cancelled.state == "CANCELLED" and cancelled.allocation_robot_binding_id is None


async def test_queued_task_is_not_shown_as_allocated(fleet):
    service, _, _, _, _, _, connect = fleet
    await connect("A")
    first = await submit_and_plan(service, USER, INPUT, "first")
    await service._dispatch_pending(wait_for_send=True)
    running = await service.get(USER, first.task_id)
    assert running.allocation_robot_binding_id == "test-binding"
    assert running.result_summary[0]["robot_binding_id"] == "test-binding"
    second = await submit_and_plan(service, USER, INPUT, "second")
    assert second.state == "QUEUED"
    assert second.allocation_robot_binding_id is None and second.plan_robot_binding_id is None
