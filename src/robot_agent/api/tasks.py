import asyncio
import json
from dataclasses import asdict

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.encoders import jsonable_encoder
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict

from robot_agent.domain.models import ConflictError, DependencyUnavailable, NotFoundError, PlanError


router = APIRouter()


@router.post("/api/robot-agent/conversations", status_code=201)
async def create_conversation(request: Request):
    from .resources import web_context
    context = await web_context(request)
    try:
        return asdict(await request.app.state.service.create_conversation(
            context, request.headers.get("idempotency-key", "")))
    except PlanError as exc:
        raise HTTPException(422, str(exc)) from None
    except DependencyUnavailable as exc:
        raise HTTPException(503, str(exc)) from None


@router.post("/api/robot-agent/tasks", status_code=202)
async def submit(request: Request):
    auth = request.headers.get("authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(401, "UNAUTHENTICATED")
    try:
        context = await request.app.state.identity.resolve_web(auth[7:])
    except PermissionError:
        raise HTTPException(401, "UNAUTHENTICATED") from None
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(422, "INVALID_TASK_INPUT") from None
    if (not isinstance(body, dict) or set(body) - {"text", "requested_robot_binding_id"}
            or not isinstance(body.get("text"), str)):
        raise HTTPException(422, "INVALID_TASK_INPUT")
    key = request.headers.get("idempotency-key", "")
    try:
        value = request.app.state.inputs.text(request_id=key, text=body["text"],
                                              requested_robot_binding_id=body.get("requested_robot_binding_id"))
        view = await request.app.state.service.submit(context, value, key)
    except ConflictError as exc:
        raise HTTPException(409, str(exc)) from None
    except PlanError as exc:
        raise HTTPException(422, str(exc)) from None
    except DependencyUnavailable as exc:
        raise HTTPException(503, str(exc)) from None
    return asdict(view)


@router.post("/api/robot-agent/tasks/audio", status_code=202)
async def submit_audio(request: Request, audio: UploadFile = File(...), requested_robot_binding_id: str | None = Form(None)):
    auth = request.headers.get("authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(401, "UNAUTHENTICATED")
    try:
        context = await request.app.state.identity.resolve_web(auth[7:])
    except PermissionError:
        raise HTTPException(401, "UNAUTHENTICATED") from None
    key = request.headers.get("idempotency-key", "")
    try:
        view = await request.app.state.inputs.audio(context, await audio.read(request.app.state.inputs.max_audio_bytes + 1),
                                                    audio.content_type or "", key, requested_robot_binding_id=requested_robot_binding_id)
    except DependencyUnavailable as exc:
        raise HTTPException(503, str(exc)) from None
    except PlanError as exc:
        raise HTTPException(422, str(exc)) from None
    except ConflictError as exc:
        raise HTTPException(409, str(exc)) from None
    return asdict(view)


@router.get("/api/robot-agent/tasks")
async def task_history(request: Request, limit: int = Query(30, ge=1, le=100),
                       before: int | None = Query(None, ge=1)):
    from .resources import web_context
    context = await web_context(request)
    return await request.app.state.service.history(context, limit=limit, before=before)


@router.get("/api/robot-agent/tasks/stream")
async def stream_task_history(request: Request):
    from .resources import web_context
    context = await web_context(request)
    service = request.app.state.service

    async def frames():
        # Subscribe before allowing the browser to read its first or recovery page.
        feed = service.store.task_updates
        with feed.subscribe(context.customer_id) as subscription:
            yield '{"type":"ready"}\n'
            while not feed.closed:
                try:
                    await asyncio.wait_for(subscription.ready.wait(), 15)
                except asyncio.TimeoutError:
                    pass
                if feed.closed:
                    return
                try:
                    if await web_context(request) != context:
                        return
                except HTTPException:
                    return
                changed = subscription.take_changes()
                if changed:
                    # History applies the same owner/robot visibility filter as a normal page.
                    data = await service.history(context, limit=len(changed), before=None,
                                                 changed_turns=list(changed))
                    if data["tasks"]:
                        yield json.dumps(jsonable_encoder({"type": "updates", "tasks": data["tasks"],
                                                           "state_counts": data["state_counts"]}),
                                         ensure_ascii=False, separators=(",", ":")) + "\n"
                        continue
                yield "\n"

    return StreamingResponse(frames(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


@router.get("/api/robot-agent/home-tasks")
async def home_tasks(request: Request):
    from .resources import web_context
    context = await web_context(request)
    return await request.app.state.service.home_tasks(context)


@router.get("/api/robot-agent/task-requests/{request_key}")
async def request_result(request_key: str, request: Request):
    from .resources import web_context
    context = await web_context(request)
    try:
        view = await request.app.state.service.request_result(context, request_key)
    except NotFoundError:
        raise HTTPException(404, "NOT_FOUND") from None
    return {"found": True, "task": asdict(view)} if view else {"found": False, "request_key": request_key}


@router.get("/api/robot-agent/tasks/{task_id}")
async def get_task(task_id: str, request: Request):
    auth = request.headers.get("authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(401, "UNAUTHENTICATED")
    try:
        context = await request.app.state.identity.resolve_web(auth[7:])
        return asdict(await request.app.state.service.get(context, task_id))
    except PermissionError:
        raise HTTPException(401, "UNAUTHENTICATED") from None
    except (NotFoundError,):
        raise HTTPException(404, "NOT_FOUND") from None


class CancelInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int
    expected_turn_id: str | None = None
    unstarted_plan_id: str | None = None


class MessageInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str
    requested_robot_binding_id: str | None = None


class ExecutionControlInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int
    expected_turn_id: str
    plan_id: str
    expected_command_id: str


async def _execution_control(task_id, body, request, operation):
    from .resources import web_context
    context = await web_context(request)
    service = request.app.state.service
    call = service.pause_execution if operation == "pause" else service.resume_execution
    try:
        return asdict(await call(context, task_id, body.expected_version,
                                 request.headers.get("idempotency-key", ""),
                                 expected_turn_id=body.expected_turn_id, plan_id=body.plan_id,
                                 expected_command_id=body.expected_command_id))
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from None
    except NotFoundError:
        raise HTTPException(404, "NOT_FOUND") from None
    except (ConflictError, PlanError) as exc:
        raise HTTPException(409, str(exc)) from None


@router.post("/api/robot-agent/tasks/{task_id}/stop-current")
async def stop_current_action(task_id: str, body: ExecutionControlInput, request: Request):
    return await _execution_control(task_id, body, request, "pause")


@router.post("/api/robot-agent/tasks/{task_id}/resume-execution")
async def resume_execution(task_id: str, body: ExecutionControlInput, request: Request):
    return await _execution_control(task_id, body, request, "resume")


@router.post("/api/robot-agent/tasks/{task_id}/messages", status_code=202)
async def task_message(task_id: str, body: MessageInput, request: Request):
    from .resources import web_context
    context = await web_context(request)
    try:
        value = request.app.state.inputs.text(
            request_id=request.headers.get("idempotency-key", ""), text=body.text,
            requested_robot_binding_id=body.requested_robot_binding_id)
        view = await request.app.state.service.message(
            context, task_id, value, request.headers.get("idempotency-key", ""))
    except PermissionError:
        raise HTTPException(401, "UNAUTHENTICATED") from None
    except NotFoundError:
        raise HTTPException(404, "NOT_FOUND") from None
    except ConflictError as exc:
        raise HTTPException(409, str(exc)) from None
    except PlanError as exc:
        raise HTTPException(422, str(exc)) from None
    except DependencyUnavailable as exc:
        raise HTTPException(503, str(exc)) from None
    return asdict(view)


@router.post("/api/robot-agent/tasks/{task_id}/messages/audio", status_code=202)
async def conversation_audio(task_id: str, request: Request, audio: UploadFile = File(...),
                             requested_robot_binding_id: str | None = Form(None)):
    from .resources import web_context
    context = await web_context(request)
    try:
        view = await request.app.state.inputs.audio(
            context, await audio.read(request.app.state.inputs.max_audio_bytes + 1),
            audio.content_type or "", request.headers.get("idempotency-key", ""),
            conversation_id=task_id, requested_robot_binding_id=requested_robot_binding_id)
        return asdict(view)
    except NotFoundError:
        raise HTTPException(404, "NOT_FOUND") from None
    except ConflictError as exc:
        raise HTTPException(409, str(exc)) from None
    except PlanError as exc:
        raise HTTPException(422, str(exc)) from None
    except DependencyUnavailable as exc:
        raise HTTPException(503, str(exc)) from None


@router.post("/api/robot-agent/tasks/{task_id}/cancel")
async def cancel_task(task_id: str, body: CancelInput, request: Request):
    auth = request.headers.get("authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(401, "UNAUTHENTICATED")
    try:
        context = await request.app.state.identity.resolve_web(auth[7:])
    except PermissionError:
        raise HTTPException(401, "UNAUTHENTICATED") from None
    try:
        return asdict(await request.app.state.service.cancel(context, task_id, body.expected_version,
                                                              request.headers.get("idempotency-key", ""),
                                                              expected_turn_id=body.expected_turn_id,
                                                              unstarted_plan_id=body.unstarted_plan_id))
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from None
    except (ConflictError, PlanError) as exc:
        raise HTTPException(409, str(exc)) from None
    except NotFoundError:
        raise HTTPException(404, "NOT_FOUND") from None


class AnswerInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    answer: str
    expected_version: int


class DecisionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_turn_id: str
    plan_id: str
    decision: str
    expected_version: int


@router.post("/api/robot-agent/tasks/{task_id}/clarifications/{clarification_id}/answer", status_code=202)
async def answer_task(task_id: str, clarification_id: str, body: AnswerInput, request: Request):
    from .resources import web_context
    context = await web_context(request)
    try:
        return asdict(await request.app.state.service.answer(context, task_id, clarification_id, body.answer,
                                                             body.expected_version, request.headers.get("idempotency-key", "")))
    except ConflictError as exc:
        raise HTTPException(409, str(exc)) from None
    except NotFoundError:
        raise HTTPException(404, "NOT_FOUND") from None
    except PlanError as exc:
        raise HTTPException(422, str(exc)) from None


@router.post("/api/robot-agent/tasks/{task_id}/decisions", status_code=202)
async def decide_task(task_id: str, body: DecisionInput, request: Request):
    from .resources import web_context
    context = await web_context(request)
    service = request.app.state.service
    try:
        return asdict(await service.decide(context, task_id, body.expected_version, body.decision,
                                            request.headers.get("idempotency-key", ""),
                                            expected_turn_id=body.expected_turn_id, plan_id=body.plan_id))
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from None
    except ConflictError as exc:
        raise HTTPException(409, str(exc)) from None
    except PlanError as exc:
        raise HTTPException(422, str(exc)) from None
    except NotFoundError:
        raise HTTPException(404, "NOT_FOUND") from None


@router.get("/api/robot-agent/tasks/{task_id}/events")
async def task_events(task_id: str, request: Request, after: int = 0):
    from .resources import web_context
    context = await web_context(request)
    try:
        return await request.app.state.service.events(context, task_id, after)
    except NotFoundError:
        raise HTTPException(404, "NOT_FOUND") from None
    except PlanError as exc:
        raise HTTPException(422, str(exc)) from None
