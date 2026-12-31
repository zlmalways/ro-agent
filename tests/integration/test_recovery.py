from tests.fixtures.submission import dispatch_ready, submit_and_plan
import pytest

from robot_agent.domain.models import RobotEvent, TaskInput, TrustedContext


pytestmark = pytest.mark.integration
CONTEXT = TrustedContext("test-customer", "user", "test-user")
INPUT = TaskInput("req", "web", "test", "")


async def test_command_timeout_unknown_keeps_slot(persisted_service, postgres_store):
    service, robot = persisted_service
    first = await submit_and_plan(service, CONTEXT, INPUT, "first")
    assert len(robot.sent) == 1
    second = await submit_and_plan(service, CONTEXT, INPUT, "second")
    service.command_timeout_seconds = 30
    robot.session.dispatch_started_at -= 60
    await service.expire_commands("test-deployment")
    await service.schedule_pending("test-deployment")
    await dispatch_ready(service)
    assert len(robot.sent) == 1
    first_after = await service.get(CONTEXT, first.task_id)
    assert first_after.result_summary[0]["outcome"] == "RESULT_UNKNOWN"
    assert (await service.get(CONTEXT, second.task_id)).result_summary == ()
    assert await postgres_store.pool.fetchval("SELECT task_id FROM ra_execution_guard") == first.task_id


async def test_disconnect_result_resolves_unknown_without_repeating_step(persisted_service):
    service, robot = persisted_service
    view = await submit_and_plan(service, CONTEXT, INPUT, "key")
    await dispatch_ready(service)
    await service.on_robot_disconnected({"customer_id": CONTEXT.customer_id, "binding_id": "test-binding"}, 1)
    await service.on_robot_event(RobotEvent("terminal", CONTEXT.customer_id, "test-binding", 1,
                                          robot.sent[0].command_id, "succeeded"))
    await dispatch_ready(service)
    assert len(robot.sent) == 1
    after = await service.get(CONTEXT, view.task_id)
    assert after.result_summary[0]["outcome"] == "SUCCEEDED"
    assert after.state == "CANCELLED" and after.reason_code == "COMMAND_CONNECTION_LOST"


async def test_late_conflict_disputes_only_conflicting_task_without_isolating_robot(persisted_service, postgres_store):
    service, robot = persisted_service
    old = await submit_and_plan(service, CONTEXT, INPUT, "old")
    await dispatch_ready(service)
    await service.on_robot_event(RobotEvent("old-first", CONTEXT.customer_id, "test-binding", 1,
                                          robot.sent[0].command_id, "succeeded"))
    await dispatch_ready(service)
    old_command = robot.sent[1]
    await service.on_robot_event(RobotEvent("old-last", CONTEXT.customer_id, "test-binding", 1,
                                          old_command.command_id, "succeeded"))
    new = await submit_and_plan(service, CONTEXT, INPUT, "new")
    await dispatch_ready(service)
    await service.on_robot_event(RobotEvent("conflict", CONTEXT.customer_id, "test-binding", 1,
                                          old_command.command_id, "failed"))
    assert (await service.get(CONTEXT, old.task_id)).state == "SUCCEEDED"
    assert (await service.get(CONTEXT, old.task_id)).result_disputed
    current = await service.get(CONTEXT, new.task_id)
    assert current.state == "RUNNING"
    assert not current.result_disputed
    assert await postgres_store.pool.fetchval("SELECT task_id FROM ra_execution_guard") == new.task_id
    assert await postgres_store.pool.fetchval("SELECT isolation_reason FROM ra_robot_bindings") == ""


async def test_readiness_clears_legacy_evidence_conflict_isolation(persisted_service, postgres_store):
    service, _ = persisted_service
    binding = {"customer_id": CONTEXT.customer_id, "binding_id": "test-binding"}
    await postgres_store.pool.execute(
        "UPDATE ra_robot_bindings SET isolation_reason='EVIDENCE_CONFLICT' WHERE customer_id=$1 AND binding_id=$2",
        CONTEXT.customer_id, "test-binding")
    # Partial readiness (brain not ready) must NOT clear isolation.
    await service.on_robot_observation(binding, 1, {
        "type": "readiness", "nav_server_ready": True, "brain_server_ready": False, "brain_engine": "starting",
    })
    assert await postgres_store.pool.fetchval("SELECT isolation_reason FROM ra_robot_bindings") == "EVIDENCE_CONFLICT"
    # Complete readiness clears EVIDENCE_CONFLICT isolation.
    await service.on_robot_observation(binding, 1, {
        "type": "readiness", "nav_server_ready": True, "brain_server_ready": True, "brain_engine": "ready",
    })
    assert await postgres_store.pool.fetchval("SELECT isolation_reason FROM ra_robot_bindings") == ""
    # Non-conflict isolation (e.g. UNTRACKED_EXECUTION) is NOT cleared by readiness.
    await postgres_store.pool.execute(
        "UPDATE ra_robot_bindings SET isolation_reason='UNTRACKED_EXECUTION' WHERE customer_id=$1 AND binding_id=$2",
        CONTEXT.customer_id, "test-binding")
    await service.on_robot_observation(binding, 1, {
        "type": "readiness", "nav_server_ready": True, "brain_server_ready": True, "brain_engine": "ready",
    })
    assert await postgres_store.pool.fetchval("SELECT isolation_reason FROM ra_robot_bindings") == "UNTRACKED_EXECUTION"


async def test_unchanged_recover_is_idempotent(persisted_service):
    service, _ = persisted_service
    view = await submit_and_plan(service, CONTEXT, INPUT, "key")
    await dispatch_ready(service)
    await service.recover("test-deployment")
    first = await service.get(CONTEXT, view.task_id)
    await service.recover("test-deployment")
    assert await service.get(CONTEXT, view.task_id) == first


async def test_prepared_command_is_preserved_but_never_sent_after_restart(persisted_service, postgres_store):
    service, robot = persisted_service
    service.policy.result = "require_confirmation"
    view = await submit_and_plan(service, CONTEXT, INPUT, "key")
    await service.recover("test-deployment")
    await service.schedule_pending("test-deployment")
    await dispatch_ready(service)
    assert not robot.sent
    assert await postgres_store.pool.fetchval("SELECT reason_code FROM ra_tasks") == "RESTART_TASK_LOST"


async def test_policy_rechecked_between_prepare_and_dispatch(persisted_service):
    service, robot = persisted_service
    original = service.policy.evaluate
    checks = 0

    async def changed_policy(context, plan, approvals):
        nonlocal checks
        checks += 1
        return await original(context, plan, approvals) if checks == 1 else "deny"

    service.policy.evaluate = changed_policy
    await submit_and_plan(service, CONTEXT, INPUT, "key")
    await dispatch_ready(service)
    assert robot.sent == []
