import asyncio
import json
from dataclasses import dataclass
from hashlib import sha256
from uuid import uuid4

from robot_agent.domain.models import ConflictError, DependencyUnavailable, NotFoundError, PlanError, TaskInput
from robot_agent.timing import TimePoint, record_timing


@dataclass(frozen=True)
class TranscribedAudio:
    input_id: str
    text: str
    provider_ref: str
    result_task_id: str | None = None
    asr_ms: float = 0.0
    reused: bool = False


class InputService:
    def __init__(self, service, asr, *, max_audio_bytes):
        self.service = service
        self.asr = asr
        self.max_audio_bytes = max_audio_bytes

    async def transcribe_audio(self, context, audio, content_type, request_key, *,
                               requested_robot_binding_id=None, conversation_id=None):
        """Persist and transcribe an input without creating or completing a task."""
        if not audio or len(audio) > self.max_audio_bytes:
            raise PlanError("AUDIO_INVALID")
        if not request_key:
            raise PlanError("IDEMPOTENCY_KEY_REQUIRED")
        header = content_type.encode()
        if requested_robot_binding_id is not None or conversation_id is not None:
            parts = [content_type, requested_robot_binding_id]
            if conversation_id is not None:
                parts.append(conversation_id)
            header = json.dumps(parts).encode()
        digest = sha256(header + b"\0" + audio).hexdigest()
        async with self.service.store.unit_of_work(context) as tx:
            existing = await tx.get_input(context, request_key)
            if existing:
                if existing["request_digest"] != digest:
                    raise ConflictError("audio request key content conflict")
                if existing["state"] == "PROCESSING":
                    raise DependencyUnavailable("INPUT_PROCESSING")
                if existing["state"] == "FAILED":
                    raise DependencyUnavailable("INPUT_FAILED")
                record_timing("asr_reused", customer_id=context.customer_id, actor_id=context.actor_id,
                              request_key=request_key, input_id=existing["input_id"],
                              turn_id=existing["result_task_id"])
                return TranscribedAudio(
                    existing["input_id"], existing["normalized_text"] or "",
                    existing["provider_ref"] or "", existing["result_task_id"], reused=True,
                )
            if self.asr is None:
                raise DependencyUnavailable("ASR_UNAVAILABLE")
            input_id = str(uuid4())
            await tx.insert_input(context, request_key, input_id, digest)
        started = TimePoint.capture()
        timing_ids = {"customer_id": context.customer_id, "actor_id": context.actor_id,
                      "request_key": request_key, "input_id": input_id}
        record_timing("asr_started", at=started, **timing_ids)
        try:
            transcript = await self.asr.transcribe(audio)
        except (Exception, asyncio.CancelledError) as exc:
            finished = TimePoint.capture()
            record_timing("asr_finished", at=finished, **timing_ids,
                          started_at=started.utc, finished_at=finished.utc,
                          elapsed_ms=finished.elapsed_ms(started),
                          status="cancelled" if isinstance(exc, asyncio.CancelledError) else "failed",
                          error_type=type(exc).__name__)
            async def _mark_failed():
                async with self.service.store.unit_of_work(context) as tx:
                    await tx.fail_input(context, request_key)

            try:
                if isinstance(exc, asyncio.CancelledError):
                    await asyncio.shield(_mark_failed())
                else:
                    await _mark_failed()
            except Exception:
                pass
            raise
        finished = TimePoint.capture()
        asr_ms = finished.elapsed_ms(started)
        record_timing("asr_finished", at=finished, **timing_ids,
                      started_at=started.utc, finished_at=finished.utc, elapsed_ms=asr_ms, status="succeeded")
        text = getattr(transcript, "text", "").strip()
        provider_ref = getattr(transcript, "provider_ref", "")
        async with self.service.store.unit_of_work(context) as tx:
            await tx.finish_input(context, request_key, text, provider_ref)
        return TranscribedAudio(input_id, text, provider_ref, asr_ms=asr_ms)

    async def audio(self, context, audio, content_type, request_key, *, wait_for_plan=False, conversation_id=None,
                    requested_robot_binding_id=None):
        if conversation_id is not None:
            async with self.service.store.unit_of_work(context) as tx:
                await self.service.require_conversation_control(tx, context, conversation_id)
        transcript = await self.transcribe_audio(context, audio, content_type, request_key,
                                                 requested_robot_binding_id=requested_robot_binding_id,
                                                 conversation_id=conversation_id)
        if transcript.result_task_id is not None:
            async with self.service.store.unit_of_work(context) as tx:
                task = await tx.load_task(transcript.result_task_id, actor_scope=False)
                if not await self.service.policy.can_control(context, task):
                    raise NotFoundError("object not found")
                if conversation_id is not None and (task.conversation_id or task.task_id) != conversation_id:
                    raise ConflictError("audio request key content conflict")
                return await self.service.view_in_transaction(tx, task)
        if not transcript.text:
            raise PlanError("ASR_EMPTY")
        value = TaskInput(transcript.input_id, "audio", transcript.text, transcript.input_id, requested_robot_binding_id)
        if conversation_id is None:
            view = await self.service.submit(context, value, transcript.input_id, wait_for_plan=wait_for_plan)
        else:
            view = await self.service.message(context, conversation_id, value, transcript.input_id)
        async with self.service.store.unit_of_work(context) as tx:
            await tx.finish_input(context, request_key, transcript.text, transcript.provider_ref, view.turn_id or view.task_id)
        self._record_task_link(context, request_key, transcript.input_id, view)
        return view

    async def submit_transcribed_audio(self, context, request_key, *, input_id, text, is_current=None):
        """Submit a trusted wake-approved command while retaining the ASR evidence."""
        if not isinstance(text, str) or not text.strip():
            raise PlanError("TEXT_REQUIRED")
        async with self.service.store.unit_of_work(context) as tx:
            stored = await tx.get_input(context, request_key)
            if stored is None or stored["input_id"] != input_id:
                raise PlanError("AUDIO_INPUT_MISMATCH")
            if stored["state"] not in {"TRANSCRIBED", "COMPLETE"}:
                raise PlanError("AUDIO_NOT_TRANSCRIBED")
            if stored["result_task_id"] is not None:
                return await self.service.view_in_transaction(tx, await tx.load_task(stored["result_task_id"]))
        if is_current is not None and not is_current():
            raise PlanError("VOICE_SESSION_REPLACED")
        view = await self.service.submit(
            context, TaskInput(input_id, "audio", text, input_id), input_id,
        )
        async with self.service.store.unit_of_work(context) as tx:
            await tx.finish_input(
                context, request_key, stored["normalized_text"], stored["provider_ref"], view.task_id,
            )
        self._record_task_link(context, request_key, input_id, view)
        return view

    async def submit_text(self, context, request_key, text, *, conversation_id=None):
        """Submit trusted text after an upstream component has already transcribed it."""
        if not isinstance(text, str) or not text.strip():
            raise PlanError("TEXT_REQUIRED")
        if not request_key:
            raise PlanError("REQUEST_KEY_REQUIRED")
        if conversation_id is not None:
            async with self.service.store.unit_of_work(context) as tx:
                await self.service.require_conversation_control(tx, context, conversation_id)
        value = TaskInput(request_key, "voice", text.strip(), "")
        view = await self.submit_value(context, value, request_key, conversation_id=conversation_id)
        if conversation_id is not None:
            # The conversation may have advanced since this request was accepted.
            async with self.service.store.unit_of_work(context) as tx:
                request = await tx.get_request(context.customer_id, context.actor_id, request_key, "message")
            return await self.service.get_turn(context, conversation_id, request[1])
        return view

    async def submit_value(self, context, value, request_key, *, conversation_id=None, wait_for_plan=False):
        """Common admission path for recognized audio and incoming text."""
        if conversation_id is None:
            return await self.service.submit(context, value, request_key, wait_for_plan=wait_for_plan)
        return await self.service.message(context, conversation_id, value, request_key)

    @staticmethod
    def _record_task_link(context, request_key, input_id, view):
        # This point is after input/task linkage is committed, not task creation.
        record_timing("input_task_linked", customer_id=context.customer_id, actor_id=context.actor_id,
                      request_key=request_key, input_id=input_id, conversation_id=view.task_id,
                      turn_id=view.turn_id or view.task_id)

    def text(self, *, request_id, text, requested_robot_binding_id=None):
        if not isinstance(text, str) or not text.strip():
            raise PlanError("TEXT_REQUIRED")
        return TaskInput(request_id, "web", text, "", requested_robot_binding_id)
