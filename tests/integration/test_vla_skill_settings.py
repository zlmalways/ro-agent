"""Real PostgreSQL tests for per-robot VLA skill settings (keep_grippers_on_ready)."""

from datetime import datetime, timezone

import httpx
import pytest

from robot_agent.adapters.identity import ConfiguredIdentity
from robot_agent.app import create_app
from robot_agent.application.resources import Resources
from robot_agent.domain.models import PlanError, RobotEvent, TaskInput, TrustedContext
from tests.fixtures.submission import dispatch_ready, submit_and_plan


MAINTAINER = TrustedContext("test-customer", "user", "owner", frozenset({"user", "maintainer", "approver"}))
VIEWER = TrustedContext("test-customer", "user", "viewer", frozenset({"user"}))


def _live_report(customer_id, binding_id, generation):
    now = datetime.now(timezone.utc).isoformat()
    return {
        "connected": {"value": True, "received_at": now, "connection_generation": generation},
        "skills": {"value": ["move_to", "vla_skill"], "received_at": now, "connection_generation": generation},
        "busy": {"value": False, "received_at": now, "connection_generation": generation},
        "brain_server_ready": {"value": True, "received_at": now, "connection_generation": generation},
        "brain_engine": {"value": "ready", "received_at": now, "connection_generation": generation},
        "brain_skills": {"value": ["pick_lollipop"], "received_at": now, "connection_generation": generation},
    }


async def test_vla_skill_setting_persists_and_injects_wire_args_on_dispatch(persisted_service, postgres_store):
    service, robot = persisted_service
    resources = Resources(
        postgres_store, freshness_seconds=20, max_entries=100,
        connected_robots=robot.connected_robots, reported_state=_live_report,
    )
    service.resources = resources
    service.planner.value = {
        "outcome": "plan",
        "steps": [{"step_id": "s1", "action": "vla_skill", "args": {"skill_id": "pick_lollipop"}, "depends_on": []}],
    }
    await resources.put(MAINTAINER, "test-binding", "capability",
                        {"pick_lollipop": "拿棒棒糖"}, ("test:cap",))

    # Non-maintainer cannot edit skill settings.
    with pytest.raises(PermissionError, match="ROBOT_SKILL_SETTINGS_DENIED"):
        await resources.set_vla_skill_setting(VIEWER, "test-binding", "pick_lollipop", True)

    # Invalid type rejected.
    with pytest.raises(PlanError, match="INVALID_VLA_SKILL_SETTINGS"):
        await resources.set_vla_skill_setting(MAINTAINER, "test-binding", "pick_lollipop", "true")

    # Default: dispatch does NOT include keep_grippers_on_ready (backward compatible).
    await submit_and_plan(service, MAINTAINER, TaskInput("r1", "web", "拿棒棒糖", ""), "k-default")
    await dispatch_ready(service)
    assert len(robot.sent) == 1
    assert robot.sent[0].wire_args == {"skill_id": "pick_lollipop"}
    await service.on_robot_event(RobotEvent("ev-1", MAINTAINER.customer_id, "test-binding", 1,
                                            robot.sent[0].command_id, "succeeded"))

    # Enable keep_grippers_on_ready for pick_lollipop.
    updated = await resources.set_vla_skill_setting(MAINTAINER, "test-binding", "pick_lollipop", True)
    assert updated["keep_grippers_on_ready"] is True
    assert updated["vla_skill_settings"] == {"pick_lollipop": {"keep_grippers_on_ready": True}}
    detail = await resources.robot_detail(MAINTAINER, "test-binding")
    assert detail.vla_skill_settings == {"pick_lollipop": {"keep_grippers_on_ready": True}}

    # Plan steps stay unchanged (only skill_id), while wire_args automatically carries keep_grippers_on_ready=True.
    t2 = await submit_and_plan(service, MAINTAINER, TaskInput("r2", "web", "再拿一次", ""), "k-keep")
    await dispatch_ready(service)
    assert len(robot.sent) == 2
    assert robot.sent[1].wire_args == {"skill_id": "pick_lollipop", "keep_grippers_on_ready": True}
    view = await service.get(MAINTAINER, t2.task_id)
    assert view.plan_steps[0]["args"] == {"skill_id": "pick_lollipop"}
    await service.on_robot_event(RobotEvent("ev-2", MAINTAINER.customer_id, "test-binding", 1,
                                            robot.sent[1].command_id, "succeeded"))

    # Disable again -> setting cleared and dispatch omits keep_grippers_on_ready.
    cleared = await resources.set_vla_skill_setting(MAINTAINER, "test-binding", "pick_lollipop", False)
    assert cleared["vla_skill_settings"] == {}
    await submit_and_plan(service, MAINTAINER, TaskInput("r3", "web", "第三次拿", ""), "k-off")
    await dispatch_ready(service)
    assert len(robot.sent) == 3
    assert robot.sent[2].wire_args == {"skill_id": "pick_lollipop"}


async def test_vla_skill_settings_http_endpoint(persisted_service, postgres_store):
    service, robot = persisted_service
    resources = Resources(
        postgres_store, freshness_seconds=20, max_entries=100,
        connected_robots=robot.connected_robots, reported_state=_live_report,
    )
    identity = ConfiguredIdentity(
        users={
            "maint-token": {"customer_id": "test-customer", "actor_id": "owner", "roles": ["user", "maintainer"]},
            "view-token": {"customer_id": "test-customer", "actor_id": "viewer", "roles": ["user"]},
        },
        robots={},
    )
    app = create_app(identity=identity, service=service, resources=resources)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        denied = await client.put(
            "/api/robot-agent/robots/test-binding/vla-skills/handover_lollipop/settings",
            headers={"Authorization": "Bearer view-token"},
            json={"keep_grippers_on_ready": True},
        )
        assert denied.status_code == 403

        ok = await client.put(
            "/api/robot-agent/robots/test-binding/vla-skills/handover_lollipop/settings",
            headers={"Authorization": "Bearer maint-token"},
            json={"keep_grippers_on_ready": True},
        )
        assert ok.status_code == 200
        assert ok.json()["vla_skill_settings"] == {"handover_lollipop": {"keep_grippers_on_ready": True}}

        detail = await client.get(
            "/api/robot-agent/robots/test-binding",
            headers={"Authorization": "Bearer maint-token"},
        )
        assert detail.status_code == 200
        assert detail.json()["vla_skill_settings"] == {"handover_lollipop": {"keep_grippers_on_ready": True}}

        bad = await client.put(
            "/api/robot-agent/robots/test-binding/vla-skills/handover_lollipop/settings",
            headers={"Authorization": "Bearer maint-token"},
            json={"keep_grippers_on_ready": "yes"},
        )
        assert bad.status_code == 422
