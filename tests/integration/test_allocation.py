# ruff: noqa: F811
"""Allocation lifecycle with real PostgreSQL transaction boundaries.

Slots are claimed at first-action dispatch (never before planning); planning
waits, failures, and cancellations leave no durable allocation.
"""
from tests.fixtures.submission import dispatch_ready, submit_and_plan
import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from robot_agent.domain.models import CandidatePlan, DependencyUnavailable
from tests.integration.test_scheduling import USER, INPUT, fleet  # noqa: F401


pytestmark = pytest.mark.integration


async def slot(store):
    async with store.system_unit_of_work() as tx:
        return (await tx.allocations(USER.customer_id)).get("test-binding")


async def test_cancel_during_planning_prevents_dispatch_and_late_response_cannot_revive(fleet, postgres_store):
    service, _, _, _, _, frames, connect = fleet
    await connect('A')
    entered, resume = asyncio.Event(), asyncio.Event()
    original = service.planner.plan

    async def slow(*args):
        entered.set()
        await resume.wait()
        return await original(*args)

    service.planner.plan = slow
    submitted = await service.submit(USER, INPUT, 'slow')
    first = asyncio.create_task(service.schedule_pending('test-deployment', task_id=submitted.task_id))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        assert await slot(postgres_store) is None
        view = await service.get(USER, submitted.task_id)
        assert view.state == 'PLANNING'
        cancelled = await service.cancel(USER, view.task_id, view.version, 'cancel')
        assert cancelled.state == 'CANCELLED' and await slot(postgres_store) is None
        service.planner.plan = original
        next_task = await submit_and_plan(service, USER, INPUT, 'next')
        assert next_task.state == 'RUNNING'
        resume.set()
        await first
        assert (await service.get(USER, submitted.task_id)).state == 'CANCELLED'
        assert (await slot(postgres_store)).task_id == next_task.task_id
        assert len(frames['A']) == 1
    finally:
        resume.set()
        if not first.done():
            await first


@pytest.mark.parametrize('outcome', ['reply', 'unsupported', 'invalid', 'approval', 'provider'])
async def test_preexecution_wait_or_failure_holds_no_allocation(fleet, postgres_store, outcome):
    service, _, _, _, _, frames, connect = fleet
    await connect('A')
    if outcome in {'provider', 'invalid'}:
        if outcome == 'provider':
            service.planner.plan = AsyncMock(side_effect=DependencyUnavailable('PLANNER_UNAVAILABLE'))
        else:
            service.planner.value = dict(outcome='plan', steps=[dict(step_id='s1', action='move_to',
                                         args={'location': 'invented'}, depends_on=[])])
        with pytest.raises(DependencyUnavailable):
            await submit_and_plan(service, USER, INPUT, outcome)
    else:
        if outcome == 'approval':
            service.policy.result = 'require_confirmation'
        elif outcome == 'reply':
            service.planner.plan = AsyncMock(return_value=CandidatePlan('reply', text='去哪里？'))
        else:
            service.planner.plan = AsyncMock(return_value=CandidatePlan('unsupported', reason='no skill'))
        result = await submit_and_plan(service, USER, INPUT, outcome)
        assert result.state in {'FAILED', 'REPLIED', 'WAITING_APPROVAL'}
    assert await slot(postgres_store) is None
    assert not any(frames.values())


async def test_second_request_queues_while_first_executes_and_starts_after_completion(fleet, postgres_store):
    service, robot, _, _, sessions, frames, connect = fleet
    await connect('A')
    first = await submit_and_plan(service, USER, INPUT, 'first')
    assert first.state == 'RUNNING' and len(frames['A']) == 1
    second = await submit_and_plan(service, USER, INPUT, 'second')
    assert second.state == 'QUEUED' and not second.plan_steps
    for index in (0, 1):
        await robot.handle(sessions['A'], dict(type='cmd_status', cmd_id=frames['A'][index]['cmd_id'], state='succeeded'))
        await dispatch_ready(service)
    assert (await service.get(USER, first.task_id)).state == 'SUCCEEDED'
    await asyncio.gather(service.schedule_pending('test-deployment'), service.schedule_pending('test-deployment'))
    assert (await slot(postgres_store)).task_id == second.task_id
    assert len(frames['A']) == 3


async def test_unsent_preflight_failure_holds_no_slot_but_unknown_send_retains(fleet, postgres_store):
    service, robot, _, _, sessions, frames, connect = fleet
    await connect('A')
    service.policy.result = 'require_confirmation'
    first = await submit_and_plan(service, USER, INPUT, 'first')
    await robot.handle(sessions['A'], dict(type='readiness', nav_server_ready=False))
    blocked = await service.decide(USER, first.task_id, first.version, 'approve', 'approve-first',
                                   expected_turn_id=first.turn_id, plan_id=first.plan_id)
    assert blocked.state == 'BLOCKED'
    assert await slot(postgres_store) is None and not frames['A']
    await robot.handle(sessions['A'], dict(type='readiness', nav_server_ready=True))
    service.policy.result = 'allow'
    second = await submit_and_plan(service, USER, INPUT, 'second')
    assert second.state == 'RUNNING' and len(frames['A']) == 1
    service.command_timeout_seconds = 30
    sessions['A'].dispatch_started_at -= 60
    await service.expire_commands('test-deployment')
    second_after = await service.get(USER, second.task_id)
    assert second_after.result_summary[0]['outcome'] == 'RESULT_UNKNOWN'
    assert (await slot(postgres_store)).task_id == second.task_id


async def test_restart_ends_interrupted_planning_and_ignores_old_model(fleet, postgres_store):
    service, _, _, _, _, frames, connect = fleet
    await connect('A')
    entered, resume = asyncio.Event(), asyncio.Event()
    original = service.planner.plan

    async def slow(*args):
        entered.set()
        await resume.wait()
        return await original(*args)

    service.planner.plan = slow
    submitted = await service.submit(USER, INPUT, 'restart-plan')
    planning = asyncio.create_task(service.schedule_pending('test-deployment', task_id=submitted.task_id))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await service.recover('test-deployment')
        resume.set()
        await planning
        ended = await service.get(USER, submitted.task_id)
        assert ended.state == 'CANCELLED' and ended.reason_code == 'RESTART_TASK_LOST'
        assert await slot(postgres_store) is None
        assert not any(frames.values())
    finally:
        resume.set()
        if not planning.done():
            await planning
