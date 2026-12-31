from tests.fixtures.submission import dispatch_ready, submit_and_plan
from datetime import datetime, timezone

import pytest

from robot_agent.adapters.identity import ConfiguredIdentity
from robot_agent.domain.models import TaskInput, TrustedContext


pytestmark = pytest.mark.integration


async def test_identity_credential_binds_customer_and_robot():
    identity = ConfiguredIdentity(users={"test-user-token": {"customer_id": "c", "actor_id": "user", "roles": ["user"]}},
                                  robots={"test-robot-token": {"customer_id": "c", "binding_id": "b", "wire_robot_id": "r"}})
    context = await identity.resolve_web("test-user-token")
    assert context.customer_id == "c"
    assert context.actor_id == "user"
    with pytest.raises(PermissionError):
        await identity.resolve_robot("test-robot-token", "other-robot")
    with pytest.raises(PermissionError):
        await identity.resolve_web("test-robot-token")


async def test_current_deny_overrides_approval(persisted_service):
    from robot_agent.domain.models import RobotEvent
    service, robot = persisted_service
    context = TrustedContext("test-customer", "user", "test-user")
    service.policy.result = "require_confirmation"
    view = await submit_and_plan(service, context, TaskInput("req", "web", "test", ""), "key")
    approved = await service.decide(context, view.task_id, view.version, "approve", "decision-key",
        expected_turn_id=view.turn_id, plan_id=view.plan_id)
    assert approved.plan_id == view.plan_id and len(robot.sent) == 1
    await service.on_robot_event(RobotEvent("s1-ok", context.customer_id, "test-binding", 1,
                                            robot.sent[0].command_id, "succeeded"))
    service.policy.result = "deny"
    await dispatch_ready(service)
    assert len(robot.sent) == 1


async def test_revoked_approval_prevents_dispatch(persisted_service, postgres_store):
    from robot_agent.domain.models import RobotEvent
    service, robot = persisted_service
    context = TrustedContext("test-customer", "user", "test-user")
    service.policy.result = "require_confirmation"
    view = await submit_and_plan(service, context, TaskInput("req", "web", "test", ""), "key")
    await service.decide(context, view.task_id, view.version, "approve", "decision-key",
        expected_turn_id=view.turn_id, plan_id=view.plan_id)
    assert len(robot.sent) == 1
    await service.on_robot_event(RobotEvent("s1-ok", context.customer_id, "test-binding", 1,
                                            robot.sent[0].command_id, "succeeded"))
    await postgres_store.pool.execute("UPDATE ra_decisions SET revoked_at=$1 WHERE kind='approval'", datetime.now(timezone.utc))
    await dispatch_ready(service)
    assert len(robot.sent) == 1


async def test_changed_resource_blocks_without_replacing_planned_target(persisted_service):
    from dataclasses import replace
    service, robot = persisted_service
    context = TrustedContext("test-customer", "user", "test-user")
    service.policy.result = "require_confirmation"
    view = await submit_and_plan(service, context, TaskInput("req", "web", "test", ""), "key")
    original = service.resources.snapshot

    async def changed_snapshot(context, binding_id=None):
        return replace(await original(context, binding_id), waypoints={"test-table": "environment:v2:table"})

    service.resources.snapshot = changed_snapshot
    result = await service.decide(context, view.task_id, view.version, "approve", "decision-key",
                                  expected_turn_id=view.turn_id, plan_id=view.plan_id)
    assert result.reason_code == "RESOURCE_VERSION_CHANGED"
    assert robot.sent == []


async def test_approval_cannot_clear_unknown_result(persisted_service):
    from robot_agent.domain.models import ConflictError
    service, robot = persisted_service
    context = TrustedContext("test-customer", "user", "test-user")
    view = await submit_and_plan(service, context, TaskInput("req", "web", "test", ""), "key")
    await dispatch_ready(service)
    await service.on_robot_disconnected({"customer_id": context.customer_id, "binding_id": "test-binding"}, 1)
    blocked = await service.get(context, view.task_id)
    with pytest.raises(ConflictError):
        await service.decide(context, view.task_id, blocked.version, "approve", "decision-key",
            expected_turn_id=blocked.turn_id, plan_id=blocked.plan_id)
    assert (await service.get(context, view.task_id)).result_summary[0]["outcome"] == "RESULT_UNKNOWN"
    assert len(robot.sent) == 1
