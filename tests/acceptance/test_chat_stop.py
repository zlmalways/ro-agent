"""Real browser + production factory + PostgreSQL; local model and robot only."""
import asyncio
import json

from playwright.async_api import async_playwright, expect
import pytest

from tests.acceptance.test_scheduling import platform, robot_link
from tests.e2e.test_dashboard import login
from tests.fixtures.submission import wait_for_task
from tests.manual.mock_robot_ws import Simulator


pytestmark = pytest.mark.integration


@pytest.mark.parametrize('entry', ['chat', 'list'])
async def test_stop_while_submit_reply_and_model_are_both_pending(configuration, postgres_store, tmp_path, entry):
    entered, release_model, finished_model = asyncio.Event(), asyncio.Event(), asyncio.Event()
    held_reply, release_reply = asyncio.Event(), asyncio.Event()
    accepted = {}
    async with platform(configuration, postgres_store, tmp_path, execute=True) as (app, base, web, prompts):
        original = app.state.service.planner.plan

        async def slow(*args):
            entered.set()
            try:
                await release_model.wait()
            except asyncio.CancelledError:
                # Deliberately emulate a provider that still returns after local
                # cancellation. The persisted cancelled task must not revive.
                await release_model.wait()
            try:
                return await original(*args)
            finally:
                finished_model.set()

        app.state.service.planner.plan = slow
        async with robot_link(app, base) as ws, async_playwright() as pw:
            browser = await pw.chromium.launch(channel='msedge')
            try:
                page = await browser.new_page(viewport={'width':1440,'height':1000})
                errors, requests = [], []
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.on('request', lambda request: requests.append(request.url) if request.url.endswith('/cancel') else None)
                await page.goto(base.replace('ws:', 'http:'))
                await login(page, 'web')

                async def hold(route):
                    if route.request.method != 'POST':
                        await route.continue_()
                        return
                    response = await route.fetch()
                    accepted.update(await response.json())
                    held_reply.set()
                    await release_reply.wait()
                    await route.fulfill(response=response)

                await page.route('**/api/robot-agent/tasks', hold)
                await page.locator('#sidebar-new').click()
                await page.get_by_label('任务指令').fill('请去前台')
                await page.locator('#send').click()
                await expect(page.locator('#task-goal')).to_have_text('请去前台')
                await expect(page.locator('#status')).to_have_text('正在处理')
                await expect(page.locator('#cancel')).to_be_enabled()
                await asyncio.wait_for(held_reply.wait(), 5)
                await asyncio.wait_for(entered.wait(), 5)
                assert accepted['state'] == 'RECEIVED'
                await page.screenshot(path=str(tmp_path/'submitted-before-reply.png'), full_page=True)
                if entry == 'chat':
                    # The task ID is still in the delayed reply. Remember stop intent.
                    await page.locator('#cancel').click()
                    await expect(page.locator('#status')).to_have_text('正在停止')
                    release_reply.set()
                else:
                    # The independent list stop must work while global writing is true.
                    await page.get_by_role('link', name='任务', exact=True).click()
                    row = page.locator('#history [data-task-id="' + accepted['task_id'] + '"]')
                    await expect(row).to_contain_text('正在生成计划')
                    await page.screenshot(path=str(tmp_path/'list-before-stop.png'), full_page=True)
                    await row.locator('.task-stop').click()
                    await expect(row).to_contain_text('已停止')
                    await row.locator('.task-open').click()
                    await expect(page.locator('#status')).to_have_text('已停止')
                    release_reply.set()
                await expect(page.locator('#status')).to_have_text('已停止')
                await expect(page.locator('#task-id')).to_have_text(accepted['task_id'])
                release_model.set()
                await asyncio.wait_for(finished_model.wait(), 5)
                final = await wait_for_task(web, accepted['task_id'], states={'CANCELLED'})
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(ws.recv(), 0.3)
                assert await postgres_store.pool.fetchval('SELECT count(*) FROM ra_plans') == 0
                assert await postgres_store.pool.fetchval('SELECT count(*) FROM ra_commands') == 0
                assert requests and not errors and final['plan_id'] is None
                await expect(page.locator('#task-goal')).to_have_text('请去前台')
                await expect(page.locator('#status')).to_have_text('已停止')
                await page.screenshot(path=str(tmp_path/'stopped-after-late-replies.png'), full_page=True)
                for width in (390, 320):
                    await page.set_viewport_size({'width':width,'height':844})
                    assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth'), width
                await page.screenshot(path=str(tmp_path/'mobile-stopped.png'), full_page=True)
                (tmp_path/'evidence.json').write_text(json.dumps({'entry':entry,'accepted':accepted,'final':final,
                    'cancel_requests':requests,'model_requests':prompts,'commands':[],'page_errors':errors},
                    ensure_ascii=False, indent=2), encoding='utf-8')
            finally:
                release_model.set()
                release_reply.set()
                await browser.close()


