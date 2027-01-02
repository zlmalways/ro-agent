"""Resource presentation only; version writes belong to Resources."""

from dataclasses import asdict

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from robot_agent.domain.models import ConflictError, DependencyUnavailable, NotFoundError, PlanError, PreflightBlocked


router = APIRouter()


class ResourceInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    entries: dict[str, str]
    source_refs: list[str]
    base_version: int


class WorkflowStepInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: str
    args: dict[str, str]


class WorkflowInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=60)
    steps: list[WorkflowStepInput] = Field(min_length=1)


class WorkflowSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(strict=True, ge=1)


class WorkflowEdit(WorkflowInput):
    expected_version: int = Field(strict=True, ge=1)


class RobotApprovalInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool
    expected_version: int = Field(strict=True, ge=1)


class SkillCreateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    skill_id: str = Field(min_length=1, max_length=120)
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=500)
    keep_grippers_on_ready: StrictBool = False


class SkillUpdateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=500)
    keep_grippers_on_ready: StrictBool = False
    expected_version: int = Field(strict=True, ge=1)


async def web_context(request):
    authorization = request.headers.get("authorization", "")
    if not authorization.startswith("Bearer "):
        raise HTTPException(401, "UNAUTHENTICATED")
    try:
        return await request.app.state.identity.resolve_web(authorization[7:])
    except PermissionError:
        raise HTTPException(401, "UNAUTHENTICATED") from None
    except DependencyUnavailable as exc:
        raise HTTPException(503, str(exc)) from None


def resource_kind(kind):
    if kind != "environment":
        raise HTTPException(404, "RESOURCE_KIND_NOT_FOUND")
    return kind


@router.post("/api/robot-agent/resources/{kind}/versions", status_code=201)
async def put_resource(kind: str, body: ResourceInput, request: Request, binding_id: str | None = None):
    context = await web_context(request)
    try:
        resources = request.app.state.resources
        if resources is None:
            raise HTTPException(503, "RESOURCES_UNAVAILABLE")
        binding_id = binding_id if binding_id is not None else await resources.binding_for(context)
        return await resources.put(context, binding_id, resource_kind(kind), body.entries, tuple(body.source_refs),
                                   base_version=body.base_version)
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from None
    except PlanError as exc:
        raise HTTPException(422, str(exc)) from None
    except ConflictError as exc:
        raise HTTPException(409, str(exc)) from None


@router.get("/api/robot-agent/resources/snapshot")
async def get_snapshot(request: Request, binding_id: str | None = None):
    context = await web_context(request)
    try:
        if request.app.state.resources is None:
            raise DependencyUnavailable("RESOURCES_UNAVAILABLE")
        return asdict(await request.app.state.resources.snapshot(context, binding_id))
    except DependencyUnavailable as exc:
        raise HTTPException(503, str(exc)) from None


@router.get("/api/robot-agent/resources/{kind}")
async def get_resource(kind: str, request: Request, binding_id: str | None = None):
    context = await web_context(request)
    try:
        if request.app.state.resources is None:
            raise HTTPException(503, "RESOURCES_UNAVAILABLE")
        return await request.app.state.resources.read(context, resource_kind(kind), binding_id)
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from None
    except DependencyUnavailable as exc:
        raise HTTPException(503, str(exc)) from None


@router.get("/api/robot-agent/robots")
async def list_robots(request: Request):
    context = await web_context(request)
    if request.app.state.resources is None:
        raise DependencyUnavailable("RESOURCES_UNAVAILABLE")
    return [asdict(row) for row in await request.app.state.resources.list_robots(context)]


@router.get("/api/robot-agent/robots/{binding_id}/workflow-availability")
async def workflow_availability(binding_id: str, request: Request):
    context = await web_context(request)
    if request.app.state.service is None:
        raise HTTPException(503, "RESOURCES_UNAVAILABLE")
    try:
        return await request.app.state.service.workflow_availability(context, binding_id)
    except NotFoundError:
        raise HTTPException(404, "NOT_FOUND") from None


@router.post("/api/robot-agent/robots/{binding_id}/workflows/{workflow_id}/reserve")
async def reserve_workflow(binding_id: str, workflow_id: str, body: WorkflowSelection, request: Request):
    context = await web_context(request)
    if request.app.state.service is None:
        raise HTTPException(503, "RESOURCES_UNAVAILABLE")
    try:
        return await request.app.state.service.reserve_workflow(
            context, binding_id, workflow_id, body.expected_version, request.headers.get("idempotency-key", ""))
    except NotFoundError:
        raise HTTPException(404, "NOT_FOUND") from None
    except ConflictError as exc:
        raise HTTPException(409, str(exc)) from None
    except PlanError as exc:
        raise HTTPException(422, str(exc)) from None


