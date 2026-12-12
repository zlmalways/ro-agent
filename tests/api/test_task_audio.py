from tests.fixtures.submission import submit_and_plan
from types import SimpleNamespace

from fastapi import FastAPI
import httpx
import pytest

from robot_agent.adapters.identity import ConfiguredIdentity
from robot_agent.adapters.llm import OpenAICompatiblePlanner
from robot_agent.application.input_service import InputService
from robot_agent.api.tasks import router
from robot_agent.domain.models import DependencyUnavailable, TaskInput, TrustedContext


pytestmark = pytest.mark.integration
CONTEXT = TrustedContext("test-customer", "user", "test-user")


class ASRFixture:
    def __init__(self):
        self.calls = 0

    async def transcribe(self, audio, *, filename="", content_type=""):
        self.calls += 1
        return SimpleNamespace(text="test: fetch cup", provider_ref="test-asr-1")


async def test_audio_and_text_share_submit(persisted_service, postgres_store):
    service, robot = persisted_service
    inputs = InputService(service, ASRFixture(), max_audio_bytes=1024)
    text = await submit_and_plan(service, CONTEXT, TaskInput("req", "web", "test: fetch cup", ""), "text-key")
    audio = await inputs.audio(CONTEXT, b"test audio fixture", "audio/wav", "audio-key")
    assert audio.state == "RECEIVED"
    await service.schedule_pending("test-deployment", task_id=audio.task_id)
    audio = await service.get(CONTEXT, audio.task_id)
    # Both inputs can finish planning before either takes the execution lock.
    assert audio.plan_id and text.plan_id and audio.plan_id != text.plan_id
    assert audio.state == text.state == "READY"
    assert audio.requested_robot_binding_id is None and text.requested_robot_binding_id is None
    assert not await postgres_store.pool.fetchval("SELECT count(*) FROM ra_execution_guard")
    assert robot.sent == []


async def test_same_key_audio_retry_returns_existing_task(persisted_service, postgres_store):
    service, _ = persisted_service
    asr = ASRFixture()
    inputs = InputService(service, asr, max_audio_bytes=1024)
    first = await inputs.audio(CONTEXT, b"test audio fixture", "audio/wav", "audio-key")
    asr.transcribe = lambda audio: (_ for _ in ()).throw(AssertionError("retry must not call ASR"))
    second = await inputs.audio(CONTEXT, b"test audio fixture", "audio/wav", "audio-key")
    assert first.task_id == second.task_id
    assert await postgres_store.pool.fetchval("SELECT count(*) FROM ra_tasks") == 1


async def test_unavailable_provider_never_creates_executable_task(persisted_service):
    service, robot = persisted_service
    service.planner = OpenAICompatiblePlanner(None, client=None, max_response_bytes=4096)
    with pytest.raises(DependencyUnavailable):
        await submit_and_plan(service, CONTEXT, TaskInput("req", "web", "test", ""), "key")
    await service._dispatch_pending(wait_for_send=True)
    assert robot.sent == []


async def test_multipart_audio_uses_same_task_service(persisted_service):
    service, robot = persisted_service
    app = FastAPI()
    app.state.service = service
    app.state.inputs = InputService(service, ASRFixture(), max_audio_bytes=1024)
    app.state.identity = ConfiguredIdentity(users={"test-token": {"customer_id": "test-customer", "actor_id": "test-user", "roles": []}}, robots={})
    app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as client:
        result = await client.post("/api/robot-agent/tasks/audio", files={"audio": ("test.wav", b"fixture", "audio/wav")},
                                   headers={"Authorization": "Bearer test-token", "Idempotency-Key": "audio-key"})
        assert result.status_code == 202
        assert result.json()["state"] == "RECEIVED"
        assert robot.sent == []


async def test_conversation_audio_preserves_target_and_rejects_changed_target_on_replay(persisted_service):
    service, _ = persisted_service
    app = FastAPI()
    app.state.service = service
    asr = ASRFixture()
    app.state.inputs = InputService(service, asr, max_audio_bytes=1024)
    app.state.identity = ConfiguredIdentity(users={'web': {'customer_id': CONTEXT.customer_id, 'actor_id': CONTEXT.actor_id,
                                                         'roles': []}}, robots={})
    app.include_router(router)
    chat = await service.create_conversation(CONTEXT, 'voice-chat')
    url = f'/api/robot-agent/tasks/{chat.task_id}/messages/audio'
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test',
                                 headers={'Authorization': 'Bearer web', 'Idempotency-Key': 'voice-target'}) as client:
        upload = {'audio': ('test.wav', b'fixture', 'audio/wav')}
        response = await client.post(url, files=upload, data={'requested_robot_binding_id': 'test-binding'})
        assert response.status_code == 202
        view = response.json()
        assert view['requested_robot_binding_id'] == 'test-binding'
        await service.schedule_pending('test-deployment', task_id=view['turn_id'])
        replay = await client.post(url, files=upload, data={'requested_robot_binding_id': 'test-binding'})
        assert replay.status_code == 202 and replay.json()['turn_id'] == view['turn_id']
        changed = await client.post(url, files=upload)
        assert changed.status_code == 409 and asr.calls == 1


async def test_failed_asr_input_is_persisted_and_retry_does_not_hang(persisted_service, postgres_store):
    service, robot = persisted_service
    class FailingASR:
        async def transcribe(self, audio):
            raise DependencyUnavailable("ASR_UNAVAILABLE")
    inputs = InputService(service, FailingASR(), max_audio_bytes=1024)
    with pytest.raises(DependencyUnavailable):
        await inputs.audio(CONTEXT, b"fixture", "audio/wav", "key")
    assert await postgres_store.pool.fetchval("SELECT state FROM ra_inputs") == "FAILED"
    with pytest.raises(DependencyUnavailable, match="INPUT_FAILED"):
        await inputs.audio(CONTEXT, b"fixture", "audio/wav", "key")
    assert await postgres_store.pool.fetchval("SELECT count(*) FROM ra_tasks") == 0
    assert robot.sent == []

