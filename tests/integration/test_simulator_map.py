"""Use the actual simulator's map message with production storage and preflight."""
# ruff: noqa: F811
from datetime import datetime, timedelta, timezone

import pytest

from tests.fixtures.submission import submit_and_plan
from tests.integration.test_scheduling import USER, INPUT, fleet  # noqa: F401
from tests.manual.mock_robot_ws import Simulator

pytestmark=pytest.mark.integration


async def ready(fleet):
    service, robot, resources, _, sessions, frames, connect=fleet
    resources.use_reported_waypoints=True
    resources.freshness_seconds=10
    await connect('A')
    simulated=Simulator('test-robot','map-A（模拟）',['test-table'],[],1)
    await robot.handle(sessions['A'],simulated.readiness())
    service.planner.value={'outcome':'plan','steps':[{'step_id':'s1','action':'move_to',
        'args':{'location':'test-table'},'depends_on':[]}]}
    return service,robot,resources,sessions,frames,simulated


async def test_map_load_result_is_saved_and_changed_map_cannot_run_old_plan(fleet,postgres_store):
    service,robot,resources,sessions,frames,simulated=await ready(fleet)
    service.policy.result = 'require_confirmation'
    snapshot=await resources.snapshot(USER,'test-binding')
    assert snapshot.readiness_evidence['preload']['value']=='loaded'
    assert snapshot.readiness_evidence['waypoints']['value']==1
    planned=await submit_and_plan(service,USER,INPUT,'old-map')
    assert planned.state=='WAITING_APPROVAL'
    simulated.map_name='map-B（模拟）'
    await robot.handle(sessions['A'],simulated.readiness())
    assert list((await resources.snapshot(USER,'test-binding')).waypoints)==['test-table']
    blocked=await service.decide(USER,planned.task_id,planned.version,'approve','approve-old-map',
                                 expected_turn_id=planned.turn_id,plan_id=planned.plan_id)
    assert blocked.state=='BLOCKED' and blocked.reason_code=='RESOURCE_VERSION_CHANGED'
    assert not frames['A'] and not blocked.result_summary


@pytest.mark.parametrize('age,still_valid', [(15.0, True), (20.001, False)])
async def test_twenty_second_validity_boundary_and_disconnect(fleet, monkeypatch, age, still_valid):
    service, robot, resources, sessions, frames, simulated = await ready(fleet)
    resources.freshness_seconds = 20
    service.policy.result = 'require_confirmation'
    snapshot = await resources.snapshot(USER, 'test-binding')
    base = datetime.fromisoformat(snapshot.readiness_evidence['map']['received_at'])
    instant = base + timedelta(seconds=age)

    class AtBoundary(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz or timezone.utc)

    monkeypatch.setattr('robot_agent.application.resources.datetime', AtBoundary)
    detail = await resources.robot_detail(USER, 'test-binding')
    if still_valid:
        assert detail.robot.connected is True
        assert bool(detail.snapshot and detail.snapshot.waypoints) is True
        view = await submit_and_plan(service, USER, INPUT, 'boundary-valid')
        assert view.state == 'WAITING_APPROVAL'
    else:
        assert detail.robot.connected is False
        view = await submit_and_plan(service, USER, INPUT, 'boundary-expired')
        assert view.state == 'BLOCKED' and view.reason_code == 'NO_ONLINE_ROBOT'
    assert not frames['A']


async def test_new_report_within_twenty_seconds_resets_validity_timer(fleet, monkeypatch):
    service, robot, resources, sessions, frames, simulated = await ready(fleet)
    resources.freshness_seconds = 20
    service.policy.result = 'require_confirmation'
    snapshot = await resources.snapshot(USER, 'test-binding')
    base = datetime.fromisoformat(snapshot.readiness_evidence['map']['received_at'])
    current_time = base + timedelta(seconds=15)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return current_time.astimezone(tz or timezone.utc)

    monkeypatch.setattr('robot_agent.application.resources.datetime', Clock)
    monkeypatch.setattr('robot_agent.adapters.dlv0.datetime', Clock)
    await robot.handle(sessions['A'], simulated.readiness())
    current_time = base + timedelta(seconds=30)
    detail = await resources.robot_detail(USER, 'test-binding')
    assert detail.robot.connected is True
    assert bool(detail.snapshot and detail.snapshot.waypoints) is True
    view = await submit_and_plan(service, USER, INPUT, 'reset-timer')
    assert view.state == 'WAITING_APPROVAL'
    assert not frames['A']
