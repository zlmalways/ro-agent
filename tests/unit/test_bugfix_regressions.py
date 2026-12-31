"""Regression tests covering logic bug fixes across runtime, domain, API, and adapters."""

import asyncio
from datetime import datetime, timezone
import gzip
import json
import struct
from types import SimpleNamespace

import asyncpg
from fastapi.testclient import TestClient
import httpx
import pytest

from robot_agent.adapters.asr import DoubaoStream
from robot_agent.adapters.identity import ConfiguredIdentity
from robot_agent.adapters.llm import OpenAICompatiblePlanner
from robot_agent.adapters.policy import ConfiguredPolicy
from robot_agent.adapters.postgres import is_storage_connection_error
from robot_agent.adapters.tts import DoubaoTTS
from robot_agent.app import create_app
from robot_agent.application.voice_service import VoiceService
from robot_agent.config import ProviderConfig, load_provider_config
from robot_agent.deployment import build_app
from robot_agent.domain.conversation import conversation_interaction
from robot_agent.domain.models import (
    ConflictError,
    ContextSnapshot,
    DependencyUnavailable,
    Plan,
    PlanError,
    PlanStep,
    Task,
    TrustedContext,
)
from robot_agent.domain.transitions import resolve_pause
from robot_agent.protocol.dlv0_schema import parse_frame
from robot_agent.runtime import Runtime


@pytest.mark.asyncio
async def test_runtime_recovers_write_available_without_schedule_error():
    recovered = asyncio.Event()

    class StoreFixture:
        write_available = False
        probes = 0

        async def probe_connection(self):
            self.probes += 1
            self.write_available = True
            return True

    class ServiceFixture:
        def __init__(self):
            self.store = StoreFixture()
            self.calls = 0

        def raise_background_error(self):
            pass

        async def recover(self, deployment_id):
            pass

        async def close_work(self):
            pass

        async def expire_commands(self, deployment_id):
            pass

        async def schedule_and_dispatch(self, deployment_id):
            self.calls += 1
            if self.store.write_available:
                recovered.set()

    service = ServiceFixture()
    runtime = Runtime(
        owner=None,
        service=service,
        deployment_id="test",
        scan_interval=0.005,
        db_probe_interval=0.005,
        db_probe_attempts=3,
    )
    await runtime.start()
    try:
        await asyncio.wait_for(recovered.wait(), 1)
        assert service.store.probes == 1
        assert service.store.write_available is True
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_runtime_throttles_on_non_connection_postgres_error():
    second_call = asyncio.Event()

    class ServiceFixture:
        def __init__(self):
            self.calls = 0

        def raise_background_error(self):
            pass

        async def recover(self, deployment_id):
            pass

        async def close_work(self):
            pass

        async def expire_commands(self, deployment_id):
            pass

        async def schedule_and_dispatch(self, deployment_id):
            self.calls += 1
            if self.calls >= 2:
                second_call.set()
            raise asyncpg.CheckViolationError("constraint failed")

    service = ServiceFixture()
    runtime = Runtime(owner=None, service=service, deployment_id="test", scan_interval=0.02)
    started = asyncio.get_running_loop().time()
    await runtime.start()
    try:
        await asyncio.wait_for(second_call.wait(), 1)
        elapsed = asyncio.get_running_loop().time() - started
        assert service.calls >= 2
        assert elapsed >= 0.015
    finally:
        await runtime.close()


def test_permission_error_is_not_storage_connection_error():
    assert is_storage_connection_error(PermissionError("UNAUTHENTICATED")) is False
    assert is_storage_connection_error(ConnectionResetError("reset")) is True


