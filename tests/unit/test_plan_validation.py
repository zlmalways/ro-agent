"""Behavior fixtures: deliberately fabricated test capabilities, never deployment data."""

from dataclasses import replace

import pytest

from robot_agent.adapters.identity import ConfiguredIdentity
from robot_agent.adapters.llm import _available_motions
from robot_agent.adapters.policy import ConfiguredPolicy
from robot_agent.application.executor import Executor
from robot_agent.application.preflight import Preflight
from robot_agent.application.task_service import task_view
from robot_agent.domain.models import (
    ActionCatalog, CandidatePlan, ContextSnapshot, Plan, PlanError, ReadinessBlocked, Task, TrustedContext,
)
from robot_agent.domain.validation import ROBOT_ACTION_CATALOG, validate_plan
from robot_agent.protocol.dlv0_schema import command_frame


def snapshot():
    return ContextSnapshot(
        customer_id="test-customer", robot_binding_id="test-binding", generation=1,
        skills=frozenset({"move_to", "vla_skill"}),
        waypoints={"test-table": "environment:v1:table"},
        brain_skills={"test-pick": "capabilities:v1:pick"},
        readiness={"nav_server_ready": True, "brain_server_ready": True, "brain_engine": "ready"},
        snapshot_id="test-snapshot", allowed_actions=frozenset({"move_to", "vla_skill"}),
    )


def candidate(steps):
    return CandidatePlan.from_dict({"outcome": "plan", "steps": steps})


def test_validated_steps_have_server_generated_evidence():
    result = validate_plan(candidate([
        {"step_id": "s1", "action": "move_to", "args": {"location": "test-table"}, "depends_on": []},
        {"step_id": "s2", "action": "vla_skill", "args": {"skill_id": "test-pick"}, "depends_on": ["s1"]},
    ]), snapshot(), ActionCatalog({"move_to": ("location",), "vla_skill": ("skill_id",)}))
    assert result.steps[0].source_refs == ("environment:v1:table",)
    assert result.steps[1].source_refs == ("capabilities:v1:pick",)


@pytest.mark.parametrize("step", [
    {"step_id": "s1", "action": "grasp", "args": {}, "depends_on": []},
    {"step_id": "s1", "action": "move_to", "args": {"location": "imaginary"}, "depends_on": []},
    {"step_id": "s1", "action": "vla_skill", "args": {"skill_id": "imaginary"}, "depends_on": []},
    {"step_id": "s1", "action": "move_to", "args": {"location": "test-table", "customer_id": "other"}, "depends_on": []},
])
def test_unsupported_or_unverified_action_cannot_be_validated(step):
    with pytest.raises(PlanError):
        validate_plan(candidate([step]), snapshot(), ActionCatalog({"move_to": ("location",), "vla_skill": ("skill_id",)}))


@pytest.mark.parametrize("args", [
    {"location": "test-table", "motion": "rotate_clockwise_90"},
    {"motion": "rotate_clockwise_90", "wz": -1.0},
    {"motion": "rotate_counterclockwise_180"},
    {"motion": None},
    {},
])
def test_motion_rejects_unknown_and_mixed_parameters(args):
    plan = candidate([{"step_id": "s1", "action": "move_to", "args": args, "depends_on": []}])
    with pytest.raises(PlanError, match="invalid action parameters"):
        validate_plan(plan, snapshot(), ROBOT_ACTION_CATALOG)


async def test_rotation_uses_navigation_readiness_without_a_waypoint():
    args = {"motion": "rotate_clockwise_90"}
    request = candidate([{"step_id": "s1", "action": "move_to", "args": args, "depends_on": []}])
    current = replace(snapshot(), waypoints={}, readiness={"nav_server_ready": True})
    assert _available_motions(current) == ["rotate_clockwise_90", "rotate_counterclockwise_90"]
    assert _available_motions(replace(current, allowed_actions=frozenset())) == []
    assert _available_motions(replace(current, skills=frozenset())) == []
    with pytest.raises(PlanError, match="ACTION_UNSUPPORTED"):
        validate_plan(request, replace(current, allowed_actions=frozenset()), ROBOT_ACTION_CATALOG)
    context = TrustedContext(current.customer_id, "user", "test-user")
    identity = ConfiguredIdentity(users={"test": {"customer_id": context.customer_id, "actor_id": context.actor_id}},
                                  robots={})
    policy = ConfiguredPolicy(identity, version="test", actions={context.customer_id: {"move_to": "allow"}},
                              approval_ttl_seconds=60)
    preflight = Preflight(ROBOT_ACTION_CATALOG, policy)
    checked = await preflight.check(context, request, current)
    assert checked.authorization == "allow"
    assert checked.validation.steps[0].source_refs == ()
    assert checked.validation.snapshot_id == current.snapshot_id
    plan = Plan("p", 1, checked.validation.steps, current.snapshot_id)
    task = Task("t", context.customer_id, "user", context.actor_id, "顺时针转90度",
                state="READY", plan=plan, snapshot=current)
    change = Executor().prepare(task)
    frame = command_frame(change.command)
    assert frame["skill"] == "move_to" and frame["args"] == args
    view = task_view(change.task)
    assert view.plan_steps[0]["description"] == view.result_summary[0]["description"] == "原地顺时针旋转 90°"
    counter = candidate([{"step_id": "s1", "action": "move_to",
                          "args": {"motion": "rotate_counterclockwise_90"}, "depends_on": []}])
    checked_counter = await preflight.check(context, counter, current)
    assert checked_counter.validation.steps[0].args == {"motion": "rotate_counterclockwise_90"}
    for readiness in ({}, {"nav_server_ready": False}):
        with pytest.raises(ReadinessBlocked) as exc:
            await preflight.check(context, plan, replace(current, readiness=readiness), phase="dispatch")
        failure = exc.value.details["checks"][0]
        assert failure["field"] == "nav_server_ready" and failure["target"] == args["motion"]
    waypoint = candidate([{"step_id": "s1", "action": "move_to",
                           "args": {"location": "test-table"}, "depends_on": []}])
    with pytest.raises(ReadinessBlocked) as exc:
        await preflight.check(context, waypoint, replace(snapshot(), readiness={"nav_server_ready": False}))
    assert exc.value.details["checks"][0]["field"] == "nav_server_ready"


def test_cyclic_dependencies_are_rejected():
    with pytest.raises(PlanError, match="depend"):
        validate_plan(candidate([
            {"step_id": "a", "action": "move_to", "args": {"location": "test-table"}, "depends_on": ["b"]},
            {"step_id": "b", "action": "vla_skill", "args": {"skill_id": "test-pick"}, "depends_on": ["a"]},
        ]), snapshot(), ActionCatalog({"move_to": ("location",), "vla_skill": ("skill_id",)}))


@pytest.mark.parametrize("field", ["source_refs", "customer_id", "approval", "validation_result"])
def test_candidate_cannot_supply_trusted_fields(field):
    with pytest.raises(PlanError):
        CandidatePlan.from_dict({"outcome": "plan", "steps": [], field: "forged"})


def test_clarification_does_not_contain_action_steps():
    with pytest.raises(PlanError):
        CandidatePlan.from_dict({"outcome": "clarify", "question": "Which table?", "steps": [
            {"step_id": "a", "action": "move_to", "args": {"location": "test-table"}, "depends_on": []},
        ]})
