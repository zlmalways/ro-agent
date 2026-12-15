"""Actual local WS server + PostgreSQL + clearly marked protocol simulator."""
from tests.fixtures.submission import submit_and_plan

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import json
import socket

from fastapi import FastAPI
import pytest
import pytest_asyncio
import uvicorn
from websockets.asyncio.client import connect

from robot_agent.adapters.dlv0 import Dlv0Robot
from robot_agent.api.robot_ws import router
from robot_agent.domain.models import Task, TrustedContext, TaskInput


pytestmark = pytest.mark.integration
CONTEXT = TrustedContext("test-customer", "user", "test-user")
BINDING = {"customer_id": "test-customer", "binding_id": "test-binding", "wire_robot_id": "test-robot"}
HELLO = {"type": "hello", "robot_id": "test-robot", "skills": ["move_to", "vla_skill"], "busy_cmd_id": ""}


class TestRobotIdentity:
    async def resolve_robot(self, token, robot_id):
        if token != "test-token" or robot_id != "test-robot":
            raise PermissionError("test unauthenticated")
        return dict(BINDING)


class TestWriteGate:
    async def healthy(self):
        return True


@pytest_asyncio.fixture
async def ws_robot(persisted_service):
    service, _ = persisted_service
    robot = Dlv0Robot(service=service, write_gate=TestWriteGate(), max_frame_bytes=8192)
    service.robot = robot
    return service, robot


async def connect_session(robot, **extra):
    frames = []

    async def send(frame):
        frames.append(frame)

    session = await robot.register(BINDING, {**HELLO, **extra}, send)
    return session, frames


async def test_stale_connection_does_not_update(ws_robot, postgres_store):
    service, robot = ws_robot
    old, frames = await connect_session(robot, busy=False)
    view = await submit_and_plan(service, CONTEXT, TaskInput("req", "web", "test", ""), "key")
    await service._dispatch_pending(wait_for_send=True)
    command_id = frames[0]["cmd_id"]
    current, _ = await connect_session(robot, busy_cmd_id=command_id)
    assert not await postgres_store.pool.fetchval("SELECT isolation_reason FROM ra_robot_bindings WHERE binding_id='test-binding'")
    assert (await service.get(CONTEXT, view.task_id)).state == "CANCELLED"
    await robot.handle(old, {"type": "cmd_status", "cmd_id": command_id, "state": "succeeded"})
    assert (await service.get(CONTEXT, view.task_id)).result_summary[0]["outcome"] == "RESULT_UNKNOWN"
    await robot.handle(current, {"type": "cmd_status", "cmd_id": command_id, "state": "succeeded"})
    assert (await service.get(CONTEXT, view.task_id)).result_summary[0]["outcome"] == "SUCCEEDED"


@pytest.mark.parametrize("report", ["idle", "busy", "matching", "unknown"])
async def test_reconnect_skips_closed_tasks_and_checks_unresolved_command(ws_robot, postgres_store, report):
    service, robot = ws_robot
    old, frames = await connect_session(robot, busy=False)
    view = await submit_and_plan(service, CONTEXT, TaskInput("req", "web", "test", ""), "key")
    command_id = frames[0]["cmd_id"]
    await robot.unregister(old)
    ended = await service.get(CONTEXT, view.task_id)
    assert ended.state == "CANCELLED" and ended.result_summary[0]["outcome"] == "RESULT_UNKNOWN"

    # Keep the old task row locked. A command existence check can read it but must not lock it.
    hello = {"idle": {"busy": False}, "busy": {"busy": True},
             "matching": {"busy_cmd_id": command_id}, "unknown": {"busy_cmd_id": "unrelated"}}
    async with postgres_store.pool.acquire() as conn, conn.transaction():
        await conn.fetchval("SELECT task_id FROM ra_tasks WHERE task_id=$1 FOR UPDATE", view.turn_id)
        async with asyncio.timeout(3):
            _, sent = await connect_session(robot, **hello[report])
    reason = await postgres_store.pool.fetchval("SELECT isolation_reason FROM ra_robot_bindings WHERE binding_id='test-binding'")
    assert reason == ("UNTRACKED_EXECUTION" if report == "unknown" else "")
    assert not sent
    assert (await service.get(CONTEXT, view.task_id)).version == ended.version


