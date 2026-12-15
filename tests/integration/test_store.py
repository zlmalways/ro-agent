"""Storage isolation and deduplication, against a real PostgreSQL server."""
from tests.fixtures.submission import submit_and_plan

import asyncio
from dataclasses import replace

import asyncpg
import pytest

from robot_agent.domain.models import (
    ConflictError, ContextSnapshot, NotFoundError, Plan, Task, TaskInput, TrustedContext,
)


pytestmark = pytest.mark.integration
CONTEXT = TrustedContext("test-customer", "user", "test-user")
INPUT = TaskInput("req-1", "web", "test: fetch cup", "")


async def _store_task(tx, name, state, *, planned_for=None, requested=None, **flags):
    task = Task(name, CONTEXT.customer_id, "user", CONTEXT.actor_id, "test", unit_id=name,
                requested_robot_binding_id=requested)
    await tx.insert_task(task)
    if planned_for:
        snapshot = ContextSnapshot(task.customer_id, planned_for, 1, frozenset(), {}, {}, {}, name, frozenset())
        task = replace(task, plan=Plan(name, 1, (), name), snapshot=snapshot)
    task = replace(task, state=state, version=2, **flags)
    await tx.save_task(task)
    return task


async def test_pending_and_dispatch_queries_preserve_submission_order(postgres_store):
    async with postgres_store.system_unit_of_work() as tx:
        await _store_task(tx, "z-new", "RECEIVED")
        await _store_task(tx, "z-waiting", "QUEUED", planned_for="test-binding")
        await _store_task(tx, "a-needs-plan", "QUEUED")
        await _store_task(tx, "planning", "PLANNING")
        for state in ("READY", "RUNNING", "WAITING_APPROVAL", "WAITING_START", "PAUSED",
                      "BLOCKED", "SUCCEEDED", "FAILED", "CANCELLED"):
            await _store_task(tx, state, state, planned_for="test-binding")
        for flag in ("cancel_requested", "result_disputed", "advancement_stopped"):
            await _store_task(tx, flag, "RUNNING", planned_for="test-binding", **{flag: True})

    async with postgres_store.system_unit_of_work() as tx:
        assert await tx.list_pending_task_ids() == ["z-new", "a-needs-plan"]
        assert not tx.loaded_versions
        tasks = await tx.list_dispatch_tasks()
        assert [task.task_id for task in tasks] == ["z-waiting", "READY", "RUNNING"]
        assert set(tx.loaded_versions) == {task.task_id for task in tasks}


async def test_disabled_query_uses_current_robot_and_excludes_finished_tasks(postgres_store):
    async with postgres_store.system_unit_of_work() as tx:
        await tx.connection.execute("""
            INSERT INTO ra_robot_bindings (customer_id, binding_id, wire_robot_id, enabled)
            VALUES ('test-customer', 'off', 'robot-off', false),
                   ('other-customer', 'test-binding', 'other-robot', false)""")
        await _store_task(tx, "requested", "RECEIVED", requested="off")
        await _store_task(tx, "planning", "PLANNING", planning_robot_id="off", planning_generation=1)
        await _store_task(tx, "approval", "WAITING_APPROVAL", planned_for="off")
        await _store_task(tx, "other-target", "QUEUED", planned_for="test-binding", requested="off")
        await _store_task(tx, "unassigned", "QUEUED")
        for state in ("REPLIED", "SUCCEEDED", "FAILED", "CANCELLED"):
            await _store_task(tx, state, state, requested="off")
        await _store_task(tx, "skipped", "COMPLETED_WITH_SKIPS", requested="off", skipped_steps=("s1",))
        held = await _store_task(tx, "held", "RUNNING", planned_for="test-binding")
        await tx.claim_slot(postgres_store.deployment_id, held, replace(held.snapshot, robot_binding_id="off"))

    async with postgres_store.system_unit_of_work() as tx:
        assert await tx.list_disabled_task_ids() == ["requested", "planning", "approval", "held"]
        assert not tx.loaded_versions


