import asyncio
import json

import httpx
import pytest

from robot_agent.adapters.llm import OpenAICompatiblePlanner
from robot_agent.config import ProviderConfig
from robot_agent.domain.models import DependencyUnavailable

from tests.api.test_tasks import HEADERS, api_app


pytestmark = pytest.mark.integration


async def test_question_reply_allows_only_the_owner_to_continue_in_the_same_chat(persisted_service):
    service, robot = persisted_service
    question = "去哪个桌子？"
    goal = "去桌边"
    answer = "test-table"
    service.planner.value = {"outcome": "reply", "text": question}
    app = api_app(service)
    app.state.identity.users["test-stranger"] = {"customer_id": "test-customer", "actor_id": "other", "roles": ["user"]}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as client:
        created = await client.post("/api/robot-agent/tasks", json={"text": goal}, headers=HEADERS)
        assert created.status_code == 202
        first = created.json()
        path = "/api/robot-agent/tasks/" + first["task_id"]
        await service.schedule_pending("test-deployment", task_id=first["turn_id"])
        asked = (await client.get(path, headers=HEADERS)).json()
        assert asked["state"] == "REPLIED" and asked["plan_id"] is None
        assert [(m["role"], m["content"]) for m in asked["messages"]] == [("user", goal), ("assistant", question)]
        assert not robot.sent

        service.planner.value = {"outcome": "plan", "steps": [
            {"step_id": "s1", "action": "move_to", "args": {"location": answer}, "depends_on": []}
        ]}
        rejected = await client.post(path + "/messages", json={"text": answer}, headers={
            "Authorization": "Bearer test-stranger", "Idempotency-Key": "stranger-answer"})
        assert rejected.status_code == 404
        accepted = await client.post(path + "/messages", json={"text": answer},
                                     headers={**HEADERS, "Idempotency-Key": "owner-answer"})
        assert accepted.status_code == 202
        next_turn = accepted.json()
        assert next_turn["task_id"] == first["task_id"] and next_turn["turn_id"] != first["turn_id"]
        await service.schedule_pending("test-deployment", task_id=next_turn["turn_id"])
        final = (await client.get(path, headers=HEADERS)).json()
        assert final["turn_id"] == next_turn["turn_id"] and final["state"] == "RUNNING"
        assert [(m["turn_id"], m["content"]) for m in final["messages"] if m["role"] == "user"] == [
            (first["turn_id"], goal), (next_turn["turn_id"], answer)]
        assert len(robot.sent) == 1
        command, = robot.sent
        assert (command.task_id, command.wire_skill, command.wire_args) == (
            next_turn["turn_id"], "move_to", {"location": answer})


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