@router.post("/api/robot-agent/robots/{binding_id}/workflow-tasks/{task_id}/start", status_code=202)
async def start_workflow(binding_id: str, task_id: str, body: WorkflowSelection, request: Request):
    context = await web_context(request)
    if request.app.state.service is None:
        raise HTTPException(503, "RESOURCES_UNAVAILABLE")
    try:
        return await request.app.state.service.start_workflow(
            context, binding_id, task_id, body.expected_version, request.headers.get("idempotency-key", ""))
    except NotFoundError:
        raise HTTPException(404, "NOT_FOUND") from None
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from None
    except ConflictError as exc:
        raise HTTPException(409, str(exc)) from None
    except PlanError as exc:
        raise HTTPException(422, str(exc)) from None
    except PreflightBlocked as exc:
        raise HTTPException(503, str(exc)) from None


@router.get("/api/robot-agent/robots/{binding_id}/workflows")
async def robot_workflows(binding_id: str, request: Request):
    context = await web_context(request)
    try:
        return await workflow_resources(request).robot_workflows(context, binding_id)
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from None


def workflow_resources(request):
    if request.app.state.resources is None:
        raise HTTPException(503, "RESOURCES_UNAVAILABLE")
    return request.app.state.resources


async def save_workflow(request, binding_id, body, workflow_id=None, expected_version=None):
    context = await web_context(request)
    try:
        return await workflow_resources(request).save_workflow(
            context, binding_id, workflow_id, body.name, [step.model_dump() for step in body.steps], expected_version)
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from None
    except ConflictError as exc:
        raise HTTPException(409, str(exc)) from None
    except PlanError as exc:
        raise HTTPException(422, str(exc)) from None


@router.post("/api/robot-agent/robots/{binding_id}/workflows", status_code=201)
async def create_workflow(binding_id: str, body: WorkflowInput, request: Request):
    return await save_workflow(request, binding_id, body)


@router.put("/api/robot-agent/robots/{binding_id}/workflows/{workflow_id}")
async def edit_workflow(binding_id: str, workflow_id: str, body: WorkflowEdit, request: Request):
    return await save_workflow(request, binding_id, body, workflow_id, body.expected_version)


@router.get("/api/robot-agent/robots/{binding_id}")
async def robot_detail(binding_id: str, request: Request):
    context = await web_context(request)
    try:
        if request.app.state.resources is None:
            raise DependencyUnavailable("RESOURCES_UNAVAILABLE")
        return asdict(await request.app.state.resources.robot_detail(context, binding_id))
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from None


@router.put("/api/robot-agent/robots/{binding_id}/approval-bypass")
async def set_robot_approval(binding_id: str, body: RobotApprovalInput, request: Request):
    context = await web_context(request)
    try:
        if request.app.state.resources is None:
            raise DependencyUnavailable("RESOURCES_UNAVAILABLE")
        return asdict(await request.app.state.resources.set_approval_bypass(
            context, binding_id, body.enabled, body.expected_version))
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from None
    except ConflictError as exc:
        raise HTTPException(409, str(exc)) from None
    except PlanError as exc:
        raise HTTPException(422, str(exc)) from None


@router.get("/api/robot-agent/skills")
async def list_skills(request: Request):
    context = await web_context(request)
    if request.app.state.resources is None:
        raise HTTPException(503, "RESOURCES_UNAVAILABLE")
    return [asdict(row) for row in await request.app.state.resources.list_skills(context)]


@router.post("/api/robot-agent/skills", status_code=201)
async def create_skill(body: SkillCreateInput, request: Request):
    context = await web_context(request)
    try:
        if request.app.state.resources is None:
            raise HTTPException(503, "RESOURCES_UNAVAILABLE")
        return asdict(await request.app.state.resources.create_skill(
            context, body.skill_id, body.name,
            description=body.description, keep_grippers_on_ready=body.keep_grippers_on_ready))
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from None
    except ConflictError as exc:
        raise HTTPException(409, str(exc)) from None
    except PlanError as exc:
        raise HTTPException(422, str(exc)) from None


@router.put("/api/robot-agent/skills/{skill_id}")
async def update_skill(skill_id: str, body: SkillUpdateInput, request: Request):
    context = await web_context(request)
    try:
        if request.app.state.resources is None:
            raise HTTPException(503, "RESOURCES_UNAVAILABLE")
        return asdict(await request.app.state.resources.update_skill(
            context, skill_id, name=body.name, description=body.description,
            keep_grippers_on_ready=body.keep_grippers_on_ready, expected_version=body.expected_version))
    except NotFoundError as exc:
        raise HTTPException(404, str(exc)) from None
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from None
    except ConflictError as exc:
        raise HTTPException(409, str(exc)) from None
    except PlanError as exc:
        raise HTTPException(422, str(exc)) from None


@router.delete("/api/robot-agent/skills/{skill_id}")
async def delete_skill(skill_id: str, request: Request, expected_version: int | None = None):
    context = await web_context(request)
    try:
        if request.app.state.resources is None:
            raise HTTPException(503, "RESOURCES_UNAVAILABLE")
        return await request.app.state.resources.delete_skill(
            context, skill_id, expected_version=expected_version)
    except NotFoundError as exc:
        raise HTTPException(404, str(exc)) from None
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from None
    except ConflictError as exc:
        raise HTTPException(409, str(exc)) from None
    except PlanError as exc:
        raise HTTPException(422, str(exc)) from None