async def test_queue_queries_skip_large_finished_history_with_generic_plans(postgres_store):
    async with postgres_store.system_unit_of_work() as tx:
        conn = tx.connection
        await _store_task(tx, "pending", "RECEIVED", requested="test-binding")
        await conn.execute("""
            INSERT INTO ra_tasks (customer_id, task_id, conversation_id, turn_seq, actor_kind, actor_id,
                                  goal_text, state, version, unit_id)
            SELECT 'test-customer', 'old-' || n, 'pending', n + 1, 'user', 'test-user',
                   'TEST history', 'SUCCEEDED', 1, 'unit-' || n
            FROM generate_series(1, 5000) n""")
        await conn.execute("UPDATE ra_robot_bindings SET enabled=false WHERE binding_id='test-binding'")
        await conn.execute("ANALYZE ra_tasks")
        await conn.execute("SET LOCAL plan_cache_mode = force_generic_plan")
        queries = []
        with conn.query_logger(queries.append):
            assert await tx.list_pending_task_ids() == ["pending"]
            assert await tx.list_disabled_task_ids() == ["pending"]
            await asyncio.sleep(0)  # asyncpg schedules query-log callbacks on the event loop.
        assert len(queries) == 2
        for query in queries:
            plan = await conn.fetch("EXPLAIN (COSTS OFF) " + query.query, *query.args)
            assert any("ra_unfinished_queue" in line[0] for line in plan), plan


async def test_binding_cleanup_locks_and_loads_only_unfinished_tasks(postgres_store):
    binding = {"customer_id": CONTEXT.customer_id, "binding_id": "test-binding"}
    async with postgres_store.system_unit_of_work() as tx:
        for state in ("REPLIED", "SUCCEEDED", "FAILED", "CANCELLED"):
            await _store_task(tx, state, state, planned_for="test-binding")
        await _store_task(tx, "skipped", "COMPLETED_WITH_SKIPS", planned_for="test-binding", skipped_steps=("s1",))
        await _store_task(tx, "queued", "QUEUED", requested="test-binding")
        await _store_task(tx, "planning", "PLANNING", planning_robot_id="test-binding", planning_generation=1)
        await _store_task(tx, "approval", "WAITING_APPROVAL", planned_for="test-binding")
        await _store_task(tx, "unassigned", "QUEUED")

    async with postgres_store.system_unit_of_work() as tx:
        tasks = await tx.tasks_for_binding(binding, unfinished_only=True)
        assert [task.task_id for task in tasks] == ["approval", "planning", "queued"]
        assert set(tx.loaded_versions) == {"approval", "planning", "queued"}
        # A second connection can still lock the finished rows while cleanup is in progress.
        rows = await postgres_store.pool.fetch("""
            SELECT task_id FROM ra_tasks WHERE task_id IN ('REPLIED','SUCCEEDED','FAILED','CANCELLED','skipped')
            FOR UPDATE NOWAIT""")
        assert len(rows) == 5

    async with postgres_store.system_unit_of_work() as tx:
        assert len(await tx.tasks_for_binding(binding)) == 8


async def test_request_key_idempotency(persisted_service, postgres_store):
    service, robot = persisted_service
    first = await submit_and_plan(service, CONTEXT, INPUT, "same-key")
    repeated = await submit_and_plan(service, CONTEXT, replace(INPUT, request_id="req-2"), "same-key")
    assert repeated.task_id == first.task_id
    assert repeated.plan_id == first.plan_id
    assert await postgres_store.pool.fetchval("SELECT count(*) FROM ra_tasks") == 1
    with pytest.raises(ConflictError):
        await submit_and_plan(service, CONTEXT, replace(INPUT, text="other request"), "same-key")
    assert robot.sent == []


async def test_request_digest_includes_channel(persisted_service):
    service, _ = persisted_service
    await submit_and_plan(service, CONTEXT, INPUT, "key")
    with pytest.raises(ConflictError):
        await submit_and_plan(service, CONTEXT, replace(INPUT, channel="robot"), "key")


