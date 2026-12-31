"""Audit the approved chat entry, navigation and observable stop states."""
# ruff: noqa: F811 -- pytest discovers the imported dashboard fixture.
import asyncio
from urllib.parse import urlsplit

from playwright.async_api import expect
import pytest

from tests.e2e.test_dashboard import dashboard, submit  # noqa: F401
from tests.fixtures.submission import dispatch_ready
from robot_agent.domain.models import TrustedContext

FIRST_USER = TrustedContext('test-customer', 'user', 'first', frozenset({'user', 'approver'}))


pytestmark = pytest.mark.integration


async def test_first_entry_and_refresh_default_to_home(dashboard, tmp_path):
    page, service, _ = dashboard
    base = page.url.split('#')[0]
    for fragment in ('', '#home', '#unknown'):
        await page.goto(base + fragment)
        await page.reload()
        await expect(page.locator('#home')).to_be_visible()
        assert urlsplit(page.url).fragment == 'home'
        await expect(page.locator('#tasks')).to_be_hidden()
    for width in (1440, 390, 320):
        await page.set_viewport_size({'width': width, 'height': 900})
        assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        await page.screenshot(path=str(tmp_path / f'entry-{width}.png'), full_page=True)
    assert (await service.history(FIRST_USER, limit=10, before=None))['tasks'] == []


async def test_connect_home_and_explicit_list_navigation(dashboard):
    page, _, _ = dashboard
    await page.get_by_role('link', name='设置', exact=True).click()
    await page.get_by_label('访问凭据').fill('first')
    await page.get_by_role('button', name='连接服务', exact=True).click()
    await expect(page.locator('#home')).to_be_visible()
    assert urlsplit(page.url).fragment == 'home'
    await page.get_by_role('link', name='任务', exact=True).click()
    await expect(page.locator('#tasks')).to_be_visible()
    await expect(page.locator('#conversation')).to_be_hidden()
    await page.locator('#sidebar-new').click()
    assert urlsplit(page.url).fragment == 'chat'
    await expect(page.locator('#goal')).to_be_visible()
    await page.go_back()
    await expect(page.locator('#tasks')).to_be_visible()


async def test_finished_conversation_accepts_next_task_without_new_task_click(dashboard):
    page, service, _ = dashboard
    service.policy.result = 'require_confirmation'
    await submit(page, '结束后再安排任务')
    await page.locator('#reject').click()
    await expect(page.locator('#status')).to_have_text('已拒绝')
    await expect(page.locator('#goal')).to_be_visible()
    await expect(page.locator('#goal')).to_have_value('')
    await page.locator('#goal').fill('接下来去另一个地方')
    await page.locator('#send').click()
    await expect(page.locator('#status')).to_have_text('等待批准')
    await expect(page.locator('#conversation-history')).to_contain_text('结束后再安排任务')
    await expect(page.locator('#task-goal')).to_have_text('接下来去另一个地方')
    assert len((await service.history(FIRST_USER, limit=10, before=None))['tasks']) == 1
    await page.locator('#sidebar-new').click()
    await expect(page.locator('#conversation-history')).to_be_empty()
    await expect(page.locator('#task-detail')).to_be_hidden()


async def test_rejected_input_is_not_shown_as_an_active_task(dashboard):
    page, service, _ = dashboard
    service.max_text_chars = 3
    await page.locator('#sidebar-new').click()
    await expect(page.locator('#goal')).to_be_enabled()
    await page.locator('#goal').fill('这个请求超过长度限制')
    await page.locator('#send').click()
    await expect(page.locator('#error')).not_to_be_empty()
    await expect(page.locator('#cancel')).to_be_hidden()
    assert (await service.history(FIRST_USER, limit=10, before=None))['tasks'] == []


async def test_rejected_4xx_after_switching_tasks_does_not_poll_task_requests_forever(dashboard):
    page, service, _ = dashboard
    await submit(page, '已存在的任务')
    service.max_text_chars = 3
    release = asyncio.Event()
    lookups = []

    async def hold_rejected_submit(route):
        if route.request.method == 'POST':
            await release.wait()
        await route.continue_()

    async def track_lookup(route):
        lookups.append(route.request.url)
        await route.continue_()

    await page.route('**/api/robot-agent/tasks/*/messages', hold_rejected_submit)
    await page.route('**/api/robot-agent/task-requests/**', track_lookup)
    await page.locator('#sidebar-new').click()
    await expect(page.locator('#goal')).to_be_enabled()
    await page.locator('#goal').fill('超长消息触发422')
    await page.locator('#send').click()
    # Switch to another task while the 422 POST is still in flight.
    await page.get_by_role('link', name='任务', exact=True).click()
    await page.locator('#history .task-open').first.click()
    release.set()
    await page.wait_for_timeout(500)
    assert lookups == []


async def test_open_execution_evidence_survives_status_polling(dashboard):
    page, service, _ = dashboard
    await submit(page, '查看机器人反馈依据')
    identifier = await page.locator('#task-id').text_content()
    await dispatch_ready(service)
    details = page.locator('#results details').first
    await details.locator('summary').click()
    for _ in range(2):
        async with page.expect_response(lambda response: response.url.endswith('/tasks/' + identifier)
                                        and response.request.method == 'GET'):
            pass
    assert await details.evaluate('(element) => element.open')


async def test_failed_stop_stays_visible_in_chat_and_list(dashboard):
    page, _, _ = dashboard
    await submit(page, '停止失败后需要明确提示')
    identifier = await page.locator('#task-id').text_content()
    stop_url = '**/api/robot-agent/tasks/' + identifier + '/stop-current'
    attempts = []

    async def fail_stop(route):
        attempts.append(route.request.url)
        await route.abort()

    await page.route(stop_url, fail_stop)
    await page.locator('#cancel').click()
    await expect(page.locator('#error')).to_contain_text('请核对最新状态')
    await expect(page.locator('#notice')).to_contain_text('请核对最新状态')
    await page.unroute(stop_url)
    assert len(attempts) == 1


@pytest.mark.parametrize("feedback_first", [False, True])
async def test_recovered_poll_clears_obsolete_stop_error(dashboard, feedback_first):
    page, service, _ = dashboard
    await submit(page, '停止已受理但回复丢失')
    identifier = await page.locator('#task-id').text_content()
    release = asyncio.Event()

    async def hold_poll(route):
        await release.wait()
        await route.continue_()

    async def lose_stop_reply(route):
        await route.fetch()
        if feedback_first:
            await release.wait()
        await route.abort()

    if not feedback_first:
        await page.route('**/api/robot-agent/tasks/' + identifier, hold_poll)
    await page.route('**/api/robot-agent/tasks/' + identifier + '/stop-current', lose_stop_reply)
    try:
        await page.locator('#cancel').click()
        if feedback_first:
            await expect(page.locator('#status')).to_have_text('正在停止当前动作')
            async with page.expect_event('requestfailed', predicate=lambda request: request.url.endswith('/stop-current')):
                release.set()
        else:
            await expect(page.locator('#error')).to_contain_text('请核对最新状态')
            release.set()
            await page.locator('#refresh-task').click()
        await expect(page.locator('#status')).to_have_text('正在停止当前动作')
        assert (await service.get(FIRST_USER, identifier)).state == 'PAUSE_REQUESTED'
    finally:
        release.set()
