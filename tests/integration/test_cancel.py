from tests.fixtures.submission import submit_and_plan
import pytest

from robot_agent.domain.models import RobotEvent, TaskInput, TrustedContext


pytestmark = pytest.mark.integration
CONTEXT = TrustedContext("test-customer", "user", "test-user")


@pytest.mark.parametrize("terminal_state, outcome", [("succeeded", "SUCCEEDED"), ("failed", "FAILED")])
async def test_cancel_waits_for_robot_terminal_status(persisted_service, terminal_state, outcome):
    service, robot = persisted_service
    view = await submit_and_plan(service, CONTEXT, TaskInput("req", "web", "test", ""), "key")
    await service._dispatch_pending(wait_for_send=True)
    current = await service.get(CONTEXT, view.task_id)
    cancelled = await service.cancel(CONTEXT, view.task_id, current.version, "cancel-key")
    assert cancelled.state == "CANCEL_REQUESTED"
    assert cancelled.result_summary[0]["outcome"] == "NONE"
    await service.on_robot_event(RobotEvent("late", CONTEXT.customer_id, "test-binding", 1,
                                          robot.sent[0].command_id, terminal_state))
    final = await service.get(CONTEXT, view.task_id)
    assert final.state == "CANCELLED"
    assert final.result_summary[0]["outcome"] == outcome
    assert not final.reason_code
    await service._dispatch_pending(wait_for_send=True)
    assert len(robot.sent) == 1


async def test_queue_cancel_sends_no_robot_cancel(persisted_service):
    service, robot = persisted_service
    service.policy.result = "require_confirmation"
    value = TaskInput("req", "web", "test", "")
    first, second = [await submit_and_plan(service, CONTEXT, value, key) for key in ("first", "second")]
    for task in (first, second):
        view = await service.decide(CONTEXT, task.task_id, task.version, "approve", task.task_id,
                                    expected_turn_id=task.turn_id, plan_id=task.plan_id)
    assert view.state == "QUEUED" and view.interaction["cancel_unstarted_plan_id"] == view.plan_id

    async def forbidden_cancel(command):
        raise AssertionError("unstarted queue task cannot send cancel")
    robot.cancel = forbidden_cancel
    final = await service.cancel(CONTEXT, view.task_id, view.version, "cancel-key",
                                 expected_turn_id=view.turn_id, unstarted_plan_id=view.plan_id)
    assert final.state == "CANCELLED"
    await service._dispatch_pending(wait_for_send=True)
    assert [command.task_id for command in robot.sent] == [first.turn_id]


async def test_dlv_cancel_write_uses_existing_wire_frame(persisted_service):
    from tests.integration.test_robot_ws import connect_session, TestWriteGate
    from robot_agent.adapters.dlv0 import Dlv0Robot
    service, _ = persisted_service
    robot = Dlv0Robot(service=service, write_gate=TestWriteGate(), max_frame_bytes=8192)
    service.robot = robot
    session, frames = await connect_session(robot, busy=False)
    view = await submit_and_plan(service, CONTEXT, TaskInput("req", "web", "test", ""), "key")
    await service._dispatch_pending(wait_for_send=True)
    current = await service.get(CONTEXT, view.task_id)
    assert current.state == "RUNNING" and session.allocation.task_id == current.turn_id
    assert len(frames) == 1 and frames[0]["type"] == "command"
    final = await service.cancel(CONTEXT, view.task_id, current.version, "cancel-key")
    assert final.state == "CANCEL_REQUESTED"
    assert frames[-1] == {"type": "cancel", "cmd_id": frames[0]["cmd_id"]}