async def test_concurrent_request_key_creates_one_task(persisted_service, postgres_store):
    service, _ = persisted_service
    first, second = await asyncio.gather(submit_and_plan(service, CONTEXT, INPUT, "key"),
                                        submit_and_plan(service, CONTEXT, INPUT, "key"))
    assert first.task_id == second.task_id
    assert await postgres_store.pool.fetchval("SELECT count(*) FROM ra_tasks") == 1
    assert await postgres_store.pool.fetchval("SELECT count(*) FROM ra_request_keys") == 1


async def test_cross_customer_fk_rejected(postgres_store):
    task = Task("task-a", "customer-a", "user", "user-a", "test", unit_id="unit-a")
    async with postgres_store.unit_of_work(TrustedContext("customer-a", "user", "user-a")) as tx:
        await tx.insert_task(task)
    with pytest.raises(asyncpg.ForeignKeyViolationError):
        await postgres_store.pool.execute("""
            INSERT INTO ra_plans (customer_id, plan_id, task_id, revision, steps, snapshot)
            VALUES ('customer-b', 'plan-b', 'task-a', 1, '[]', '{}')
        """)
    with pytest.raises(asyncpg.ForeignKeyViolationError):
        await postgres_store.pool.execute("""
            INSERT INTO ra_request_keys (customer_id, actor_id, operation, key, request_digest, result_ref)
            VALUES ('customer-b', 'user-b', 'submit', 'key', 'digest', 'task-a')
        """)


async def test_store_hides_other_customer_and_actor(persisted_service, postgres_store):
    service, _ = persisted_service
    view = await submit_and_plan(service, CONTEXT, INPUT, "key")
    for stranger in (TrustedContext("other", "user", "test-user"),
                     TrustedContext("test-customer", "user", "other-user")):
        async with postgres_store.unit_of_work(stranger) as tx:
            with pytest.raises(NotFoundError):
                await tx.load_task(view.task_id)


async def test_version_condition_rejects_stale_update(persisted_service, postgres_store):
    service, _ = persisted_service
    view = await submit_and_plan(service, CONTEXT, INPUT, "key")
    async with postgres_store.unit_of_work(CONTEXT) as tx:
        original = await tx.load_task(view.task_id)
    async with postgres_store.unit_of_work(CONTEXT) as tx:
        await tx.save_task(replace(original, reason_code="first", version=original.version + 1),
                           expected_version=original.version)
    async with postgres_store.unit_of_work(CONTEXT) as tx:
        with pytest.raises(ConflictError):
            await tx.save_task(replace(original, reason_code="stale", version=original.version + 1),
                               expected_version=original.version)
    assert (await service.get(CONTEXT, view.task_id)).reason_code == "first"


async def test_plan_version_cannot_be_overwritten(persisted_service, postgres_store):
    service, _ = persisted_service
    view = await submit_and_plan(service, CONTEXT, INPUT, "key")
    async with postgres_store.unit_of_work(CONTEXT) as tx:
        task = await tx.load_task(view.task_id)
        changed_step = replace(task.plan.steps[0], args={"location": "different-target"})
        mutated = replace(task, plan=replace(task.plan, steps=(changed_step,) + task.plan.steps[1:]),
                          version=task.version + 1)
        with pytest.raises(ConflictError):
            await tx.save_task(mutated, expected_version=task.version)
    async with postgres_store.unit_of_work(CONTEXT) as tx:
        assert (await tx.load_task(view.task_id)).plan.steps[0].args == {"location": "test-table"}


async def test_adoption_persists_plan_decisions_and_event(persisted_service, postgres_store):
    service, _ = persisted_service
    view = await submit_and_plan(service, CONTEXT, INPUT, "key")
    rows = await postgres_store.pool.fetch("SELECT kind, result FROM ra_decisions ORDER BY kind")
    assert {(row["kind"], row["result"]) for row in rows} == {("validation", "valid"), ("authorization", "allow")}
    events = await postgres_store.pool.fetch("SELECT seq, task_version FROM ra_task_events ORDER BY seq")
    assert [row["seq"] for row in events] == [1, 2, 3]
    assert events[-1]["task_version"] == view.version
