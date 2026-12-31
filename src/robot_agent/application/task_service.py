"""One task-write boundary: live commands run on their owning robot connection."""

import asyncio
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import logging
from uuid import NAMESPACE_URL, uuid4, uuid5

from robot_agent.domain.models import (
    CandidatePlan, CandidateStep, ChangeSet, ConflictError, ContextSnapshot, Decision, DependencyUnavailable, ModelOutputError, NotFoundError, Plan, PlanError,
    PlanningRepair, PreflightBlocked, ReadinessBlocked, SendObservation, Task, TaskEvent, TaskView, TrustedContext,
)
from robot_agent.domain.errors import action_failure_details, error_code, make_error, public_error, stop_task
from robot_agent.domain.conversation import conversation_interaction, execution_pause_blocker
from robot_agent.domain.validation import ROTATE_CLOCKWISE_90, ROTATE_COUNTERCLOCKWISE_90, validate_plan

from .scheduling import AllocationResult, schedule
from .executor import Executor
from .preflight import Preflight, approval_covers
from robot_agent.domain.transitions import (
    EXECUTION_PAUSE_STATES, TERMINAL_TASK_STATES, can_resume_execution, inflight_commands,
    is_abandoned, next_step_after_pause, resolve_pause, step_outcomes_at_restart, uncertain_execution,
)


def _keep_grippers_on_ready(binding, skill_id):
    if not isinstance(binding, dict) or not isinstance(skill_id, str) or not skill_id:
        return False
    settings = binding.get("vla_skill_settings")
    if isinstance(settings, str):
        try:
            settings = json.loads(settings)
        except ValueError:
            return False
    entry = settings.get(skill_id) if isinstance(settings, dict) else None
    return isinstance(entry, dict) and entry.get("keep_grippers_on_ready") is True


def step_description(action, args, labels):
    if action == "move_to":
        if args.get("motion") == ROTATE_CLOCKWISE_90:
            return "原地顺时针旋转 90°"
        if args.get("motion") == ROTATE_COUNTERCLOCKWISE_90:
            return "原地逆时针旋转 90°"
        return "导航到：" + str(args.get("location", ""))
    skill_id = str(args.get("skill_id", ""))
    return "调用技能：" + labels.get(skill_id, skill_id)


def plan_has_started(task, *, excluding=None):
    """Whether any action in this plan has been attempted outside PREPARED/NOT_SENT."""
    return any(command.dispatch_state not in {"PREPARED", "NOT_SENT"} for command in task.commands
               if command.command_id != excluding)


def unstarted_execution(task, *, has_allocation):
    return bool(task and task.plan and task.state in {"READY", "QUEUED"} and not has_allocation
                and not (task.cancel_requested or task.cancel_result or task.result_disputed or task.advancement_stopped)
                and not task.completed and not task.skipped_steps and not plan_has_started(task))