def test_build_app_rejects_duplicate_user_credentials():
    config = {
        "database": {"dsn_env": "DSN"},
        "limits": {
            "freshness_seconds": 60, "max_resource_entries": 100, "max_audio_bytes": 1024,
            "max_frame_bytes": 1024, "max_text_chars": 500, "max_plan_steps": 5,
            "provider_response_bytes": 4096, "scan_interval": 1, "command_timeout": 30,
        },
        "deployment": {"id": "dep", "host_id": "h1", "execution_enabled": False},
        "users": [
            {"customer_id": "c1", "actor_id": "u1", "roles": ["user"], "token_env": "TOK1"},
            {"customer_id": "c2", "actor_id": "u2", "roles": ["user"], "token_env": "TOK2"},
        ],
        "robots": [],
        "policy": {"version": "v1", "actions": {}, "approval_ttl_seconds": 60},
    }
    with pytest.raises(ValueError, match="duplicate user credential"):
        build_app(config, environment={"DSN": "postgresql://u:p@127.0.0.1/db", "TOK1": "same", "TOK2": "same"})


@pytest.mark.asyncio
async def test_identity_resolve_robot_rejects_none_or_empty_robot_id():
    identity = ConfiguredIdentity(
        users={},
        robots={"tok": {"customer_id": "c1", "binding_id": "b1", "wire_robot_id": "r1"}},
    )
    with pytest.raises(PermissionError):
        await identity.resolve_robot("tok", None)
    with pytest.raises(PermissionError):
        await identity.resolve_robot("tok", "")


@pytest.mark.asyncio
async def test_policy_can_control_robot_task_when_robot_credential_missing():
    identity = ConfiguredIdentity(
        users={"utok": {"customer_id": "c1", "actor_id": "u1", "roles": ["user"]}},
        robots={},
        known_robot_bindings={("c1", "b1")},
    )
    policy = ConfiguredPolicy(identity, version="v1", actions={}, approval_ttl_seconds=60)
    user = TrustedContext("c1", "user", "u1", frozenset({"user"}))
    robot_task = SimpleNamespace(customer_id="c1", actor_kind="robot", actor_id="b1")
    other_robot_task = SimpleNamespace(customer_id="c1", actor_kind="robot", actor_id="b2")
    assert await policy.can_control(user, robot_task) is True
    assert await policy.can_control(user, other_robot_task) is False


def test_load_provider_config_empty_timeout_uses_default():
    cfg = load_provider_config({"DEEPLEAP_LLM_PROVIDER": "gpt", "GPT_TIMEOUT_S": ""})
    assert cfg is not None
    assert cfg.timeout_seconds == 30.0


def test_conversation_interaction_idle_for_cancelled_untracked_or_disputed_task():
    for kwargs in (
        {"reason_code": "UNTRACKED_EXECUTION"},
        {"result_disputed": True},
    ):
        task = Task(
            task_id="t1",
            customer_id="c1",
            actor_kind="user",
            actor_id="u1",
            goal_text="go",
            state="CANCELLED",
            cancel_requested=True,
            **kwargs,
        )
        interaction = conversation_interaction(task)
        assert interaction["phase"] == "idle"
        assert interaction["can_message"] is True


def test_dlv0_hello_accepts_null_optional_identifiers():
    frame = parse_frame({
        "type": "hello",
        "robot_id": "r1",
        "busy_cmd_id": None,
        "runtime_id": None,
        "executor": None,
    })
    assert frame["robot_id"] == "r1"
    assert frame["busy_cmd_id"] is None


