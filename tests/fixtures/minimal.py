"""Explicit P0 substitutes. Not importable from production adapters or app assembly."""

from contextlib import ExitStack, asynccontextmanager
from copy import deepcopy
import asyncio
from uuid import uuid4

from robot_agent.application.task_service import TaskService
from robot_agent.domain.transitions import TERMINAL_TASK_STATES, inflight_commands
from robot_agent.domain.models import ActionCatalog, CandidatePlan, ConflictError, ContextSnapshot, RobotAllocation, SendObservation


class MemoryTestStore:
    def __init__(self):
        self.tasks = {}
        self.conversations = {}
        self.messages = {}
        self.request_keys = {}
        self.slots = {}
        self.deployment_id = "test-deployment"
        self.events = []
        self.decisions = []
        self.robot_events = {}
        self.context = None
        self.lock = asyncio.Lock()

    @asynccontextmanager
    async def unit_of_work(self, context):
        async with self.lock:
            backup = deepcopy((self.tasks, self.conversations, self.messages, self.request_keys,
                               self.slots, self.events, self.decisions, self.robot_events))
            prev_context = self.context
            self.context = context
            with ExitStack() as rollback:
                committed = ExitStack()
                self.on_rollback, self.on_commit = rollback.callback, committed.callback
                try:
                    yield self
                except BaseException:
                    (self.tasks, self.conversations, self.messages, self.request_keys,
                     self.slots, self.events, self.decisions, self.robot_events) = backup
                    raise
                finally:
                    self.context = prev_context
                rollback.pop_all()
                committed.close()

    def system_unit_of_work(self):
        return self.unit_of_work(None)

    async def create_conversation(self, customer_id, conversation_id, actor_kind, actor_id):
        self.conversations.setdefault(
            (customer_id, conversation_id),
            {"customer_id": customer_id, "conversation_id": conversation_id,
             "actor_kind": actor_kind, "actor_id": actor_id},
        )

    async def get_conversation(self, conversation_id, *, for_update=False, actor_scope=True):
        for (cid, conv_id), row in self.conversations.items():
            if conv_id == conversation_id:
                if self.context is not None and cid != self.context.customer_id:
                    continue
                return deepcopy(row)
        return None

    async def conversation_task(self, conversation_id, *, for_update=False, actor_scope=True, allow_empty=False):
        matching = [t for t in self.tasks.values()
                    if (t.conversation_id or t.task_id) == conversation_id
                    and (self.context is None or t.customer_id == self.context.customer_id)]
        if matching:
            latest = max(matching, key=lambda t: t.turn_seq or 1)
            return deepcopy(latest)
        if allow_empty:
            return None
        from robot_agent.domain.models import NotFoundError
        raise NotFoundError("object not found")

    async def task_visible(self, task_id):
        if self.context is None:
            return True
        conv = await self.get_conversation(task_id)
        if conv is not None:
            return conv["customer_id"] == self.context.customer_id
        task = self.tasks.get(task_id)
        return task is not None and task.customer_id == self.context.customer_id

    async def conversation_turns(self, customer_id, conversation_id):
        return [deepcopy(t) for t in self.tasks.values()
                if t.customer_id == customer_id and (t.conversation_id or t.task_id) == conversation_id]

    async def conversation_messages(self, first, second=None):
        if second is None:
            conversation_id = first
            customer_id = self.context.customer_id if self.context is not None else None
            if customer_id is not None:
                return deepcopy(self.messages.get((customer_id, conversation_id), []))
            for (_, conv_id), bucket in self.messages.items():
                if conv_id == conversation_id:
                    return deepcopy(bucket)
            return []
        return deepcopy(self.messages.get((first, second), []))

    async def append_message(self, customer_id, conversation_id, turn_id, role, message_kind, content, *,
                             request_key=None, message_id=None):
        bucket = self.messages.setdefault((customer_id, conversation_id), [])
        message_id = message_id or str(uuid4())
        if any(m["message_id"] == message_id for m in bucket):
            return message_id
        bucket.append({
            "message_id": message_id, "turn_id": turn_id, "seq": len(bucket) + 1,
            "role": role, "message_kind": message_kind, "content": content, "request_key": request_key,
        })
        return message_id

    async def mark_llm_output_invalid(self, customer_id, llm_call_id, task_id):
        pass

    async def insert_task(self, task):
        conv_id = task.conversation_id or task.task_id
        await self.create_conversation(task.customer_id, conv_id, task.actor_kind, task.actor_id)
        self.tasks[task.task_id] = deepcopy(task)

    async def load_task(self, task_id, *, for_update=False, actor_scope=True, live_task=None):
        if live_task is not None and live_task.version == self.tasks[task_id].version:
            return live_task
        return deepcopy(self.tasks[task_id])

    async def save_task(self, task):
        self.tasks[task.task_id] = deepcopy(task)

    async def apply_changes(self, changes):
        await self.save_task(changes.task)
        self.decisions.extend(deepcopy(changes.decisions))
        if changes.event:
            self.robot_events[changes.event.event_id] = deepcopy(changes.event)

    async def event_seen(self, event):
        return event.event_id in self.robot_events

    async def append_event(self, task_id, value):
        self.events.append((task_id, deepcopy(value)))

    async def find_event_task(self, event):
        return next((deepcopy(task) for task in self.tasks.values() if task.customer_id == event.customer_id
                     and any(command.command_id == event.cmd_id for command in task.commands)), None)

    async def get_binding(self, customer_id, binding_id, *, for_update=False):
        if customer_id == "test-customer" and binding_id == "test-binding":
            return {"customer_id": customer_id, "binding_id": binding_id, "enabled": True,
                    "isolation_reason": "", "connection_generation": 1,
                    "approval_bypass": False, "approval_bypass_version": 0}
        return None

    async def list_skills(self, customer_id):
        return []

    async def get_skill(self, customer_id, skill_id):
        return None

    async def record_diagnostic(self, binding, generation, event_id, frame):
        pass

    async def has_inflight_command(self, binding, command_id):
        return any(cmd.customer_id == binding["customer_id"] and cmd.robot_binding_id == binding["binding_id"]
                   and (not command_id or cmd.command_id == command_id)
                   for task in self.tasks.values() for cmd in inflight_commands(task))

    async def tasks_for_binding(self, binding, *, unfinished_only=False):
        return [deepcopy(task) for task in self.tasks.values() if task.customer_id == binding["customer_id"]
                and (not unfinished_only or task.state not in TERMINAL_TASK_STATES)
                and ((task.snapshot and task.snapshot.robot_binding_id == binding["binding_id"])
                     or (task.state == "PLANNING" and task.planning_robot_id == binding["binding_id"]))]

    async def has_earlier_dispatch(self, task, binding_id):
        for previous in self.tasks.values():
            if previous.task_id == task.task_id:
                break
            if (previous.customer_id == task.customer_id and previous.state in {"QUEUED", "READY"}
                    and previous.plan and previous.snapshot.robot_binding_id == binding_id
                    and not (previous.cancel_requested or previous.result_disputed or previous.advancement_stopped)):
                return True
        return False

    async def list_tasks(self):
        return deepcopy(list(self.tasks.values()))

    async def list_pending_task_ids(self):
        return [task.task_id for task in self.tasks.values()
                if task.state in {"RECEIVED", "QUEUED"} and task.plan is None]

    async def list_dispatch_tasks(self):
        return [deepcopy(task) for task in self.tasks.values()
                if task.state in {"READY", "QUEUED", "RUNNING"} and task.plan and task.snapshot
                and not (task.cancel_requested or task.result_disputed or task.advancement_stopped)]

    async def list_disabled_task_ids(self):
        disabled = []
        for task in self.tasks.values():
            if task.state in TERMINAL_TASK_STATES:
                continue
            binding_id = await self.task_allocation_binding(task)
            if not binding_id and task.snapshot:
                binding_id = task.snapshot.robot_binding_id
            if not binding_id and task.state == "PLANNING":
                binding_id = task.planning_robot_id
            binding_id = binding_id or task.requested_robot_binding_id
            if binding_id:
                binding = await self.get_binding(task.customer_id, binding_id)
                if binding and not binding["enabled"]:
                    disabled.append(task.task_id)
        return disabled

    async def get_request(self, customer_id, actor_id, key, operation="submit"):
        return self.request_keys.get((customer_id, actor_id, operation, key))

    async def put_request(self, customer_id, actor_id, key, digest, task_id, operation="submit"):
        self.request_keys[customer_id, actor_id, operation, key] = (digest, task_id)

    async def approvals(self, task):
        return [dict(decision.detail) for decision in self.decisions if decision.kind == "approval"
                and decision.detail["plan_id"] == task.plan.plan_id]

    @property
    def slot(self):
        assert len(self.slots) <= 1, "single-robot test used for a multi-robot case"
        return next(iter(self.slots.values()), None)

    async def task_allocation_binding(self, task):
        allocation = await self.task_allocation(task)
        return allocation.robot_binding_id if allocation else None

    async def allocation_holders(self, customer_id, binding_ids):
        return {binding: self.slots[customer_id, binding].task_id for binding in binding_ids
                if (customer_id, binding) in self.slots}

    async def allocations(self, customer_id):
        return {binding: deepcopy(value) for (customer, binding), value in self.slots.items() if customer == customer_id}

    async def task_allocation(self, task):
        return next((deepcopy(value) for value in self.slots.values()
                     if value.customer_id == task.customer_id and value.task_id == task.task_id), None)

    async def claim_slot(self, deployment_id, task, snapshot):
        key = (task.customer_id, snapshot.robot_binding_id)
        if key in self.slots or await self.task_allocation(task) or snapshot.customer_id != task.customer_id:
            raise ConflictError("allocation scope or occupied robot")
        allocation = RobotAllocation(task.customer_id, task.task_id, snapshot.robot_binding_id, snapshot, str(uuid4()))
        self.slots[key] = allocation
        return allocation

    async def release_allocation(self, allocation):
        key = (allocation.customer_id, allocation.robot_binding_id)
        if self.slots.get(key) == allocation:
            del self.slots[key]


