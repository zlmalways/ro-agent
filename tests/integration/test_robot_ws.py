"""Business-level robot WebSocket protocol, authentication, isolation, and disconnect handling."""
import asyncio
from contextlib import asynccontextmanager
import json
import socket

from fastapi import FastAPI
import pytest
import pytest_asyncio
import uvicorn
from websockets.asyncio.client import connect

from robot_agent.adapters.dlv0 import Dlv0Robot
from robot_agent.api.robot_ws import router
from robot_agent.domain.models import TaskInput, TrustedContext
from tests.fixtures.submission import dispatch_ready, submit_and_plan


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


async def test_stale_connection_does_not_update(ws_robot):
    service, robot = ws_robot
    old, frames = await connect_session(robot, busy=False)
    view = await submit_and_plan(service, CONTEXT, TaskInput("req", "web", "test", ""), "key")
    await dispatch_ready(service)
    command_id = frames[0]["cmd_id"]
    current, _ = await connect_session(robot, busy_cmd_id=command_id)
    assert (await service.get(CONTEXT, view.task_id)).state == "CANCELLED"
    await robot.handle(old, {"type": "cmd_status", "cmd_id": command_id, "state": "succeeded"})
    assert (await service.get(CONTEXT, view.task_id)).result_summary[0]["outcome"] == "RESULT_UNKNOWN"
    await robot.handle(current, {"type": "cmd_status", "cmd_id": command_id, "state": "succeeded"})
    assert (await service.get(CONTEXT, view.task_id)).result_summary[0]["outcome"] == "SUCCEEDED"


@pytest.mark.parametrize("report", ["idle", "busy", "matching", "unknown"])
async def test_reconnect_checks_unresolved_command_and_isolates_unknown(ws_robot, postgres_store, report):
    from robot_agent.application.resources import Resources
    service, robot = ws_robot
    old, frames = await connect_session(robot, busy=False)
    view = await submit_and_plan(service, CONTEXT, TaskInput("req", "web", "test", ""), "key")
    await dispatch_ready(service)
    command_id = frames[0]["cmd_id"]
    await robot.unregister(old)
    ended = await service.get(CONTEXT, view.task_id)
    assert ended.state == "CANCELLED" and ended.result_summary[0]["outcome"] == "RESULT_UNKNOWN"

    hello = {"idle": {"busy": False}, "busy": {"busy": True},
             "matching": {"busy_cmd_id": command_id}, "unknown": {"busy_cmd_id": "unrelated"}}
    _, sent = await connect_session(robot, **hello[report])
    assert not sent
    assert (await service.get(CONTEXT, view.task_id)).version == ended.version
    robots = await Resources(postgres_store, freshness_seconds=60, max_entries=100).list_robots(CONTEXT)
    assert robots[0].isolation_reason == ("UNTRACKED_EXECUTION" if report == "unknown" else "")


async def test_cross_customer_cmd_rejected(ws_robot, postgres_store):
    service, robot = ws_robot
    owner, frames = await connect_session(robot, busy=False)
    view = await submit_and_plan(service, CONTEXT, TaskInput("req", "web", "test", ""), "key")
    await dispatch_ready(service)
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


async def test_hello_id_mismatch_rejected(ws_robot):
    _, robot = ws_robot
    with pytest.raises(PermissionError):
        await connect_session(robot, robot_id="different-robot")


async def test_unknown_busy_isolates(ws_robot, postgres_store):
    from robot_agent.application.resources import Resources
    service, robot = ws_robot
    resources = Resources(postgres_store, freshness_seconds=60, max_entries=100)
    session, frames = await connect_session(robot, busy_cmd_id="untracked-command")
    assert (await resources.list_robots(CONTEXT))[0].isolation_reason == "UNTRACKED_EXECUTION"
    await robot.handle(session, {"type": "readiness", "busy": False, "nav_server_ready": True})
    view = await submit_and_plan(service, CONTEXT, TaskInput("req", "web", "test", ""), "key")
    await dispatch_ready(service)
    assert frames == []
    assert (await service.get(CONTEXT, view.task_id)).result_summary == ()
    assert (await resources.list_robots(CONTEXT))[0].isolation_reason == "UNTRACKED_EXECUTION"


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
            await dispatch_ready(service)
            command = json.loads(await asyncio.wait_for(ws.recv(), 5))
            assert command["type"] == "command"
            await ws.send(json.dumps({"type": "cmd_status", "cmd_id": command["cmd_id"], "state": "succeeded"}))
            async with asyncio.timeout(3):
                while (await service.get(CONTEXT, view.task_id)).result_summary[0]["outcome"] != "SUCCEEDED":
                    await asyncio.sleep(0.01)


async def test_connection_loss_without_receipt_does_not_repeat_or_start_next_task(ws_robot):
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
            await dispatch_ready(service)
            command = json.loads(await asyncio.wait_for(ws.recv(), 5))
            assert command["skill"] == "move_to"

        async with asyncio.timeout(5):
            while (await service.get(CONTEXT, first.task_id)).reason_code != "COMMAND_CONNECTION_LOST":
                await asyncio.sleep(0.01)
        async with connect(url, additional_headers=headers, proxy=None) as ws:
            assert json.loads(await asyncio.wait_for(ws.recv(), 5))["state"] == "ready"
            await ws.send(json.dumps({**HELLO, "busy_cmd_id": command["cmd_id"]}))
            assert json.loads(await asyncio.wait_for(ws.recv(), 5))["channel"] == "command"
            await dispatch_ready(service)
            current = await service.get(CONTEXT, first.task_id)
            assert current.state == "CANCELLED" and current.reason_code == "COMMAND_CONNECTION_LOST"
            assert current.allocation_robot_binding_id is None
            assert current.interaction["can_message"] and not current.interaction["can_resume_execution"]
            assert [(c["command_id"], c["outcome"]) for c in current.result_summary] == [
                (command["cmd_id"], "RESULT_UNKNOWN")
            ]
            assert (await service.get(CONTEXT, second.task_id)).result_summary == ()
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(ws.recv(), timeout=0.1)
