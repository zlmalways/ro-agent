"""Audit the approved chat entry, navigation and observable stop states."""
# ruff: noqa: F811 -- pytest discovers the imported dashboard fixture.
import asyncio
from urllib.parse import urlsplit

from playwright.async_api import expect
import pytest

from tests.e2e.test_dashboard import dashboard, submit  # noqa: F401


pytestmark = pytest.mark.integration


async def test_first_entry_and_refresh_default_to_new_chat(dashboard, tmp_path):
    page, service, _ = dashboard
    base = page.url.split('#')[0]
    for fragment in ('', '#tasks', '#home', '#robots', '#settings', '#unknown'):
        await page.goto(base + fragment)
        # A fragment-only goto is same-document navigation, not a fresh app load.
        await page.reload()
        await expect(page.locator('#conversation')).to_be_visible()
        await expect(page.locator('#chat-empty')).to_be_visible()
        await expect(page.locator('#goal')).to_be_visible()
        await expect(page.locator('#send')).to_be_disabled()
        await expect(page.locator('#chat-access-note')).to_contain_text('连接工作台')
        assert urlsplit(page.url).fragment == 'chat'
        await expect(page.locator('#tasks')).to_be_hidden()
    for width in (1440, 390, 320):
        await page.set_viewport_size({'width':width,'height':900})
        assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        await page.screenshot(path=str(tmp_path / f'entry-{width}.png'), full_page=True)
    assert await service.store.pool.fetchval('SELECT count(*) FROM ra_tasks') == 0


async def test_connect_chat_and_explicit_list_navigation(dashboard):
    page, _, _ = dashboard
    await page.get_by_role('link', name='设置', exact=True).click()
    await page.get_by_label('访问凭据').fill('first')
    await page.get_by_role('button', name='连接服务', exact=True).click()
    await expect(page.locator('#conversation')).to_be_visible()
    assert urlsplit(page.url).fragment == 'chat'
    await expect(page.locator('#chat-access-note')).to_be_hidden()
    await page.get_by_role('link', name='任务', exact=True).click()
    await expect(page.locator('#history')).to_be_visible()
    await expect(page.locator('#conversation')).to_be_hidden()
    await page.locator('#sidebar-new').click()
    assert urlsplit(page.url).fragment == 'chat'
    await expect(page.locator('#goal')).to_be_visible()
    await page.go_back()
    await expect(page.locator('#tasks')).to_be_visible()
    await page.reload()
    await expect(page.locator('#chat-empty')).to_be_visible()
    assert urlsplit(page.url).fragment == 'chat'


async def test_finished_conversation_accepts_next_task_without_new_task_click(dashboard):
    page, service, _ = dashboard
    await submit(page, '结束后再安排任务')
    first_id = await page.locator('#task-id').text_content()
    await page.locator('#cancel').click()
    await expect(page.locator('#status')).to_have_text('已停止')
    await expect(page.locator('#goal')).to_be_visible()
    await expect(page.locator('#goal')).to_have_value('')
    await expect(page.locator('#followup-new')).to_be_hidden()
    await page.locator('#goal').fill('接下来去另一个地方')
    async with page.expect_response(lambda response: response.url.endswith('/tasks/' + first_id)
                                    and response.request.method == 'GET'):
        pass
    await expect(page.locator('#goal')).to_have_value('接下来去另一个地方')
    await page.locator('#send').click()
    await expect(page.locator('#task-id')).not_to_have_text(first_id)
    await expect(page.locator('#conversation-history')).to_contain_text('结束后再安排任务')
    await expect(page.locator('#conversation-history')).to_contain_text('已停止')
    await expect(page.locator('#task-goal')).to_have_text('接下来去另一个地方')
    assert await service.store.pool.fetchval('SELECT count(*) FROM ra_tasks') == 2
    await page.locator('#sidebar-new').click()
    await expect(page.locator('#conversation-history')).to_be_empty()
    await expect(page.locator('#chat-empty')).to_be_visible()
    await expect(page.locator('#task-detail')).to_be_hidden()


