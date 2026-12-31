"""PCM-to-task is an explicit local-test configuration, never implied by audio."""
import pytest

from robot_agent.deployment import build_pcm_segments, build_pcm_voice
from robot_agent.domain.models import TaskView


def test_capture_defaults_do_not_assemble_task_submission():
    assert build_pcm_voice({}, object()) is None
    assert build_pcm_voice({'voice_pcm': {'enabled': True}}, object()) is None


@pytest.mark.parametrize('settings', [
    {'enabled': True, 'submit_tasks': 'true'},
    {'enabled': True, 'submit_tasks': 1},
    {'enabled': False, 'submit_tasks': True},
    {'submit_tasks': True},
])
def test_invalid_or_disabled_submission_fails_during_assembly(settings):
    with pytest.raises(ValueError):
        build_pcm_segments({'voice_pcm': settings}, {})
    with pytest.raises(ValueError):
        build_pcm_voice({'voice_pcm': settings}, object())


@pytest.mark.asyncio
async def test_explicit_pcm_submission_accepts_pcm_without_bypassing_wav_wake():
    submitted = []

    class InputsStub:
        async def audio(self, context, data, content_type, key, *, channel="web", robot_binding_id=None, **kwargs):
            submitted.append((key, channel, robot_binding_id, data))
            return TaskView("task-1", "test-customer", "RECEIVED", "", 1, (), None, (), None, (), None)

    sent = []

    async def send(frame):
        sent.append(frame)

    from robot_agent.application.pcm_segment_service import AudioSegment

    service = build_pcm_voice(
        {'voice_pcm': {'enabled': True, 'submit_tasks': True}, 'limits': {'max_audio_bytes': 65536}},
        InputsStub(),
    )
    binding = {"customer_id": "test-customer", "binding_id": "test-binding", "wire_robot_id": "test-robot"}
    session = service.register(binding, send)
    # Unwoken WAV segment must NOT bypass wake and submit a task.
    await service.deliver(session, b"RIFFwav", woke=False)
    assert submitted == []
    # Complete PCM sentence is explicitly allowed to submit a task.
    await service.deliver_pcm(session, AudioSegment("seg-pcm", b"RIFFpcm", 1000, "silence"))
    assert len(submitted) == 1 and submitted[0][0] == "seg-pcm"
    await service.close()
