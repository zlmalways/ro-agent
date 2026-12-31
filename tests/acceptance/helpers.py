"""Shared full-stack acceptance helpers (real build_app, local HTTP LLM stub, WS link)."""
import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
import json
import os
import socket

from fastapi import FastAPI, Request
import httpx
from websockets.asyncio.client import connect

from robot_agent.deployment import build_app
from tests.integration.test_robot_ws import live_app


def add_b(configuration):
    row = deepcopy(configuration['robots'][0])
    row.update(binding_id='binding-b', wire_robot_id='robot-b', token_env='TOKEN_B')
    configuration['robots'].append(row)


@asynccontextmanager
async def platform(configuration, store, tmp_path, *, execute=False, model_hook=None, two_steps=False, environment_extra=None):
    config = deepcopy(configuration)
    config['database']['schema'] = await store.pool.fetchval('SELECT current_schema()')
    config['resources'] = {'use_reported_waypoints': True}
    config['allow_external_calls'] = True
    if execute:
        config['deployment'].update(execution_enabled=True, host_id=socket.gethostname(),
                                    lock_path=str(tmp_path / 'owner.lock'), advisory_key=490043)
    prompts = []
    model = FastAPI()

    @model.post('/chat/completions')
    async def propose(request: Request):
        payload = await request.json()
        system = payload['messages'][0]['content']
        context = json.loads(system.split('\n当前机器人资料：', 1)[1].splitlines()[0])['robot_context']
        prompts.append(context)
        override = await model_hook(context) if model_hook else None
        candidate = override if override is not None else {'outcome': 'plan', 'steps': [{'step_id': 's1', 'action': 'move_to',
                     'args': {'location': context['waypoints'][0]}, 'depends_on': []}]}
        if two_steps:
            candidate['steps'].append({'step_id': 's2', 'action': 'move_to',
                                      'args': {'location': context['waypoints'][0]}, 'depends_on': ['s1']})
        return {'choices': [{'message': {'content': json.dumps(candidate, ensure_ascii=False)}}]}

    async with live_app(model) as model_url:
        env = {'TEST_DSN': os.environ['RO_AGENT_TEST_DSN'], 'TEST_USER_TOKEN': 'web',
               'TEST_ROBOT_TOKEN': 'device', 'TOKEN_B': 'device-b', 'DEEPLEAP_LLM_PROVIDER': 'gpt',
               'GPT_BASE_URL': model_url.replace('ws:', 'http:'), 'GPT_MODEL': 'local-protocol-fixture',
               'GPT_API_KEY': 'test-only', 'GPT_TIMEOUT_S': '5'}
        env.update(environment_extra or {})
        app = build_app(config, environment=env)
        async with app.router.lifespan_context(app), live_app(app) as base:
            async with httpx.AsyncClient(base_url=base.replace('ws:', 'http:'), trust_env=False,
                                          headers={'Authorization': 'Bearer web'}) as web:
                yield app, base, web, prompts


@asynccontextmanager
async def robot_link(app, base, *, name='test-robot', token='device', binding='test-binding', busy_cmd_id='', user_token='web', skills=('move_to',)):
    async with connect(base + '/api/voice/robot/ws?robot_id=' + name,
                       additional_headers={'x-robot-token': token}, proxy=None) as ws:
        await ws.recv()
        await ws.send(json.dumps(dict(type='hello', robot_id=name, skills=list(skills), busy_cmd_id=busy_cmd_id)))
        await ws.recv()
        await ws.send(json.dumps(dict(type='readiness', busy=bool(busy_cmd_id), map='模拟地图', nav_server_ready=True,
                                      waypoint_names=['研发桌一' if binding == 'test-binding' else 'B的地点'])))
        async with httpx.AsyncClient(base_url=base.replace('ws:', 'http:'), trust_env=False,
                                     headers={'Authorization': 'Bearer ' + user_token}) as web:
            async with asyncio.timeout(5):
                while True:
                    detail = (await web.get('/api/robot-agent/robots/' + binding)).json()
                    if (detail.get('snapshot') or {}).get('waypoints'):
                        break
                    await asyncio.sleep(0.01)
        yield ws


async def task_until(web, identifier, predicate):
    async with asyncio.timeout(6):
        while True:
            task = (await web.get('/api/robot-agent/tasks/' + identifier)).json()
            if predicate(task):
                return task
            await asyncio.sleep(0.02)
