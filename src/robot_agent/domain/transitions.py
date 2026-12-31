"""Command evidence reduction. No networking or persistence occurs here."""

from dataclasses import replace

from .models import ChangeSet, Command, RobotEvent, Task
from .errors import stop_task


TERMINAL_TASK_STATES = frozenset({"REPLIED", "SUCCEEDED", "COMPLETED_WITH_SKIPS", "FAILED", "CANCELLED"})
EXECUTION_PAUSE_STATES = frozenset({"PAUSE_REQUESTED", "PAUSED"})


def remaining_steps(task):
    resolved = set(task.completed) | set(task.skipped_steps)
    return tuple(step for step in task.plan.steps if step.step_id not in resolved) if task.plan else ()


def step_outcomes_at_restart(task, *, has_allocation):
    """Describe the serial plan at restart without inventing commands or receipts."""
    if not task.plan:
        return {}
    commands = {command.step_id: command for command in task.commands}
    may_have_started = (task.state in {"RUNNING", "CANCEL_REQUESTED", "PAUSE_REQUESTED"}
                        or (task.state == "BLOCKED" and has_allocation))
    outcomes = {}
    for step in task.plan.steps:
        key = step.step_id
        command = commands.get(key)
        if command and command.evidence_conflict:
            outcome = "CONFLICT"
        elif command and command.outcome in {"SUCCEEDED", "FAILED"}:
            outcome = command.outcome
        elif key in task.completed:
            outcome = "SUCCEEDED"
        elif key in task.skipped_steps:
            outcome = "SKIPPED"
        elif command:
            outcome = "NOT_SENT" if command.dispatch_state in {"NOT_SENT", "PREPARED"} else "RESULT_UNKNOWN"
        elif may_have_started and (task.state != "PAUSE_REQUESTED" or key == task.pause_step_id):
            outcome = "RESULT_UNKNOWN"
        else:
            outcome = "NOT_SENT"
        outcomes[key] = outcome
        if outcome != "SUCCEEDED" and key not in task.skipped_steps:
            may_have_started = False
    return outcomes


def completed_state(task):
    return "COMPLETED_WITH_SKIPS" if task.skipped_steps else "SUCCEEDED"


def next_step_after_pause(task) -> str | None:
    return next((step.step_id for step in remaining_steps(task) if step.step_id != task.pause_step_id), None)


def resolve_pause(task, *, resume=False):
    """After a definitive result, wait for a choice only if another step exists."""
    next_id = next_step_after_pause(task)
    if next_id and not resume:
        return replace(task, state="PAUSED", reason_code="")

    step = task.pause_step_id
    if not next_id and step and step not in task.completed:
        return replace(task, pause_step_id="", pause_command_id="", pause_result=None,
                       state="CANCELLED", reason_code="", cancel_requested=True)

    skipped = task.skipped_steps
    if step and step not in task.completed and step not in skipped:
        skipped += (step,)
    resolved = replace(task, skipped_steps=skipped, pause_step_id="", pause_command_id="",
                       pause_result=None, reason_code="")
    return replace(resolved, state="READY" if next_id else completed_state(resolved))


def can_resume_execution(task):
    if (task.state != "PAUSED" or not task.plan or not task.snapshot or task.cancel_requested or task.advancement_stopped
            or task.result_disputed or inflight_commands(task) or not task.pause_result
            or task.pause_result.get("status") == "PENDING" or not next_step_after_pause(task)):
        return False
    if not task.pause_command_id:
        return not task.pause_step_id
    target = next((item for item in task.commands if item.command_id == task.pause_command_id), None)
    return bool(target and target.step_id == task.pause_step_id and not target.evidence_conflict
                and (target.outcome in {"SUCCEEDED", "FAILED"} or target.dispatch_state == "NOT_SENT"))


def inflight_commands(task: Task) -> tuple[Command, ...]:
    """Already started commands without a definitive result; PREPARED is unsent."""
    return tuple(command for command in task.commands if command.dispatch_state not in {"PREPARED", "NOT_SENT"}
                 and command.outcome not in {"SUCCEEDED", "FAILED"})


def is_abandoned(task: Task) -> bool:
    """Policy-ended tasks accept old evidence without resuming execution."""
    return task.state == "CANCELLED" and task.reason_code in {
        "RESTART_TASK_LOST", "ROBOT_DISABLED", "COMMAND_CONNECTION_LOST"}


