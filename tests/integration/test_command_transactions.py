"""Real commits/rollbacks; the simulated robot stays under tests/fixtures."""
from tests.fixtures.submission import submit_and_plan

import asyncio

import asyncpg
import pytest

from robot_agent.adapters.dlv0 import Dlv0Robot
from tests.integration.test_robot_ws import connect_session
from robot_agent.domain.models import ConflictError, RobotEvent, TaskInput, TrustedContext


pytestmark = pytest.mark.integration
CONTEXT = TrustedContext("test-customer", "user", "test-user")
INPUT = TaskInput("req", "web", "test: fetch cup", "")


async def install_deferred_failure(store, condition):
    # Inject a real COMMIT-time failure, rather than replacing the store with a mock.
    await store.pool.execute(f"""
        CREATE FUNCTION test_fail_command_commit() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF {condition} THEN
                RAISE EXCEPTION 'test commit rejected' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END $$;
        CREATE CONSTRAINT TRIGGER test_command_commit
        AFTER INSERT OR UPDATE ON ra_commands DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION test_fail_command_commit();
    """)


@pytest.mark.parametrize(("report", "outcome"), [("pending", "NONE"), ("running", "RUNNING")])
async def test_inflight_command_is_live_until_result(persisted_service, postgres_store, report, outcome):
    service, robot = persisted_service
    view = await submit_and_plan(service, CONTEXT, INPUT, "key")
    await service._dispatch_pending(wait_for_send=True)
    command, = robot.sent
    await service.on_robot_event(RobotEvent("progress", CONTEXT.customer_id, "test-binding", 1,
                                           command.command_id, report))
    await service._dispatch_pending(wait_for_send=True)
    live = await service.get(CONTEXT, view.task_id)
    assert robot.sent == [command]
    assert [(c["command_id"], c["outcome"]) for c in live.result_summary] == [(command.command_id, outcome)]
    assert await postgres_store.pool.fetchval("SELECT count(*) FROM ra_commands") == 0
    assert await postgres_store.pool.fetchval("SELECT count(*) FROM ra_robot_events") == 0
    assert await postgres_store.pool.fetchval("SELECT task_id FROM ra_execution_guard") == view.task_id


async def test_terminal_updates_atomically(persisted_service, postgres_store):
    service, robot = persisted_service
    view = await submit_and_plan(service, CONTEXT, INPUT, "key")
    await service._dispatch_pending(wait_for_send=True)
    command = robot.sent[0]
    event = RobotEvent("result-1", CONTEXT.customer_id, "test-binding", 1, command.command_id, "succeeded")
    await service.on_robot_event(event)
    first = await service.get(CONTEXT, view.task_id)
    await service.on_robot_event(event)
    await service.on_robot_event(RobotEvent("replayed-result", CONTEXT.customer_id, "test-binding", 1,
                                          command.command_id, "succeeded"))
    await service.on_robot_event(RobotEvent("late-running", CONTEXT.customer_id, "test-binding", 1,
                                          command.command_id, "running"))
    assert await service.get(CONTEXT, view.task_id) == first
    assert first.result_summary[0]["outcome"] == "SUCCEEDED"
    async with postgres_store.unit_of_work(CONTEXT) as tx:
        assert (await tx.load_task(view.task_id)).completed == ("s1",)
    assert await postgres_store.pool.fetchval("SELECT next_step_id FROM ra_units") == "s2"
    assert await postgres_store.pool.fetchval("SELECT count(*) FROM ra_robot_events WHERE event_id = 'result-1'") == 1


async def test_failed_terminal_commit_leaves_no_partial_result(persisted_service, postgres_store):
    service, robot = persisted_service
    view = await submit_and_plan(service, CONTEXT, INPUT, "key")
    await service._dispatch_pending(wait_for_send=True)
    before = await service.get(CONTEXT, view.task_id)
    await install_deferred_failure(postgres_store, "NEW.outcome = 'SUCCEEDED'")
    with pytest.raises(asyncpg.CheckViolationError):
        await service.on_robot_event(RobotEvent("failed-commit-event", CONTEXT.customer_id, "test-binding", 1,
                                              robot.sent[0].command_id, "succeeded"))
    assert await service.get(CONTEXT, view.task_id) == before
    assert await postgres_store.pool.fetchval("SELECT count(*) FROM ra_robot_events") == 0
    assert await postgres_store.pool.fetchval("SELECT next_step_id FROM ra_units") == "s1"


