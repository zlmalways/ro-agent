"""Business-level command atomicity, locking, deduplication, and immutability against PostgreSQL."""
import asyncio

import asyncpg
import pytest

from robot_agent.domain.models import ConflictError, RobotEvent, TaskInput, TrustedContext
from tests.fixtures.submission import dispatch_ready, submit_and_plan


pytestmark = pytest.mark.integration
CONTEXT = TrustedContext("test-customer", "user", "test-user")
INPUT = TaskInput("req", "web", "test: fetch cup", "")


async def install_deferred_failure(store, condition):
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


async def test_terminal_updates_atomically(persisted_service):
    service, robot = persisted_service
    view = await submit_and_plan(service, CONTEXT, INPUT, "key")
    await dispatch_ready(service)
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


async def test_failed_terminal_commit_leaves_no_partial_result(persisted_service, postgres_store):
    service, robot = persisted_service
    view = await submit_and_plan(service, CONTEXT, INPUT, "key")
    await dispatch_ready(service)
    before = await service.get(CONTEXT, view.task_id)
    await install_deferred_failure(postgres_store, "NEW.outcome = 'SUCCEEDED'")
    with pytest.raises(asyncpg.CheckViolationError):
        await service.on_robot_event(RobotEvent("failed-commit-event", CONTEXT.customer_id, "test-binding", 1,
                                              robot.sent[0].command_id, "succeeded"))
    assert await service.get(CONTEXT, view.task_id) == before


async def test_concurrent_dispatch_creates_one_command(persisted_service):
    service, robot = persisted_service
    view = await submit_and_plan(service, CONTEXT, INPUT, "key")
    await asyncio.gather(dispatch_ready(service), dispatch_ready(service))
    assert len(robot.sent) == 1
    current = await service.get(CONTEXT, view.task_id)
    assert current.allocation_robot_binding_id == "test-binding"


async def test_one_robot_has_one_active_task(persisted_service):
    service, robot = persisted_service
    first = await submit_and_plan(service, CONTEXT, INPUT, "first-key")
    second = await submit_and_plan(service, CONTEXT, INPUT, "second-key")
    await dispatch_ready(service)
    await dispatch_ready(service)
    assert len(robot.sent) == 1
    assert robot.sent[0].task_id == first.task_id
    assert (await service.get(CONTEXT, second.task_id)).result_summary == ()


async def test_feedback_before_send_return_preserves_success(persisted_service):
    service, robot = persisted_service
    original_send = robot.send

    async def send_then_receive(command):
        result = await original_send(command)
        if len(robot.sent) == 1:
            await service.on_robot_event(RobotEvent("early", CONTEXT.customer_id, "test-binding", 1,
                                                  command.command_id, "succeeded"))
        return result

    robot.send = send_then_receive
    view = await submit_and_plan(service, CONTEXT, INPUT, "key")
    await dispatch_ready(service)
    result = await service.get(CONTEXT, view.task_id)
    assert result.result_summary[0]["outcome"] == "SUCCEEDED"
    assert result.result_summary[0]["dispatch_state"] == "SENT"


async def test_event_id_cannot_be_reused_for_different_result(persisted_service):
    service, robot = persisted_service
    view = await submit_and_plan(service, CONTEXT, INPUT, "key")
    await dispatch_ready(service)
    command = robot.sent[0]
    await service.on_robot_event(RobotEvent("same-id", CONTEXT.customer_id, "test-binding", 1,
                                          command.command_id, "succeeded"))
    before = await service.get(CONTEXT, view.task_id)
    with pytest.raises(ConflictError):
        await service.on_robot_event(RobotEvent("same-id", CONTEXT.customer_id, "test-binding", 1,
                                              command.command_id, "failed"))
    assert await service.get(CONTEXT, view.task_id) == before


async def test_command_wire_is_immutable_in_database(persisted_service, postgres_store):
    service, robot = persisted_service
    await submit_and_plan(service, CONTEXT, INPUT, "key")
    await dispatch_ready(service)
    command, = robot.sent
    await service.on_robot_event(RobotEvent("result-1", CONTEXT.customer_id, "test-binding", 1,
                                           command.command_id, "succeeded"))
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
    await dispatch_ready(service)
    assert robot.sent == []
