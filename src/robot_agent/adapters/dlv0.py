"""Authenticated dlv/0 transport."""

import asyncio
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import logging

import asyncpg
from time import monotonic
from uuid import uuid4

from robot_agent.domain.models import PlanError, RobotAllocation, RobotEvent, SendObservation, Task
from robot_agent.domain.robot_report import record_observations
from robot_agent.protocol.dlv0_schema import cancel_frame, command_frame, parse_frame


log = logging.getLogger(__name__)
_STORAGE_ERRORS = (asyncpg.PostgresError, asyncpg.InterfaceError, asyncpg.InternalClientError, OSError)


@dataclass(eq=False)
class RobotSession:
    binding: dict
    generation: int
    send: object
    observations: dict = field(default_factory=dict, repr=False)
    allocation: RobotAllocation | None = field(default=None, repr=False)

    execution: Task | None = field(default=None, repr=False)
    dispatch_started_at: float | None = None

    pending_results: dict = field(default_factory=dict, repr=False)

    def has_pending_result(self, command_id):
        return any(key[0] == command_id for key in self.pending_results)

    def record_execution(self, allocation, task):
        if self.allocation is not allocation or task.task_id != allocation.task_id:
            return
        previous = self.execution
        if previous and previous.version > task.version:
            return
        current = task.commands[-1] if task.commands else None
        if (current is None or current.dispatch_state not in {"DISPATCHING", "SENT"}
                or current.outcome not in {"NONE", "RUNNING"}):
            self.dispatch_started_at = None
        elif (self.dispatch_started_at is None or previous is None or not previous.commands
                or previous.commands[-1].command_id != current.command_id):
            self.dispatch_started_at = monotonic()
        self.execution = task

    def try_occupy(self, allocation):
        if (self.allocation is not None or self.generation != allocation.snapshot.generation
                or self.observations.get("busy", {}).get("value") is not False):
            return False
        self.allocation = allocation
        return True

    def owns_command(self, command):
        return (self.allocation is not None
                and self.allocation.task_id == command.task_id
                and self.allocation.customer_id == command.customer_id
                and self.allocation.robot_binding_id == command.robot_binding_id
                and self.generation == command.dispatch_generation)

    def release(self, allocation):
        if self.allocation and self.allocation.allocation_id == allocation.allocation_id:
            self.allocation = None
            self.execution = None
            self.dispatch_started_at = None


