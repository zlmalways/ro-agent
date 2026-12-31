"""Step 27: two real WS connections, local HTTP model, production allocation/dispatch/storage."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import json

import pytest
from websockets.asyncio.client import connect

from tests.acceptance.helpers import add_b, platform, task_until

pytestmark=pytest.mark.integration


@asynccontextmanager
async def robot_with_report(web, base, *, name, token, binding, place, busy):
    async with connect(base + '/api/voice/robot/ws?robot_id=' + name, additional_headers={'x-robot-token': token}, proxy=None) as ws:
        await ws.recv()
        await ws.send(json.dumps(dict(type='hello', robot_id=name, skills=['move_to'])))
        await ws.recv()
        frame = dict(type='readiness', map='模拟地图-' + name, waypoint_names=[place], nav_server_ready=True)
        if busy is not None:
            frame['busy'] = busy
        await ws.send(json.dumps(frame))
        async with asyncio.timeout(4):
            while not ((await web.get('/api/robot-agent/robots/' + binding)).json().get('snapshot') or {}).get('waypoints'):
                await asyncio.sleep(0.01)
        yield ws


@pytest.mark.parametrize('kind', ['missing', 'unknown', 'expired'])
async def test_only_free_b_supplies_model_context_receives_command_and_completes(configuration, postgres_store, tmp_path, kind):
    add_b(configuration)
    async with platform(configuration, postgres_store, tmp_path, execute=True) as (app, base, web, prompts):
        async with robot_with_report(web, base, name='test-robot', token='device', binding='test-binding', place='A专属地点',
                                     busy=None if kind == 'missing' else False) as a:
            async with robot_with_report(web, base, name='robot-b', token='device-b', binding='binding-b', place='B专属地点', busy=False) as b:
                session_a = app.state.robot.sessions[('test-customer', 'test-binding')]
                if kind == 'unknown':
                    session_a.observations['busy']['connection_generation'] -= 1
                elif kind == 'expired':
                    old = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
                    session_a.observations['busy']['received_at'] = old
                detail_a = (await web.get('/api/robot-agent/robots/test-binding')).json()
                detail_b = (await web.get('/api/robot-agent/robots/binding-b')).json()
                assert (detail_a.get('snapshot') or {}).get('readiness', {}).get('busy') is None
                assert (detail_b.get('snapshot') or {}).get('readiness', {}).get('busy') is False
                response = await web.post('/api/robot-agent/tasks', json={'text': '移动到B专属地点'}, headers={'Idempotency-Key': kind})
                identifier = response.json()['task_id']
                command = json.loads(await asyncio.wait_for(b.recv(), 5))
                assert command['type'] == 'command' and command['args'] == {'location': 'B专属地点'}
                assert len(prompts) == 1 and prompts[0]['waypoints'] == ['B专属地点']
                assert 'A专属地点' not in json.dumps(prompts, ensure_ascii=False)
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(a.recv(), 0.2)
                before = await task_until(web, identifier, lambda task: bool(task['result_summary']))
                assert before['state'] == 'RUNNING' and before['plan_robot_binding_id'] == 'binding-b'
                receipt = dict(type='cmd_status', cmd_id=command['cmd_id'], state='succeeded', progress=1.0)
                await b.send(json.dumps(receipt))
                final = await task_until(web, identifier, lambda task: task['state'] == 'SUCCEEDED')
                assert final['result_summary'][0]['robot_binding_id'] == 'binding-b'
                assert len(final['result_summary']) == 1
                assert final['allocation_robot_binding_id'] is None
                (tmp_path / 'only-b-flow.json').write_text(json.dumps(dict(a_state=kind, model_inputs=prompts, command=command,
                    receipt=receipt, before_receipt=before, final=final), ensure_ascii=False, indent=2), encoding='utf-8')
