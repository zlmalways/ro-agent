"""Selection chooses a snapshot. The first command takes the execution slot."""
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from robot_agent.application.scheduling import schedule
from robot_agent.domain.models import Plan, Task, RobotAllocation, TrustedContext
from tests.fixtures.minimal import TestResources as ResourcesFixture


@pytest.fixture
async def data():
    task = Task('task', 'test-customer', 'user', 'test-user', '去桌边', unit_id='unit')
    snapshot = await ResourcesFixture().snapshot(TrustedContext('test-customer', 'user', 'test-user'))
    tx = SimpleNamespace(allocations=AsyncMock(return_value={}), prior_waiters=AsyncMock(return_value=[]))
    return task, snapshot, tx


@pytest.mark.parametrize('busy,reason,status', [(True, 'ROBOT_BUSY', 'waiting'), (None, 'ROBOT_STATE_UNKNOWN', 'blocked')])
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


async def test_prior_waiter_or_other_allocation_cannot_be_overtaken(data):
    task, snapshot, tx = data
    task = replace(task, plan=Plan("plan", 1, (), snapshot.snapshot_id), snapshot=snapshot)
    tx.prior_waiters.return_value = [replace(task, task_id="prior")]
    assert (await schedule(task, [snapshot], tx)).reason_code == 'QUEUE_ORDER'
    tx.allocations.return_value = {snapshot.robot_binding_id: RobotAllocation(task.customer_id, 'other-task', snapshot.robot_binding_id, snapshot)}
    assert (await schedule(task, [snapshot], tx)).reason_code == 'EXECUTION_CAPACITY_BUSY'


async def test_foreign_customer_or_changed_connection_cannot_reuse_allocation(data):
    task, snapshot, tx = data
    assert (await schedule(task, [replace(snapshot, customer_id='other')], tx)).status == 'blocked'
    tx.allocations.return_value = {snapshot.robot_binding_id: RobotAllocation(task.customer_id, task.task_id, snapshot.robot_binding_id, snapshot)}
    assert (await schedule(task, [replace(snapshot, generation=2)], tx)).reason_code == 'CONNECTION_CHANGED'


async def test_unplanned_older_task_does_not_hold_an_executable_plan(data):
    task, snapshot, tx = data
    ready = replace(task, plan=Plan('p', 1, (), snapshot.snapshot_id), snapshot=snapshot)
    tx.prior_waiters.return_value = [replace(task, task_id='older')]
    assert (await schedule(ready, [snapshot], tx)).snapshot == snapshot


@pytest.mark.parametrize('states,reason,status,chosen', [
    ([], 'NO_ONLINE_ROBOT', 'blocked', None),
    ([True, True], 'ROBOT_BUSY', 'waiting', None),
    ([True, None], 'ROBOT_STATE_UNKNOWN', 'blocked', None),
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


async def test_ambiguous_old_request_does_not_block_a_fixed_plan(data):
    task, a, tx = data
    b = replace(a, robot_binding_id='b')
    fixed = replace(task, plan=Plan('plan', 1, (), b.snapshot_id), snapshot=b)
    tx.prior_waiters.return_value = [replace(task, task_id='older')]
    result = await schedule(fixed, [a, b], tx)
    assert result.status == 'assigned' and result.snapshot.robot_binding_id == 'b'
