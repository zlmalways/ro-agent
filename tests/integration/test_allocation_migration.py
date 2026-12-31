"""Upgrade populated legacy v7/v8 schemas to the current schema cleanly."""
from hashlib import sha256
import json
import os
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest

from robot_agent.adapters.postgres import PostgresStore
from robot_agent.domain.models import ContextSnapshot, TrustedContext


pytestmark = pytest.mark.integration
USER = TrustedContext('test-customer', 'user', 'test-user')


async def _apply_migrations_before(pool, stop_version):
    await pool.execute('CREATE TABLE ra_schema_migrations(version integer PRIMARY KEY, checksum text NOT NULL)')
    for path in sorted((Path(__file__).parents[2] / 'db/migrations').glob('*.sql')):
        version = int(path.name.split('_')[0])
        if version >= stop_version:
            break
        sql = path.read_text(encoding='utf-8')
        await pool.execute(sql)
        await pool.execute('INSERT INTO ra_schema_migrations VALUES($1,$2)', version, sha256(sql.encode()).hexdigest())


async def test_populated_v7_upgrade_preserves_history_and_migrates_to_latest(postgres_store):
    schema = 'ra_upgrade_' + uuid4().hex
    await postgres_store.pool.execute(f'CREATE SCHEMA "{schema}"')
    pool = await asyncpg.create_pool(os.environ['RO_AGENT_TEST_DSN'], min_size=1, max_size=3,
                                    server_settings={'search_path': schema})
    store = PostgresStore(pool, deployment_id='test-deployment')
    try:
        await _apply_migrations_before(pool, 8)
        await pool.execute("""INSERT INTO ra_robot_bindings(customer_id,binding_id,wire_robot_id,enabled,
            allowed_capabilities,connection_generation) VALUES('test-customer','test-binding','test-robot',true,
            ARRAY['move_to','vla_skill'],1)""")
        snapshot_json = json.dumps({
            "customer_id": "test-customer", "robot_binding_id": "test-binding", "generation": 1,
            "skills": ["move_to"], "waypoints": {"test-table": "ref"}, "brain_skills": {},
            "readiness": {"nav_server_ready": True}, "snapshot_id": "snap-v7",
            "allowed_actions": ["move_to"], "readiness_evidence": {},
            "capability_labels": {}, "environment_labels": {}, "binding_version": 1, "valid_until": None,
        })
        await pool.execute("""INSERT INTO ra_tasks(customer_id,task_id,actor_kind,actor_id,goal_text,state,reason_code,version,unit_id)
            VALUES('test-customer','old-task','user','test-user','去桌边','RUNNING','',2,'old-unit')""")
        await pool.execute("""INSERT INTO ra_plans(customer_id,plan_id,task_id,revision,steps,snapshot)
            VALUES('test-customer','old-plan','old-task',1,'[]'::jsonb,$1::jsonb)""", snapshot_json)
        await pool.execute("UPDATE ra_tasks SET active_plan_id='old-plan' WHERE task_id='old-task'")
        await pool.execute("""INSERT INTO ra_units(customer_id,unit_id,task_id,plan_id,binding_id,state,version)
            VALUES('test-customer','old-unit','old-task','old-plan','test-binding','ACTIVE',1)""")
        await pool.execute("""INSERT INTO ra_execution_guard(deployment_id,customer_id,task_id,unit_id,binding_id,state)
            VALUES('test-deployment','test-customer','old-task','old-unit','test-binding','ACTIVE')""")

        await store.migrate()
        await store.migrate()  # Re-running the startup upgrade is idempotent.
        total_migrations = len(list((Path(__file__).parents[2] / 'db/migrations').glob('*.sql')))
        assert await pool.fetchval('SELECT count(*) FROM ra_schema_migrations') == total_migrations
        assert await pool.fetchval("SELECT goal_text FROM ra_tasks WHERE task_id='old-task'") == '去桌边'
        assert await pool.fetchval("SELECT conversation_id FROM ra_tasks WHERE task_id='old-task'") == 'old-task'
        assert await pool.fetchval("SELECT binding_id FROM ra_execution_guard WHERE task_id='old-task'") == 'test-binding'

        await pool.execute("""INSERT INTO ra_robot_bindings(customer_id,binding_id,wire_robot_id,enabled)
            VALUES('other-customer','foreign-binding','foreign-robot',true)""")
        with pytest.raises(asyncpg.ForeignKeyViolationError):
            await pool.execute("UPDATE ra_execution_guard SET binding_id='foreign-binding'")
        assert await pool.fetchval('SELECT binding_id FROM ra_execution_guard') == 'test-binding'
    finally:
        await pool.close()
        await postgres_store.pool.execute(f'DROP SCHEMA "{schema}" CASCADE')


async def test_v8_upgrade_preserves_active_allocation_to_latest(postgres_store):
    schema = 'ra_upgrade_' + uuid4().hex
    await postgres_store.pool.execute(f'CREATE SCHEMA "{schema}"')
    pool = await asyncpg.create_pool(os.environ['RO_AGENT_TEST_DSN'], min_size=1, max_size=3,
                                    server_settings={'search_path': schema})
    store = PostgresStore(pool, deployment_id='test-deployment')
    try:
        await _apply_migrations_before(pool, 9)
        await pool.execute("""INSERT INTO ra_robot_bindings(customer_id,binding_id,wire_robot_id,enabled,
            allowed_capabilities,connection_generation) VALUES('test-customer','test-binding','test-robot',true,
            ARRAY['move_to','vla_skill'],1)""")
        snapshot_json = json.dumps({
            "customer_id": "test-customer", "robot_binding_id": "test-binding", "generation": 1,
            "skills": ["move_to"], "waypoints": {"test-table": "ref"}, "brain_skills": {},
            "readiness": {"nav_server_ready": True}, "snapshot_id": "snap-v8",
            "allowed_actions": ["move_to"], "readiness_evidence": {},
            "capability_labels": {}, "environment_labels": {}, "binding_version": 1, "valid_until": None,
        })
        await pool.execute("""INSERT INTO ra_tasks(customer_id,task_id,actor_kind,actor_id,goal_text,state,reason_code,version,unit_id)
            VALUES('test-customer','v8-task','user','test-user','去桌边','RUNNING','',2,'v8-unit')""")
        await pool.execute("""INSERT INTO ra_execution_guard(deployment_id,customer_id,task_id,unit_id,binding_id,state,allocation_snapshot)
            VALUES('test-deployment','test-customer','v8-task','v8-unit','test-binding','ACTIVE',$1::jsonb)""", snapshot_json)

        await store.migrate()
        assert await pool.fetchval("SELECT binding_id FROM ra_execution_guard WHERE task_id='v8-task'") == 'test-binding'
        assert await pool.fetchval("SELECT conversation_id FROM ra_tasks WHERE task_id='v8-task'") == 'v8-task'
    finally:
        await pool.close()
        await postgres_store.pool.execute(f'DROP SCHEMA "{schema}" CASCADE')
