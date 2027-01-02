"""Customer-owned, immutable capability and environment documents."""

from datetime import datetime, timedelta, timezone
from collections.abc import Callable
import logging
from uuid import uuid4

from robot_agent.domain.models import ConflictError, ContextSnapshot, DependencyUnavailable, PlanError

from robot_agent.domain.models import CandidatePlan, CandidateStep
from robot_agent.domain.validation import ROBOT_ACTION_CATALOG, validate_plan
from robot_agent.ports import ConnectedRobots
from robot_agent.domain.models import RobotApprovalSettings, RobotDetail, RobotSummary, SkillRecord
from robot_agent.domain.robot_report import REPORT_FIELDS, RobotReportError, brain_skill_id, validate_report_value


_FRESHNESS_FIELDS = (
    "busy", "map", "nav_server_ready", "waypoint_names",
    "brain_server_ready", "brain_engine", "brain_skills",
)


def _validate_observations(observations):
    if not isinstance(observations, dict):
        raise RobotReportError("observations")
    for field, evidence in observations.items():
        if field not in REPORT_FIELDS:
            continue
        if not isinstance(evidence, dict) or not {"value", "received_at", "connection_generation"} <= evidence.keys():
            raise RobotReportError(field)
        validate_report_value(field, evidence["value"])
        if type(evidence["connection_generation"]) is not int or evidence["connection_generation"] < 0:
            raise RobotReportError(field + ".connection_generation")
        if not isinstance(evidence["received_at"], str):
            raise RobotReportError(field + ".received_at")
        try:
            instant = datetime.fromisoformat(evidence["received_at"])
        except ValueError:
            raise RobotReportError(field + ".received_at") from None
        if instant.tzinfo is None:
            raise RobotReportError(field + ".received_at")
        if field == "waypoint_names" and "reported_map" in evidence and evidence["reported_map"] is not None \
                and not isinstance(evidence["reported_map"], str):
            raise RobotReportError(field + ".reported_map")


def _waypoints_match_map(places, current_map):
    if "reported_map" in places:
        return places["reported_map"] == current_map["value"]
    # Old readiness frames stamped every field in a single report with the same time.
    return places["received_at"] == current_map["received_at"]