async def test_only_current_lock_owner_can_stop_its_command(ws_robot):
    service, robot = ws_robot
    old, _ = await connect_session(robot, busy=False)
    current, frames = await connect_session(robot, busy=False)
    first = await submit_and_plan(service, CONTEXT, TaskInput("first", "web", "test", ""), "first")
    await service._dispatch_pending(wait_for_send=True)
    command = current.execution.commands[-1]
    assert command.task_id == first.turn_id and frames[-1]["cmd_id"] == command.command_id
    assert not (await robot.cancel(replace(command, dispatch_generation=old.generation))).sent
    assert (await robot.cancel(command)).sent
    assert frames[-1] == {"type": "cancel", "cmd_id": command.command_id}
    await robot.handle(current, {"type":"cmd_status", "cmd_id":command.command_id, "state":"succeeded"})
    assert current.allocation.task_id == command.task_id
    await service._dispatch_pending(wait_for_send=True)
    last = current.execution.commands[-1]
    assert last.command_id != command.command_id
    count = len(frames)
    assert (await robot.cancel(command)).reason_code == "CURRENT_ACTION_CHANGED"
    assert len(frames) == count
    await robot.handle(current, {"type":"cmd_status", "cmd_id":last.command_id, "state":"failed"})
    assert current.allocation is None
    count = len(frames)
    assert (await robot.cancel(command)).reason_code == "ALLOCATION_LOST"
    assert len(frames) == count
    await submit_and_plan(service, CONTEXT, TaskInput("second", "web", "test", ""), "second")
    await service._dispatch_pending(wait_for_send=True)
    count = len(frames)
    assert current.allocation.task_id != command.task_id
    assert (await robot.cancel(command)).reason_code == "ALLOCATION_LOST"
    assert len(frames) == count


async def test_disconnect_between_selection_and_claim(ws_robot, postgres_store):
    service, robot = ws_robot
    session, _ = await connect_session(robot)
    task = Task("disconnect-race", CONTEXT.customer_id, CONTEXT.actor_kind, CONTEXT.actor_id,
                "move", state="RECEIVED", unit_id="race-unit")
    async with postgres_store.unit_of_work(CONTEXT) as tx:
        await tx.insert_task(task)

    async with asyncio.timeout(10), postgres_store.pool.acquire() as blocker:
        async with blocker.transaction():
            # Candidate reads may finish; the task's final FOR UPDATE must wait.
            await blocker.fetchval("SELECT task_id FROM ra_tasks WHERE task_id=$1 FOR SHARE", task.task_id)
            scheduling = asyncio.create_task(service._schedule_task(task.task_id, postgres_store.deployment_id))
            blocker_pid = blocker.get_server_pid()
            while not await postgres_store.pool.fetchval("""
                    SELECT EXISTS (SELECT FROM pg_stat_activity
                    WHERE $1::int = ANY(pg_blocking_pids(pid)) AND query LIKE '%ra_tasks%FOR UPDATE%')
                    """, blocker_pid):
                if scheduling.done():
                    scheduling.result()
                    pytest.fail("scheduler did not reach its final check")
                await asyncio.sleep(0.01)
            disconnect = asyncio.create_task(robot.unregister(session))
            while robot.connected_robots(task.customer_id):
                await asyncio.sleep(0.01)
        assert await scheduling is None
        await disconnect
    async with postgres_store.system_unit_of_work() as tx:
        result = await tx.load_task(task.task_id)
        assert result.reason_code == "NO_ONLINE_ROBOT"
        assert await tx.task_allocation(result) is None


@pytest.mark.parametrize("reconnect_before_retry", [False, True])
async def test_rejected_disconnect_write_retains_original_command(ws_robot, postgres_store, reconnect_before_retry):
    service, robot = ws_robot
    session, frames = await connect_session(robot, busy=False)
    old = await submit_and_plan(service, CONTEXT, TaskInput("old", "web", "first", ""), "old")
    await service._dispatch_pending(wait_for_send=True)
    command, = frames
    await postgres_store.pool.execute("""
        CREATE FUNCTION test_refuse_disconnect() RETURNS trigger LANGUAGE plpgsql AS $body$
        BEGIN RAISE EXCEPTION 'TEST refused disconnect'; END $body$;
        CREATE TRIGGER test_refuse_disconnect BEFORE UPDATE ON ra_tasks
        FOR EACH ROW WHEN (NEW.reason_code='COMMAND_CONNECTION_LOST') EXECUTE FUNCTION test_refuse_disconnect();
    """)
    try:
        await robot.unregister(session)
        assert not robot.connected_robots(CONTEXT.customer_id)
        assert await postgres_store.pool.fetchval("SELECT task_id FROM ra_execution_guard") == old.turn_id
        await postgres_store.pool.execute("DROP TRIGGER test_refuse_disconnect ON ra_tasks")
        if reconnect_before_retry:
            await connect_session(robot, busy=False)
        async with asyncio.timeout(5):
            while (await service.get(CONTEXT, old.task_id)).state != "CANCELLED":
                await asyncio.sleep(.02)
        ended = await service.get(CONTEXT, old.task_id)
        assert ended.interaction["can_message"] and not ended.interaction["can_resume_execution"]
        assert [(c["command_id"], c["outcome"]) for c in ended.result_summary] == [
            (command["cmd_id"], "RESULT_UNKNOWN")]
        assert ended.allocation_robot_binding_id is None
        if not reconnect_before_retry:
            await connect_session(robot, busy=False)
        new = await submit_and_plan(service, CONTEXT, TaskInput("new", "web", "next", ""), "new")
        await service._dispatch_pending(wait_for_send=True)
        await asyncio.wait_for(asyncio.gather(*robot.cleanup_jobs), 5)
        assert await postgres_store.pool.fetchval("SELECT task_id FROM ra_execution_guard") == new.turn_id
    finally:
        await robot.close()


