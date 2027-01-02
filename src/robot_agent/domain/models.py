"""Domain data contracts independent of HTTP, SDKs, and persistence."""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping


class ModuleFailure:
    """Carry a module's reason without exposing arbitrary exception text to users."""

    def __init__(self, reason, *, source="", phase=""):
        super().__init__(reason)
        self.reason = reason
        self.source = source
        self.phase = phase


class PlanError(ModuleFailure, ValueError):
    pass


class ModelOutputError(PlanError):
    """A repairable defect in model-authored content, never a dependency failure."""

    def __init__(self, reason, *, feedback, raw_output="", llm_call_id=None):
        super().__init__(reason, source="planning", phase="planning")
        self.feedback = feedback
        self.raw_output = raw_output
        self.llm_call_id = llm_call_id


class ConflictError(ValueError):
    pass


class NotFoundError(LookupError):
    pass


class DependencyUnavailable(ModuleFailure, RuntimeError):
    pass


class PreflightBlocked(ModuleFailure, ValueError):
    pass


class ReadinessBlocked(PreflightBlocked):
    def __init__(self, *, error_id, phase, details):
        super().__init__("READINESS_UNKNOWN", source="resources", phase=phase)
        self.error_id = error_id
        self.details = details


@dataclass(frozen=True)
class TrustedContext:
    customer_id: str
    actor_kind: str
    actor_id: str
    roles: frozenset[str] = frozenset()
    authentication_ref: str = ""


@dataclass(frozen=True)
class TaskInput:
    request_id: str
    channel: str
    text: str
    source_ref: str
    requested_robot_binding_id: str | None = None


@dataclass(frozen=True)
class CandidateStep:
    step_id: str
    action: str
    args: Mapping[str, Any]
    depends_on: tuple[str, ...]


@dataclass(frozen=True)
class PlanningRepair:
    previous_output: str
    feedback: str


@dataclass(frozen=True)
class CandidatePlan:
    outcome: str
    steps: tuple[CandidateStep, ...] = ()
    question: str = ""
    required_slots: tuple[str, ...] = ()
    reason: str = ""
    text: str = ""
    # Adapter facts; from_dict never accepts these from the model.
    model_output: str = field(default="", compare=False, repr=False)
    llm_call_id: str | None = field(default=None, compare=False)

    @classmethod
    def from_dict(cls, value: dict) -> "CandidatePlan":
        allowed = {"outcome", "steps", "question", "required_slots", "reason", "text"}
        if not isinstance(value, dict) or set(value) - allowed:
            raise PlanError("invalid candidate fields")
        outcome = value.get("outcome")
        if not isinstance(outcome, str) or outcome not in {"plan", "unsupported", "reply"}:
            raise PlanError("invalid candidate outcome")
        raw_steps = value.get("steps", [])
        if not isinstance(raw_steps, list):
            raise PlanError("invalid steps")
        if outcome != "plan" and raw_steps:
            raise PlanError("non-plan outcomes cannot contain steps")
        if outcome == "plan" and not raw_steps:
            raise PlanError("plan requires steps")
        steps = []
        for item in raw_steps:
            if not isinstance(item, dict) or set(item) != {"step_id", "action", "args", "depends_on"}:
                raise PlanError("invalid step fields")
            if not isinstance(item["step_id"], str) or not item["step_id"]:
                raise PlanError("invalid step id")
            if not isinstance(item["action"], str) or not isinstance(item["args"], dict):
                raise PlanError("invalid action/args")
            if not isinstance(item["depends_on"], list) or any(not isinstance(dep, str) for dep in item["depends_on"]):
                raise PlanError("invalid dependencies")
            steps.append(CandidateStep(item["step_id"], item["action"], dict(item["args"]), tuple(item["depends_on"])))
        question = value.get("question", "")
        if not isinstance(question, str):
            raise PlanError("invalid question")
        reason = value.get("reason", "")
        if not isinstance(reason, str):
            raise PlanError("invalid reason")
        slots = value.get("required_slots", [])
        if not isinstance(slots, list) or any(not isinstance(slot, str) for slot in slots):
            raise PlanError("invalid required slots")
        text = value.get("text", "")
        if not isinstance(text, str):
            raise PlanError("invalid reply text")
        if outcome == "reply":
            if not text.strip():
                raise PlanError("reply requires text")
            if question or slots or value.get("reason", ""):
                raise PlanError("reply cannot contain clarification or unsupported fields")
        elif text:
            raise PlanError("text is only allowed for reply")
        return cls(outcome, tuple(steps), question, tuple(slots), reason, text)


@dataclass(frozen=True)
class ContextSnapshot:
    customer_id: str
    robot_binding_id: str
    generation: int
    skills: frozenset[str]
    waypoints: Mapping[str, str]
    brain_skills: Mapping[str, str]
    readiness: Mapping[str, Any]
    snapshot_id: str
    allowed_actions: frozenset[str]
    readiness_evidence: Mapping[str, Any] = field(default_factory=dict)
    capability_labels: Mapping[str, str] = field(default_factory=dict)
    environment_labels: Mapping[str, str] = field(default_factory=dict)
    binding_version: int = 0
    valid_until: datetime | None = None
    captured_at: str | None = None
    freshness_seconds: float | None = None


@dataclass(frozen=True)
class RobotAllocation:
    customer_id: str
    task_id: str
    robot_binding_id: str
    snapshot: ContextSnapshot
    allocation_id: str = ""


@dataclass(frozen=True)
class ActionCatalog:
    required: Mapping[str, tuple[str, ...]]


