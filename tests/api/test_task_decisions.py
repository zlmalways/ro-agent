import asyncio

import httpx
import pytest
from robot_agent.domain.models import DependencyUnavailable

from tests.api.test_tasks import HEADERS, api_app


pytestmark = pytest.mark.integration


async def test_clarification_keeps_task_and_rejects_other_speaker(persisted_service):
    service, robot = persisted_service
    service.planner.value = {"outcome": "clarify", "question": "Which table?", "required_slots": ["location"]}
    app = api_app(service)
    app.state.identity.users["test-stranger"] = {"customer_id": "test-customer", "actor_id": "other", "roles": ["user"]}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as client:
        view = (await client.post("/api/robot-agent/tasks", json={"text": "test"}, headers=HEADERS)).json()
        assert view["state"] == "RECEIVED"
        await service.schedule_pending("test-deployment")
        view = (await client.get('/api/robot-agent/tasks/' + view['task_id'], headers=HEADERS)).json()
        assert view["state"] == "NEEDS_CLARIFICATION"
        service.planner.value = {"outcome": "plan", "steps": [{"step_id": "s1", "action": "move_to", "args": {"location": "test-table"}, "depends_on": []}]}
        path = f"/api/robot-agent/tasks/{view['task_id']}/clarifications/{view['clarification_id']}/answer"
        rejected = await client.post(path, json={"answer": "test-table", "expected_version": view["version"]},
                                     headers={"Authorization": "Bearer test-stranger", "Idempotency-Key": "answer-key"})
        assert rejected.status_code == 404
        result = await client.post(path, json={"answer": "test-table", "expected_version": view["version"]},
                                   headers={**HEADERS, "Idempotency-Key": "answer-key"})
        assert result.status_code == 202
        assert result.json()["task_id"] == view["task_id"]
        assert result.json()["state"] == "RECEIVED"
        await service.schedule_pending("test-deployment")
        final = (await client.get('/api/robot-agent/tasks/' + view['task_id'], headers=HEADERS)).json()
        assert final['state'] == 'READY'
        assert robot.sent == []


async def test_approval_endpoint_rejects_wrong_plan_and_unauthorized_user(persisted_service):
    service, robot = persisted_service
    service.policy.result = "require_confirmation"
    app = api_app(service)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as client:
        view = (await client.post("/api/robot-agent/tasks", json={"text": "test"}, headers=HEADERS)).json()
        assert view["state"] == "RECEIVED"
        await service.schedule_pending("test-deployment")
        view = (await client.get('/api/robot-agent/tasks/' + view['task_id'], headers=HEADERS)).json()
        request = {"expected_turn_id": view["turn_id"], "plan_id": "other-plan", "decision": "approve", "expected_version": view["version"]}
        response = await client.post(f"/api/robot-agent/tasks/{view['task_id']}/decisions", json=request, headers=HEADERS)
        assert response.status_code == 409
        async def cannot_approve(context, task):
            return False
        service.policy.can_approve = cannot_approve
        request["plan_id"] = view["plan_id"]
        denied = await client.post(f"/api/robot-agent/tasks/{view['task_id']}/decisions", json=request, headers=HEADERS)
        assert denied.status_code == 403
        assert robot.sent == []


async def test_inflight_approval_cannot_change_the_next_turn(persisted_service, postgres_store):
    service, robot = persisted_service
    service.policy.result = "require_confirmation"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(api_app(service)), base_url="http://test") as client:
        chat = await client.post("/api/robot-agent/conversations", headers=HEADERS)
        assert chat.status_code == 201
        path = "/api/robot-agent/tasks/" + chat.json()["task_id"]

        async def new_plan(text, key):
            response = await client.post(path + "/messages", json={"text": text},
                                         headers={**HEADERS, "Idempotency-Key": key})
            assert response.status_code == 202
            await service.schedule_pending("test-deployment", task_id=response.json()["turn_id"])
            view = (await client.get(path, headers=HEADERS)).json()
            assert view["state"] == "WAITING_APPROVAL"
            return view

        async def decide(view, decision, key):
            return await client.post(path + "/decisions", headers={**HEADERS, "Idempotency-Key": key},
                                     json={"expected_turn_id": view["turn_id"], "plan_id": view["plan_id"],
                                           "expected_version": view["version"], "decision": decision})

        first = await new_plan("go to the fridge", "first")
        snapshot_read, finish_check = asyncio.Event(), asyncio.Event()
        read_snapshot = service.resources.snapshot

        async def read_before_other_page(*args, **kwargs):
            snapshot = await read_snapshot(*args, **kwargs)
            if asyncio.current_task() is approval:
                snapshot_read.set()
                await finish_check.wait()
            return snapshot

        # Order the two clients at the resource read, leaving the real decision and DB writes intact.
        service.resources.snapshot = read_before_other_page
        approval = asyncio.create_task(decide(first, "approve", "page-a"))
        try:
            await asyncio.wait_for(snapshot_read.wait(), timeout=10)
            assert (await decide(first, "reject", "page-b")).status_code == 202
            second = await new_plan("go home", "second")
            assert first["turn_id"] != second["turn_id"] and first["plan_id"] != second["plan_id"]
            assert first["version"] == second["version"]
        finally:
            finish_check.set()
            stale = await approval
            service.resources.snapshot = read_snapshot
        assert stale.status_code == 409
        latest = (await client.get(path, headers=HEADERS)).json()
        assert (latest["turn_id"], latest["state"], latest["version"]) == (
            second["turn_id"], "WAITING_APPROVAL", second["version"])
        replay = await decide(first, "reject", "page-b")
        assert replay.status_code == 202
        assert (replay.json()["turn_id"], replay.json()["state"]) == (first["turn_id"], "CANCELLED")
        assert (await decide(second, "reject", "page-b")).status_code == 409
        assert not await postgres_store.pool.fetchval("SELECT EXISTS (SELECT 1 FROM ra_decisions WHERE kind='approval')")
        assert not robot.sent


async def test_provider_failure_after_acceptance_is_persistent_and_queryable(persisted_service, postgres_store):
    from robot_agent.adapters.llm import OpenAICompatiblePlanner
    service, robot = persisted_service
    service.planner = OpenAICompatiblePlanner(None, client=None, max_response_bytes=4096)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(api_app(service)), base_url="http://test") as client:
        response = await client.post("/api/robot-agent/tasks", json={"text": "test"}, headers=HEADERS)
        assert response.status_code == 202 and response.json()['state'] == 'RECEIVED'
        with pytest.raises(DependencyUnavailable):
            await service.schedule_pending("test-deployment")
        final = (await client.get('/api/robot-agent/tasks/' + response.json()['task_id'], headers=HEADERS)).json()
        assert final['state'] == 'BLOCKED' and final['reason_code'] == 'PLANNER_UNAVAILABLE'
        assert await postgres_store.pool.fetchval("SELECT state FROM ra_tasks") == "BLOCKED"
        assert robot.sent == []
