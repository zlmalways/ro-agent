"""Unknown transport facts never replace physical terminal evidence."""
from tests.fixtures.submission import dispatch_ready, submit_and_plan

from dataclasses import replace

import pytest

from robot_agent.domain.models import RobotEvent, TaskInput, TrustedContext
from tests.fixtures.minimal import build_service


CONTEXT = TrustedContext("test-customer", "user", "test-user")


async def test_restart_marks_inflight_command_unknown_and_never_resends():
    service, robot, _ = build_service()
    view = await submit_and_plan(service, CONTEXT, TaskInput("req", "web", "test", ""), "key")
    await dispatch_ready(service)
    assert len(robot.sent) == 1
    await service.recover("test-deployment")
    recovered = await service.get(CONTEXT, view.task_id)
    assert recovered.result_summary[0]["outcome"] == "RESULT_UNKNOWN"
    assert recovered.state == "CANCELLED" and recovered.reason_code == "RESTART_TASK_LOST"
    await dispatch_ready(service)
    assert len(robot.sent) == 1


async def test_send_error_after_early_success_cannot_overwrite_result():
    service, robot, _ = build_service()

    async def failed_send_with_feedback(command):
        robot.sent.append(command)
        await service.on_robot_event(RobotEvent("early", CONTEXT.customer_id, "test-binding", 1, command.command_id, "succeeded"))
        raise OSError("test write failure after accepted frame")

    robot.send = failed_send_with_feedback
    view = await submit_and_plan(service, CONTEXT, TaskInput("req", "web", "test", ""), "key")
    await dispatch_ready(service)
    result = await service.get(CONTEXT, view.task_id)
    assert result.result_summary[0]["outcome"] == "SUCCEEDED"


async def test_running_does_not_resolve_unknown():
    service, robot, _ = build_service()
    view = await submit_and_plan(service, CONTEXT, TaskInput("req", "web", "test", ""), "key")
    await dispatch_ready(service)
    await service.recover("test-deployment")
    command = robot.sent[0]
    await service.on_robot_event(RobotEvent("running", CONTEXT.customer_id, "test-binding", 1, command.command_id, "running"))
    after = await service.get(CONTEXT, view.task_id)
    assert after.result_summary[0]["outcome"] == "RESULT_UNKNOWN"
    assert after.state == "CANCELLED"
    assert after.reason_code == "RESTART_TASK_LOST"
