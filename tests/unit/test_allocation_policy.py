"""Selection chooses a snapshot. The first command takes the execution slot."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from robot_agent.application.scheduling import schedule
from robot_agent.domain.models import Plan, Task, RobotAllocation, TrustedContext
from tests.fixtures.minimal import TestResources as ResourcesFixture, build_service


@pytest.fixture
async def data():
    task = Task('task', 'test-customer', 'user', 'test-user', '去桌边', unit_id='unit')
    snapshot = await ResourcesFixture().snapshot(TrustedContext('test-customer', 'user', 'test-user'))
    tx = SimpleNamespace(allocations=AsyncMock(return_value={}))
    return task, snapshot, tx


@pytest.mark.parametrize('busy,reason,status', [(True, 'ROBOT_BUSY', 'waiting'), (None, 'ROBOT_STATE_UNKNOWN', 'waiting')])
async def test_busy_or_unknown_does_not_acquire(data, busy, reason, status):
    task, snapshot, tx = data
    result = await schedule(task, [replace(snapshot, readiness={'busy':busy})], tx)
    assert (result.status, result.reason_code) == (status, reason)


async def test_existing_allocation_is_reused_and_busy_does_not_drop_it(data):
    task, snapshot, tx = data
    holder = RobotAllocation(task.customer_id, task.task_id, snapshot.robot_binding_id, snapshot)
    tx.allocations.return_value = {snapshot.robot_binding_id: holder}
    assert (await schedule(task, [snapshot], tx)).snapshot == snapshot
    busy = await schedule(task, [replace(snapshot, readiness={'busy': True})], tx)
    assert busy.status == 'waiting'


async def test_only_an_actual_allocation_blocks_the_candidate(data):
    task, snapshot, tx = data
    assert (await schedule(task, [snapshot], tx)).status == "assigned"
    tx.allocations.return_value = {snapshot.robot_binding_id: RobotAllocation(task.customer_id, 'other-task', snapshot.robot_binding_id, snapshot)}
    assert (await schedule(task, [snapshot], tx)).reason_code == 'EXECUTION_CAPACITY_BUSY'


async def test_foreign_customer_or_changed_connection_cannot_reuse_allocation(data):
    task, snapshot, tx = data
    assert (await schedule(task, [replace(snapshot, customer_id='other')], tx)).status == 'blocked'
    tx.allocations.return_value = {snapshot.robot_binding_id: RobotAllocation(task.customer_id, task.task_id, snapshot.robot_binding_id, snapshot)}
    assert (await schedule(task, [replace(snapshot, generation=2)], tx)).reason_code == 'CONNECTION_CHANGED'


@pytest.mark.parametrize('states,reason,status,chosen', [
    ([], 'NO_ONLINE_ROBOT', 'blocked', None),
    ([True, True], 'ROBOT_BUSY', 'waiting', None),
    ([True, None], 'ROBOT_BUSY', 'waiting', None),
    ([None, True], 'ROBOT_BUSY', 'waiting', None),
    ([None, None], 'ROBOT_STATE_UNKNOWN', 'waiting', None),
    ([None, False], '', 'assigned', 'b-1'),
    ([True, False], '', 'assigned', 'b-1'),
    ([False, False], 'MULTI_ROBOT_SCHEDULING_NOT_IMPLEMENTED', 'blocked', None),
    ([True, True, None, False, True], '', 'assigned', 'b-3'),
    ([True, True, None, False, False], 'MULTI_ROBOT_SCHEDULING_NOT_IMPLEMENTED', 'blocked', None),
])
async def test_filters_busy_and_unknown_before_counting_any_size_fleet(data, states, reason, status, chosen):
    task, snapshot, tx = data
    candidates = [replace(snapshot, robot_binding_id=f'b-{i}', readiness={'busy': state}) for i, state in enumerate(states)]
    result = await schedule(task, candidates, tx)
    assert (result.status, result.reason_code) == (status, reason)
    assert (result.snapshot.robot_binding_id if result.snapshot else None) == chosen


async def test_occupied_robot_keeps_the_queue_when_another_connects_without_a_report(data):
    task, a, tx = data
    b = replace(a, robot_binding_id='b', readiness={})
    tx.allocations.return_value = {a.robot_binding_id: RobotAllocation(task.customer_id, 'holder', a.robot_binding_id, a)}
    for candidates in ([a, b], [b, a]):
        decision = await schedule(task, candidates, tx)
        assert (decision.status, decision.reason_code) == ('waiting', 'EXECUTION_CAPACITY_BUSY')


async def test_only_continuous_unknown_time_can_end_the_wait(data):
    task, a, tx = data
    unknown = replace(a, readiness={})
    now = datetime.now(timezone.utc)
    queued = replace(task, state='QUEUED', reason_code='ROBOT_STATE_UNKNOWN', queued_at=now - timedelta(seconds=19))
    assert (await schedule(queued, [unknown], tx)).status == 'waiting'
    expired = replace(queued, queued_at=now - timedelta(seconds=20))
    result = await schedule(expired, [unknown], tx)
    assert (result.status, result.reason_code) == ('blocked', 'ROBOT_STATE_UNKNOWN')
    assert (await schedule(expired, [a], tx)).status == 'assigned'
    busy = replace(a, robot_binding_id='b', readiness={'busy': True})
    assert (await schedule(expired, [unknown, busy], tx)).reason_code == 'ROBOT_BUSY'
    for reason in ('ROBOT_BUSY', 'EXECUTION_CAPACITY_BUSY'):
        earlier_wait = replace(expired, reason_code=reason)
        assert (await schedule(earlier_wait, [unknown], tx)).status == 'waiting'


async def test_fixed_plan_keeps_its_target_when_other_robots_are_free(data):
    service, robot, store = build_service()
    task, a, _ = data
    b = replace(a, robot_binding_id='b', snapshot_id='snapshot-b')
    fixed = replace(task, state='QUEUED', plan=Plan('plan', 1, (), b.snapshot_id), snapshot=b)
    await store.insert_task(fixed)

    await service.schedule_pending(store.deployment_id, task_id=fixed.task_id)

    assert await store.load_task(fixed.task_id) == fixed
    assert not robot.sent