@pytest.mark.parametrize("dispatch_wins", [False, True], ids=["still-queued", "robot-claimed"])
async def test_cancel_displayed_unstarted_plan(persisted_service, postgres_store, dispatch_wins):
    from robot_agent.domain.models import RobotEvent, TaskInput, TrustedContext
    from tests.fixtures.submission import submit_and_plan

    service, robot = persisted_service
    user = TrustedContext("test-customer", "user", "test-user")
    service.policy.result = "require_confirmation"
    value = TaskInput("request", "web", "去桌边", "")
    holder, target = [await submit_and_plan(service, user, value, key) for key in ("holder", "target")]

    async def approve(view):
        return await service.decide(user, view.task_id, view.version, "approve", view.turn_id,
                                    expected_turn_id=view.turn_id, plan_id=view.plan_id)

    await approve(holder)
    # A plan saved with execution disabled represents a READY record from before immediate dispatch.
    owner = service.ownership
    service.ownership = None
    try:
        displayed = await approve(target)
    finally:
        service.ownership = owner
    assert displayed.state == "READY"
    path = "/api/robot-agent/tasks/" + target.task_id
    body = {"expected_turn_id": displayed.turn_id, "expected_version": displayed.version,
            "unstarted_plan_id": displayed.interaction["cancel_unstarted_plan_id"]}
    assert body["unstarted_plan_id"] == target.plan_id
    await service._dispatch_pending(wait_for_send=True)
    queued = await service.get(user, target.task_id)
    assert queued.state == "QUEUED" and queued.version > displayed.version
    history = await service.history(user, limit=10, before=None)
    row = next(row for row in history["tasks"] if row["turn_id"] == target.turn_id)
    assert row["interaction"]["cancel_unstarted_plan_id"] == target.plan_id

    async with httpx.AsyncClient(transport=httpx.ASGITransport(api_app(service)), base_url="http://test") as client:
        async def cancel(payload, key="cancel"):
            return await client.post(path + "/cancel", json=payload, headers={**HEADERS, "Idempotency-Key": key})

        if dispatch_wins:
            for index in (0, 1):
                command = robot.sent[index]
                await service.on_robot_event(RobotEvent(f"done-{index}", command.customer_id, command.robot_binding_id,
                                                        command.dispatch_generation, command.command_id, "succeeded"))
                await service._dispatch_pending(wait_for_send=True)
            running = await service.get(user, target.task_id)
            assert running.state == "RUNNING" and robot.sent[-1].task_id == target.turn_id
            for version in (displayed.version, running.version):
                response = await cancel({**body, "expected_version": version})
                assert response.status_code == 409 and response.json()["detail"] == "CANCEL_EXECUTION_STARTED"
            latest = (await client.get(path, headers=HEADERS)).json()
            assert latest["state"] == "RUNNING" and latest["cancel_result"] is None
            assert latest["interaction"]["can_stop_execution"]
            return

        for rejected in ({**body, "unstarted_plan_id": "different"}, {**body, "expected_turn_id": holder.turn_id},
                         {**body, "expected_version": queued.version + 1}, {**body, "expected_version": 0},
                         {**body, "expected_turn_id": None}, {**body, "unstarted_plan_id": None}):
            assert (await cancel(rejected)).status_code == 409
        accepted = await cancel(body)
        assert accepted.status_code == 200 and accepted.json()["state"] == "CANCELLED"
        assert accepted.json()["cancel_result"]["code"] == "CANCEL_NOT_NEEDED"
        assert [cmd.task_id for cmd in robot.sent] == [holder.turn_id]
        next_turn = await client.post(path + "/messages", json={"text": "回原点"},
                                      headers={**HEADERS, "Idempotency-Key": "next"})
        assert next_turn.status_code == 202
        next_id = next_turn.json()["turn_id"]
        assert next_id != target.turn_id
        await service.schedule_pending("test-deployment", task_id=next_id)
        replay = await cancel(body)
        assert replay.status_code == 200 and replay.json()["turn_id"] == target.turn_id
        assert (await cancel(body, "another-click")).status_code == 409
        latest = (await client.get(path, headers=HEADERS)).json()
        assert (latest["turn_id"], latest["cancel_result"]) == (next_id, None)
        assert await postgres_store.pool.fetchval(
            "SELECT count(*) FROM ra_task_events WHERE task_id=$1 AND event_type='cancel_requested'",
            target.turn_id) == 1


async def test_provider_failure_after_acceptance_is_persistent_and_queryable(persisted_service, postgres_store):
    service, robot = persisted_service
    config = ProviderConfig("test", "https://provider.test/v1", "test-only", "test-model", 1)
    goal = "去桌边"

    def unavailable(request):
        assert request.method == "POST" and request.url.path == "/v1/chat/completions"
        assert json.loads(request.content)["messages"][-1] == {"role": "user", "content": goal}
        return httpx.Response(503, json={"error": "test provider unavailable"})

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(unavailable)) as provider,
        httpx.AsyncClient(transport=httpx.ASGITransport(api_app(service)), base_url="http://test") as client,
    ):
        service.planner = OpenAICompatiblePlanner(
            config, client=provider, history_loader=postgres_store.conversation_messages, audit_store=postgres_store)
        response = await client.post("/api/robot-agent/tasks", json={"text": goal}, headers=HEADERS)
        assert response.status_code == 202
        accepted = response.json()
        assert accepted["state"] == "RECEIVED"
        with pytest.raises(DependencyUnavailable, match="PLANNER_UNAVAILABLE"):
            await service.schedule_pending("test-deployment", task_id=accepted["turn_id"])
        final = (await client.get("/api/robot-agent/tasks/" + accepted["task_id"], headers=HEADERS)).json()
        assert (final["state"], final["reason_code"]) == ("BLOCKED", "PLANNER_UNAVAILABLE")
        rows = await postgres_store.pool.fetch("""
            SELECT t.state, t.reason_code, c.status, c.http_status
            FROM ra_tasks t JOIN ra_llm_calls c ON (c.customer_id, c.turn_id) = (t.customer_id, t.task_id)
            WHERE t.customer_id=$1 AND t.task_id=$2""", "test-customer", accepted["turn_id"])
        assert [tuple(row) for row in rows] == [("BLOCKED", "PLANNER_UNAVAILABLE", "FAILED", 503)]
        assert not robot.sent
