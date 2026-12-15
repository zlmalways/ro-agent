"""Allocate the sole available robot; execution checks still belong to Preflight."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Sequence

from robot_agent.domain.models import ContextSnapshot, Task


BUSY_REPORT_WAIT = timedelta(seconds=20)


@dataclass(frozen=True)
class SchedulingResult:
    snapshot: ContextSnapshot | None = None
    reason_code: str = ""


def select_single_candidate(candidates: Sequence[ContextSnapshot]) -> SchedulingResult:
    """Choose from the nonempty list of available robots."""
    if len(candidates) > 1:
        return SchedulingResult(reason_code="MULTI_ROBOT_SCHEDULING_NOT_IMPLEMENTED")
    return SchedulingResult(snapshot=candidates[0])


@dataclass(frozen=True)
class AllocationResult:
    status: str
    snapshot: ContextSnapshot | None = None
    reason_code: str = ""


def available_choice(task, candidates, allocations):
    """Filter by this task’s target, current ownership and reported readiness."""
    own = next((item for item in allocations.values() if item.task_id == task.task_id
                and item.customer_id == task.customer_id), None)
    target = own.robot_binding_id if own else None
    considered = [s for s in candidates if not target or s.robot_binding_id == target]
    if not considered:
        return None, "NO_ONLINE_ROBOT", False
    available, busy_reported, occupied = [], False, False
    for snapshot in considered:
        holder = allocations.get(snapshot.robot_binding_id)
        if holder and holder != own:
            occupied = True
            continue
        if own and own.snapshot.generation != snapshot.generation:
            return None, "CONNECTION_CHANGED", False
        busy = snapshot.readiness.get("busy")
        if busy is False:
            available.append(snapshot)
        elif busy is True:
            busy_reported = True
    if available:
        choice = select_single_candidate(available)
        return choice.snapshot, choice.reason_code, False
    if occupied:
        return None, "EXECUTION_CAPACITY_BUSY", True
    if busy_reported:
        return None, "ROBOT_BUSY", True

    # Only a continuous interval with no usable busy/idle report counts.
    expired = (task.state == "QUEUED" and task.reason_code == "ROBOT_STATE_UNKNOWN"
               and task.queued_at is not None and datetime.now(timezone.utc) - task.queued_at >= BUSY_REPORT_WAIT)
    return None, "ROBOT_STATE_UNKNOWN", not expired


async def schedule(task: Task, candidates: Sequence[ContextSnapshot], tx) -> AllocationResult:
    """Choose a candidate without reserving it."""
    if any(snapshot.customer_id != task.customer_id for snapshot in candidates):
        return AllocationResult("blocked", reason_code="CANDIDATE_CUSTOMER_MISMATCH")
    allocations = await tx.allocations(task.customer_id)
    snapshot, reason, waiting = available_choice(task, candidates, allocations)
    if snapshot is None:
        return AllocationResult("waiting" if waiting else "blocked", reason_code=reason)
    return AllocationResult("assigned", snapshot)
