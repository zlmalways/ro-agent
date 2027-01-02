"""Real PostgreSQL tests for the platform skill catalog (ra_skills) and keep_grippers_on_ready."""

from datetime import datetime, timezone

import httpx
import pytest

from robot_agent.adapters.identity import ConfiguredIdentity
from robot_agent.app import create_app
from robot_agent.application.resources import Resources
from robot_agent.domain.models import ConflictError, PlanError, RobotEvent, TaskInput, TrustedContext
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
        "brain_skills": {"value": ["pick_lollipop", "unregistered_skill"], "received_at": now, "connection_generation": generation},
    }


async def test_skill_catalog_intersection_and_live_dispatch_lookup(persisted_service, postgres_store):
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

    # Non-maintainer cannot write skills.
    with pytest.raises(PermissionError, match="SKILL_WRITE_DENIED"):
        await resources.create_skill(VIEWER, "pick_lollipop", "拿棒棒糖")

    # Invalid type rejected.
    with pytest.raises(PlanError, match="INVALID_SKILL"):
        await resources.create_skill(MAINTAINER, "pick_lollipop", "拿棒棒糖", keep_grippers_on_ready="true")

    created = await resources.create_skill(MAINTAINER, "pick_lollipop", "拿棒棒糖")
    assert created.version == 1 and created.keep_grippers_on_ready is False

    # Intersection: only skills registered in ra_skills AND reported by robot appear in snapshot.
    snap = await resources.snapshot(MAINTAINER, "test-binding")
    assert set(snap.brain_skills) == {"pick_lollipop"}
    assert snap.brain_skills["pick_lollipop"] == "skill:test-customer:pick_lollipop"
    assert snap.capability_labels == {"pick_lollipop": "拿棒棒糖"}

    # Default (False): dispatch omits keep_grippers_on_ready for backward compatibility.
    await submit_and_plan(service, MAINTAINER, TaskInput("r1", "web", "拿棒棒糖", ""), "k-default")
    await dispatch_ready(service)
    assert len(robot.sent) == 1
    assert robot.sent[0].wire_args == {"skill_id": "pick_lollipop"}
    await service.on_robot_event(RobotEvent("ev-1", MAINTAINER.customer_id, "test-binding", 1,
                                            robot.sent[0].command_id, "succeeded"))

    # Plan first with keep_grippers_on_ready=False (awaiting approval), then flip catalog to True BEFORE dispatch (Rule 4A).
    service.policy.result = "require_confirmation"
    t2 = await submit_and_plan(service, MAINTAINER, TaskInput("r2", "web", "再拿一次", ""), "k-keep")
    updated = await resources.update_skill(
        MAINTAINER, "pick_lollipop", name="拿棒棒糖", description="手里有物时保持夹爪",
        keep_grippers_on_ready=True, expected_version=1,
    )
    assert updated.version == 2 and updated.keep_grippers_on_ready is True

    # Stale expected_version rejected.
    with pytest.raises(ConflictError, match="SKILL_VERSION_CHANGED"):
        await resources.update_skill(
            MAINTAINER, "pick_lollipop", name="旧版本", keep_grippers_on_ready=False, expected_version=1,
        )

    await service.decide(MAINTAINER, t2.task_id, t2.version, "approve", "approve-keep",
                         expected_turn_id=t2.turn_id, plan_id=t2.plan_id)
    await dispatch_ready(service)
    assert len(robot.sent) == 2
    assert robot.sent[1].wire_args == {"skill_id": "pick_lollipop", "keep_grippers_on_ready": True}
    # Plan steps themselves still only contain skill_id.
    view = await service.get(MAINTAINER, t2.task_id)
    assert view.plan_steps[0]["args"] == {"skill_id": "pick_lollipop"}
    await service.on_robot_event(RobotEvent("ev-2", MAINTAINER.customer_id, "test-binding", 1,
                                            robot.sent[1].command_id, "succeeded"))

    # Disable again -> dispatch omits keep_grippers_on_ready.
    service.policy.result = "allow"
    await resources.update_skill(
        MAINTAINER, "pick_lollipop", name="拿棒棒糖", keep_grippers_on_ready=False, expected_version=2,
    )
    await submit_and_plan(service, MAINTAINER, TaskInput("r3", "web", "第三次拿", ""), "k-off")
    await dispatch_ready(service)
    assert len(robot.sent) == 3
    assert robot.sent[2].wire_args == {"skill_id": "pick_lollipop"}


async def test_skills_catalog_http_crud_and_legacy_capabilities_removed(persisted_service, postgres_store):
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
        # Legacy /resources/capabilities endpoint is removed (3A).
        legacy = await client.post(
            "/api/robot-agent/resources/capabilities/versions?binding_id=test-binding",
            headers={"Authorization": "Bearer maint-token"},
            json={"entries": {"pick_lollipop": "拿棒棒糖"}, "source_refs": ["ref"], "base_version": 0},
        )
        assert legacy.status_code == 404

        # Viewer cannot create skill.
        denied = await client.post(
            "/api/robot-agent/skills",
            headers={"Authorization": "Bearer view-token"},
            json={"skill_id": "handover_lollipop", "name": "递棒棒糖", "keep_grippers_on_ready": True},
        )
        assert denied.status_code == 403

        # Create skill.
        created = await client.post(
            "/api/robot-agent/skills",
            headers={"Authorization": "Bearer maint-token"},
            json={"skill_id": "handover_lollipop", "name": "递棒棒糖", "description": "保持夹爪", "keep_grippers_on_ready": True},
        )
        assert created.status_code == 201
        assert created.json()["version"] == 1
        assert created.json()["keep_grippers_on_ready"] is True

        # Duplicate returns 409.
        dup = await client.post(
            "/api/robot-agent/skills",
            headers={"Authorization": "Bearer maint-token"},
            json={"skill_id": "handover_lollipop", "name": "递棒棒糖"},
        )
        assert dup.status_code == 409

        # Viewer can list skills.
        listed = await client.get("/api/robot-agent/skills", headers={"Authorization": "Bearer view-token"})
        assert listed.status_code == 200
        assert len(listed.json()) == 1 and listed.json()[0]["skill_id"] == "handover_lollipop"

        # Update skill.
        updated = await client.put(
            "/api/robot-agent/skills/handover_lollipop",
            headers={"Authorization": "Bearer maint-token"},
            json={"name": "递出棒棒糖", "description": "", "keep_grippers_on_ready": False, "expected_version": 1},
        )
        assert updated.status_code == 200
        assert updated.json()["version"] == 2 and updated.json()["keep_grippers_on_ready"] is False

        # Robot detail exposes catalog skills without per-robot override field.
        detail = await client.get("/api/robot-agent/robots/test-binding", headers={"Authorization": "Bearer maint-token"})
        assert detail.status_code == 200
        assert detail.json()["capability"]["entries"] == {"handover_lollipop": "递出棒棒糖"}
        assert "vla_skill_settings" not in detail.json()

        # Delete skill.
        deleted = await client.delete(
            "/api/robot-agent/skills/handover_lollipop?expected_version=2",
            headers={"Authorization": "Bearer maint-token"},
        )
        assert deleted.status_code == 200 and deleted.json()["deleted"] is True
        after = await client.get("/api/robot-agent/skills", headers={"Authorization": "Bearer maint-token"})
        assert after.json() == []