async def test_one_receipt_retries_only_its_result(persisted_service, postgres_store):
    service, _ = persisted_service
    robot = Dlv0Robot(service=service, write_gate=service.ownership, max_frame_bytes=8192)
    service.robot = robot
    session, frames = await connect_session(robot, busy=False)
    try:
        await submit_and_plan(service, CONTEXT, INPUT, "key")
        await service._dispatch_pending(wait_for_send=True)
        first, = frames
        assert first["skill"] == "move_to"
        await install_deferred_failure(postgres_store, "NEW.outcome = 'SUCCEEDED'")
        await robot.handle(session, {"type": "cmd_status", "cmd_id": first["cmd_id"], "state": "succeeded"})
        assert session.has_pending_result(first["cmd_id"])
        await service._dispatch_pending(wait_for_send=True)
        assert frames == [first]
        assert await postgres_store.pool.fetchval("SELECT count(*) FROM ra_commands") == 0
        assert await postgres_store.pool.fetchval("SELECT next_step_id FROM ra_units") == "s1"

        await postgres_store.pool.execute("DROP TRIGGER test_command_commit ON ra_commands")
        async with asyncio.timeout(5):
            while session.has_pending_result(first["cmd_id"]):
                await asyncio.sleep(0.02)
        rows = await postgres_store.pool.fetch("SELECT command_id,outcome FROM ra_commands")
        assert [tuple(row) for row in rows] == [(first["cmd_id"], "SUCCEEDED")]
        assert await postgres_store.pool.fetchval("SELECT count(*) FROM ra_robot_events") == 1
        await service._dispatch_pending(wait_for_send=True)
        await service._dispatch_pending(wait_for_send=True)
        assert [frame["skill"] for frame in frames] == ["move_to", "vla_skill"]
    finally:
        await robot.close()
        await robot.unregister(session)


async def test_concurrent_dispatch_creates_one_command(persisted_service, postgres_store):
    service, robot = persisted_service
    await submit_and_plan(service, CONTEXT, INPUT, "key")
    await asyncio.gather(service._dispatch_pending(wait_for_send=True), service._dispatch_pending(wait_for_send=True))
    assert len(robot.sent) == 1
    assert await postgres_store.pool.fetchval("SELECT count(*) FROM ra_commands") == 0
    assert await postgres_store.pool.fetchval("SELECT count(*) FROM ra_execution_guard WHERE task_id IS NOT NULL") == 1


async def test_one_robot_has_one_active_task(persisted_service, postgres_store):
    service, robot = persisted_service
    first = await submit_and_plan(service, CONTEXT, INPUT, "first-key")
    second = await submit_and_plan(service, CONTEXT, INPUT, "second-key")
    await service._dispatch_pending(wait_for_send=True)
    await service._dispatch_pending(wait_for_send=True)
    assert len(robot.sent) == 1
    assert robot.sent[0].task_id == first.task_id
    assert (await service.get(CONTEXT, second.task_id)).result_summary == ()


async def test_feedback_before_send_return_preserves_success(persisted_service):
    service, robot = persisted_service
    view = await submit_and_plan(service, CONTEXT, INPUT, "key")
    original_send = robot.send

    async def send_then_receive(command):
        result = await original_send(command)
        await service.on_robot_event(RobotEvent("early", CONTEXT.customer_id, "test-binding", 1,
                                              command.command_id, "succeeded"))
        return result

    robot.send = send_then_receive
    await service._dispatch_pending(wait_for_send=True)
    result = await service.get(CONTEXT, view.task_id)
    assert result.result_summary[0]["outcome"] == "SUCCEEDED"
    assert result.result_summary[0]["dispatch_state"] == "SENT"


async def test_event_id_cannot_be_reused_for_different_result(persisted_service, postgres_store):
    service, robot = persisted_service
    view = await submit_and_plan(service, CONTEXT, INPUT, "key")
    await service._dispatch_pending(wait_for_send=True)
    command = robot.sent[0]
    await service.on_robot_event(RobotEvent("same-id", CONTEXT.customer_id, "test-binding", 1,
                                          command.command_id, "succeeded"))
    before = await service.get(CONTEXT, view.task_id)
    with pytest.raises(ConflictError):
        await service.on_robot_event(RobotEvent("same-id", CONTEXT.customer_id, "test-binding", 1,
                                              command.command_id, "failed"))
    assert await service.get(CONTEXT, view.task_id) == before
    assert await postgres_store.pool.fetchval("SELECT payload->>'state' FROM ra_robot_events WHERE event_id='same-id'") == "succeeded"


async def test_command_wire_is_immutable_in_database(persisted_service, postgres_store):
    service, robot = persisted_service
    await submit_and_plan(service, CONTEXT, INPUT, "key")
    await service._dispatch_pending(wait_for_send=True)
    command, = robot.sent
    await service.on_robot_event(RobotEvent("result-1", CONTEXT.customer_id, "test-binding", 1,
                                           command.command_id, "succeeded"))
    assert await postgres_store.pool.fetchval("SELECT command_id FROM ra_commands") == command.command_id
    with pytest.raises(asyncpg.CheckViolationError):
        await postgres_store.pool.execute("UPDATE ra_commands SET wire_args='{}'::jsonb")
    assert robot.sent[0].wire_args == {"location": "test-table"}


async def test_validation_record_failure_never_creates_executable_plan(persisted_service, postgres_store):
    service, robot = persisted_service
    await postgres_store.pool.execute("""
        CREATE FUNCTION test_fail_validation() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.kind='validation' THEN RAISE EXCEPTION 'test validation rejected' USING ERRCODE='23514'; END IF;
            RETURN NEW;
        END $$;
        CREATE CONSTRAINT TRIGGER test_validation_commit AFTER INSERT ON ra_decisions
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION test_fail_validation();
    """)
    with pytest.raises(asyncpg.CheckViolationError):
        await submit_and_plan(service, CONTEXT, INPUT, "key")
    await service._dispatch_pending(wait_for_send=True)
    assert robot.sent == []
    assert await postgres_store.pool.fetchval("SELECT count(*) FROM ra_plans") == 0
    assert await postgres_store.pool.fetchval("SELECT state FROM ra_tasks") == "PLANNING"