@pytest.mark.asyncio
async def test_doubao_tts_handles_non_object_sse_json():
    def handler(request):
        return httpx.Response(200, text="data: null\n\n", headers={"content-type": "text/event-stream"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        tts = DoubaoTTS(endpoint="https://example.invalid", api_key="k",
                        resource_id="r", speaker="s", sample_rate=16000,
                        timeout_seconds=5.0, max_audio_bytes=65536, client=client)
        with pytest.raises(DependencyUnavailable, match="TTS_UNAVAILABLE"):
            await tts.synthesize("hello")


@pytest.mark.asyncio
async def test_voice_service_submit_catches_conflict_error():
    class FakeInputs:
        async def audio(self, *args, **kwargs):
            raise ConflictError("audio request key content conflict")

    class FakeOutput:
        async def render(self, *, robot_id, transcript, view, error):
            return [{"type": "state", "state": "error", "message": error}]

    voice = VoiceService(
        inputs=FakeInputs(),
        output=FakeOutput(),
        allow_woken_audio=True,
        max_audio_bytes=65536,
        duplicate_policy="per_turn",
    )
    ctx = TrustedContext("c1", "robot", "b1")
    frames = await voice.submit(ctx, "r1", b"wav", "k1", woke=True)
    assert frames == [{"type": "state", "state": "error", "message": "audio request key content conflict"}]


@pytest.mark.asyncio
async def test_voice_service_deliver_preserves_capture_id_and_checks_currency():
    sent = []

    async def send(frame):
        sent.append(frame)

    class FakeWakeEval:
        async def evaluate_audio(self, context, audio, key, is_current=None):
            return {"type": "wake_result", "woke": True}

    voice = VoiceService(
        inputs=SimpleNamespace(),
        output=SimpleNamespace(),
        allow_woken_audio=False,
        max_audio_bytes=65536,
        wake_evaluation=FakeWakeEval(),
    )
    binding = {"customer_id": "c1", "binding_id": "b1", "wire_robot_id": "r1"}
    session = voice.register(binding, send)
    await voice.deliver(session, b"wav", woke=True, capture_id="cap-1")
    assert len(sent) == 2
    assert sent[1]["capture_id"] == "cap-1"


@pytest.mark.asyncio
async def test_planner_rejects_oversized_response_before_json_and_audit_payload():
    audits = []

    class FakeAudit:
        async def start_llm_call(self, **kwargs):
            audits.append(("start", kwargs))

        async def finish_llm_call(self, customer_id, llm_call_id, **kwargs):
            audits.append(("finish", kwargs))

    big_body = b'{"choices":[{"message":{"content":"' + (b"x" * 2048) + b'"}}]}'

    def handler(request):
        return httpx.Response(200, content=big_body, headers={"content-type": "application/json"})

    async def load_history(customer_id, conversation_id):
        return [{"role": "user", "message_kind": "user_text", "content": "go"}]

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    planner = OpenAICompatiblePlanner(
        ProviderConfig("gpt", "https://api.example.invalid/v1", "k", "m", 5.0),
        client=client,
        max_response_bytes=128,
        audit_store=FakeAudit(),
        history_loader=load_history,
    )
    snap = ContextSnapshot(
        snapshot_id="s1", customer_id="c1", robot_binding_id="b1", generation=1,
        skills=frozenset({"move_to"}), waypoints={"desk": "ref"}, brain_skills={},
        readiness={"nav_server_ready": True}, allowed_actions=frozenset({"move_to"}),
        captured_at=datetime.now(timezone.utc).isoformat(),
    )
    try:
        with pytest.raises(DependencyUnavailable, match="PLANNER_RESPONSE_TOO_LARGE"):
            await planner.call_llm("conv1", snap, turn_id="t1")
    finally:
        await client.aclose()
    finish = next(payload for kind, payload in audits if kind == "finish")
    assert finish["status"] == "FAILED"
    assert finish["response_json"] is None
    assert finish["response_text"] is None


@pytest.mark.asyncio
async def test_doubao_asr_handles_corrupt_gzip_and_null_result():
    from websockets.asyncio.server import serve
    from tests.contract.test_asr import wav_fixture

    header = bytes((0x11, (9 << 4) | 2, 0x11, 0))
    bad_gz = b"\x1f\x8b\x08\x00truncated"
    null_res = gzip.compress(json.dumps({"is_last_package": True, "result": None}).encode())
    payloads = [
        header + struct.pack(">I", len(bad_gz)) + bad_gz,
        header + struct.pack(">I", len(null_res)) + null_res,
    ]
    index = {"i": 0}

    async def handler(ws):
        await ws.recv()
        await ws.send(payloads[index["i"]])
        index["i"] += 1

    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        stream = DoubaoStream(stream_url=f"ws://127.0.0.1:{port}", api_key="k", resource_id="r",
                              timeout_seconds=5.0, max_response_bytes=4096)
        with pytest.raises(DependencyUnavailable, match="ASR_INVALID_RESPONSE"):
            await stream.transcribe(wav_fixture(), filename="test.wav", content_type="audio/wav")
        with pytest.raises(PlanError, match="ASR_EMPTY"):
            await stream.transcribe(wav_fixture(), filename="test.wav", content_type="audio/wav")


def test_api_error_status_codes():
    identity = ConfiguredIdentity(
        users={"good": {"customer_id": "c1", "actor_id": "u1", "roles": ["user", "approver"]}},
        robots={},
    )

    class StubService:
        async def decide(self, *args, **kwargs):
            raise PlanError("invalid approval decision")

    app = create_app()
    app.state.identity = identity
    app.state.service = StubService()
    app.state.resources = None
    client = TestClient(app)

    # Invalid bearer token on /cancel -> 401 (not 403)
    resp = client.post(
        "/api/robot-agent/tasks/t1/cancel",
        headers={"Authorization": "Bearer wrong"},
        json={"expected_version": 1},
    )
    assert resp.status_code == 401

    # Malformed JSON on /tasks -> 422 (not 500)
    resp = client.post(
        "/api/robot-agent/tasks",
        headers={"Authorization": "Bearer good", "Content-Type": "application/json"},
        content=b"{not-json",
    )
    assert resp.status_code == 422

    # Invalid decision on /decisions -> 422 (not 500)
    resp = client.post(
        "/api/robot-agent/tasks/t1/decisions",
        headers={"Authorization": "Bearer good", "Idempotency-Key": "k1"},
        json={"expected_turn_id": "t1", "plan_id": "p1", "decision": "maybe", "expected_version": 1},
    )
    assert resp.status_code == 422

    # Missing resources service on /resources/{kind} -> 503 (not 500)
    resp = client.get(
        "/api/robot-agent/resources/environment",
        headers={"Authorization": "Bearer good"},
    )
    assert resp.status_code == 503


@pytest.mark.asyncio
async def test_pause_requested_task_can_be_cancelled():
    from tests.fixtures.minimal import build_service
    from tests.fixtures.submission import submit_and_plan
    from robot_agent.domain.models import TaskInput

    service, robot, store = build_service()
    ctx = TrustedContext("test-customer", "user", "test-user")
    view = await submit_and_plan(service, ctx, TaskInput("r1", "web", "go", ""), "k1")
    cmd = robot.sent[0]
    paused = await service.pause_execution(
        ctx, view.task_id, view.version, "pause-1",
        expected_turn_id=view.task_id, plan_id=view.plan_id, expected_command_id=cmd.command_id,
    )
    assert paused.state == "PAUSE_REQUESTED"
    cancelled = await service.cancel(ctx, view.task_id, paused.version, "cancel-1")
    assert cancelled.state == "CANCEL_REQUESTED"
    assert cancelled.cancel_result is not None


@pytest.mark.asyncio
async def test_on_robot_event_disconnect_race_unknown_cmd_does_not_raise_stop_iteration():
    from tests.fixtures.minimal import build_service
    from tests.fixtures.submission import submit_and_plan
    from robot_agent.domain.models import RobotEvent, TaskInput

    service, robot, _ = build_service()
    ctx = TrustedContext("test-customer", "user", "test-user")
    view = await submit_and_plan(service, ctx, TaskInput("r1", "web", "go", ""), "k1")
    binding = {"customer_id": "test-customer", "binding_id": "test-binding", "wire_robot_id": "test-robot"}
    await service.on_robot_disconnected(binding, 1)
    await service.on_robot_event(
        RobotEvent("ev-unknown", "test-customer", "test-binding", 1, "non-existent-cmd", "succeeded"),
    )
    assert (await service.get(ctx, view.task_id)).state == "CANCELLED"


@pytest.mark.asyncio
async def test_decide_rejects_empty_request_key():
    from tests.fixtures.minimal import build_service
    service, _, _ = build_service()
    ctx = TrustedContext("test-customer", "user", "test-user")
    with pytest.raises(PlanError, match="IDEMPOTENCY_KEY_REQUIRED"):
        await service.decide(ctx, "t1", 1, "approve", "", expected_turn_id="t1", plan_id="p1")


@pytest.mark.asyncio
async def test_input_service_marks_failed_on_cancelled_and_isolates_conversation_id():
    from contextlib import asynccontextmanager
    from robot_agent.application.input_service import InputService

    rows = {}

    class StubTx:
        async def get_input(self, ctx, key):
            return rows.get(key)

        async def insert_input(self, ctx, key, input_id, digest):
            rows[key] = {"input_id": input_id, "request_digest": digest, "state": "PROCESSING",
                         "normalized_text": None, "provider_ref": None, "result_task_id": None}

        async def fail_input(self, ctx, key):
            rows[key]["state"] = "FAILED"

        async def finish_input(self, ctx, key, text, provider_ref):
            rows[key].update(state="READY", normalized_text=text, provider_ref=provider_ref)

    class StubStore:
        @asynccontextmanager
        async def unit_of_work(self, ctx):
            yield StubTx()

    class CancelledASR:
        async def transcribe(self, audio):
            raise asyncio.CancelledError

    ctx = TrustedContext("c1", "user", "u1")
    svc = InputService(SimpleNamespace(store=StubStore()), CancelledASR(), max_audio_bytes=1024)
    with pytest.raises(asyncio.CancelledError):
        await svc.transcribe_audio(ctx, b"wav", "audio/wav", "k-cancel")
    assert rows["k-cancel"]["state"] == "FAILED"

    # Conversation ID is included in the audio idempotency digest.
    class OkASR:
        async def transcribe(self, audio):
            return SimpleNamespace(text="hello", provider_ref="p1")

    svc2 = InputService(SimpleNamespace(store=StubStore()), OkASR(), max_audio_bytes=1024)
    await svc2.transcribe_audio(ctx, b"wav", "audio/wav", "k-conv", conversation_id="conv-1")
    with pytest.raises(ConflictError):
        await svc2.transcribe_audio(ctx, b"wav", "audio/wav", "k-conv", conversation_id=None)
    with pytest.raises(ConflictError):
        await svc2.transcribe_audio(ctx, b"wav", "audio/wav", "k-conv", conversation_id="conv-2")


def test_robot_ws_segment_rejects_non_string_wav_b64_cleanly():
    from fastapi import FastAPI
    from starlette.websockets import WebSocketDisconnect
    from robot_agent.api.robot_ws import router as ws_router

    app = FastAPI()
    app.include_router(ws_router)
    app.state.robot = SimpleNamespace(max_frame_bytes=65536)
    app.state.identity = ConfiguredIdentity(users={}, robots={"tok": {
        "customer_id": "c1", "binding_id": "b1", "wire_robot_id": "cmd", "voice_wire_robot_id": "voice"}})
    app.state.voice = SimpleNamespace(register=lambda b, s: "sess", unregister=lambda s: None)
    with TestClient(app) as client, client.websocket_connect(
        "/api/voice/robot/ws?robot_id=voice", headers={"x-robot-token": "tok"}
    ) as ws:
        assert ws.receive_json()["state"] == "ready"
        ws.send_json({"type": "segment", "wav_b64": None})
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_json()
        assert exc.value.code == 1003


@pytest.mark.asyncio
async def test_voice_service_deliver_skips_send_when_session_replaced_and_pcm_cleans_admission():
    from robot_agent.application.pcm_segment_service import AudioSegment

    sent = []

    async def send(frame):
        sent.append(frame)

    class ReplacingWakeEval:
        async def evaluate_audio(self, context, audio, key, is_current=None):
            voice.unregister(session)
            return {"type": "wake_result", "woke": True}

    voice = VoiceService(
        inputs=SimpleNamespace(),
        output=SimpleNamespace(),
        allow_woken_audio=False,
        max_audio_bytes=65536,
        wake_evaluation=ReplacingWakeEval(),
    )
    binding = {"customer_id": "c1", "binding_id": "b1", "wire_robot_id": "r1"}
    session = voice.register(binding, send)
    await voice.deliver(session, b"wav", woke=True, capture_id="cap-1")
    # Only initial "thinking" frame sent; result skipped because session was unregistered during await.
    assert len(sent) == 1 and sent[0]["state"] == "thinking"

    # deliver_pcm rejects overlong max_duration segments cleanly.
    session2 = voice.register(binding, send)
    with pytest.raises(PlanError, match="PCM_TOO_LONG"):
        await voice.deliver_pcm(session2, AudioSegment("seg-over", b"wav", 1000, "max_duration"))
