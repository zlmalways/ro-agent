"""Recorded S1 placement uses local motion while other skills require inference."""

from dataclasses import replace

import pytest

from robot_agent.adapters.identity import ConfiguredIdentity
from robot_agent.adapters.policy import ConfiguredPolicy
from robot_agent.application.preflight import Preflight
from robot_agent.domain.models import (
    CandidatePlan, CandidateStep, ContextSnapshot, Plan, PlanError, ReadinessBlocked, TrustedContext,
)
from robot_agent.domain.validation import ROBOT_ACTION_CATALOG


REPLAY = "place_left_drink_in_meeting_room"
COFFEE_REPLAY = "handover_coffee_to_person_left_replay"
MODEL = "place_drink_on_table"


@pytest.fixture
def placement():
    context = TrustedContext("test-customer", "user", "test-user")
    identity = ConfiguredIdentity(
        users={"test": {"customer_id": context.customer_id, "actor_id": context.actor_id}}, robots={},
    )
    policy = ConfiguredPolicy(
        identity, version="test", actions={context.customer_id: {"vla_skill": "require_confirmation"}},
        approval_ttl_seconds=60,
    )
    snapshot = ContextSnapshot(
        customer_id=context.customer_id, robot_binding_id="test-binding", generation=1,
        skills=frozenset({"vla_skill"}), waypoints={}, snapshot_id="test-snapshot",
        brain_skills={
            REPLAY: "test:replay",
            COFFEE_REPLAY: "test:coffee-replay",
            MODEL: "test:model",
        },
        readiness={"brain_server_ready": True, "brain_engine": "error:model_offline"},
        allowed_actions=frozenset({"vla_skill"}),
    )
    return Preflight(ROBOT_ACTION_CATALOG, policy), context, snapshot


def request(*skill_ids):
    return CandidatePlan("plan", tuple(
        CandidateStep(str(index), "vla_skill", {"skill_id": skill}, (str(index - 1),) if index else ())
        for index, skill in enumerate(skill_ids)
    ))


async def test_replay_keeps_authorization_and_rechecks_server_at_dispatch(placement):
    preflight, context, snapshot = placement
    checked = await preflight.check(context, request(REPLAY), snapshot)
    assert checked.authorization == "require_confirmation"
    assert checked.validation.steps[0].source_refs == ("test:replay",)
    plan = Plan("p", 1, checked.validation.steps, snapshot.snapshot_id)
    await preflight.check(context, plan, replace(snapshot, readiness={"brain_server_ready": True}),
                          phase="dispatch")
    with pytest.raises(ReadinessBlocked) as exc:
        await preflight.check(context, plan, replace(snapshot, readiness={"brain_server_ready": False}),
                              phase="dispatch")
    assert [item["field"] for item in exc.value.details["checks"]] == ["brain_server_ready"]


async def test_new_coffee_replay_does_not_require_inference_engine(placement):
    preflight, context, snapshot = placement
    checked = await preflight.check(context, request(COFFEE_REPLAY), snapshot)
    assert checked.authorization == "require_confirmation"
    assert checked.validation.steps[0].source_refs == ("test:coffee-replay",)


@pytest.mark.parametrize("skills", [(MODEL,), (REPLAY, MODEL)])
async def test_each_model_step_still_requires_its_engine(placement, skills):
    preflight, context, snapshot = placement
    with pytest.raises(ReadinessBlocked) as exc:
        await preflight.check(context, request(*skills), snapshot)
    assert [(item["field"], item["target"]) for item in exc.value.details["checks"]] == [
        ("brain_engine", MODEL),
    ]


async def test_replay_must_be_verified_and_allowed(placement):
    preflight, context, snapshot = placement
    with pytest.raises(PlanError, match="SKILL_UNVERIFIED"):
        await preflight.check(context, request(REPLAY), replace(snapshot, brain_skills={}))
    with pytest.raises(PlanError, match="ACTION_UNSUPPORTED"):
        await preflight.check(context, request(REPLAY), replace(snapshot, allowed_actions=frozenset()))