async def test_late_disconnect_cleanup_cannot_release_new_allocation(ws_robot, postgres_store):
    service, robot = ws_robot
    old, _ = await connect_session(robot)

    async def allocate(identifier):
        task = Task(identifier, CONTEXT.customer_id, CONTEXT.actor_kind, CONTEXT.actor_id,
                    "move", state="PLANNING", unit_id=identifier + "-unit")
        snapshot = await service.resources.snapshot(CONTEXT, "test-binding")
        async with postgres_store.system_unit_of_work() as tx:
            await tx.insert_task(task)
            await tx.claim_slot(postgres_store.deployment_id, task, snapshot)
        return task

    first = await allocate("old-turn")
    await robot.unregister(old)
    current, _ = await connect_session(robot)
    second = await allocate("new-turn")
    await service.on_robot_disconnected(old.binding, old.generation)
    async with postgres_store.system_unit_of_work() as tx:
        assert (await tx.load_task(first.task_id)).state == "CANCELLED"
        assert await tx.task_allocation(first) is None
        assert (await tx.load_task(second.task_id)).state == "PLANNING"
        assert (await tx.task_allocation(second)).snapshot.generation == current.generation


async def test_cross_customer_cmd_rejected(ws_robot, postgres_store):
    service, robot = ws_robot
    owner, frames = await connect_session(robot, busy=False)
    view = await submit_and_plan(service, CONTEXT, TaskInput("req", "web", "test", ""), "key")
    await service._dispatch_pending(wait_for_send=True)
    await postgres_store.pool.execute("""INSERT INTO ra_robot_bindings (customer_id,binding_id,wire_robot_id,enabled)
        VALUES ('other-customer','other-binding','other-robot',true)""")
    other = await robot.register({"customer_id": "other-customer", "binding_id": "other-binding", "wire_robot_id": "other-robot"},
                                 {"type": "hello", "robot_id": "other-robot", "skills": ["move_to"]}, lambda frame: None)
    command, = frames
    receipt = {"type": "cmd_status", "cmd_id": command["cmd_id"], "state": "succeeded"}
    await robot.handle(other, receipt)
    assert (await service.get(CONTEXT, view.task_id)).result_summary[0]["outcome"] == "NONE"
    await robot.handle(owner, receipt)
    assert (await service.get(CONTEXT, view.task_id)).result_summary[0]["outcome"] == "SUCCEEDED"


async def test_hello_id_mismatch_rejected(ws_robot, postgres_store):
    _, robot = ws_robot
    with pytest.raises(PermissionError):
        await connect_session(robot, robot_id="different-robot")
    assert await postgres_store.pool.fetchval("SELECT connection_generation FROM ra_robot_bindings") == 1


async def test_unknown_busy_isolates(ws_robot, postgres_store):
    service, robot = ws_robot
    session, frames = await connect_session(robot, busy_cmd_id="untracked-command")
    assert await postgres_store.pool.fetchval("SELECT isolation_reason FROM ra_robot_bindings") == "UNTRACKED_EXECUTION"
    await robot.handle(session, {"type": "readiness", "busy": False, "nav_server_ready": True})
    view = await submit_and_plan(service, CONTEXT, TaskInput("req", "web", "test", ""), "key")
    await service._dispatch_pending(wait_for_send=True)
    assert frames == []
    assert (await service.get(CONTEXT, view.task_id)).result_summary == ()
    assert await postgres_store.pool.fetchval("SELECT isolation_reason FROM ra_robot_bindings") == "UNTRACKED_EXECUTION"