def check_transition(task: Task, command: Command | None, event: RobotEvent, *, current_generation=None) -> ChangeSet:
    if command is None or command.dispatch_state in {"PREPARED", "NOT_SENT"}:
        return ChangeSet(task)
    if event.customer_id != command.customer_id or event.robot_binding_id != command.robot_binding_id:
        return ChangeSet(task)
    generation = task.snapshot.generation if current_generation is None else current_generation
    if event.connection_generation != generation or event.cmd_id != command.command_id:
        return ChangeSet(task)
    if event.state not in {"pending", "running", "succeeded", "failed"}:
        return ChangeSet(task)
    original = task
    stopped = task.advancement_stopped or is_abandoned(task)
    outcome = {"pending": "NONE", "running": "RUNNING", "succeeded": "SUCCEEDED", "failed": "FAILED"}[event.state]
    if command.outcome in {"SUCCEEDED", "FAILED"}:
        if outcome in {"SUCCEEDED", "FAILED"} and outcome != command.outcome:
            changed = replace(command, evidence_conflict=True, evidence_ids=command.evidence_ids + (event.event_id,))
            task = replace(task, result_disputed=True,
                           state=task.state if task.state in TERMINAL_TASK_STATES else "BLOCKED",
                           reason_code="EVIDENCE_CONFLICT")
            task = stop_task(task, "EVIDENCE_CONFLICT", source="execution", phase="feedback", command=command)
        else:
            return ChangeSet(task)
    else:
        if command.outcome == "RESULT_UNKNOWN" and outcome in {"NONE", "RUNNING"}:
            return ChangeSet(task)
        if command.outcome == "RUNNING" and outcome == "NONE":
            return ChangeSet(task)
        changed = replace(command, outcome=outcome, evidence_ids=command.evidence_ids + (event.event_id,))
        pausing = (task.state in EXECUTION_PAUSE_STATES and command.command_id == task.pause_command_id
                   and not task.cancel_requested)
        if outcome == "SUCCEEDED" and not stopped:
            task = replace(task, completed=task.completed + (command.step_id,))
            if pausing:
                task = resolve_pause(task)
            elif task.cancel_requested or task.state == "CANCEL_REQUESTED":
                task = replace(task, state="CANCELLED")
            elif not remaining_steps(task) and not (
                task.state == "BLOCKED" and task.reason_code and task.reason_code != "RESULT_UNKNOWN"
            ):
                task = replace(task, state=completed_state(task))
        elif outcome == "FAILED" and not stopped:
            if pausing:
                task = resolve_pause(task)
            elif task.cancel_requested or task.state == "CANCEL_REQUESTED":
                task = replace(task, state="CANCELLED", reason_code="")
            else:
                task = replace(task, state="BLOCKED", reason_code="ACTION_FAILED")
                task = stop_task(task, "ACTION_FAILED", source="execution", phase="feedback", command=command)
    if stopped:
        # Late evidence belongs to the old command, never to a new execution.
        task = replace(task, state=original.state, reason_code=original.reason_code,
                       completed=original.completed, resume_phase=original.resume_phase)
    commands = tuple(changed if item.command_id == command.command_id else item for item in task.commands)
    return ChangeSet(replace(task, commands=commands, version=task.version + 1), changed, event)


def uncertain_execution(task: Task, *, reason="RESULT_UNKNOWN", phase="feedback") -> ChangeSet:
    if task.state in TERMINAL_TASK_STATES:
        return ChangeSet(task)
    changed = tuple(replace(command, outcome="RESULT_UNKNOWN")
                    if command.dispatch_state in {"DISPATCHING", "SENT"} and command.outcome in {"NONE", "RUNNING"}
                    else command for command in task.commands)
    if changed == task.commands:
        return ChangeSet(task)
    if task.state in EXECUTION_PAUSE_STATES and not task.cancel_requested:
        # A timeout/disconnect is not an end receipt. Keep the pause and its
        # allocation until a definitive result arrives; do not enable resume.
        return ChangeSet(replace(task, commands=changed, state="PAUSE_REQUESTED", version=task.version + 1))
    # Preserve independent isolation/authorization reasons; uncertainty still stays on the command.
    task_reason = task.reason_code if task.reason_code and task.reason_code != "RESULT_UNKNOWN" else reason
    state = "CANCEL_REQUESTED" if task.cancel_requested else "BLOCKED"
    updated = replace(task, commands=changed, state=state, reason_code=task_reason, version=task.version + 1)
    command = next((item for item in changed if item.outcome == "RESULT_UNKNOWN"), None)
    return ChangeSet(stop_task(updated, reason, source="transport" if phase == "write" else "execution",
                               phase=phase, command=command))