def submission_digest(value, **scope):
    fields = {"channel": value.channel, "text": value.text, "source_ref": value.source_ref, **scope}
    if value.requested_robot_binding_id is not None:
        fields["requested_robot_binding_id"] = value.requested_robot_binding_id
    return sha256(json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def task_view(task, allocation_robot_binding_id=None):
    conversation_id = task.conversation_id or task.task_id
    return TaskView(conversation_id, task.version, task.state, task.reason_code,
                    task.plan.plan_id if task.plan else None, task.clarification, task.result_disputed,
                    tuple({"command_id": command.command_id, "step_id": command.step_id,
                           "robot_binding_id": command.robot_binding_id, "action": command.wire_skill,
                           "args": dict(command.wire_args), "dispatch_state": command.dispatch_state,
                           "outcome": command.outcome, "evidence_ids": command.evidence_ids,
                           "evidence_conflict": command.evidence_conflict,
                           "description": step_description(command.wire_skill, command.wire_args, {})}
                          for command in task.commands), task.clarification_id,
                    tuple({"step_id": step.step_id, "action": step.action, "args": dict(step.args), "depends_on": step.depends_on,
                           "source_refs": step.source_refs,
                           "description": step_description(step.action, step.args, task.snapshot.capability_labels)}
                          for step in task.plan.steps) if task.plan else (), goal_text=task.goal_text,
                    requested_robot_binding_id=task.requested_robot_binding_id,
                    allocation_robot_binding_id=allocation_robot_binding_id,
                    plan_robot_binding_id=task.snapshot.robot_binding_id if task.plan and task.snapshot else None,
                    error=public_error(task), advancement_stopped=task.advancement_stopped, cancel_result=task.cancel_result,
                    turn_id=task.task_id, turn_seq=task.turn_seq or 1,
                    pause_step_id=task.pause_step_id, pause_command_id=task.pause_command_id,
                    pause_result=task.pause_result, skipped_steps=task.skipped_steps)


@dataclass
class PlanningWork:
    task: Task
    snapshot: ContextSnapshot
    job: asyncio.Task | None = None
    completing: bool = False


class TaskService:
    def __init__(self, *, store, planner, robot, resources, policy, catalog, queue_policy=None, ownership=None,
                 max_text_chars=None, max_plan_steps=None, command_timeout_seconds=None):
        self.store = store
        self.planner = planner
        self.robot = robot
        self.resources = resources
        self.policy = policy
        self.catalog = catalog
        self.preflight = Preflight(catalog, policy)
        self.executor = Executor()
        self.queue_policy = queue_policy
        self.ownership = ownership
        self.max_text_chars = max_text_chars
        self.max_plan_steps = max_plan_steps
        self.command_timeout_seconds = command_timeout_seconds
        self._planning = {}
        self._dispatches = {}
        self._sending = {}
        self._work_errors = {}
        self._closing = False

    async def interaction(self, context, task, *, has_allocation=False):
        controls = conversation_interaction(task, has_allocation=has_allocation)
        if context is not None:
            controller = await self.policy.can_control(context, task)
            controls["can_message"] &= controller
            if any(controls[key] for key in ("can_pause", "can_stop", "can_stop_execution",
                                              "can_resume_execution", "can_end_execution")):
                allowed = await self.policy.can_cancel(context, task)
                for key in ("can_pause", "can_stop", "can_stop_execution", "can_resume_execution", "can_end_execution"):
                    controls[key] &= allowed and controller
            if controls["can_decide"]:
                controls["can_decide"] = await self.policy.can_approve(context, task)
        controls["cancel_unstarted_plan_id"] = (task.plan.plan_id if controls["can_stop"]
                                              and unstarted_execution(task, has_allocation=has_allocation) else None)
        return controls

    async def require_conversation_control(self, tx, context, conversation_id):
        conversation = await tx.get_conversation(conversation_id, actor_scope=False)
        owner = TrustedContext(conversation["customer_id"], conversation["actor_kind"], conversation["actor_id"])
        if not await self.policy.can_control(context, owner):
            raise NotFoundError("object not found")
        return owner

    @staticmethod
    def empty_conversation_view(conversation_id, *, can_message=True):
        controls = conversation_interaction(None)
        controls["can_message"] = can_message
        return TaskView(conversation_id, 0, "IDLE", "", None, "", False, interaction=controls)

    async def create_conversation(self, context, request_key):
        if not request_key:
            raise PlanError("REQUEST_KEY_REQUIRED")
        # Creation has no varying payload. The same owner/key always identifies
        # the same empty conversation, including after a lost HTTP response.
        identifier = str(uuid5(NAMESPACE_URL, json.dumps(
            ["ro-agent-conversation", context.customer_id, context.actor_kind, context.actor_id, request_key])))
        async with self.store.unit_of_work(context) as tx:
            await tx.create_conversation(context.customer_id, identifier, context.actor_kind, context.actor_id)
        return await self.get(context, identifier)

    async def view_in_transaction(self, tx, task, *, context=None):
        task = self._current_execution(task)
        view = task_view(task, await tx.task_allocation_binding(task))
        if hasattr(tx, "conversation_messages"):
            messages = list(await tx.conversation_messages(task.conversation_id or task.task_id))
        else:
            messages = []
        if not messages:
            messages = [{"message_id": "legacy:" + task.task_id, "turn_id": task.task_id, "seq": 1,
                         "role": "user", "message_kind": "user_text", "content": task.goal_text}]
        if task.clarification and not any(item.get("message_kind") == "clarify" for item in messages):
            messages.append({"message_id": "legacy:" + task.task_id + ":clarify", "turn_id": task.task_id,
                             "seq": len(messages) + 1, "role": "assistant", "message_kind": "clarify",
                             "content": task.clarification})
        if task.reason_code == "UNSUPPORTED" and not any(item.get("message_kind") == "unsupported" for item in messages):
            messages.append({"message_id": "legacy:" + task.task_id + ":unsupported", "turn_id": task.task_id,
                             "seq": len(messages) + 1, "role": "assistant", "message_kind": "unsupported",
                             "content": "当前能力无法完成这个任务。"})
        controls = await self.interaction(context or tx.context, task,
                                          has_allocation=view.allocation_robot_binding_id is not None)
        return replace(view, messages=tuple(messages), interaction=controls)

    async def _record_conversation_change(self, tx, change, assistant_message=None):
        task = change.task
        conversation_id = task.conversation_id or task.task_id

        async def record(key, text, kind="assistant_text"):
            await tx.append_message(task.customer_id, conversation_id, task.task_id,
                                    "assistant", kind, text,
                                    message_id=task.task_id + ":" + key)

        if task.plan and task.state in {"WAITING_APPROVAL", "READY", "QUEUED", "RUNNING"}:
            labels = task.snapshot.capability_labels if task.snapshot else {}
            steps = "\n".join(f"{i}. {step_description(step.action, step.args, labels)}"
                              for i, step in enumerate(task.plan.steps, 1))
            suffix = ("请确认执行或拒绝这个计划。" if task.state == "WAITING_APPROVAL"
                      else "计划已保存，等待下发动作。")
            await record("plan:" + task.plan.plan_id, "执行计划：\n" + steps + "\n" + suffix)
        if assistant_message:
            kind, text = assistant_message
            key = task.clarification_id if kind == "clarify" else kind
            await record("reply:" + key, text, kind)
        elif task.state == "SUCCEEDED" and not task.result_disputed:
            await record("completed", "机器人已报告本轮任务完成。")
        elif task.state == "COMPLETED_WITH_SKIPS" and not task.result_disputed:
            await record("completed-with-skips", "本轮执行已结束，包含由用户跳过的步骤；跳过的动作不计为成功。")
        elif task.state in EXECUTION_PAUSE_STATES and task.pause_result:
            pause_key = task.pause_result["request_key"]
            if task.state == "PAUSE_REQUESTED":
                await record("execution-pausing:" + pause_key, "正在停止当前动作，等待机器人回报结果。")
            else:
                target = next((item for item in task.commands if item.command_id == task.pause_command_id), None)
                text = ("当前动作已报告成功。" if target and target.outcome == "SUCCEEDED" else
                        "当前动作已结束，原执行结果已保留。" if target and target.outcome == "FAILED" else
                        "当前没有仍在执行的动作。")
                await record("execution-paused:" + pause_key, text + "后续步骤已暂停，等待你选择继续或结束本轮任务。")
        elif task.state == "CANCELLED":
            if task.restart_step_outcomes:
                labels = {"SUCCEEDED": "成功", "FAILED": "失败", "SKIPPED": "已跳过", "CONFLICT": "回执冲突",
                          "RESULT_UNKNOWN": "结果未知", "NOT_SENT": "未执行"}
                lines = ["平台重启，原任务已结束。重启时各步记录如下："]
                for number, step in enumerate(task.plan.steps, 1):
                    outcome = task.restart_step_outcomes[step.step_id]
                    label = labels[outcome]
                    if step.step_id in task.skipped_steps and outcome != "SKIPPED":
                        label += "（用户已跳过）"
                    description = step_description(step.action, step.args, task.snapshot.capability_labels)
                    lines.append(f"{number}. {description} — {label}")
                text = "\n".join(lines)
            elif task.reason_code == "APPROVAL_REJECTED" and not task.error:
                text = "已拒绝这个计划，可以继续输入。"
            else:
                text = ("本轮规划已暂停，可以继续在这个会话中输入。"
                        if not task.plan and not task.error else
                        "本轮后续执行已结束。已发动作的结果以机器人回执为准。")
            await record("cancelled", text)
        elif task.state == "CANCEL_REQUESTED" and task.cancel_result:
            result = task.cancel_result
            await record("cancel:" + result["code"], result["message"])
        if task.error and not assistant_message:
            error = public_error(task)
            suffix = ("已发动作的执行结果仍待确认。" if error["execution_status"] in {"UNKNOWN", "CONFLICT"}
                      else "本轮后续执行已结束。")
            # Device diagnostics belong on the error card. Chat history feeds the next model call.
            action = error.get("action_description")
            message = f"「{action}」执行失败。" if action else error["message"]
            await record("error:" + error["error_id"], message + suffix)
        if (change.event and change.command and not change.command.evidence_conflict
                and change.command.outcome in {"SUCCEEDED", "FAILED"}):
            command = change.command
            if task.advancement_stopped or task.cancel_requested:
                label = "成功" if command.outcome == "SUCCEEDED" else "失败"
                await record("receipt:" + command.command_id + ":" + command.outcome,
                             "机器人补充回报：动作" + label + "。原任务不会继续执行后续步骤。")

    def _execution_session(self, task):
        if task.snapshot is None:
            return None
        session = self.robot.execution_session_for(task.customer_id, task.snapshot.robot_binding_id, task.snapshot.generation)
        if session and session.allocation and session.allocation.task_id == task.task_id:
            return session
        return None

    def _current_execution(self, task):
        session = self._execution_session(task)
        live = session.execution if session else None
        return live if live and live.version == task.version else task

    async def _reload_execution(self, tx, task, *, for_update=False):
        session = self._execution_session(task)
        return await tx.load_task(task.task_id, for_update=for_update, live_task=session.execution if session else None)

    async def _persist(self, tx, change, *, assistant_message=None):
        """Single task-write policy for every channel and execution entry point."""
        task = change.task
        if task.state in {"BLOCKED", "FAILED"} or (task.state == "CANCELLED" and task.reason_code in {
                "RESTART_TASK_LOST", "ROBOT_DISABLED"}):
            task = stop_task(task, command=change.command)
            change = replace(change, task=task)
        await tx.apply_changes(change)
        await self._record_conversation_change(tx, change, assistant_message)
        session = self._execution_session(task)
        if session:
            tx.on_commit(session.record_execution, session.allocation, task)
        return change

    async def _require_requested_robot(self, tx, context, binding_id):
        if binding_id is None:
            return
        if not isinstance(binding_id, str) or not binding_id.strip():
            raise PlanError("REQUESTED_ROBOT_UNAVAILABLE")
        binding = await tx.get_binding(context.customer_id, binding_id, for_update=True)
        online = self.robot.connected_robots(context.customer_id)
        if (not binding or not binding["enabled"] or binding["isolation_reason"]
                or online.get(binding_id) != binding["connection_generation"]):
            raise PlanError("REQUESTED_ROBOT_UNAVAILABLE")

    async def submit(self, context, value, request_key, *, wait_for_plan=False):
        if not value.text.strip() or not request_key:
            raise PlanError("empty task/request key")
        if self.max_text_chars is not None and len(value.text) > self.max_text_chars:
            raise PlanError("TEXT_LIMIT_EXCEEDED")
        digest = submission_digest(value)
        async with self.store.unit_of_work(context) as tx:
            existing = await tx.get_request(context.customer_id, context.actor_id, request_key)
            if existing:
                if existing[0] != digest:
                    raise ConflictError("request key content conflict")
                task = await tx.load_task(existing[1], for_update=True)
                return await self.view_in_transaction(tx, task)
            else:
                await self._require_requested_robot(tx, context, value.requested_robot_binding_id)
                conversation_id = str(uuid4())
                task = Task(conversation_id, context.customer_id, context.actor_kind, context.actor_id, value.text,
                            state="RECEIVED", unit_id=str(uuid4()), conversation_id=conversation_id, turn_seq=1,
                            requested_robot_binding_id=value.requested_robot_binding_id)
                await tx.insert_task(task)
                if hasattr(tx, "append_message"):
                    await tx.append_message(context.customer_id, conversation_id, task.task_id,
                                            "user", "user_text", value.text, request_key=request_key)
                await tx.put_request(context.customer_id, context.actor_id, request_key, digest, task.task_id)
                await tx.append_event(task.task_id, TaskEvent("received", {"state": task.state}))
        if wait_for_plan:
            # Legacy robot voice replies include a planning question or approval
            # notice. This changes response timing only, not admission/scheduling.
            await self.schedule_pending(self.store.deployment_id, task_id=task.task_id)
            return await self.get(context, task.conversation_id or task.task_id)
        # Admission is committed before replying. The existing durable runtime scans
        # RECEIVED tasks; no model/network work belongs to this HTTP round trip.
        return await self.get(context, task.conversation_id or task.task_id)

    async def message(self, context, conversation_id, value, request_key):
        """Append a user message to a conversation and start its next turn."""
        if not value.text.strip() or not request_key:
            raise PlanError("empty message/request key")
        if self.max_text_chars is not None and len(value.text) > self.max_text_chars:
            raise PlanError("TEXT_LIMIT_EXCEEDED")
        digest = submission_digest(value, conversation_id=conversation_id)
        target_id = None
        async with self.store.system_unit_of_work() as tx:
            existing = await tx.get_request(context.customer_id, context.actor_id, request_key, "message")
            if existing:
                if existing[0] != digest:
                    raise ConflictError("request key content conflict")
                current = await tx.conversation_task(conversation_id)
                if not await self.policy.can_control(context, current):
                    raise NotFoundError("object not found")
                return await self.view_in_transaction(tx, current, context=context)
            current = await tx.conversation_task(conversation_id, for_update=True, allow_empty=True)
            owner = await self.require_conversation_control(tx, context, conversation_id)
            if not conversation_interaction(current)["can_message"]:
                raise ConflictError("conversation has an active turn")
            if (current and current.state == "NEEDS_CLARIFICATION" and value.requested_robot_binding_id is not None
                    and value.requested_robot_binding_id != current.requested_robot_binding_id):
                raise ConflictError("TURN_ROBOT_FIXED")
            await self._require_requested_robot(tx, context, value.requested_robot_binding_id)
            if current is None:
                first = Task(str(uuid4()), owner.customer_id, owner.actor_kind, owner.actor_id,
                             value.text, unit_id=str(uuid4()), conversation_id=conversation_id, turn_seq=1,
                             requested_robot_binding_id=value.requested_robot_binding_id)
                await tx.insert_task(first)
                await tx.append_message(first.customer_id, conversation_id, first.task_id,
                                        "user", "user_text", value.text, request_key=request_key)
                await tx.put_request(context.customer_id, context.actor_id, request_key, digest,
                                     first.task_id, "message")
                await tx.append_event(first.task_id, TaskEvent("received", {
                    "state": first.state, "actor_kind": context.actor_kind, "actor_id": context.actor_id}))
                target_id = first.task_id
            elif current.state == "NEEDS_CLARIFICATION":
                changed = replace(current, state="RECEIVED", reason_code="", resume_phase="",
                                  clarification="", clarification_id="", answers=current.answers + (value.text,),
                                  error=None, advancement_stopped=False, cancel_requested=False,
                                  cancel_result=None, version=current.version + 1)
                await tx.append_message(current.customer_id, current.conversation_id or current.task_id,
                                        current.task_id, "user", "user_text", value.text, request_key=request_key)
                await self._persist(tx, ChangeSet(changed))
                await tx.put_request(context.customer_id, context.actor_id, request_key, digest,
                                     current.task_id, "message")
                await tx.append_event(current.task_id, TaskEvent("message_received", {
                    "state": changed.state, "actor_kind": context.actor_kind, "actor_id": context.actor_id}))
                target_id = current.task_id
            else:
                next_task = await tx.start_turn(current, value.text, requested_robot_binding_id=value.requested_robot_binding_id)
                await tx.put_request(context.customer_id, context.actor_id, request_key, digest,
                                     next_task.task_id, "message")
                await tx.append_event(next_task.task_id, TaskEvent("received", {
                    "state": next_task.state, "actor_kind": context.actor_kind, "actor_id": context.actor_id}))
                target_id = next_task.task_id
        await self.schedule_pending(self.store.deployment_id, task_id=target_id, wait_for_plan=False)
        return await self.get(context, conversation_id)

    def _watch_work(self, job, registry, key, entry):
        def finished(done):
            if registry.get(key) is entry:
                del registry[key]
            if not done.cancelled():
                error = done.exception()  # Always retrieve failures, including detached work.
                if error is not None:
                    self._work_errors[done] = error
        job.add_done_callback(finished)

    async def _join_work(self, jobs):
        jobs = list(dict.fromkeys(job for job in jobs if job is not None))
        if not jobs:
            return
        # An HTTP caller disappearing must not cancel admitted work.
        outcomes = await asyncio.gather(*(asyncio.shield(job) for job in jobs), return_exceptions=True)
        for job in jobs:
            self._work_errors.pop(job, None)
        for outcome in outcomes:
            if isinstance(outcome, Exception):
                raise outcome

    def raise_background_error(self):
        if self._work_errors:
            job = next(iter(self._work_errors))
            raise self._work_errors.pop(job)

    async def close_work(self):
        self._closing = True
        jobs = [work.job for work in self._planning.values()] + list(self._dispatches.values()) + list(self._sending.values())
        for job in jobs:
            if not job.done():
                job.cancel()
        if jobs:
            await asyncio.gather(*jobs, return_exceptions=True)
        self._planning.clear()
        self._dispatches.clear()
        self._sending.clear()

    async def _cancel_invalid_planning(self):
        # A planning job belongs to one task version and one robot connection.
        for work in list(self._planning.values()):
            async with self.store.system_unit_of_work() as tx:
                if work.job.done() or work.job.cancelling() or work.completing:
                    continue
                valid = await self._current_planning_task(tx, work) is not None
                if not valid:
                    work.job.cancel()

    async def _run_planning(self, work):
        try:
            # Starting after commit also covers cancellation between commit and launch.
            async with self.store.system_unit_of_work() as tx:
                if await self._current_planning_task(tx, work) is None:
                    return
            await self._generate_plan(work.task, work.snapshot, work=work)
        except asyncio.CancelledError:
            # A shutdown/explicit cancellation invalidates unsent planning only.
            async with self.store.system_unit_of_work() as tx:
                current = await tx.load_task(work.task.task_id, for_update=True)
                if current.state == "PLANNING" and current.version == work.task.version:
                    reason = ("OWNERSHIP_UNAVAILABLE" if self.ownership is not None and not await self.ownership.healthy()
                              else "PLANNING_INTERRUPTED")
                    changed = replace(current, state="BLOCKED", reason_code=reason,
                                      resume_phase="PLANNING", version=current.version + 1)
                    await self._persist(tx, ChangeSet(changed))
                    await tx.append_event(current.task_id, TaskEvent("planning_interrupted", {"reason_code": changed.reason_code}))
                    await self._release_unstarted(tx, changed)
            raise
        except (DependencyUnavailable, PreflightBlocked):
            raise  # The precise provider/check failure was already saved.

    async def _can_schedule(self):
        return (not self._closing and getattr(self.store, "write_available", True)
                and (self.ownership is None or await self.ownership.healthy()))

    async def _can_dispatch(self):
        return self.queue_policy is not None and self.ownership is not None and await self._can_schedule()

    async def schedule_and_dispatch(self, deployment_id):
        """One background pass shares the disabled-robot scan, never the per-task checks."""
        if not await self._can_schedule():
            return
        await self._abandon_disabled_tasks()
        await self._schedule_pending(deployment_id, task_id=None, wait_for_plan=False)
        self.raise_background_error()
        await self._dispatch_pending(wait_for_send=False)

    async def schedule_pending(self, deployment_id, *, task_id=None, wait_for_plan=True):
        if not await self._can_schedule():
            return
        await self._abandon_disabled_tasks()
        await self._schedule_pending(deployment_id, task_id=task_id, wait_for_plan=wait_for_plan)

    async def _schedule_pending(self, deployment_id, *, task_id, wait_for_plan):
        await self._cancel_invalid_planning()
        if task_id is not None:
            identifiers = [task_id]
        else:
            if self.queue_policy is None:
                return
            async with self.store.system_unit_of_work() as tx:
                identifiers = await tx.list_pending_task_ids()
        jobs = []
        for identifier in identifiers:
            if not await self._can_schedule():
                break
            jobs.append(await self._schedule_task(identifier, deployment_id))
        if wait_for_plan:
            await self._join_work(jobs)

    async def _schedule_task(self, task_id, deployment_id):
        async with self.store.system_unit_of_work() as tx:
            task = await tx.load_task(task_id)
            if task.state == "PLANNING":
                work = self._planning.get((task.customer_id, task.task_id))
                return work.job if work else None
            if task.plan is not None or task.state not in {"RECEIVED", "QUEUED"}:
                return None
            if task.cancel_requested or task.result_disputed or task.advancement_stopped:
                return None
        context = TrustedContext(task.customer_id, task.actor_kind, task.actor_id)
        try:
            target = task.requested_robot_binding_id
            if target is None:
                candidates = await self.resources.online_robot_details(context)
            else:
                candidates = [await self.resources.snapshot(context, target)]
        except (DependencyUnavailable, PreflightBlocked, PermissionError) as exc:
            await self._block_current(task, exc, phase="scheduling")
            return None
        async with self.store.system_unit_of_work() as tx:
            current = await tx.load_task(task_id, for_update=True)
            if await self._abandon_if_disabled(tx, current):
                return None
            if current.version != task.version:
                return None
            # A robot can disconnect while its details are being read for planning.
            online = self.robot.connected_robots(task.customer_id)
            verified = []
            for snapshot in candidates:
                if online.get(snapshot.robot_binding_id) != snapshot.generation:
                    continue
                binding = await tx.get_binding(task.customer_id, snapshot.robot_binding_id)
                if (binding and binding["enabled"] and not binding["isolation_reason"]
                        and (not snapshot.binding_version or (binding["version"] == snapshot.binding_version
                             and binding["connection_generation"] == snapshot.generation))):
                    verified.append(snapshot)
            if target is None:
                result = await schedule(task, verified, tx)
            elif verified and (verified[0].customer_id, verified[0].robot_binding_id) == (task.customer_id, target):
                # An explicit choice grounds planning even while the robot is busy.
                # Dispatch takes the exclusive execution lock immediately before sending.
                result = AllocationResult("assigned", verified[0])
            else:
                result = AllocationResult("blocked", reason_code="NO_ONLINE_ROBOT")
            if result.status == "waiting":
                await self._queue_for_robot(tx, task, result.reason_code)
                return None
            state = "PLANNING" if result.status == "assigned" else "BLOCKED"
            changed = replace(task, state=state, reason_code=result.reason_code, resume_phase="",
                              queued_at=None, version=task.version + 1)
            if state == "PLANNING":
                changed = replace(changed, planning_robot_id=result.snapshot.robot_binding_id,
                                  planning_generation=result.snapshot.generation)
            await self._persist(tx, ChangeSet(changed))
            await tx.append_event(task_id, TaskEvent("scheduled", {"state": state, "reason_code": result.reason_code}))
            if state == "BLOCKED":
                await self._release_unstarted(tx, changed)
                return None
        key = (changed.customer_id, changed.task_id)
        work = PlanningWork(changed, result.snapshot)
        work.job = asyncio.create_task(self._run_planning(work), name="plan:" + changed.task_id)
        self._planning[key] = work
        self._watch_work(work.job, self._planning, key, work)
        return work.job

    async def _current_planning_task(self, tx, work):
        """Re-read ownership/cancellation before each model attempt and retry event."""
        current = await tx.load_task(work.task.task_id, for_update=True)
        if (self._closing or current.state != "PLANNING" or current.version != work.task.version
                or current.cancel_requested or current.advancement_stopped or current.result_disputed):
            return None
        if await self._abandon_if_disabled(tx, current):
            return None
        selected = work.snapshot
        if (current.planning_robot_id, current.planning_generation) != (selected.robot_binding_id, selected.generation):
            return None
        binding = await tx.get_binding(current.customer_id, selected.robot_binding_id)
        online = self.robot.connected_robots(current.customer_id)
        if not binding or binding["connection_generation"] != selected.generation or online.get(selected.robot_binding_id) != selected.generation:
            await self._abandon_task(tx, current, "COMMAND_CONNECTION_LOST")
            return None
        if binding["isolation_reason"]:
            changed = stop_task(replace(current, state="BLOCKED", version=current.version + 1),
                                "REVALIDATION_REQUIRED", phase="planning")
            await self._persist(tx, ChangeSet(changed))
            await tx.append_event(current.task_id, TaskEvent("planning_interrupted", {"reason_code": "REVALIDATION_REQUIRED"}))
            await self._release_unstarted(tx, changed)
            return None
        return current

    async def _generate_candidate(self, task, snapshot, *, work):
        """One initial attempt plus one content repair within this task's planning work."""
        repair = None
        for attempt in (1, 2):
            if self.ownership is not None and not await self.ownership.healthy():
                raise DependencyUnavailable("OWNERSHIP_UNAVAILABLE")
            async with self.store.system_unit_of_work() as tx:
                if await self._current_planning_task(tx, work) is None:
                    return None
                await tx.append_event(task.task_id, TaskEvent("planner_request_started", {
                    "attempt": attempt, "repair": repair is not None,
                }))
            candidate = None
            try:
                planner_call = getattr(self.planner, "call_llm", None)
                if planner_call is not None:
                    options = {"repair": repair} if repair is not None else {}
                    candidate = await planner_call(task.conversation_id or task.task_id, snapshot,
                                                   turn_id=task.task_id, **options)
                elif repair is None:
                    # Legacy development adapters cannot silently drop repair feedback.
                    candidate = await self.planner.plan(task.goal_text, list(task.answers), snapshot)
                else:
                    raise DependencyUnavailable("PLANNER_REPAIR_UNAVAILABLE", source="configuration")
                if candidate.outcome == "plan":
                    if self.max_plan_steps is not None and len(candidate.steps) > self.max_plan_steps:
                        raise ModelOutputError("PLAN_LIMIT_EXCEEDED",
                                               feedback=f"计划最多允许 {self.max_plan_steps} 步，请重新生成完整计划。")
                    validate_plan(candidate, snapshot, self.catalog, model_output=True)
                return candidate
            except ModelOutputError as exc:
                raw_output = exc.raw_output or (candidate.model_output if candidate is not None else "")
                call_id = exc.llm_call_id or (candidate.llm_call_id if candidate is not None else None)
                async with self.store.system_unit_of_work() as tx:
                    if await self._current_planning_task(tx, work) is None:
                        return None
                    if call_id is not None:
                        await tx.mark_llm_output_invalid(task.customer_id, call_id, task.task_id)
                    await tx.append_event(task.task_id, TaskEvent("planner_output_invalid", {
                        "attempt": attempt, "llm_call_id": call_id, "reason_code": exc.reason,
                        "feedback": exc.feedback, "will_retry": attempt == 1,
                    }))
                if attempt == 2:
                    raise PlanError("PLANNER_REPAIR_FAILED", source="planning", phase="planning") from exc
                repair = PlanningRepair(raw_output, exc.feedback)

    async def _check_plan(self, task, context, candidate, snapshot, phase, approvals=(), **options):
        try:
            return await self.preflight.check(context, candidate, snapshot, phase, approvals, **options)
        except ReadinessBlocked as exc:
            logging.getLogger(__name__).warning("READINESS_UNKNOWN %s", json.dumps({
                "error_id": exc.error_id, "conversation_id": task.conversation_id or task.task_id,
                "turn_id": task.task_id, "turn_seq": task.turn_seq, "phase": phase, **exc.details,
            }, ensure_ascii=False))
            raise

    async def _generate_plan(self, task, snapshot, *, work):
        context = TrustedContext(task.customer_id, task.actor_kind, task.actor_id)
        records = ()
        check = None
        assistant_message = None
        planning_failure = None
        candidate = None
        try:
            candidate = await self._generate_candidate(task, snapshot, work=work)
            if candidate is None:
                return  # A cancelled/replaced planning turn cannot start another attempt or be revived.
            if candidate.outcome == "reply":
                changed = replace(task, state="REPLIED", reason_code="", clarification="", clarification_id="")
                assistant_message = ("reply", candidate.text)
            elif candidate.outcome == "unsupported":
                changed = replace(task, state="REPLIED", reason_code="", clarification="", clarification_id="")
                assistant_message = ("reply", candidate.reason or "当前能力无法完成这个任务。")
            else:
                check = await self._check_plan(task, context, candidate, snapshot, "planning")
                state = {"allow": "READY", "deny": "FAILED", "require_confirmation": "WAITING_APPROVAL",
                         "unavailable": "BLOCKED"}[check.authorization]
                changed = replace(task, state=state, reason_code="" if state == "READY" else "AUTHORIZATION_" + check.authorization.upper(),
                                  snapshot=snapshot, plan=Plan(str(uuid4()), 1, check.validation.steps, check.validation.snapshot_id))
                records = check.records
        except (DependencyUnavailable, PreflightBlocked, PlanError, PermissionError) as exc:
            if candidate is None and isinstance(exc, DependencyUnavailable):
                planning_failure = exc
            code = error_code(exc, "PLAN_INVALID" if isinstance(exc, PlanError) else "INTERNAL_ERROR")
            changed = stop_task(replace(task, state="FAILED" if isinstance(exc, PlanError) else "BLOCKED",
                                        reason_code=code), exc, phase="planning", fallback=code)
        except Exception as exc:
            logging.getLogger(__name__).exception("unexpected planning error for task %s", task.task_id)
            planning_failure = DependencyUnavailable("INTERNAL_ERROR", source="planning")
            changed = stop_task(replace(task, state="BLOCKED", reason_code="INTERNAL_ERROR"),
                                exc, phase="planning", fallback="INTERNAL_ERROR")
        if self.ownership is not None and not await self.ownership.healthy():
            changed = replace(task, state="BLOCKED", reason_code="OWNERSHIP_UNAVAILABLE", resume_phase="PLANNING")
            records = ()
            assistant_message = None
        if changed.state in {"BLOCKED", "FAILED"}:
            changed = stop_task(changed, phase="planning")
        # Once the final write starts, let it finish and report any error; cleanup
        # must not turn a committed provider failure into a silent cancellation.
        work.completing = True
        async with self.store.system_unit_of_work() as tx:
            current = await self._current_planning_task(tx, work)
            if current is None:
                return
            if check is not None and changed.plan is not None:
                # The setting write uses the same short system transaction lock.
                # Capture it at plan creation, including changes made while the LLM ran.
                binding = await tx.get_binding(task.customer_id, snapshot.robot_binding_id)
                if binding is None:
                    planning_failure = DependencyUnavailable("ROBOT_BINDING_UNAVAILABLE")
                    changed = stop_task(replace(task, state="BLOCKED", reason_code="ROBOT_BINDING_UNAVAILABLE"),
                                        planning_failure, phase="planning", fallback="ROBOT_BINDING_UNAVAILABLE")
                    records = ()
                else:
                    enabled, version = binding["approval_bypass"], binding["approval_bypass_version"]
                    check = check.with_approval_settings(enabled=enabled, version=version)
                    changed = replace(changed, plan=replace(changed.plan, approval_bypass=enabled,
                                                           approval_bypass_version=version))
                    if changed.state == "WAITING_APPROVAL" and check.authorization == "allow":
                        changed = replace(changed, state="READY", reason_code="")
                    records = check.records
            changed = replace(changed, version=current.version + 1)
            await self._persist(tx, ChangeSet(changed, decisions=records), assistant_message=assistant_message)
            await tx.append_event(task.task_id, TaskEvent("planned", {"state": changed.state, "reason_code": changed.reason_code}))
            if changed.state == "READY":
                command = await self._admit_execution(tx, changed)
            else:
                command = None
                await self._release_unstarted(tx, changed)
        await self._wait_for_command_write(command)
        # Notify the waiting caller or background scheduler only after the error is durable.
        if planning_failure is not None and changed.reason_code == error_code(planning_failure):
            raise planning_failure

    async def _release_allocation(self, tx, task):
        # Called only with current task facts inside the short state transaction.
        allocation = await tx.task_allocation(task)
        if allocation:
            await tx.release_allocation(allocation)
            session = self.robot.session_for(task.customer_id, allocation.robot_binding_id, allocation.snapshot.generation)
            if session:
                tx.on_commit(session.release, allocation)

    async def _release_unstarted(self, tx, task):
        if task.state in EXECUTION_PAUSE_STATES and not task.cancel_requested and not task.advancement_stopped:
            return  # A resumable pause retains this robot's allocation.
        if task.reason_code == "UNTRACKED_EXECUTION" or (task.error and task.error["code"] == "UNTRACKED_EXECUTION"):
            return
        if not task.result_disputed and not any(command.dispatch_state not in {"PREPARED", "NOT_SENT"}
                and command.outcome not in {"SUCCEEDED", "FAILED"} for command in task.commands):
            await self._release_allocation(tx, task)

    async def _execution_control_request(self, tx, context, conversation_id, expected_version, request_key,
                                         expected_turn_id, plan_id, expected_command_id, operation):
        if not request_key or not expected_turn_id or not plan_id:
            raise PlanError("EXECUTION_CONTROL_ID_REQUIRED")
        digest = sha256(json.dumps([conversation_id, expected_version, expected_turn_id,
                                  plan_id, expected_command_id]).encode()).hexdigest()
        existing = await tx.get_request(context.customer_id, context.actor_id, request_key, operation)
        task = (await tx.load_task(existing[1], for_update=True) if existing else
                await tx.conversation_task(conversation_id, for_update=True))
        if not await self.policy.can_control(context, task):
            raise NotFoundError("object not found")
        if existing:
            if existing[0] != digest:
                raise ConflictError("request key content conflict")
            return task, digest, True
        if task.task_id != expected_turn_id:
            raise ConflictError("turn version changed")
        if task.plan is None or task.plan.plan_id != plan_id:
            raise ConflictError("plan version changed")
        if task.version != expected_version:
            raise ConflictError("task version changed")
        if not await self.policy.can_cancel(context, task):
            raise PermissionError("CANCEL_POLICY_UNAVAILABLE")
        return self._current_execution(task), digest, False

    async def pause_execution(self, context, conversation_id, expected_version, request_key, *,
                              expected_turn_id, plan_id, expected_command_id):
        async with self.store.system_unit_of_work() as tx:
            task, digest, replay = await self._execution_control_request(
                tx, context, conversation_id, expected_version, request_key,
                expected_turn_id, plan_id, expected_command_id, "pause_execution")
            if replay:
                return await self.view_in_transaction(tx, task, context=context)
            binding_id = await tx.task_allocation_binding(task)
            blocker = execution_pause_blocker(task, has_allocation=binding_id is not None)
            if blocker:
                raise ConflictError(blocker)
            if self.ownership is None or not await self.ownership.healthy():
                raise DependencyUnavailable("OWNERSHIP_UNAVAILABLE")
            current = next(iter(inflight_commands(task)), None)
            if (current.command_id if current else "") != expected_command_id:
                raise ConflictError("CURRENT_ACTION_CHANGED")
            changed = replace(task, state="PAUSE_REQUESTED" if current else "PAUSED",
                              pause_step_id=current.step_id if current else "",
                              pause_command_id=current.command_id if current else "",
                              pause_result={"request_key": request_key,
                                            "status": "PENDING" if current else "NOT_SENT",
                                            "code": "PAUSE_DELIVERY_PENDING" if current else "PAUSE_BETWEEN_ACTIONS",
                                            "occurred_at": datetime.now(timezone.utc).isoformat()},
                              version=task.version + 1)
            await self._persist(tx, ChangeSet(changed))
            await tx.put_request(context.customer_id, context.actor_id, request_key, digest,
                                 task.task_id, "pause_execution")
            await tx.append_event(task.task_id, TaskEvent("execution_pause_requested", {
                "step_id": changed.pause_step_id, "command_id": changed.pause_command_id,
                "request_key": request_key, "actor_kind": context.actor_kind, "actor_id": context.actor_id}))
        if current is not None:
            cancelled = False
            try:
                observation = (await self.robot.cancel(current) if getattr(self.store, "write_available", True)
                               else SendObservation(False, False, "PERSISTENCE_UNCONFIRMED", "runtime"))
            except (OSError, RuntimeError):
                observation = SendObservation(False, True, "SEND_INTERRUPTED")
            except asyncio.CancelledError:
                cancelled = True
                observation = SendObservation(False, True, "SEND_INTERRUPTED")
            if observation is None:
                observation = SendObservation(False, True, "SEND_INTERRUPTED")

            async def _record_pause_delivery():
                async with self.store.system_unit_of_work() as tx:
                    latest = await self._reload_execution(tx, task, for_update=True)
                    result = {"request_key": request_key,
                              "status": "SENT" if observation.sent else "UNKNOWN" if observation.may_have_sent else "NOT_SENT",
                              "code": "CANCEL_SENT" if observation.sent else error_code(observation.reason_code, "SEND_FAILED"),
                              "occurred_at": datetime.now(timezone.utc).isoformat()}
                    # A late transport result must not alter a later pause/turn.
                    if latest.pause_result and latest.pause_result.get("request_key") == request_key:
                        await self._persist(tx, ChangeSet(replace(latest, pause_result=result, version=latest.version + 1)))
                    await tx.append_event(task.task_id, TaskEvent("execution_pause_delivery", result))

            if cancelled:
                try:
                    await asyncio.shield(_record_pause_delivery())
                except Exception:
                    logging.getLogger(__name__).exception("failed to persist cancelled pause delivery")
                raise asyncio.CancelledError
            await _record_pause_delivery()
        return await self.get_turn(context, conversation_id, expected_turn_id)

    async def resume_execution(self, context, conversation_id, expected_version, request_key, *,
                               expected_turn_id, plan_id, expected_command_id):
        async with self.store.system_unit_of_work() as tx:
            task, digest, replay = await self._execution_control_request(
                tx, context, conversation_id, expected_version, request_key,
                expected_turn_id, plan_id, expected_command_id, "resume_execution")
            if replay:
                return await self.view_in_transaction(tx, task, context=context)
            if task.pause_command_id != expected_command_id:
                raise ConflictError("CURRENT_ACTION_CHANGED")
            if not can_resume_execution(task):
                raise ConflictError("EXECUTION_NOT_RESUMABLE")
            allocation = await tx.task_allocation(task)
            if allocation is None or allocation.robot_binding_id != task.snapshot.robot_binding_id:
                raise ConflictError("ALLOCATION_LOST")
            approvals = await tx.approvals(task)
        if self.ownership is None or not await self.ownership.healthy():
            raise DependencyUnavailable("OWNERSHIP_UNAVAILABLE")
        snapshot = await self.resources.snapshot(context, task.snapshot.robot_binding_id)
        if snapshot.readiness.get("busy") is not False:
            raise PreflightBlocked("ROBOT_STATE_UNKNOWN")
        check = await self._check_plan(
            task, context, task.plan, snapshot, "dispatch", approvals,
            require_fresh_approval=not plan_has_started(task),
        )
        if check.authorization != "allow":
            raise PreflightBlocked("AUTHORIZATION_" + check.authorization.upper())
        async with self.store.system_unit_of_work() as tx:
            current, digest, replay = await self._execution_control_request(
                tx, context, conversation_id, expected_version, request_key,
                expected_turn_id, plan_id, expected_command_id, "resume_execution")
            if replay:
                return await self.view_in_transaction(tx, current, context=context)
            if not can_resume_execution(current) or current.pause_command_id != expected_command_id:
                raise ConflictError("EXECUTION_NOT_RESUMABLE")
            latest_allocation = await tx.task_allocation(current)
            binding = await tx.get_binding(context.customer_id, snapshot.robot_binding_id)
            if latest_allocation is None or latest_allocation.allocation_id != allocation.allocation_id:
                raise ConflictError("ALLOCATION_LOST")
            if (not binding or not binding["enabled"] or binding["isolation_reason"]
                    or binding["connection_generation"] != snapshot.generation
                    or binding["version"] != snapshot.binding_version):
                raise PreflightBlocked("REVALIDATION_REQUIRED")
            if (snapshot.valid_until is None or datetime.now(timezone.utc) >= snapshot.valid_until
                    or not await self.ownership.healthy()):
                raise PreflightBlocked("REVALIDATION_REQUIRED")
            if await tx.approvals(current) != approvals or check.records[-1].rule_or_policy_version != self.policy.version:
                raise PreflightBlocked("APPROVAL_CHANGED")
            changed = replace(resolve_pause(current, resume=True), version=current.version + 1)
            skipped_now = current.pause_step_id if changed.skipped_steps != current.skipped_steps else ""
            await self._persist(tx, ChangeSet(changed, decisions=check.records))
            await tx.put_request(context.customer_id, context.actor_id, request_key, digest,
                                 current.task_id, "resume_execution")
            await tx.append_event(current.task_id, TaskEvent("execution_resumed", {
                "request_key": request_key, "actor_kind": context.actor_kind, "actor_id": context.actor_id,
                "plan_id": plan_id,
                "pause_command_id": current.pause_command_id, "skipped_step_id": skipped_now,
                "next_step_id": next_step_after_pause(current)}))
            await tx.append_message(current.customer_id, conversation_id, current.task_id, "assistant", "assistant_text",
                                    ("按你的选择跳过当前动作，" if skipped_now else "当前动作记录已保留，")
                                    + "继续执行后续步骤。",
                                    message_id=current.task_id + ":execution-resume:" + request_key)
            command = await self._admit_execution(tx, changed, keep_allocation=True)
        await self._wait_for_command_write(command)
        return await self.get_turn(context, conversation_id, expected_turn_id)

    async def cancel(self, context, task_id, expected_version, request_key, *,
                     expected_turn_id=None, unstarted_plan_id=None):
        if not request_key:
            raise PlanError("REQUEST_KEY_REQUIRED")
        payload = [task_id, expected_version]
        if expected_turn_id is not None:
            payload.append(expected_turn_id)
        if unstarted_plan_id is not None:
            if not expected_turn_id or not unstarted_plan_id:
                raise PlanError("EXECUTION_CONTROL_ID_REQUIRED")
            payload.append(unstarted_plan_id)
        digest = sha256(json.dumps(payload).encode()).hexdigest()
        async with self.store.system_unit_of_work() as tx:
            existing = await tx.get_request(context.customer_id, context.actor_id, request_key, "cancel")
            task = (await tx.load_task(existing[1]) if existing else
                    await tx.conversation_task(task_id, for_update=True))
            if not await self.policy.can_control(context, task):
                raise NotFoundError("object not found")
            if existing:
                if existing[0] != digest:
                    raise ConflictError("request key content conflict")
                return await self.view_in_transaction(tx, task, context=context)
            if expected_turn_id is not None and task.task_id != expected_turn_id:
                raise ConflictError("turn version changed")
            if expected_turn_id is None and task.turn_seq > 1:
                raise ConflictError("EXECUTION_CONTROL_ID_REQUIRED")
            if unstarted_plan_id is not None and (not task.plan or task.plan.plan_id != unstarted_plan_id):
                raise ConflictError("CANCEL_PLAN_CHANGED")
            if task.cancel_requested:
                # A new HTTP idempotency key never creates another physical stop
                # attempt for the same task. Preserve the first delivery result.
                await tx.put_request(context.customer_id, context.actor_id, request_key, digest, task.task_id, "cancel")
                return await self.view_in_transaction(tx, task, context=context)
            if not await self.policy.can_cancel(context, task):
                raise PermissionError("CANCEL_POLICY_UNAVAILABLE")
            task = self._current_execution(task)
            if unstarted_plan_id is not None:
                allocated = await tx.task_allocation_binding(task) is not None
                if allocated or plan_has_started(task):
                    raise ConflictError("CANCEL_EXECUTION_STARTED")
                if not unstarted_execution(task, has_allocation=allocated):
                    raise ConflictError("task version changed")
                # A queue update may advance the version without changing what this click cancels.
                if not 1 <= expected_version <= task.version:
                    raise ConflictError("task version changed")
            elif task.version != expected_version:
                raise ConflictError("task version changed")
            controls = conversation_interaction(task)
            if not (controls["can_pause"] or controls["can_stop"] or controls["can_decide"] or controls["can_end_execution"]
                    or (controls["can_message"] and task.state == "NEEDS_CLARIFICATION")
                    or (task.state == "PAUSE_REQUESTED" and not task.cancel_requested and not task.cancel_result)):
                raise ConflictError("task already ended")
            in_flight = next((command for command in task.commands if command.dispatch_state not in {"PREPARED", "NOT_SENT"}
                             and command.outcome not in {"SUCCEEDED", "FAILED"}), None)
            changed = replace(task, state="CANCEL_REQUESTED" if in_flight else "CANCELLED", cancel_requested=True,
                              version=task.version + 1, cancel_result={
                                  "status": "UNKNOWN" if in_flight else "NOT_SENT",
                                  "code": "CANCEL_DELIVERY_PENDING" if in_flight else "CANCEL_NOT_NEEDED",
                                  "message": ("停止请求是否送达尚未确认，尚未确认机器人停止。" if in_flight
                                              else "后续步骤已结束，当前没有等待回执的执行指令。"),
                                  "occurred_at": datetime.now(timezone.utc).isoformat()})
            await self._persist(tx, ChangeSet(changed))
            await tx.put_request(context.customer_id, context.actor_id, request_key, digest, task.task_id, "cancel")
            await tx.append_event(task.task_id, TaskEvent("cancel_requested", {
                "state": changed.state, "actor_kind": context.actor_kind, "actor_id": context.actor_id}))
            if not in_flight:
                await self._release_unstarted(tx, changed)
        if in_flight:
            try:
                observation = (await self.robot.cancel(in_flight) if getattr(self.store, "write_available", True)
                               else SendObservation(False, False, "PERSISTENCE_UNCONFIRMED", "runtime"))
            except (OSError, RuntimeError):
                observation = SendObservation(False, True, "SEND_INTERRUPTED")
            if observation is None:
                observation = SendObservation(False, True, "SEND_INTERRUPTED")
            status = "SENT" if observation.sent else "UNKNOWN" if observation.may_have_sent else "NOT_SENT"
            message = {"SENT": "停止请求已发送，仍需等待机器人回执确认执行结果。",
                       "NOT_SENT": "停止请求未能发送，尚未确认机器人停止。",
                       "UNKNOWN": "停止请求是否送达尚未确认，尚未确认机器人停止。"}[status]
            async with self.store.system_unit_of_work() as tx:
                current = await self._reload_execution(tx, task, for_update=True)
                changed = replace(current, version=current.version + 1, cancel_result={
                    "status": status, "code": "CANCEL_SENT" if observation.sent else error_code(observation.reason_code, "SEND_FAILED"),
                    "message": message, "occurred_at": datetime.now(timezone.utc).isoformat()})
                if not observation.sent:
                    code = "CANCEL_SEND_UNKNOWN" if observation.may_have_sent else "CANCEL_NOT_SENT"
                    changed = stop_task(replace(changed, reason_code=current.reason_code or code), code,
                                        source=observation.source, phase="cancel", command=in_flight)
                await self._persist(tx, ChangeSet(changed))
                await tx.append_event(task.task_id, TaskEvent("cancel_delivery", dict(changed.cancel_result)))
        else:
            await self._cancel_invalid_planning()
        return await self.get_turn(context, task_id, task.task_id)

    async def answer(self, context, task_id, clarification_id, answer, expected_version, request_key):
        if not answer.strip() or not request_key:
            raise PlanError("ANSWER_REQUIRED")
        digest = sha256(json.dumps([task_id, clarification_id, answer, expected_version]).encode()).hexdigest()
        async with self.store.system_unit_of_work() as tx:
            existing = await tx.get_request(context.customer_id, context.actor_id, request_key, "answer")
            if existing:
                if existing[0] != digest:
                    raise ConflictError("request key content conflict")
                task = await tx.load_task(existing[1])
                if not await self.policy.can_control(context, task):
                    raise NotFoundError("object not found")
                return await self.view_in_transaction(tx, task, context=context)
            task = await tx.conversation_task(task_id, for_update=True)
            if not await self.policy.can_control(context, task):
                raise NotFoundError("object not found")
            if (task.version != expected_version or task.state != "NEEDS_CLARIFICATION"
                    or not conversation_interaction(task)["can_message"] or task.clarification_id != clarification_id):
                raise ConflictError("clarification version changed")
            changed = replace(task, state="RECEIVED", answers=task.answers + (answer,), clarification="",
                              clarification_id="", reason_code="", resume_phase="", version=task.version + 1)
            await tx.append_message(task.customer_id, task.conversation_id or task.task_id, task.task_id,
                                    "user", "user_text", answer, request_key=request_key)
            await self._persist(tx, ChangeSet(changed))
            await tx.put_request(context.customer_id, context.actor_id, request_key, digest, task.task_id, "answer")
            await tx.append_event(task.task_id, TaskEvent("clarification_answered", {
                "state": changed.state, "actor_kind": context.actor_kind, "actor_id": context.actor_id}))
        # A clarification is also durable input, not a request to wait for the model.
        await self.schedule_pending(self.store.deployment_id, task_id=changed.task_id, wait_for_plan=False)
        return await self.get(context, changed.conversation_id or changed.task_id)

    async def _dispatch_pending(self, *, wait_for_send):
        if not await self._can_dispatch():
            return
        jobs = []
        for task in await self._dispatch_candidates():
            key = (task.customer_id, task.snapshot.robot_binding_id)
            job = self._dispatches.get(key)
            if job is None:
                job = asyncio.create_task(self._run_dispatch(task), name="dispatch:" + task.task_id)
                self._dispatches[key] = job
                self._watch_work(job, self._dispatches, key, job)
            jobs.append(job)
        if wait_for_send:
            await self._join_work(jobs)

    async def _dispatch_candidates(self):
        async with self.store.system_unit_of_work() as tx:
            tasks = self.queue_policy.order(await tx.list_dispatch_tasks())
            targets = {}
            for task in tasks:
                targets.setdefault(task.customer_id, set()).add(task.snapshot.robot_binding_id)
            holders = {customer: await tx.allocation_holders(customer, bindings)
                       for customer, bindings in targets.items()}
            candidates = []
            for task in tasks:
                holder = holders[task.customer_id].get(task.snapshot.robot_binding_id)
                if holder is None or holder == task.task_id:
                    candidates.append(task)
                elif task.state != "RUNNING":
                    await self._queue_for_robot(tx, task, "EXECUTION_CAPACITY_BUSY")
            return candidates

    async def _queue_for_robot(self, tx, task, reason):
        if task.state == "QUEUED" and task.reason_code == reason and task.queued_at is not None:
            return
        waiting = replace(task, state="QUEUED", reason_code=reason, resume_phase="",
                          queued_at=datetime.now(timezone.utc), version=task.version + 1)
        await self._persist(tx, ChangeSet(waiting))
        await tx.append_event(task.task_id, TaskEvent("scheduled", {"state": waiting.state, "reason_code": reason}))

    async def _workflow_availability(self, tx, context, binding_id):
        customer_id = context.customer_id
        binding = await tx.get_binding(customer_id, binding_id)
        if binding is None:
            raise NotFoundError("object not found")
        holder = await tx.workflow_holder(context, binding_id)
        if holder:
            pending = None
            if holder["pending_steps"] is not None:
                pending = {"task_id": holder["task_id"], "workflow_id": holder["workflow_id"],
                           "version": holder["version"], "name": holder["goal_text"],
                           "can_start": "approver" in context.roles,
                           "steps": [{"action": s["action"], "args": s["args"]} for s in json.loads(holder["pending_steps"])]}
            return "机器人在忙", pending, None

        session = self.robot.session_for(customer_id, binding_id, binding["connection_generation"])
        if not binding["enabled"] or binding["isolation_reason"] or not session:
            return "机器人当前不可用", None, None
        snapshot = await self.resources.snapshot_for_binding(tx, context, binding)
        busy = snapshot.readiness.get("busy")
        if busy is True or session.allocation:
            return "机器人在忙", None, None
        if busy is not False:
            return "机器人忙闲状态尚未确认", None, None

        return "", None, snapshot

    async def workflow_availability(self, context, binding_id):
        async with self.store.system_unit_of_work() as tx:
            return await self.workflow_availability_in(tx, context, binding_id)

    async def workflow_availability_in(self, tx, context, binding_id):
        reason, pending, _ = await self._workflow_availability(tx, context, binding_id)
        return {"available": not reason, "reason": reason, "pending": pending}

    async def reserve_workflow(self, context, binding_id, workflow_id, expected_version, request_key):
        if not request_key:
            raise PlanError("REQUEST_KEY_REQUIRED")
        digest = sha256(json.dumps([binding_id, workflow_id, expected_version]).encode()).hexdigest()
        async with self.store.system_unit_of_work() as tx:
            previous = await tx.get_request(context.customer_id, context.actor_id, request_key, "reserve_workflow")
            if previous:
                if previous[0] != digest:
                    raise ConflictError("request key content conflict")
                task = await tx.load_task(previous[1])
                return {"task_id": task.task_id, "state": task.state}
            reason, _, snapshot = await self._workflow_availability(tx, context, binding_id)
            if reason:
                raise ConflictError(reason)
            flow = await tx.get_robot_workflow(context.customer_id, binding_id, workflow_id)
            if flow is None:
                raise NotFoundError("object not found")
            if flow["version"] != expected_version:
                raise ConflictError("方案已修改，请刷新后重新选用。")
            steps = tuple(CandidateStep(f"s{i}", step["action"], step["args"], (f"s{i-1}",) if i > 1 else ())
                          for i, step in enumerate(flow["steps"], 1))
            if self.max_plan_steps is not None and len(steps) > self.max_plan_steps:
                raise PlanError("工作流超过当前步数上限。")
            checked = validate_plan(CandidatePlan("plan", steps), snapshot, self.catalog)
            plan = Plan(str(uuid4()), 1, checked.steps, snapshot.snapshot_id)
            task_id = str(uuid4())
            task = Task(task_id, context.customer_id, context.actor_kind, context.actor_id, flow["name"],
                        state="WAITING_START", unit_id=str(uuid4()), conversation_id=task_id, turn_seq=1)
            await tx.insert_task(task)
            await tx.append_message(context.customer_id, task_id, task_id, "user", "user_text", flow["name"])
            task = replace(task, plan=plan, snapshot=snapshot, version=task.version + 1)
            session = self.robot.session_for(context.customer_id, binding_id, snapshot.generation)
            if session is None or not await self._occupy_session(tx, task, snapshot, session):
                raise ConflictError("机器人状态已变化，请刷新后重新选用。")
            await self._persist(tx, ChangeSet(task), assistant_message=("reply", "工作流已占用机器人，等待开始。"))
            await tx.append_event(task_id, TaskEvent("workflow_reserved", {
                "workflow_id": workflow_id, "workflow_version": expected_version, "binding_id": binding_id}))
            await tx.put_request(context.customer_id, context.actor_id, request_key, digest, task_id, "reserve_workflow")
            return {"task_id": task_id, "state": task.state}

    async def start_workflow(self, context, binding_id, task_id, expected_version, request_key):
        if not request_key:
            raise PlanError("REQUEST_KEY_REQUIRED")
        digest = sha256(json.dumps([binding_id, task_id, expected_version]).encode()).hexdigest()
        async with self.store.system_unit_of_work() as tx:
            task = await tx.load_task(task_id, for_update=True)
            if (not await self.policy.can_control(context, task) or task.snapshot is None
                    or task.snapshot.robot_binding_id != binding_id):
                raise NotFoundError("object not found")
            if not await self.policy.can_approve(context, task):
                raise PermissionError("APPROVAL_DENIED")
            previous = await tx.get_request(context.customer_id, context.actor_id, request_key, "start_workflow")
            if previous:
                if previous[0] != digest:
                    raise ConflictError("request key content conflict")
                return {"task_id": task_id, "state": task.state}
            if (task.state != "WAITING_START" or task.version != expected_version
                    or task.cancel_requested or task.advancement_stopped or task.result_disputed):
                raise ConflictError("这条任务已不再等待本次启动，请刷新状态。")
            session = self.robot.session_for(context.customer_id, binding_id, task.snapshot.generation)
            allocation = await tx.task_allocation(task)
            if (not allocation or allocation.robot_binding_id != binding_id or not session or not session.allocation
                    or session.allocation.allocation_id != allocation.allocation_id):
                raise ConflictError("原来的机器人已断开或占用已释放，请刷新状态。")

            approval = self._plan_approval(context, task)
            ready = replace(task, state="READY", version=task.version + 1)
            await tx.append_message(task.customer_id, task.conversation_id, task_id, "user", "user_text",
                                    "开始执行这个工作流。", message_id=task_id + ":workflow-start")
            await self._persist(tx, ChangeSet(ready, decisions=(approval,)))
            await tx.append_event(task_id, TaskEvent("workflow_started", {"plan_id": task.plan.plan_id}))
            await tx.put_request(context.customer_id, context.actor_id, request_key, digest, task_id, "start_workflow")
            command = await self._admit_execution(tx, ready, keep_allocation=True)
            if command is None:
                return {"task_id": task_id, "state": (await tx.load_task(task_id)).state}
        await self._wait_for_command_write(command)
        async with self.store.system_unit_of_work() as tx:
            return {"task_id": task_id, "state": (await tx.load_task(task_id)).state}

    async def _admit_execution(self, tx, task, *, keep_allocation=False):
        """Make the first dispatch decision before committing approval, start or resume."""
        if self.ownership is None or self.queue_policy is None:
            return  # Execution disabled: keep the plan available for inspection.
        context = TrustedContext(task.customer_id, task.actor_kind, task.actor_id)
        target = task.snapshot.robot_binding_id
        try:
            if self._closing or not await self.ownership.healthy():
                raise DependencyUnavailable("OWNERSHIP_UNAVAILABLE")
            allocation = await tx.task_allocation(task)
            if keep_allocation and (allocation is None or self._execution_session(task) is None):
                raise ConflictError("ALLOCATION_LOST")
            if allocation is None:
                if await tx.allocation_holders(task.customer_id, [target]):
                    await self._queue_for_robot(tx, task, "EXECUTION_CAPACITY_BUSY")
                    return
            binding = await tx.get_binding(task.customer_id, target)
            if await self._abandon_if_disabled(tx, task):
                return
            if binding is None or binding["isolation_reason"]:
                raise PreflightBlocked("BINDING_ISOLATED")
            snapshot = await self.resources.snapshot_for_binding(tx, context, binding)
            approvals = await tx.approvals(task)
            check = await self._check_plan(task, context, task.plan, snapshot, "dispatch", approvals,
                                           require_fresh_approval=not plan_has_started(task))
        except (PlanError, PreflightBlocked, DependencyUnavailable, PermissionError) as exc:
            await self._save_blocked(tx, task, exc, phase="dispatch")
            return
        command = await self._prepare_checked_dispatch(tx, task, snapshot, check, approvals)
        if command:
            tx.on_commit(self._start_command_write, task, command)
        return command

    def _start_command_write(self, task, command):
        job = asyncio.create_task(self._run_dispatch(task, command), name="send:" + command.command_id)
        self._sending[command.command_id] = job
        self._watch_work(job, self._sending, command.command_id, job)

    async def _wait_for_command_write(self, command):
        if command:
            await self._join_work([self._sending.get(command.command_id)])

    async def _claim_first_action(self, tx, task, snapshot):
        """Reserve the robot before publishing the first command to its live session."""
        if task.commands or snapshot.robot_binding_id != task.snapshot.robot_binding_id:
            return False
        session = self.robot.session_for(task.customer_id, snapshot.robot_binding_id, task.snapshot.generation)
        if session is None or session.generation != snapshot.generation:
            await self._abandon_task(tx, task, "COMMAND_CONNECTION_LOST")
            return False
        if snapshot.valid_until and datetime.now(timezone.utc) >= snapshot.valid_until:
            await self._save_blocked(tx, task, PreflightBlocked("RESOURCE_EXPIRED"), phase="dispatch")
            return False
        # Recheck this plan's target inside the transaction that claims the slot.
        if (await tx.allocation_holders(task.customer_id, [snapshot.robot_binding_id])
                or await tx.has_earlier_dispatch(task, snapshot.robot_binding_id)):
            await self._queue_for_robot(tx, task, "EXECUTION_CAPACITY_BUSY")
            return False
        busy = snapshot.readiness.get("busy")
        if busy is True:
            await self._queue_for_robot(tx, task, "ROBOT_BUSY")
            return False
        if busy is not False:
            reason = "ROBOT_STATE_UNKNOWN"
            await self._persist(tx, ChangeSet(replace(task, state="BLOCKED", reason_code=reason,
                                                      version=task.version + 1)))
            await tx.append_event(task.task_id, TaskEvent("dispatch_blocked", {"reason_code": reason}))
            return False
        if await self._occupy_session(tx, task, snapshot, session):
            return True
        await self._save_blocked(tx, task, PreflightBlocked("REVALIDATION_REQUIRED"), phase="dispatch")
        return False

    async def _occupy_session(self, tx, task, snapshot, session):
        allocation = await tx.claim_slot(self.store.deployment_id, task, snapshot)
        if (self.robot.session_for(task.customer_id, snapshot.robot_binding_id, snapshot.generation) is not session
                or (snapshot.valid_until and datetime.now(timezone.utc) >= snapshot.valid_until)
                or not session.try_occupy(allocation)):
            await tx.release_allocation(allocation)
            return False
        tx.on_rollback(session.release, allocation)
        return True

    async def _run_dispatch(self, original, command=None):
        try:
            if command is None:
                await self._dispatch_task(original)
            else:
                await self._send_command(original, command)
        except BaseException:
            # A cancelled socket write may have reached the robot. Keep uncertainty
            # and the allocation instead of retrying or declaring physical failure.
            async with self.store.system_unit_of_work() as tx:
                current = await self._reload_execution(tx, original, for_update=True)
                change = uncertain_execution(current, reason="SEND_INTERRUPTED", phase="write")
                if change.task != current:
                    await self._persist(tx, change)
                    await tx.append_event(current.task_id, TaskEvent("result_unknown", {"reason_code": "SEND_INTERRUPTED"}))
            raise

    async def _dispatch_task(self, task):
        async with self.store.system_unit_of_work() as tx:
            # Another dispatch may have finished after the scheduler's list read.
            task = await self._reload_execution(tx, task)
            if task.state not in {"READY", "QUEUED", "RUNNING"}:
                return
            if task.cancel_requested or task.advancement_stopped or task.result_disputed or task.plan is None or task.snapshot is None:
                return
            if inflight_commands(task):
                # Reports still update observations. Check them only when preparing
                # a new send; an in-flight command must wait for execution evidence.
                return
            context = TrustedContext(task.customer_id, task.actor_kind, task.actor_id)
            approvals = await tx.approvals(task)
        try:
            snapshot = await self.resources.snapshot(context, task.snapshot.robot_binding_id)
            check = await self._check_plan(
                task, context, task.plan, snapshot, "dispatch", approvals,
                require_fresh_approval=not plan_has_started(task),
            )
        except (PlanError, PreflightBlocked, DependencyUnavailable, PermissionError) as exc:
            await self._block_current(task, exc)
            return
        async with self.store.system_unit_of_work() as tx:
            current = await self._reload_execution(tx, task, for_update=True)
            if current.version != task.version or inflight_commands(current):
                return
            command = await self._prepare_checked_dispatch(tx, current, snapshot, check, approvals)
        if command:
            await self._send_command(current, command)

    async def _prepare_checked_dispatch(self, tx, task, snapshot, check, approvals):
        if check.authorization != "allow":
            started = any(item.dispatch_state not in {"PREPARED", "NOT_SENT"} for item in task.commands)
            state = "WAITING_APPROVAL" if check.authorization == "require_confirmation" and not started and not approvals else "BLOCKED"
            reason = "AUTHORIZATION_REQUIRED" if check.authorization == "require_confirmation" else "AUTHORIZATION_" + check.authorization.upper()
            await self._persist(tx, ChangeSet(replace(task, state=state, reason_code=reason,
                                                    version=task.version + 1), decisions=check.records))
            await tx.append_event(task.task_id, TaskEvent("dispatch_blocked", {"reason_code": reason}))
            await self._release_unstarted(tx, task)
            return
        if await self._abandon_if_disabled(tx, task):
            return
        binding = await tx.get_binding(task.customer_id, task.snapshot.robot_binding_id)
        reason = ""
        if binding is None or not binding["enabled"] or binding["isolation_reason"]:
            reason = "BINDING_ISOLATED"
        elif snapshot.binding_version and (binding["version"] != snapshot.binding_version
                                           or binding["connection_generation"] != snapshot.generation):
            reason = "REVALIDATION_REQUIRED"
        if reason:
            await self._persist(tx, ChangeSet(replace(task, state="BLOCKED", reason_code=reason,
                                                    version=task.version + 1)))
            await tx.append_event(task.task_id, TaskEvent("dispatch_blocked", {"reason_code": reason}))
            await self._release_unstarted(tx, task)
            return
        prepared = self.executor.prepare(task)
        if prepared.command is None:
            return
        allocation = await tx.task_allocation(task)
        if allocation is None:
            if not await self._claim_first_action(tx, task, snapshot):
                return
        elif allocation.robot_binding_id != snapshot.robot_binding_id or allocation.snapshot.generation != snapshot.generation:
            await self._abandon_task(tx, task, "COMMAND_CONNECTION_LOST")
            return
        session = self._execution_session(task)
        if session is None:
            await self._abandon_task(tx, task, "COMMAND_CONNECTION_LOST")
            return
        wire_args = dict(prepared.command.wire_args)
        if prepared.command.wire_skill == "vla_skill" and _keep_grippers_on_ready(binding, wire_args.get("skill_id")):
            wire_args["keep_grippers_on_ready"] = True
        command = replace(prepared.command, wire_args=wire_args, dispatch_state="DISPATCHING",
                          owner_run_id=self.ownership.run_id, dispatch_started_at=datetime.now(timezone.utc))
        running = replace(prepared.task, commands=task.commands + (command,),
                          reason_code="" if task.state == "QUEUED" else prepared.task.reason_code)
        if task.state != "RUNNING":
            await self._persist(tx, ChangeSet(running, decisions=check.records))
        else:
            tx.on_commit(session.record_execution, session.allocation, replace(running, version=task.version))
        return command

    async def _send_command(self, task, command):
        try:
            observation = (await self.robot.send(command) if await self.ownership.healthy()
                           else SendObservation(False, False, "OWNERSHIP_UNAVAILABLE", "runtime"))
        except (OSError, RuntimeError):
            observation = SendObservation(False, True, "SEND_INTERRUPTED")
        sent_at = datetime.now(timezone.utc)
        if observation is None:
            observation = SendObservation(False, True, "SEND_INTERRUPTED")
        async with self.store.system_unit_of_work() as tx:
            task = await self._reload_execution(tx, task, for_update=True)
            if await self._abandon_if_disabled(tx, task):
                task = await self._reload_execution(tx, task)
            stored = next((item for item in task.commands if item.command_id == command.command_id), None)
            if stored is None or stored.outcome in {"SUCCEEDED", "FAILED", "RESULT_UNKNOWN"}:
                return
            if observation.sent:
                session = self._execution_session(task)
                if session:
                    commands = tuple(replace(item, dispatch_state="SENT", sent_at=item.sent_at or sent_at) if item == stored else item
                                     for item in task.commands)
                    tx.on_commit(session.record_execution, session.allocation, replace(task, commands=commands))
                return
            if not observation.may_have_sent:
                updated = replace(stored, dispatch_state="NOT_SENT", outcome="NONE")
            else:
                updated = replace(stored, outcome="RESULT_UNKNOWN")
            commands = tuple(updated if item.command_id == command.command_id else item for item in task.commands)
            changed = replace(task, commands=commands, version=task.version + 1)
            pausing = task.state in EXECUTION_PAUSE_STATES and task.pause_command_id == command.command_id
            if pausing and not task.cancel_requested and not task.advancement_stopped:
                # A stop can win the final write gate. NOT_SENT proves this
                # target never started; an ambiguous send still needs a receipt.
                if updated.dispatch_state == "NOT_SENT":
                    changed = resolve_pause(changed)
                else:
                    changed = replace(changed, state="PAUSE_REQUESTED")
            else:
                reason = error_code(observation.reason_code, "SEND_FAILED" if observation.may_have_sent else "SEND_NOT_ATTEMPTED")
                state = task.state if task.state in (TERMINAL_TASK_STATES | {"CANCEL_REQUESTED"}) else "BLOCKED"
                changed = stop_task(replace(changed, state=state, reason_code=task.reason_code or reason),
                                    observation.readiness_failure or reason,
                                    source=observation.source, phase="write", command=updated)
            await self._persist(tx, ChangeSet(changed, updated))
            await tx.append_event(task.task_id, TaskEvent("send_observed", {
                "command_id": command.command_id, "dispatch_state": updated.dispatch_state,
                "sent": observation.sent, "may_have_sent": observation.may_have_sent,
                "reason_code": observation.reason_code}))
            if changed.state in TERMINAL_TASK_STATES or changed.advancement_stopped:
                await self._release_unstarted(tx, changed)
        return

    async def on_robot_event(self, event, *, received_execution=None):
        async with self.store.system_unit_of_work() as tx:
            binding = await tx.get_binding(event.customer_id, event.robot_binding_id)
            if binding is None:
                return
            if event.connection_generation != binding["connection_generation"] and received_execution is None:
                await tx.record_diagnostic(binding, event.connection_generation, event.event_id,
                                           {"cmd_id": event.cmd_id, "state": event.state, "reason": "STALE_CONNECTION"})
                return
            if not binding["enabled"]:
                await self._abandon_binding_tasks(tx, binding, "ROBOT_DISABLED")
            session = self.robot.session_for(event.customer_id, event.robot_binding_id, event.connection_generation)
            live = session.execution if session else None
            if binding["enabled"] and live and any(command.command_id == event.cmd_id for command in live.commands):
                task = await self._reload_execution(tx, live, for_update=True)
            else:
                # After release, late evidence still belongs to the original stored command.
                task = await tx.find_event_task(event)
            if task is None and received_execution and session is None:
                # The receipt arrived on the old authenticated socket before disconnection.
                previous = await tx.load_task(received_execution.task_id, for_update=True)
                if previous.version == received_execution.version and not is_abandoned(previous):
                    await self._abandon_task(tx, received_execution, "COMMAND_CONNECTION_LOST")
                    task = await tx.find_event_task(event)
                elif is_abandoned(previous) and previous.plan == received_execution.plan:
                    cmd = next((item for item in received_execution.commands if item.command_id == event.cmd_id), None)
                    if cmd is not None:
                        task = replace(previous, commands=previous.commands + (cmd,))
            if task is None:
                await tx.record_diagnostic(binding, event.connection_generation, event.event_id,
                                           {"cmd_id": event.cmd_id, "state": event.state, "reason": "UNKNOWN_COMMAND"})
                return
            if await tx.event_seen(event):
                return
            task = self._current_execution(task)
            if event.connection_generation != binding["connection_generation"] and not is_abandoned(task):
                return
            change = self.executor.apply_event(task, event, current_generation=event.connection_generation)
            if change.task == task:
                return
            confirmed = replace(change.command, dispatch_state="SENT",
                                sent_at=change.command.sent_at or event.received_at)
            if event.state in {"pending", "running"}:
                if session and session.execution and session.execution.task_id == task.task_id:
                    original = next(item for item in task.commands if item.command_id == event.cmd_id)
                    command = replace(confirmed, evidence_ids=original.evidence_ids)
                    commands = tuple(command if item.command_id == event.cmd_id else item for item in task.commands)
                    tx.on_commit(session.record_execution, session.allocation, replace(task, commands=commands))
                return
            confirmed = replace(confirmed, finished_at=confirmed.finished_at or event.received_at)
            commands = tuple(confirmed if item.command_id == event.cmd_id else item for item in change.task.commands)
            error = change.task.error
            if not task.error and error and error["code"] == "ACTION_FAILED":
                # Use the original send timestamp, before any fallback to receipt time.
                labels = task.snapshot.capability_labels if task.snapshot else {}
                error = {**error, **action_failure_details(change.command, event),
                         "robot_id": binding.get("wire_robot_id") or event.robot_binding_id,
                         "action_description": step_description(confirmed.wire_skill, confirmed.wire_args, labels)}
            change = replace(change, task=replace(change.task, commands=commands, error=error), command=confirmed)
            await self._persist(tx, change)
            await tx.append_event(task.task_id, TaskEvent("robot_feedback", {"command_id": event.cmd_id,
                                                                          "state": change.task.state}))
            if change.command and change.command.evidence_conflict and not is_abandoned(task):
                # A contradictory result belongs to this command only. Do not isolate
                # the whole robot, because later readiness reports can be valid and
                # unrelated commands must remain schedulable.
                await tx.append_event(task.task_id, TaskEvent("result_conflict", {
                    "reason_code": "EVIDENCE_CONFLICT", "command_id": change.command.command_id}))
            if change.task.state in TERMINAL_TASK_STATES and is_abandoned(change.task):
                await self._release_allocation(tx, task)
            elif change.task.state in TERMINAL_TASK_STATES or change.task.advancement_stopped:
                await self._release_unstarted(tx, change.task)
            return await self.view_in_transaction(tx, change.task)

    async def _block_current(self, original, reason, *, resume_phase="", phase="dispatch"):
        async with self.store.system_unit_of_work() as tx:
            task = await self._reload_execution(tx, original, for_update=True)
            if await self._abandon_if_disabled(tx, task):
                return
            if task.version != original.version:
                return
            await self._save_blocked(tx, task, reason, phase=phase)

    async def _save_blocked(self, tx, task, reason, *, phase):
        code = error_code(reason, "PLAN_INVALID" if isinstance(reason, PlanError) else "INTERNAL_ERROR")
        changed = stop_task(replace(task, state="BLOCKED", reason_code=code, version=task.version + 1),
                            reason, phase=phase, fallback=code)
        await self._persist(tx, ChangeSet(changed))
        await tx.append_event(task.task_id, TaskEvent("blocked", {"reason_code": code, "error_id": changed.error["error_id"]}))
        await self._release_unstarted(tx, task)

    def _plan_approval(self, context, task):
        ttl = getattr(self.policy, "approval_ttl_seconds", None)
        if ttl is None or ttl <= 0 or not self.policy.version:
            raise PreflightBlocked("APPROVAL_VALIDITY_UNAVAILABLE")
        now = datetime.now(timezone.utc)
        evidence = {"customer_id": task.customer_id, "plan_id": task.plan.plan_id, "plan_revision": task.plan.revision,
                    "scope": tuple(step.step_id for step in task.plan.steps), "approver_id": context.actor_id,
                    "policy_version": self.policy.version, "issued_at": now, "expires_at": now + timedelta(seconds=ttl),
                    "revoked_at": None}
        return Decision(str(uuid4()), "approval", "approve", self.policy.version, detail=evidence)

    async def decide(self, context, conversation_id, expected_version, decision, request_key, *,
                     expected_turn_id, plan_id):
        if not request_key:
            raise PlanError("IDEMPOTENCY_KEY_REQUIRED")
        if decision not in {"approve", "reject"}:
            raise PlanError("invalid approval decision")
        digest = sha256(json.dumps([conversation_id, expected_version, decision]).encode()).hexdigest()

        async def decision_target(tx, *, for_update=False):
            """Read the displayed turn and decide whether this is a replay of its saved request."""
            existing = await tx.get_request(context.customer_id, context.actor_id, request_key, "decide")
            task = await tx.load_task(expected_turn_id, for_update=for_update)
            if task.customer_id != context.customer_id or (task.conversation_id or task.task_id) != conversation_id:
                raise NotFoundError("object not found")
            if not await self.policy.can_approve(context, task):
                raise PermissionError("APPROVAL_DENIED")
            if existing and existing != (digest, expected_turn_id):
                raise ConflictError("request key content conflict")
            if task.plan is None or task.plan.plan_id != plan_id:
                raise ConflictError("plan version changed")
            if existing:
                return task, True
            if task.version != expected_version:
                raise ConflictError("task version changed")
            if not conversation_interaction(task)["can_decide"]:
                raise ConflictError("task does not await approval")
            return task, False

        async with self.store.system_unit_of_work() as tx:
            task, replay = await decision_target(tx)
            if replay:
                return await self.view_in_transaction(tx, task, context=context)
            approvals = await tx.approvals(task) if decision == "approve" else []
        records, failure = (), None
        try:
            if decision == "approve":
                approval = self._plan_approval(context, task)
                snapshot = await self.resources.snapshot(context, task.snapshot.robot_binding_id)
                check = await self._check_plan(task, context, task.plan, snapshot, "approval", approvals + [approval.detail])
                state = "READY" if check.authorization == "allow" else "BLOCKED"
                reason = "" if state == "READY" else "AUTHORIZATION_" + check.authorization.upper()
                records = check.records + (approval,)
            else:
                state, reason = "CANCELLED", "APPROVAL_REJECTED"
        except (PlanError, PreflightBlocked, DependencyUnavailable, PermissionError) as exc:
            failure = exc
            state, reason = "BLOCKED", error_code(exc, "PLAN_INVALID" if isinstance(exc, PlanError) else "INTERNAL_ERROR")
        async with self.store.system_unit_of_work() as tx:
            current, replay = await decision_target(tx, for_update=True)
            if replay:
                return await self.view_in_transaction(tx, current, context=context)
            changed = replace(current, state=state, reason_code=reason, version=current.version + 1)
            if failure is not None:
                changed = stop_task(changed, failure, phase="approval", fallback=reason)
            await tx.append_message(current.customer_id, current.conversation_id or current.task_id,
                                    current.task_id, "user", "user_text",
                                    "确认执行这个计划。" if decision == "approve" else "拒绝执行这个计划。",
                                    message_id=current.task_id + ":decision:" + request_key)
            saved = await self._persist(tx, ChangeSet(changed, decisions=records))
            if decision == "approve" and state == "READY":
                await tx.append_message(current.customer_id, current.conversation_id or current.task_id,
                                        current.task_id, "assistant", "assistant_text",
                                        "批准已受理，平台将按这个计划执行。",
                                        message_id=current.task_id + ":approved:" + current.plan.plan_id)
            await tx.put_request(context.customer_id, context.actor_id, request_key, digest, task.task_id, "decide")
            await tx.append_event(current.task_id, TaskEvent("decision", {"decision": decision, "state": state}))
            command = await self._admit_execution(tx, saved.task) if state == "READY" else None
            if command is None:
                return await self.view_in_transaction(tx, await tx.load_task(expected_turn_id), context=context)
        await self._wait_for_command_write(command)
        return await self.get_turn(context, conversation_id, expected_turn_id)

    async def on_robot_connected(self, binding, frame):
        async with self.store.system_unit_of_work() as tx:
            stored = await tx.get_binding(binding["customer_id"], binding["binding_id"])
            if stored is None or not stored["enabled"] or stored["wire_robot_id"] != frame["robot_id"]:
                raise PermissionError("robot binding unavailable")
            # A replacement may arrive before the old socket's disconnect cleanup.
            await self._abandon_binding_tasks(tx, stored, "COMMAND_CONNECTION_LOST")
            generation = await tx.activate_binding(stored)
            await self._isolate_untracked_execution(tx, stored, generation, frame)
        await self._cancel_invalid_planning()
        return generation

    async def _isolate_untracked_execution(self, tx, binding, generation, frame) -> bool:
        """Return True only when this report requires isolating the robot."""
        command_id = frame.get("busy_cmd_id") or ""
        if not command_id and frame.get("busy") is not True:
            return False

        session = self.robot.session_for(binding["customer_id"], binding["binding_id"], generation)
        if session and session.execution and any(
            session.owns_command(cmd) and (not command_id or cmd.command_id == command_id)
            for cmd in inflight_commands(session.execution)
        ):
            return False
        if await tx.has_inflight_command(binding, command_id):
            return False

        evidence_id = str(uuid4())
        await tx.record_diagnostic(binding, generation, evidence_id, {"reason": "UNTRACKED_EXECUTION", "busy_cmd_id": command_id})
        await tx.isolate_binding(binding, "UNTRACKED_EXECUTION", evidence_id)
        return True

    async def on_robot_observation(self, binding, generation, frame):
        async with self.store.system_unit_of_work() as tx:
            stored = await tx.get_binding(binding["customer_id"], binding["binding_id"])
            if stored is None or stored["connection_generation"] != generation:
                return
            if (stored["isolation_reason"] == "EVIDENCE_CONFLICT"
                    and frame.get("type") == "readiness"
                    and frame.get("nav_server_ready") is True
                    and ("brain_server_ready" not in frame
                         or (frame.get("brain_server_ready") is True
                             and frame.get("brain_engine") == "ready"))):
                await tx.clear_evidence_conflict_isolation(stored)
            if not stored["enabled"]:
                await self._abandon_binding_tasks(tx, binding, "ROBOT_DISABLED")
            elif await self._isolate_untracked_execution(tx, stored, generation, frame):
                for task in await tx.tasks_for_binding(binding, unfinished_only=True):
                    task = self._current_execution(task)
                    changed = replace(task, state="BLOCKED", reason_code="UNTRACKED_EXECUTION", version=task.version + 1)
                    await self._persist(tx, ChangeSet(changed))
                    await tx.append_event(task.task_id, TaskEvent("binding_isolated", {"reason_code": "UNTRACKED_EXECUTION"}))

    async def on_robot_disconnected(self, binding, generation, *, execution=None):
        async with self.store.system_unit_of_work() as tx:
            # Include an explicitly targeted submission that was committing when its session closed.
            stored = await tx.get_binding(binding["customer_id"], binding["binding_id"], for_update=True)
            if stored is None or stored["connection_generation"] != generation:
                return
            reason = "COMMAND_CONNECTION_LOST" if stored["enabled"] else "ROBOT_DISABLED"
            await self._abandon_binding_tasks(tx, binding, reason, execution=execution)
        await self._cancel_invalid_planning()

    async def _abandon_binding_tasks(self, tx, binding, reason, *, execution=None):
        for task in await tx.tasks_for_binding(binding, unfinished_only=True):
            if execution and task.task_id == execution.task_id and task.version == execution.version:
                task = execution
            await self._abandon_task(tx, task, reason)

    async def _abandon_disabled_tasks(self):
        # Scope by durable allocation or plan, never by the robot currently online.
        async with self.store.system_unit_of_work() as tx:
            for task_id in await tx.list_disabled_task_ids():
                task = await tx.load_task(task_id, for_update=True)
                await self._abandon_if_disabled(tx, task)

    async def _abandon_if_disabled(self, tx, task):
        if task.state in TERMINAL_TASK_STATES:
            return False
        allocation = await tx.task_allocation(task)
        binding_id = allocation.robot_binding_id if allocation else (task.snapshot.robot_binding_id if task.snapshot else None)
        if binding_id is None and task.state == "PLANNING":
            binding_id = task.planning_robot_id
        binding_id = binding_id or task.requested_robot_binding_id
        if binding_id is None:
            return False
        binding = await tx.get_binding(task.customer_id, binding_id)
        if binding is None or binding["enabled"]:
            return False
        await self._abandon_task(tx, task, "ROBOT_DISABLED")
        return True

    async def _abandon_task(self, tx, task, reason):
        """End one current task; keep evidence and release only its exact allocation."""
        if task.state in TERMINAL_TASK_STATES:
            return
        task = self._current_execution(task)
        uncertain = uncertain_execution(task).task
        ended = replace(uncertain, state="CANCELLED", reason_code=reason,
                        cancel_requested=True, resume_phase="", version=task.version + 1, error=task.error)
        payload = {"reason_code": reason}
        if reason == "RESTART_TASK_LOST" and task.plan:
            outcomes = step_outcomes_at_restart(task, has_allocation=await tx.task_allocation(task) is not None)
            payload["step_outcomes"] = outcomes
            ended = replace(ended, restart_step_outcomes=outcomes)
        ended = stop_task(ended, reason, source="runtime", phase="recovery")
        await self._persist(tx, ChangeSet(ended))
        await tx.append_event(task.task_id, TaskEvent("task_abandoned", payload))
        await self._release_allocation(tx, task)

    async def recover(self, deployment_id):
        # Startup must commit this before accepting requests, even with dispatch off.
        if self.ownership is not None and not await self.ownership.healthy():
            raise DependencyUnavailable("OWNERSHIP_UNAVAILABLE")
        async with self.store.system_unit_of_work() as tx:
            for original in await tx.list_tasks():
                task = await tx.load_task(original.task_id, for_update=True)
                await self._abandon_task(tx, task, "RESTART_TASK_LOST")

    async def expire_commands(self, deployment_id):
        if self.command_timeout_seconds is None:
            return
        expired = self.robot.expired_executions(self.command_timeout_seconds)
        if not expired:
            return
        async with self.store.system_unit_of_work() as tx:
            for original in expired:
                task = await self._reload_execution(tx, original, for_update=True)
                if not task.commands or task.commands[-1].command_id != original.commands[-1].command_id:
                    continue
                session = self._execution_session(task)
                if session and session.has_pending_result(task.commands[-1].command_id):
                    continue
                task_id = task.task_id
                change = uncertain_execution(task, reason="COMMAND_TIMEOUT", phase="timeout")
                if change.task != task:
                    await self._persist(tx, change)
                    await tx.append_event(task_id, TaskEvent("result_unknown", {"reason_code": "COMMAND_TIMEOUT"}))

    async def may_write(self, command):
        def denied(reason, source=""):
            failure = make_error(reason, source=source, phase="write")
            return SendObservation(False, False, failure["code"], failure["source"],
                                   readiness_failure=reason if isinstance(reason, ReadinessBlocked) else None)

        if not getattr(self.store, "write_available", True):
            return denied("PERSISTENCE_UNCONFIRMED")
        if self.ownership is None or not await self.ownership.healthy() or command.owner_run_id != self.ownership.run_id:
            return denied("OWNERSHIP_UNAVAILABLE")
        async with self.store.system_unit_of_work() as tx:
            try:
                session = self.robot.session_for(command.customer_id, command.robot_binding_id, command.dispatch_generation)
                task = await tx.load_task(command.task_id, for_update=True, live_task=session.execution if session else None)
            except NotFoundError:
                return denied("TASK_CHANGED")
            allocation = await tx.task_allocation(task)
            if task.customer_id != command.customer_id or allocation is None or (
                    allocation.customer_id, allocation.task_id, allocation.robot_binding_id) != (
                    command.customer_id, command.task_id, command.robot_binding_id):
                return denied("ALLOCATION_LOST")
            if task.advancement_stopped or task.cancel_requested or task.state in EXECUTION_PAUSE_STATES:
                return denied("TASK_CHANGED")
            approvals = await tx.approvals(task)
        context = TrustedContext(task.customer_id, task.actor_kind, task.actor_id)
        try:
            snapshot = await self.resources.snapshot(context, command.robot_binding_id)
            check = await self._check_plan(
                task, context, task.plan, snapshot, "write", approvals,
                require_fresh_approval=not plan_has_started(task, excluding=command.command_id),
            )
        except (PlanError, PreflightBlocked, DependencyUnavailable, PermissionError) as exc:
            return denied(exc)
        if check.authorization != "allow":
            return denied("AUTHORIZATION_" + check.authorization.upper())
        async with self.store.system_unit_of_work() as tx:
            current = await self._reload_execution(tx, task, for_update=True)
            if (current.version != task.version or current.cancel_requested or current.advancement_stopped
                    or current.state in EXECUTION_PAUSE_STATES):
                return denied("TASK_CHANGED")
            binding = await tx.get_binding(command.customer_id, command.robot_binding_id)
            if binding is None or not binding["enabled"] or binding["isolation_reason"]:
                return denied("BINDING_ISOLATED")
            if snapshot.binding_version and (binding["version"] != snapshot.binding_version
                                             or binding["connection_generation"] != snapshot.generation):
                return denied("REVALIDATION_REQUIRED")
            if snapshot.valid_until is not None and datetime.now(timezone.utc) >= snapshot.valid_until:
                return denied("RESOURCE_EXPIRED")
            latest_allocation = await tx.task_allocation(current)
            if latest_allocation is None or latest_allocation.allocation_id != allocation.allocation_id:
                return denied("ALLOCATION_LOST")
            latest = await tx.approvals(current)
            if latest != approvals:
                return denied("APPROVAL_CHANGED")
            if (check.records[-1].detail["base_result"] == "require_confirmation"
                    and not current.plan.approval_bypass and not any(approval_covers(
                    evidence, customer_id=task.customer_id, plan_id=task.plan.plan_id, revision=task.plan.revision,
                    scope=tuple(step.step_id for step in task.plan.steps), policy_version=self.policy.version,
                    now=datetime.now(timezone.utc), require_fresh=not plan_has_started(current, excluding=command.command_id))
                    for evidence in latest)):
                return denied("AUTHORIZATION_REQUIRED")
            if check.records[-1].rule_or_policy_version != self.policy.version:
                return denied("APPROVAL_CHANGED")
            if binding["connection_generation"] != command.dispatch_generation:
                return denied("CONNECTION_CHANGED")
            stored = next((item for item in current.commands if item.command_id == command.command_id), None)
            if (stored is None or stored.dispatch_state != "DISPATCHING"
                    or stored.outcome not in {"NONE", "RUNNING"} or current.state != "RUNNING"):
                return denied("COMMAND_NOT_DISPATCHABLE")
            return SendObservation(True, False)

    async def home_tasks(self, context):
        async with self.store.read_snapshot(context) as tx:
            rows = await tx.home_task_rows()
            # Rows already passed the shared customer/owner/robot visibility filter.
            views = {row["task_id"]: await self.view_in_transaction(tx, await tx.load_task(row["turn_id"], actor_scope=False)) for row in rows}
        result = []
        for row in rows:
            item = dict(row)
            labels = json.loads(item.pop("labels") or "{}")
            steps = json.loads(item.pop("steps") or "[]")
            item["plan_steps"] = [{"step_id": step["step_id"],
                                   "description": step_description(step["action"], step["args"], labels)}
                                  for step in steps]
            item.pop("commands")
            view = views[row["task_id"]]
            item["result_summary"] = view.result_summary
            item.update(error=view.error, advancement_stopped=view.advancement_stopped, cancel_result=view.cancel_result,
                        pause_step_id=view.pause_step_id, pause_command_id=view.pause_command_id,
                        pause_result=view.pause_result, skipped_steps=view.skipped_steps,
                        result_disputed=view.result_disputed,
                        allocation_robot_binding_id=view.allocation_robot_binding_id,
                        plan_robot_binding_id=view.plan_robot_binding_id, interaction=view.interaction)
            result.append(item)
        return result

    async def history(self, context, *, limit, before, changed_turns=None):
        async with self.store.read_snapshot(context) as tx:
            rows, state_counts = await tx.owner_history(limit + 1, before, changed_turns)
            # Keep the same visibility when adding persisted error details.
            page = rows[:limit]
            for row in page:
                task = self._current_execution(await tx.load_task(row["turn_id"], actor_scope=False))
                row.update(error=public_error(task), advancement_stopped=task.advancement_stopped,
                           cancel_result=task.cancel_result, result_summary=task_view(task).result_summary,
                           pause_step_id=task.pause_step_id, pause_command_id=task.pause_command_id,
                           pause_result=task.pause_result, skipped_steps=task.skipped_steps,
                           result_disputed=task.result_disputed, turn_seq=task.turn_seq,
                           interaction=await self.interaction(
                               context, task, has_allocation=row["allocation_robot_binding_id"] is not None))
        return {"tasks": page, "next_before": page[-1]["queue_seq"] if len(rows) > limit else None,
                "state_counts": state_counts}

    async def _can_view_task(self, context, tx, task):
        if task.customer_id != context.customer_id:
            return False
        if await tx.task_visible(task.conversation_id or task.task_id):
            return True
        return "approver" in context.roles and await self.policy.can_approve(context, task)

    async def get(self, context, task_id):
        async with self.store.unit_of_work(context) as tx:
            task = await tx.conversation_task(task_id, actor_scope=False, allow_empty=True)
            if task is None:
                if not await tx.task_visible(task_id):
                    raise NotFoundError(task_id)
                conversation = await tx.get_conversation(task_id, actor_scope=False)
                owner = TrustedContext(conversation["customer_id"], conversation["actor_kind"], conversation["actor_id"])
                return self.empty_conversation_view(task_id, can_message=await self.policy.can_control(context, owner))
            if not await self._can_view_task(context, tx, task):
                raise NotFoundError(task_id)
            return await self.view_in_transaction(tx, task)

    async def get_turn(self, context, task_id, turn_id):
        """Read one admitted turn, never the conversation's newer replacement."""
        async with self.store.unit_of_work(context) as tx:
            task = await tx.load_task(turn_id, actor_scope=False)
            if ((task.conversation_id or task.task_id) != task_id
                    or not await self._can_view_task(context, tx, task)):
                raise NotFoundError("object not found")
            return await self.view_in_transaction(tx, task)

    async def request_result(self, context, request_key):
        """Read an admission result using exactly the owner's original key."""
        if not request_key:
            raise PlanError("REQUEST_KEY_REQUIRED")
        async with self.store.unit_of_work(context) as tx:
            existing = await tx.find_request(context.customer_id, context.actor_id, request_key)
            if existing is None:
                return None
            task = await tx.load_task(existing[1], actor_scope=False)
            if not await self.policy.can_control(context, task):
                raise NotFoundError("object not found")
            return await self.view_in_transaction(tx, task)

    async def events(self, context, task_id, after):
        if after < 0:
            raise PlanError("invalid event cursor")
        async with self.store.unit_of_work(context) as tx:
            task = await tx.conversation_task(task_id, actor_scope=False)
            if not await self._can_view_task(context, tx, task):
                raise NotFoundError(task_id)
            events = await tx.task_events(task.task_id, after, 100)
        return {"events": events, "next_seq": events[-1]["seq"] if events else after}