async def test_unrelated_telemetry_does_not_refresh_readiness(ws_robot, postgres_store):
    _, robot = ws_robot
    session, _ = await connect_session(robot)
    await robot.handle(session, {"type": "readiness", "nav_server_ready": True})
    before = dict(session.observations)
    await robot.handle(session, {"type": "telemetry", "battery": 80})
    after = session.observations
    assert json.loads(await postgres_store.pool.fetchval("SELECT observations FROM ra_robot_bindings")) == {}
    assert after["nav_server_ready"] == before["nav_server_ready"]
    assert after["battery"]["value"] == 80


@asynccontextmanager
async def live_app(app):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off", ws="websockets-sansio"))
    running = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        async with asyncio.timeout(5):
            while not server.started:
                if running.done():
                    running.result()
                await asyncio.sleep(0.01)
        yield "ws://127.0.0.1:" + str(sock.getsockname()[1])
    finally:
        server.should_exit = True
        await asyncio.wait_for(running, 5)
        sock.close()


async def test_authenticated_robot_ws_uses_single_read_loop(ws_robot):
    service, robot = ws_robot
    app = FastAPI()
    app.state.robot = robot
    app.state.identity = TestRobotIdentity()
    app.include_router(router)
    async with live_app(app) as base:
        async with connect(base + "/api/voice/robot/ws?robot_id=test-robot", additional_headers={"x-robot-token": "test-token"}, proxy=None) as ws:
            assert json.loads(await asyncio.wait_for(ws.recv(), 5)) == {"type": "state", "state": "ready", "protocol": "dlv/0", "robot_id": "test-robot"}
            await ws.send(json.dumps({**HELLO, "busy": False}))
            assert json.loads(await asyncio.wait_for(ws.recv(), 5))["channel"] == "command"
            view = await submit_and_plan(service, CONTEXT, TaskInput("req", "web", "test", ""), "key")
            await service._dispatch_pending(wait_for_send=True)
            command = json.loads(await asyncio.wait_for(ws.recv(), 5))
            assert command["type"] == "command"
            await ws.send(json.dumps({"type": "cmd_status", "cmd_id": command["cmd_id"], "state": "succeeded"}))
            async with asyncio.timeout(3):
                while (await service.get(CONTEXT, view.task_id)).result_summary[0]["outcome"] != "SUCCEEDED":
                    await asyncio.sleep(0.01)


async def test_connection_loss_without_receipt_does_not_repeat_or_start_next_task(ws_robot, postgres_store):
    service, robot = ws_robot
    app = FastAPI()
    app.state.robot = robot
    app.state.identity = TestRobotIdentity()
    app.include_router(router)

    async with live_app(app) as base:
        url = base + "/api/voice/robot/ws?robot_id=test-robot"
        headers = {"x-robot-token": "test-token"}
        async with connect(url, additional_headers=headers, proxy=None) as ws:
            assert json.loads(await asyncio.wait_for(ws.recv(), 5))["state"] == "ready"
            await ws.send(json.dumps({**HELLO, "busy": False}))
            assert json.loads(await asyncio.wait_for(ws.recv(), 5))["channel"] == "command"
            first = await submit_and_plan(service, CONTEXT, TaskInput("req1", "web", "first", ""), "first")
            second = await submit_and_plan(service, CONTEXT, TaskInput("req2", "web", "second", ""), "second")
            await service._dispatch_pending(wait_for_send=True)
            command = json.loads(await asyncio.wait_for(ws.recv(), 5))
            assert command["skill"] == "move_to"

        async with asyncio.timeout(5):
            while (await service.get(CONTEXT, first.task_id)).reason_code != "COMMAND_CONNECTION_LOST":
                await asyncio.sleep(0.01)
        async with connect(url, additional_headers=headers, proxy=None) as ws:
            assert json.loads(await asyncio.wait_for(ws.recv(), 5))["state"] == "ready"
            await ws.send(json.dumps({**HELLO, "busy_cmd_id": command["cmd_id"]}))
            assert json.loads(await asyncio.wait_for(ws.recv(), 5))["channel"] == "command"
            await service._dispatch_pending(wait_for_send=True)
            current = await service.get(CONTEXT, first.task_id)
            assert current.state == "CANCELLED" and current.reason_code == "COMMAND_CONNECTION_LOST"
            assert current.interaction["can_message"] and not current.interaction["can_resume_execution"]
            assert [(c["command_id"], c["outcome"]) for c in current.result_summary] == [
                (command["cmd_id"], "RESULT_UNKNOWN")
            ]
            assert (await service.get(CONTEXT, second.task_id)).result_summary == ()
            assert await postgres_store.pool.fetchval("SELECT count(*) FROM ra_commands") == 1
            assert await postgres_store.pool.fetchval("SELECT count(*) FROM ra_execution_guard") == 0
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(ws.recv(), timeout=0.1)