class TestPlanner:
    def __init__(self, value):
        self.value = value

    async def plan(self, goal, answers, snapshot):
        return CandidatePlan.from_dict(deepcopy(self.value))


class TestRobot:
    def connected_robots(self, customer_id):
        return {"test-binding": 1} if customer_id == "test-customer" else {}

    def __init__(self):
        from robot_agent.adapters.dlv0 import RobotSession
        self.sent = []
        self.session = RobotSession({}, 1, self.send, observations={"busy": {"value": False}})

    def session_for(self, customer_id, binding_id, generation):
        if self.connected_robots(customer_id).get(binding_id) == generation:
            return self.session
        return None

    execution_session_for = session_for

    def expired_executions(self, timeout):
        from time import monotonic
        started = self.session.dispatch_started_at
        return [self.session.execution] if started is not None and started <= monotonic() - timeout else []

    async def send(self, command):
        self.sent.append(deepcopy(command))
        return SendObservation(True)

    async def cancel(self, command):
        return SendObservation(True)


class TestResources:
    async def list_robots(self, context):
        from robot_agent.domain.models import RobotSummary
        return [RobotSummary("test-binding", "test-robot", True, True, "", 1)]

    async def robot_detail(self, context, binding_id):
        from robot_agent.domain.models import RobotDetail
        return RobotDetail((await self.list_robots(context))[0], await self.snapshot(context, binding_id), {}, None, None)

    async def fleet_details(self, tx, context, binding_ids=None):
        if binding_ids is not None and "test-binding" not in binding_ids:
            return []
        return [await self.robot_detail(context, "test-binding")]

    async def online_robot_details(self, context):
        return [await self.snapshot(context)]

    async def snapshot(self, context, binding_id=None):
        binding = None
        if getattr(self, "store", None) is not None:
            async with self.store.system_unit_of_work() as tx:
                binding = await tx.get_binding(context.customer_id, binding_id or "test-binding")
        return await self.snapshot_for_binding(None, context, binding)

    async def snapshot_for_binding(self, tx, context, binding):
        generation = binding["connection_generation"] if binding else 1
        return ContextSnapshot(
            customer_id=context.customer_id, robot_binding_id="test-binding", generation=generation,
            skills=frozenset({"move_to", "vla_skill"}),
            waypoints={"test-table": "environment:v1:table"},
            brain_skills={"test-pick": "capabilities:v1:pick"},
            readiness={"busy": False, "nav_server_ready": True, "brain_server_ready": True, "brain_engine": "ready"},
            snapshot_id="test-snapshot", allowed_actions=frozenset({"move_to", "vla_skill"}),
        )