class Resources:
    def __init__(self, store, *, freshness_seconds, max_entries, use_reported_waypoints=False,
                 connected_robots: ConnectedRobots | None = None, missing_credentials=frozenset(),
                 reported_state: Callable[[str, str, int], dict] | None = None, max_plan_steps=None):
        self.max_plan_steps = max_plan_steps
        self.store = store
        self.freshness_seconds = freshness_seconds
        self.max_entries = max_entries
        self.use_reported_waypoints = use_reported_waypoints
        self.connected_robots = connected_robots
        self.reported_state = reported_state
        self.missing_credentials = frozenset(missing_credentials)

    @staticmethod
    def _approval_settings(context, binding):
        return RobotApprovalSettings(
            enabled=binding["approval_bypass"], version=binding["approval_bypass_version"],
            can_edit=context.actor_kind == "user" and "approver" in context.roles,
            updated_by=binding["approval_bypass_updated_by"], updated_at=binding["approval_bypass_updated_at"],
        )

    async def set_approval_bypass(self, context, binding_id, enabled, expected_version):
        if context.actor_kind != "user" or "approver" not in context.roles:
            raise PermissionError("ROBOT_APPROVAL_SETTINGS_DENIED")
        if type(enabled) is not bool or type(expected_version) is not int or expected_version < 1:
            raise PlanError("INVALID_ROBOT_APPROVAL_SETTINGS")
        async with self.store.system_unit_of_work() as tx:
            binding = await tx.get_binding(context.customer_id, binding_id)
            if binding is None:
                raise PermissionError("RESOURCE_BINDING_DENIED")
            updated = await tx.set_approval_bypass(context, binding_id, enabled, expected_version)
        logging.getLogger(__name__).info(
            "robot_approval_bypass_changed customer_id=%s binding_id=%s actor_id=%s enabled=%s version=%s",
            context.customer_id, binding_id, context.actor_id, enabled, updated["approval_bypass_version"],
        )
        return self._approval_settings(context, updated)

    @staticmethod
    def _skill_record(row):
        return SkillRecord(
            customer_id=row["customer_id"],
            skill_id=row["skill_id"],
            name=row["name"],
            description=row.get("description", ""),
            keep_grippers_on_ready=bool(row.get("keep_grippers_on_ready", False)),
            version=row["version"],
            updated_by=row.get("updated_by", ""),
            updated_at=row.get("updated_at"),
        )

    async def list_skills(self, context):
        async with self.store.system_unit_of_work() as tx:
            rows = await tx.list_skills(context.customer_id)
        return [self._skill_record(row) for row in rows]

    async def create_skill(self, context, skill_id, name, *, description="", keep_grippers_on_ready=False):
        if "maintainer" not in context.roles:
            raise PermissionError("SKILL_WRITE_DENIED")
        if (not isinstance(skill_id, str) or not skill_id.strip()
                or not isinstance(name, str) or not name.strip()
                or not isinstance(description, str)
                or type(keep_grippers_on_ready) is not bool):
            raise PlanError("INVALID_SKILL")
        skill_id = skill_id.strip()
        name = name.strip()
        description = description.strip()
        async with self.store.system_unit_of_work() as tx:
            created = await tx.create_skill(context, skill_id, name, description, keep_grippers_on_ready)
        logging.getLogger(__name__).info(
            "skill_created customer_id=%s actor_id=%s skill_id=%s keep_grippers_on_ready=%s",
            context.customer_id, context.actor_id, skill_id, keep_grippers_on_ready,
        )
        return self._skill_record(created)

    async def update_skill(self, context, skill_id, *, name, description="", keep_grippers_on_ready=False,
                           expected_version):
        if "maintainer" not in context.roles:
            raise PermissionError("SKILL_WRITE_DENIED")
        if (not isinstance(skill_id, str) or not skill_id.strip()
                or not isinstance(name, str) or not name.strip()
                or not isinstance(description, str)
                or type(keep_grippers_on_ready) is not bool
                or type(expected_version) is not int or expected_version < 1):
            raise PlanError("INVALID_SKILL")
        skill_id = skill_id.strip()
        name = name.strip()
        description = description.strip()
        async with self.store.system_unit_of_work() as tx:
            updated = await tx.update_skill(
                context, skill_id, name, description, keep_grippers_on_ready, expected_version)
        logging.getLogger(__name__).info(
            "skill_updated customer_id=%s actor_id=%s skill_id=%s keep_grippers_on_ready=%s version=%s",
            context.customer_id, context.actor_id, skill_id, keep_grippers_on_ready, updated["version"],
        )
        return self._skill_record(updated)

    async def delete_skill(self, context, skill_id, *, expected_version=None):
        if "maintainer" not in context.roles:
            raise PermissionError("SKILL_WRITE_DENIED")
        if not isinstance(skill_id, str) or not skill_id.strip():
            raise PlanError("INVALID_SKILL")
        if expected_version is not None and (type(expected_version) is not int or expected_version < 1):
            raise PlanError("INVALID_SKILL")
        skill_id = skill_id.strip()
        async with self.store.system_unit_of_work() as tx:
            deleted = await tx.delete_skill(context, skill_id, expected_version)
        logging.getLogger(__name__).info(
            "skill_deleted customer_id=%s actor_id=%s skill_id=%s",
            context.customer_id, context.actor_id, skill_id,
        )
        return {"skill_id": skill_id, "deleted": deleted}

    async def put(self, context, binding_id, kind, entries, source_refs, *, base_version=None):
        if "maintainer" not in context.roles:
            raise PermissionError("RESOURCE_WRITE_DENIED")
        if kind != "environment" or not isinstance(entries, dict) or not entries or len(entries) > self.max_entries:
            raise PlanError("invalid resource entries")
        if any(not isinstance(key, str) or not key or not isinstance(value, str) or not value.strip()
               for key, value in entries.items()) or not source_refs or any(not isinstance(ref, str) or not ref for ref in source_refs):
            raise PlanError("resource labels and provenance required")
        async with self.store.system_unit_of_work() as tx:
            binding = await tx.get_binding(context.customer_id, binding_id)
            if binding is None:
                raise PermissionError("RESOURCE_BINDING_DENIED")
            current = await tx.current_resource(context.customer_id, binding_id, kind)
            if base_version is not None and base_version != (current["revision"] if current else 0):
                raise ConflictError("resource version changed")
            return await tx.put_resource(context, binding_id, kind, entries, source_refs)

    async def _default_binding(self, tx, context):
        """Compatibility for the old single-robot resource endpoints only."""
        bindings = await tx.customer_bindings(context.customer_id)
        if len(bindings) != 1:
            raise DependencyUnavailable("ROBOT_BINDING_UNAVAILABLE")
        return bindings[0]

    async def read(self, context, kind, binding_id=None):
        async with self.store.system_unit_of_work() as tx:
            binding = await self._default_binding(tx, context) if binding_id is None else await tx.get_binding(context.customer_id, binding_id)
            if binding is None:
                raise PermissionError("RESOURCE_BINDING_DENIED")
            return await tx.current_resource(context.customer_id, binding["binding_id"], kind)

    async def binding_for(self, context):
        async with self.store.system_unit_of_work() as tx:
            return (await self._default_binding(tx, context))["binding_id"]

    async def online_robot_details(self, context):
        if self.connected_robots is None:
            return []
        connections = self.connected_robots(context.customer_id)
        snapshots = []
        unavailable = []
        for binding_id, generation in connections.items():
            try:
                snapshot = await self.snapshot(context, binding_id)
            except DependencyUnavailable as exc:
                if not isinstance(exc, RobotReportError) and exc.reason not in {
                    "ROBOT_BINDING_UNAVAILABLE", "ROBOT_DISABLED", "ROBOT_ISOLATED"
                }:
                    raise
                unavailable.append(exc)
                continue
            if self._report_expired(snapshot.readiness_evidence, snapshot.generation, datetime.now(timezone.utc)):
                continue
            if snapshot.generation == generation:
                snapshots.append(snapshot)
        # Database reads yield control: a connection may have disappeared or been replaced.
        current = self.connected_robots(context.customer_id)
        if not snapshots and unavailable:
            raise unavailable[0]
        return [snapshot for snapshot in snapshots
                if current.get(snapshot.robot_binding_id) == snapshot.generation]

    async def snapshot(self, context, binding_id=None):
        async with self.store.system_unit_of_work() as tx:
            if binding_id is None:
                binding = await self._default_binding(tx, context)
            else:
                binding = await tx.get_binding(context.customer_id, binding_id)
            if binding is None:
                raise DependencyUnavailable("ROBOT_BINDING_UNAVAILABLE")
            if not binding["enabled"]:
                raise DependencyUnavailable("ROBOT_DISABLED", source="resources")
            if binding["isolation_reason"]:
                raise DependencyUnavailable("ROBOT_ISOLATED", source="resources")
            return await self.snapshot_for_binding(tx, context, binding)

    def _report_expired(self, observations, generation, now):
        if not isinstance(observations, dict):
            return False
        timestamps = []
        for field in _FRESHNESS_FIELDS:
            evidence = observations.get(field)
            if not isinstance(evidence, dict) or evidence.get("connection_generation") != generation:
                continue
            raw = evidence.get("received_at")
            if isinstance(raw, str):
                try:
                    timestamps.append(datetime.fromisoformat(raw))
                except ValueError:
                    continue
        if not timestamps:
            return False
        return (now - max(timestamps)).total_seconds() > self.freshness_seconds

    def _current_report(self, context, binding):
        if self.reported_state is None:
            return {}
        return self.reported_state(context.customer_id, binding["binding_id"], binding["connection_generation"])

    async def _snapshot(self, context, binding, environment, skills_catalog, *, observations=None):
        generation = binding["connection_generation"]
        if observations is None:
            observations = self._current_report(context, binding)
        _validate_observations(observations)
        now = datetime.now(timezone.utc)

        def fresh(field):
            evidence = observations.get(field)
            if not isinstance(evidence, dict) or evidence.get("connection_generation") != generation:
                return None
            instant = datetime.fromisoformat(evidence["received_at"])
            return evidence.get("value") if 0 <= (now - instant).total_seconds() <= self.freshness_seconds else None

        connected_ev = observations.get("connected", {})
        connected = (connected_ev.get("value") is True
                     and connected_ev.get("connection_generation") == generation
                     and not self._report_expired(observations, generation, now))
        declaration = observations.get("skills", {})
        skills = frozenset(declaration.get("value", ())) if connected and not binding["isolation_reason"] \
            and declaration.get("connection_generation") == generation else frozenset()
        waypoints, skill_refs = {}, {}
        names = fresh("waypoint_names")
        environment_labels = environment["entries"] if environment else {}
        if self.use_reported_waypoints:
            map_name = fresh("map")
            if (connected and not binding["isolation_reason"] and isinstance(map_name, str) and map_name.strip()
                    and isinstance(names, list) and names):
                if _waypoints_match_map(observations["waypoint_names"], observations["map"]):
                    for name in names:
                        if isinstance(name, str) and name.strip():
                            waypoints[name] = f"robot-waypoint:{binding['binding_id']}:{generation}:{map_name}:{name}"
            environment_labels = {name: environment_labels[name] for name in waypoints if name in environment_labels}
        elif environment:
            for name in names or ():
                if isinstance(name, str) and name in environment["entries"]:
                    waypoints[name] = f"environment:{binding['binding_id']}:{environment['revision']}:{name}"
        skills_by_id = {row["skill_id"]: row for row in (skills_catalog or ())}
        if skills_by_id:
            for item in fresh("brain_skills") or ():
                identifier = brain_skill_id(item)
                skill = skills_by_id.get(identifier)
                if isinstance(identifier, str) and skill is not None:
                    skill_refs[identifier] = f"skill:{context.customer_id}:{identifier}"
        readiness = {field: fresh(field) for field in ("nav_server_ready", "brain_server_ready", "brain_engine", "busy")
                     if fresh(field) is not None}
        deadline_fields = tuple(readiness) + ("waypoint_names", "brain_skills")
        if self.use_reported_waypoints and waypoints:
            deadline_fields += ("map",)
        deadlines = [datetime.fromisoformat(observations[field]["received_at"]) + timedelta(seconds=self.freshness_seconds)
                     for field in deadline_fields if fresh(field) is not None]
        capability_labels = {row["skill_id"]: row["name"] for row in (skills_catalog or ())}
        return ContextSnapshot(context.customer_id, binding["binding_id"], generation, skills, waypoints, skill_refs,
                               readiness, str(uuid4()), frozenset(binding["allowed_capabilities"]), observations,
                               capability_labels, environment_labels, binding["version"],
                               min(deadlines) if deadlines else None,
                               captured_at=now.isoformat(), freshness_seconds=self.freshness_seconds)

    async def snapshot_for_binding(self, tx, context, binding):
        environment = await tx.current_resource(context.customer_id, binding["binding_id"], "environment")
        skills_catalog = await tx.list_skills(context.customer_id)
        return await self._snapshot(context, binding, environment, skills_catalog)

    async def robot_workflows(self, context, binding_id):
        async with self.store.system_unit_of_work() as tx:
            if await tx.get_binding(context.customer_id, binding_id) is None:
                raise PermissionError("RESOURCE_BINDING_DENIED")
            return await tx.list_robot_workflows(context.customer_id, binding_id)

    async def save_workflow(self, context, binding_id, workflow_id, name, steps, expected_version):
        name = name.strip()
        if not name or not steps:
            raise PlanError("请填写方案名称并至少确认一个动作。")
        if self.max_plan_steps is not None and len(steps) > self.max_plan_steps:
            raise PlanError(f"工作流最多允许 {self.max_plan_steps} 步。")
        async with self.store.system_unit_of_work() as tx:
            binding = await tx.get_binding(context.customer_id, binding_id)
            if binding is None:
                raise PermissionError("RESOURCE_BINDING_DENIED")
            online = self.connected_robots(context.customer_id) if self.connected_robots else {}
            if (not binding["enabled"] or binding["isolation_reason"]
                    or online.get(binding_id) != binding["connection_generation"]):
                raise PlanError("当前无法核实这台机器人的可用动作，请刷新机器人资料。")
            snapshot = await self.snapshot_for_binding(tx, context, binding)
            for index, step in enumerate(steps, 1):
                action = step["action"]
                target = CandidateStep(str(index), action, step["args"], ())
                try:
                    validate_plan(CandidatePlan("plan", (target,)), snapshot, ROBOT_ACTION_CATALOG)
                    if (action == "move_to" and "motion" in target.args
                            and snapshot.readiness.get("nav_server_ready") is not True):
                        raise PlanError("MOTION_UNAVAILABLE")
                except PlanError as exc:
                    message = {"WAYPOINT_UNVERIFIED": "地点已不可用", "SKILL_UNVERIFIED": "技能已不可用",
                               "MOTION_UNAVAILABLE": "原地旋转暂不可用",
                               "ACTION_UNSUPPORTED": "动作不受该机器人支持"}.get(exc.reason, "动作参数无效")
                    raise PlanError(f"第 {index} 步的{message}，请重新选择。") from None
            return await tx.save_robot_workflow(context.customer_id, binding_id, workflow_id or str(uuid4()),
                                                name, steps, expected_version)

    async def list_robots(self, context):
        async with self.store.system_unit_of_work() as tx:
            return [item.robot for item in await self.fleet_details(tx, context)]

    async def fleet_details(self, tx, context, binding_ids=None):
        if binding_ids is None:
            bindings = await tx.customer_bindings(context.customer_id, include_disabled=True)
        else:
            bindings = []
            for binding_id in sorted(binding_ids):
                binding = await tx.get_binding(context.customer_id, binding_id)
                if binding is not None:
                    bindings.append(binding)
        return [await self._robot_detail(tx, context, row) for row in bindings]

    async def robot_detail(self, context, binding_id):
        async with self.store.system_unit_of_work() as tx:
            binding = await tx.get_binding(context.customer_id, binding_id)
            if binding is None:
                raise PermissionError("RESOURCE_BINDING_DENIED")
            return await self._robot_detail(tx, context, binding)

    async def _robot_detail(self, tx, context, binding):
        binding_id = binding["binding_id"]
        environment = await tx.current_resource(context.customer_id, binding_id, "environment")
        skills_catalog = await tx.list_skills(context.customer_id)
        capability = (
            {
                "entries": {row["skill_id"]: row["name"] for row in skills_catalog},
                "skills": [
                    {
                        "skill_id": row["skill_id"],
                        "name": row["name"],
                        "description": row.get("description", ""),
                        "keep_grippers_on_ready": bool(row.get("keep_grippers_on_ready", False)),
                        "version": row["version"],
                    }
                    for row in skills_catalog
                ],
            }
            if skills_catalog else None
        )
        issues = []
        if not binding["enabled"]:
            issues.append("DISABLED")
        if binding["isolation_reason"]:
            issues.append("ISOLATED")
        if (context.customer_id, binding_id) in self.missing_credentials:
            issues.append("CREDENTIAL_MISSING")
        snapshot = None
        last_report = {}
        observations = self._current_report(context, binding)
        # Registration seeds the current session's report; disconnect removes it.
        connected = bool(observations) if self.reported_state is not None else (
            self.connected_robots is not None
            and self.connected_robots(context.customer_id).get(binding_id) == binding["connection_generation"])
        if connected and self._report_expired(observations, binding["connection_generation"], datetime.now(timezone.utc)):
            connected = False
        try:
            snapshot = await self._snapshot(context, binding, environment, skills_catalog, observations=observations)
            last_report = {key: value for key, value in snapshot.readiness_evidence.items() if key in REPORT_FIELDS}
        except RobotReportError:
            issues.append("REPORT_INVALID")
        if not connected:
            issues.append("OFFLINE")
        if issues:
            snapshot = None
        summary = RobotSummary(binding_id, binding["wire_robot_id"], binding["enabled"], connected,
                               binding["isolation_reason"], binding["connection_generation"], tuple(issues))
        return RobotDetail(summary, snapshot, last_report, environment, capability,
                           self._approval_settings(context, binding))
