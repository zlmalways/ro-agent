"""Unit tests for the voice wake service and wake evaluation pipeline."""

from types import SimpleNamespace
import pytest

from robot_agent.application.voice_wake_evaluation import VoiceWakeEvaluation
from robot_agent.application.voice_wake_service import VoiceWakeConfig, VoiceWakeService
from robot_agent.domain.models import ConflictError, PlanError, TrustedContext


def test_voice_wake_config_validation():
    with pytest.raises(ValueError):
        VoiceWakeConfig(wake_word="   ")
    with pytest.raises(ValueError):
        VoiceWakeConfig(followup_seconds=0)
    with pytest.raises(ValueError):
        VoiceWakeConfig(followup_seconds=True)
    with pytest.raises(ValueError):
        VoiceWakeConfig(aliases=("",))


def test_wake_word_command_and_followup_window(monkeypatch):
    from robot_agent.application import voice_wake_service

    clock = [100.0]
    monkeypatch.setattr(voice_wake_service.time, "monotonic", lambda: clock[0])
    wake = VoiceWakeService(VoiceWakeConfig(wake_word="小千小千", aliases=("小千",), followup_seconds=10.0))
    key = ("c1", "b1")

    # Before wake, normal speech is ignored.
    d0 = wake.evaluate(key, "去前台")
    assert d0.action == "ignore" and d0.awake is False

    # Wake word alone opens the followup window.
    clock[0] = 101.0
    d1 = wake.evaluate(key, "小千小千")
    assert d1.action == "wake_only" and d1.awake is True and d1.matched_alias == "小千小千"

    # Followup within window becomes a command even without repeating wake word.
    clock[0] = 105.0
    d2 = wake.evaluate(key, "去前台拿水")
    assert d2.action == "command" and d2.command == "去前台拿水" and d2.awake is True

    # After window expires, normal speech is ignored again.
    clock[0] = 120.0
    d3 = wake.evaluate(key, "去会议室")
    assert d3.action == "ignore" and d3.reason == "awake_expired" and d3.awake is False

    # Wake word + command in a single utterance executes immediately.
    clock[0] = 125.0
    d4 = wake.evaluate(key, "小千，去冰箱")
    assert d4.action == "command" and d4.command == "去冰箱" and d4.matched_alias == "小千"

    # forget() clears wake state for that robot.
    wake.forget(key)
    clock[0] = 126.0
    d5 = wake.evaluate(key, "再拿一瓶")
    assert d5.action == "ignore" and d5.reason == "not_awake"


def test_observe_speech_renews_window_only_when_already_awake(monkeypatch):
    from robot_agent.application import voice_wake_service

    clock = [10.0]
    monkeypatch.setattr(voice_wake_service.time, "monotonic", lambda: clock[0])
    wake = VoiceWakeService(VoiceWakeConfig(followup_seconds=5.0))
    key = ("c1", "b1")

    adm_cold = wake.observe_speech(key, "seg-1", observed_at=10.0, started_at=10.0)
    assert adm_cold.accepted is False and adm_cold.reason == "not_awake"

    clock[0] = 20.0
    wake.evaluate(key, "小千小千")
    adm_warm = wake.observe_speech(key, "seg-2", observed_at=24.0, started_at=23.5)
    assert adm_warm.accepted is True and adm_warm.reason == "awake_followup"
    # Window renewed from observed_at=24.0 -> expires at 29.0
    clock[0] = 28.0
    d = wake.evaluate(key, "去前台", admission=adm_warm)
    assert d.action == "command" and d.command == "去前台"


@pytest.mark.asyncio
async def test_voice_wake_evaluation_success_and_guards():
    wake = VoiceWakeService(VoiceWakeConfig(followup_seconds=10.0))

    class FakeInputs:
        def __init__(self, text="小千小千，去前台", result_task_id=None):
            self.text = text
            self.result_task_id = result_task_id

        async def transcribe_audio(self, context, audio, content_type, request_key):
            return SimpleNamespace(
                input_id="in-1", text=self.text, provider_ref="asr:1",
                result_task_id=self.result_task_id, reused=False, asr_ms=12.5,
            )

    ctx = TrustedContext("c1", "robot", "b1")
    ev = VoiceWakeEvaluation(FakeInputs(), wake)
    res = await ev.evaluate_audio(ctx, b"wav", "seg-1")
    assert res["type"] == "pcm_wake"
    assert res["action"] == "command" and res["command"] == "去前台"

    # Session replaced guard before/after ASR.
    with pytest.raises(PlanError, match="VOICE_SESSION_REPLACED"):
        await ev.evaluate_audio(ctx, b"wav", "seg-2", is_current=lambda: False)

    # Already-assigned input raises ConflictError.
    ev_conflict = VoiceWakeEvaluation(FakeInputs(result_task_id="task-1"), wake)
    with pytest.raises(ConflictError):
        await ev_conflict.evaluate_audio(ctx, b"wav", "seg-3")

    # Empty transcript raises PlanError("ASR_EMPTY").
    ev_empty = VoiceWakeEvaluation(FakeInputs(text=""), wake)
    with pytest.raises(PlanError, match="ASR_EMPTY"):
        await ev_empty.evaluate_audio(ctx, b"wav", "seg-4")