async def test_rejected_input_is_not_shown_as_an_active_task(dashboard):
    page, service, _ = dashboard
    service.max_text_chars = 3
    await page.locator('#sidebar-new').click()
    await page.get_by_label('任务指令').fill('这个请求超过长度限制')
    await page.locator('#send').click()
    await expect(page.locator('#status')).to_have_text('提交结果未确认')
    await expect(page.locator('#composer-message')).to_contain_text('提交结果未确认')
    await expect(page.locator('#refresh-task')).to_have_text('查询提交结果')
    await expect(page.locator('#cancel')).to_be_hidden()
    await expect(page.locator('#followup-new')).to_be_visible()
    assert await service.store.pool.fetchval('SELECT count(*) FROM ra_tasks') == 0


async def test_open_execution_evidence_survives_status_polling(dashboard):
    page, service, _ = dashboard
    await submit(page, '查看机器人反馈依据')
    identifier = await page.locator('#task-id').text_content()
    await service._dispatch_pending(wait_for_send=True)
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
    cancel_url = '**/api/robot-agent/tasks/' + identifier + '/cancel'
    cancellations = []

    async def fail_cancel(route):
        cancellations.append(route.request.url)
        await route.abort()

    await page.route(cancel_url, fail_cancel)
    await page.locator('#cancel').click()
    await expect(page.locator('#error')).to_contain_text('停止请求结果未确认')
    async with page.expect_response(lambda response: response.url.endswith('/tasks/' + identifier)
                                    and response.request.method == 'GET'):
        pass
    await expect(page.locator('#stop-hint')).to_contain_text('停止请求结果未确认')
    await expect(page.locator('#cancel')).to_be_hidden()
    await page.get_by_role('link', name='任务', exact=True).click()
    row = page.locator('#history [data-task-id="' + identifier + '"]')
    await expect(row).to_contain_text('停止请求结果未确认')
    await expect(row.locator('.task-stop')).to_have_count(0)
    await page.unroute(cancel_url)
    await row.locator('.task-open').click()
    await page.locator('#refresh-task').click()
    await expect(page.locator('#status')).not_to_have_text('已停止')
    await expect(page.locator('#cancel')).to_be_hidden()
    assert len(cancellations) == 1


@pytest.mark.parametrize("feedback_first", [False, True])
async def test_recovered_poll_clears_obsolete_stop_error(dashboard, feedback_first):
    page, service, _ = dashboard
    await submit(page, '停止已受理但回复丢失')
    identifier = await page.locator('#task-id').text_content()
    release = asyncio.Event()

    async def hold_poll(route):
        await release.wait()
        await route.continue_()

    async def lose_cancel_reply(route):
        await route.fetch()
        if feedback_first:
            await release.wait()
        await route.abort()

    if not feedback_first:
        await page.route('**/api/robot-agent/tasks/' + identifier, hold_poll)
    await page.route('**/api/robot-agent/tasks/' + identifier + '/cancel', lose_cancel_reply)
    try:
        await page.locator('#cancel').click()
        if feedback_first:
            await expect(page.locator('#status')).to_have_text('已停止')
            async with page.expect_event('requestfailed', predicate=lambda request: request.url.endswith('/cancel')):
                release.set()
            async with page.expect_response(lambda response: response.url.endswith('/tasks/' + identifier)
                                            and response.request.method == 'GET'):
                pass
        else:
            await expect(page.locator('#error')).to_contain_text('停止请求结果未确认')
            release.set()
        await expect(page.locator('#status')).to_have_text('已停止')
        await expect(page.locator('#error')).to_be_empty()
        await expect(page.locator('#cancel')).to_be_hidden()
        assert await service.store.pool.fetchval(
            "SELECT count(*) FROM ra_task_events WHERE event_type='cancel_requested'") == 1
    finally:
        release.set()