@pytest.mark.parametrize('scenario', ['last', 'middle', 'success', 'delayed'])
async def test_running_stop_waits_for_simulator_receipt(configuration, postgres_store, tmp_path, scenario):
    simulator = Simulator('test-robot', '模拟地图', ['研发桌一'], [], 60)
    two_steps = scenario in {'last', 'middle'}
    async with platform(configuration, postgres_store, tmp_path, execute=True, two_steps=two_steps) as (app, base, web, prompts):
        async with robot_link(app, base) as ws, async_playwright() as pw:
            browser = await pw.chromium.launch(channel='msedge')
            try:
                page = await browser.new_page(viewport={'width': 1440, 'height': 1000})
                await page.goto(base.replace('ws:', 'http:') + '/#settings')
                await page.locator('#credential').fill('web')
                await page.locator('#settings-form button').click()
                await expect(page.locator('#connection-status')).to_contain_text('已连接')
                await page.locator('#sidebar-new').click()
                await page.locator('#goal').fill('分两步去研发桌一' if two_steps else '请去研发桌一')
                await page.locator('#send').click()

                async def receive_action(number):
                    frame = json.loads(await asyncio.wait_for(ws.recv(), 5))
                    assert frame['type'] == 'command'
                    running = simulator.handle(frame, asyncio.get_running_loop().time())
                    assert running['state'] == 'running'
                    await ws.send(json.dumps(running))
                    results = page.locator('#results .result')
                    await expect(results).to_have_count(number)
                    await expect(results.last).to_contain_text('机器人正在执行')
                    return frame

                command = await receive_action(1)
                if scenario == 'last':
                    await ws.send(json.dumps(simulator.finish('succeeded', 'first step complete')))
                    command = await receive_action(2)
                if scenario == 'success':
                    # The robot finished before the stop arrived. Its receipt is still in transit.
                    simulator.finish('succeeded', 'already complete')
                hint = '等待手动继续' if scenario == 'middle' else '自动结束本轮'
                await expect(page.locator('#stop-hint')).to_contain_text(hint)
                identifier = await page.locator('#task-id').text_content()
                await page.locator('#cancel').click()
                cancel = json.loads(await asyncio.wait_for(ws.recv(), 5))
                assert cancel == {'type': 'cancel', 'cmd_id': command['cmd_id']}
                receipt = simulator.handle(cancel, asyncio.get_running_loop().time())
                assert receipt['state'] == ('succeeded' if scenario == 'success' else 'failed')
                await expect(page.locator('#status')).to_have_text('正在停止当前动作')
                if scenario == 'delayed':
                    # Keep the final receipt back across several scheduler cycles.
                    with pytest.raises(asyncio.TimeoutError):
                        await asyncio.wait_for(ws.recv(), 1)
                    await expect(page.locator('#resume-execution')).to_have_text('等待当前动作结束')
                    await expect(page.locator('#resume-execution')).to_be_disabled()
                    await expect(page.locator('#end-execution')).to_be_hidden()
                    await expect(page.locator('#goal')).to_be_disabled()
                    await page.screenshot(path=tmp_path/'TEST-waiting.png')
                waiting = (await web.get('/api/robot-agent/tasks/' + identifier)).json()
                assert waiting['state'] == 'PAUSE_REQUESTED'
                assert waiting['allocation_robot_binding_id'] == 'test-binding'
                assert await postgres_store.pool.fetchval('SELECT task_id FROM ra_execution_guard') == waiting['turn_id']
                await ws.send(json.dumps(receipt))

                if scenario == 'middle':
                    paused = await wait_for_task(web, identifier, states={'PAUSED'})
                    assert paused['allocation_robot_binding_id'] == 'test-binding'
                    await expect(page.locator('#resume-execution')).to_be_enabled()
                    await expect(page.locator('#end-execution')).to_be_enabled()
                    await page.locator('#resume-execution').click()
                    await receive_action(2)
                    await ws.send(json.dumps(simulator.finish('succeeded', 'second step complete')))

                succeeded = scenario == 'success'
                await expect(page.locator('#status')).to_have_text('已完成' if succeeded else '执行结束，包含跳过步骤')
                await expect(page.locator('#goal')).to_be_enabled()
                for selector in ('#resume-execution', '#end-execution', '#cancel'):
                    await expect(page.locator(selector)).to_be_hidden()
                final = await wait_for_task(web, identifier, states={'SUCCEEDED' if succeeded else 'COMPLETED_WITH_SKIPS'})
                assert final['skipped_steps'] == ([] if succeeded else ['s2' if scenario == 'last' else 's1'])
                assert final['allocation_robot_binding_id'] is None
                assert not await postgres_store.pool.fetchval('SELECT count(*) FROM ra_execution_guard')
                results = final['result_summary']
                assert [row['step_id'] for row in results] == (['s1', 's2'] if two_steps else ['s1'])
                for row in results:
                    assert row['outcome'] == ('FAILED' if row['step_id'] in final['skipped_steps'] else 'SUCCEEDED')
                await page.screenshot(path=tmp_path/'TEST-finished.png')
                (tmp_path/'TEST-evidence.json').write_text(json.dumps({
                    'model_requests': prompts, 'command': command, 'cancel': cancel, 'receipt': receipt,
                    'waiting': waiting, 'final': final}, ensure_ascii=False, indent=2), encoding='utf-8')
            finally:
                await browser.close()