@dataclass(frozen=True)
class PlanStep:
    step_id: str
    action: str
    args: Mapping[str, Any]
    depends_on: tuple[str, ...]
    source_refs: tuple[str, ...]


@dataclass(frozen=True)
class ValidationResult:
    steps: tuple[PlanStep, ...]
    snapshot_id: str


@dataclass(frozen=True)
class Plan:
    plan_id: str
    revision: int
    steps: tuple[PlanStep, ...]
    snapshot_id: str
    approval_bypass: bool = False
    approval_bypass_version: int = 0


@dataclass(frozen=True)
class Command:
    command_id: str
    task_id: str
    customer_id: str
    unit_id: str
    plan_id: str
    step_id: str
    robot_binding_id: str
    wire_skill: str
    wire_args: Mapping[str, Any]
    dispatch_generation: int
    dispatch_state: str = "PREPARED"
    outcome: str = "NONE"
    evidence_conflict: bool = False
    evidence_ids: tuple[str, ...] = ()
    owner_run_id: str = ""
    dispatch_started_at: datetime | None = None
    sent_at: datetime | None = None
    finished_at: datetime | None = None


@dataclass(frozen=True)
class RobotEvent:
    event_id: str
    customer_id: str
    robot_binding_id: str
    connection_generation: int
    cmd_id: str
    state: str
    received_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    details: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Decision:
    decision_id: str
    kind: str
    result: str
    rule_or_policy_version: str
    evidence_refs: tuple[str, ...] = ()
    detail: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class TaskEvent:
    event_type: str
    public_payload: Mapping[str, Any]


@dataclass(frozen=True)
class SendObservation:
    sent: bool
    # False by itself is not evidence of non-delivery. Adapters must explicitly
    # state that the socket write was never attempted.
    may_have_sent: bool = True
    reason_code: str = ""
    source: str = "transport"
    readiness_failure: ReadinessBlocked | None = field(default=None, compare=False, repr=False)

    def __bool__(self):
        return self.sent


@dataclass(frozen=True)
class Task:
    task_id: str
    customer_id: str
    actor_kind: str
    actor_id: str
    goal_text: str
    state: str = "RECEIVED"
    reason_code: str = ""
    version: int = 1
    plan: Plan | None = None
    snapshot: ContextSnapshot | None = None
    unit_id: str = ""
    commands: tuple[Command, ...] = ()
    completed: tuple[str, ...] = ()
    clarification: str = ""
    result_disputed: bool = False
    clarification_id: str = ""
    answers: tuple[str, ...] = ()
    cancel_requested: bool = False
    resume_phase: str = ""
    error: Mapping[str, Any] | None = None
    advancement_stopped: bool = False
    cancel_result: Mapping[str, Any] | None = None
    # task_id is the durable execution-turn id inside the store.  The public
    # conversation id is stable across all turns in one chat session.
    conversation_id: str = ""
    turn_seq: int = 0
    # Execution pauses retain the plan; cancellation still ends the whole turn.
    pause_step_id: str = ""
    pause_command_id: str = ""
    pause_result: Mapping[str, Any] | None = None
    # User-skipped steps are not successful robot execution evidence.
    skipped_steps: tuple[str, ...] = ()
    planning_robot_id: str | None = None
    planning_generation: int | None = None
    # Snapshot recorded by startup recovery, independent of later robot receipts.
    restart_step_outcomes: Mapping[str, str] = field(default_factory=dict)
    requested_robot_binding_id: str | None = None
    # Start of the current queue reason, independent of submission order.
    queued_at: datetime | None = None


@dataclass(frozen=True)
class ChangeSet:
    task: Task
    command: Command | None = None
    event: RobotEvent | None = None
    decisions: tuple[Decision, ...] = ()


@dataclass(frozen=True)
class TaskView:
    task_id: str
    version: int
    state: str
    reason_code: str
    plan_id: str | None
    clarification: str
    result_disputed: bool
    result_summary: tuple[dict, ...] = field(default_factory=tuple)
    clarification_id: str = ""
    plan_steps: tuple[dict, ...] = ()
    goal_text: str = ""
    allocation_robot_binding_id: str | None = None
    plan_robot_binding_id: str | None = None
    error: Mapping[str, Any] | None = None
    advancement_stopped: bool = False
    cancel_result: Mapping[str, Any] | None = None
    turn_id: str = ""
    turn_seq: int = 0
    messages: tuple[dict, ...] = ()
    interaction: Mapping[str, Any] = field(default_factory=dict)
    pause_step_id: str = ""
    pause_command_id: str = ""
    pause_result: Mapping[str, Any] | None = None
    skipped_steps: tuple[str, ...] = ()
    requested_robot_binding_id: str | None = None


@dataclass(frozen=True)
class RobotSummary:
    binding_id: str
    wire_robot_id: str
    enabled: bool
    connected: bool
    isolation_reason: str
    generation: int
    issues: tuple[str, ...] = ()


@dataclass(frozen=True)
class RobotApprovalSettings:
    enabled: bool
    version: int
    can_edit: bool
    updated_by: str = ""
    updated_at: datetime | None = None


@dataclass(frozen=True)
class SkillRecord:
    customer_id: str
    skill_id: str
    name: str
    description: str = ""
    keep_grippers_on_ready: bool = False
    version: int = 1
    updated_by: str = ""
    updated_at: datetime | None = None


@dataclass(frozen=True)
class RobotDetail:
    robot: RobotSummary
    snapshot: ContextSnapshot | None
    last_report: Mapping[str, Any]
    environment: Mapping[str, Any] | None
    capability: Mapping[str, Any] | None
    approval_settings: RobotApprovalSettings | None = None