class TestPolicy:
    version = "test-policy:v1"
    approval_ttl_seconds = 300

    async def can_approve(self, context, task):
        return context.customer_id == task.customer_id

    async def can_control(self, context, task):
        return ((context.customer_id, context.actor_kind, context.actor_id)
                == (task.customer_id, task.actor_kind, task.actor_id))

    async def can_cancel(self, context, task):
        return await self.can_control(context, task)

    def __init__(self, result):
        self.result = result

    async def evaluate(self, context, plan, approvals):
        return self.result


class TestQueuePolicy:
    """Fixture-only ordering; not a product-policy default."""

    def order(self, tasks):
        return list(tasks)


class TestOwnership:
    run_id = "test-owner-run"

    async def healthy(self):
        return True


def build_service(plan=None, policy_result="allow"):
    if plan is None:
        plan = {"outcome": "plan", "steps": [
            {"step_id": "s1", "action": "move_to", "args": {"location": "test-table"}, "depends_on": []},
            {"step_id": "s2", "action": "vla_skill", "args": {"skill_id": "test-pick"}, "depends_on": ["s1"]},
        ]}
    store, robot = MemoryTestStore(), TestRobot()
    service = TaskService(
        store=store, planner=TestPlanner(plan), robot=robot, resources=TestResources(),
        policy=TestPolicy(policy_result),
        catalog=ActionCatalog({"move_to": ("location",), "vla_skill": ("skill_id",)}),
        queue_policy=TestQueuePolicy(), ownership=TestOwnership(),
    )
    return service, robot, store