class Dlv0Robot:
    def __init__(self, *, service, write_gate, max_frame_bytes, fleet_updates=None):
        self.fleet_updates = fleet_updates
        self.service = service
        self.write_gate = write_gate
        self.max_frame_bytes = max_frame_bytes
        self.sessions = {}
        self.write_locks = {}
        self.cleanup_jobs = set()
        self.disconnecting = {}

    def _notify_fleet(self, customer_id, binding_id):
        if self.fleet_updates is not None:
            self.fleet_updates.notify(customer_id, binding_id)

    def _write_lock(self, customer_id, binding_id):
        # Registration/replacement, writes and unregister share one lock per robot.
        # Retain it while the adapter lives so an old waiter cannot use another lock.
        return self.write_locks.setdefault((customer_id, binding_id), asyncio.Lock())

    def connected_robots(self, customer_id):
        """Copy public connection coordinates, never credentials or send handles."""
        return {binding_id: session.generation
                for (customer, binding_id), session in self.sessions.items() if customer == customer_id}

    def session_for(self, customer_id, binding_id, generation):
        session = self.sessions.get((customer_id, binding_id))
        return session if session and session.generation == generation else None

    def execution_session_for(self, customer_id, binding_id, generation):
        # Keep in-flight evidence until cleanup commits. Only sessions in self.sessions can send.
        session = self.sessions.get((customer_id, binding_id)) or self.disconnecting.get((customer_id, binding_id))
        return session if session and session.generation == generation else None

    def expired_executions(self, timeout):
        cutoff = monotonic() - timeout
        return [session.execution for session in self.sessions.values()
                if session.execution and session.dispatch_started_at is not None
                and session.dispatch_started_at <= cutoff
                and not session.has_pending_result(session.execution.commands[-1].command_id)]

    def reported_state(self, customer_id, binding_id, generation):
        session = self.sessions.get((customer_id, binding_id))
        if session is None or session.generation != generation:
            return {}
        # Planning keeps its own copy even if a later report replaces the map or skills.
        return deepcopy(session.observations)

    def _bounded_frame(self, frame):
        if len(json.dumps(frame).encode()) > self.max_frame_bytes:
            raise PlanError("robot frame size exceeded")
        return parse_frame(frame)

    async def register(self, binding, frame, send):
        frame = self._bounded_frame(frame)
        if frame["type"] != "hello" or frame["robot_id"] != binding["wire_robot_id"]:
            raise PermissionError("robot_id mismatch")
        received_at = datetime.now(timezone.utc)
        async with self._write_lock(binding["customer_id"], binding["binding_id"]):
            key = (binding["customer_id"], binding["binding_id"])
            pending = self.disconnecting.get(key)
            if pending is not None:
                await self._finish_disconnect(key, pending)
            generation = await self.service.on_robot_connected(binding, frame)
            session = RobotSession(dict(binding), generation, send)
            record_observations(session.observations, generation, {**frame, "connected": True}, received_at)
            self.sessions[key] = session
            self._notify_fleet(*key)
            return session

    async def handle(self, session, frame):
        key = (session.binding["customer_id"], session.binding["binding_id"])
        if self.sessions.get(key) is not session:
            return
        frame = self._bounded_frame(frame)
        if frame["type"] == "cmd_status":
            event = RobotEvent(str(uuid4()), key[0], key[1], session.generation, frame["cmd_id"], frame["state"],
                               details={field: frame[field] for field in ("detail", "error_code") if field in frame})
            live = session.execution
            if (event.state in {"succeeded", "failed"} and live
                    and any(item.command_id == event.cmd_id for item in live.commands)):
                key = (event.cmd_id, event.state)
                if key not in session.pending_results:
                    retrying = bool(session.pending_results)
                    session.pending_results[key] = (event, live)
                    if not retrying:
                        try:
                            await self._flush_results(session)
                        except _STORAGE_ERRORS:
                            log.warning("robot result save pending task=%s command=%s", live.task_id, event.cmd_id,
                                        exc_info=True)
                            job = asyncio.create_task(self._retry_results(session))
                            self.cleanup_jobs.add(job)
                            job.add_done_callback(self.cleanup_jobs.discard)
            else:
                await self.service.on_robot_event(event)
        elif frame["type"] in {"readiness", "telemetry", "hello"}:
            if frame["type"] == "hello" and frame["robot_id"] != session.binding["wire_robot_id"]:
                raise PermissionError("robot_id mismatch")
            received_at = datetime.now(timezone.utc)
            await self.service.on_robot_observation(session.binding, session.generation, frame)
            if self.sessions.get(key) is session:
                record_observations(session.observations, session.generation, frame, received_at)
                self._notify_fleet(*key)

    async def _flush_results(self, session):
        while session.pending_results:
            key = next(iter(session.pending_results))
            event, execution = session.pending_results[key]
            await self.service.on_robot_event(event, received_execution=execution)
            del session.pending_results[key]

    async def _retry_results(self, session):
        delay = 0.25
        while session.pending_results:
            await asyncio.sleep(delay)
            try:
                await self._flush_results(session)
            except _STORAGE_ERRORS:
                delay = min(5, delay * 2)
            else:
                log.info("pending robot results saved robot=%s generation=%s",
                         session.binding["binding_id"], session.generation)

    async def send(self, command):
        if self.write_gate is None or not await self.write_gate.healthy():
            return SendObservation(False, False, "OWNERSHIP_UNAVAILABLE", "runtime")
        async with self._write_lock(command.customer_id, command.robot_binding_id):
            if not await self.write_gate.healthy():
                return SendObservation(False, False, "OWNERSHIP_UNAVAILABLE", "runtime")
            session = self.sessions.get((command.customer_id, command.robot_binding_id))
            if session is None or session.generation != command.dispatch_generation:
                return SendObservation(False, False, "ROBOT_DISCONNECTED")
            permission = await self.service.may_write(command)
            if not permission:
                return permission if isinstance(permission, SendObservation) else SendObservation(False, False, "SEND_NOT_ATTEMPTED")
            if not session.owns_command(command):
                return SendObservation(False, False, "ALLOCATION_LOST", "runtime")
            frame = command_frame(command)
            try:
                await session.send(frame)
            except (OSError, RuntimeError):
                return SendObservation(False, True, "SEND_FAILED")
            return SendObservation(True)

    async def unregister(self, session):
        async with self._write_lock(session.binding["customer_id"], session.binding["binding_id"]):
            key = (session.binding["customer_id"], session.binding["binding_id"])
            if self.sessions.get(key) is session:
                del self.sessions[key]
                self._notify_fleet(*key)
                self.disconnecting[key] = session
                try:
                    await self._finish_disconnect(key, session)
                except _STORAGE_ERRORS:
                    log.warning("disconnect cleanup pending customer=%s robot=%s generation=%s", *key,
                                session.generation, exc_info=True)
                    job = asyncio.create_task(self._retry_disconnect(key, session))
                    self.cleanup_jobs.add(job)
                    job.add_done_callback(self.cleanup_jobs.discard)

    async def _finish_disconnect(self, key, session):
        # Called under the robot's write lock. Reconnect and retry cannot finish different sessions together.
        await self.service.on_robot_disconnected(session.binding, session.generation, execution=session.execution)
        del self.disconnecting[key]

    async def _retry_disconnect(self, key, session):
        delay = 1
        while True:
            await asyncio.sleep(delay)
            async with self._write_lock(*key):
                if self.disconnecting.get(key) is not session:
                    return
                try:
                    await self._finish_disconnect(key, session)
                except _STORAGE_ERRORS:
                    delay = min(delay * 2, 30)
                    continue
                log.info("disconnect cleanup finished customer=%s robot=%s generation=%s", *key, session.generation)
                return

    async def close(self):
        # On process shutdown the next startup recovers all unfinished tasks.
        jobs = list(self.cleanup_jobs)
        for job in jobs:
            job.cancel()
        if jobs:
            await asyncio.gather(*jobs, return_exceptions=True)

    async def cancel(self, command):
        if self.write_gate is None or not await self.write_gate.healthy():
            return SendObservation(False, False, "OWNERSHIP_UNAVAILABLE", "runtime")
        async with self._write_lock(command.customer_id, command.robot_binding_id):
            if not await self.write_gate.healthy():
                return SendObservation(False, False, "OWNERSHIP_UNAVAILABLE", "runtime")
            session = self.sessions.get((command.customer_id, command.robot_binding_id))
            if session is None or session.generation != command.dispatch_generation:
                return SendObservation(False, False, "ROBOT_DISCONNECTED")
            if not session.owns_command(command):
                return SendObservation(False, False, "ALLOCATION_LOST", "runtime")
            current = session.execution.commands[-1] if session.execution and session.execution.commands else None
            if current is None or current.command_id != command.command_id or current.outcome in {"SUCCEEDED", "FAILED"}:
                return SendObservation(False, False, "CURRENT_ACTION_CHANGED", "runtime")
            try:
                await session.send(cancel_frame(command.command_id))
            except (OSError, RuntimeError):
                return SendObservation(False, True, "SEND_FAILED")
            return SendObservation(True)
