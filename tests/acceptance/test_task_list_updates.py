"""Task list regression through the normal browser, HTTP routes and PostgreSQL."""
import asyncio
import json
import os
from contextlib import asynccontextmanager
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pytest
from playwright.async_api import async_playwright, expect

from robot_agent.deployment import build_app
from tests.integration.test_robot_ws import live_app


pytestmark = pytest.mark.integration
TASKS = "/api/robot-agent/tasks"


@asynccontextmanager
async def history_platform(configuration, store):
    configuration["database"]["schema"] = await store.pool.fetchval("SELECT current_schema()")
    configuration["users"].append(dict(customer_id="second", actor_id="another-user",
                                       roles=["user"], token_env="SECOND_USER"))
    env = dict(TEST_DSN=os.environ["RO_AGENT_TEST_DSN"], TEST_USER_TOKEN="web", SECOND_USER="other")
    app = build_app(configuration, environment=env)
    async with app.router.lifespan_context(app), live_app(app) as ws_url:
        async with httpx.AsyncClient(base_url=ws_url.replace("ws:", "http:"), trust_env=False,
                                     headers={"Authorization": "Bearer web"}) as web:
            yield web


async def submit(web, title, *, token="web"):
    response = await web.post(TASKS, json={"text": title},
                              headers={"Authorization": "Bearer " + token, "Idempotency-Key": str(uuid4())})
    response.raise_for_status()
    return response.json()["task_id"]


async def follow_up(web, task_id, text):
    response = await web.post(f"{TASKS}/{task_id}/messages", headers={"Idempotency-Key": str(uuid4())},
                              json={"text": text})
    assert response.status_code == 202, response.text


async def test_task_list_pages_receives_changes_and_recovers(configuration, postgres_store):
    async with history_platform(configuration, postgres_store) as web, async_playwright() as pw:
        ids = [await submit(web, f"列表任务 {index}") for index in range(45)]
        browser = await pw.chromium.launch(channel="msedge")
        try:
            context = await browser.new_context(viewport={"width": 1280, "height": 720})
            page = await context.new_page()
            errors, reads, streams = [], [], []

            def note_read(request):
                url = urlsplit(request.url)
                if request.method == "GET" and url.path == TASKS:
                    reads.append(url.query)
                elif url.path == TASKS + "/stream":
                    streams.append(request)

            page.on("request", note_read)
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            await page.goto(str(web.base_url))
            await page.get_by_role("link", name="设置").click()
            await page.get_by_label("访问凭据").fill("web")
            await page.get_by_role("button", name="连接服务").click()
            await expect(page.locator("#connection-status")).to_contain_text("已连接")

            threads = page.locator("#thread-history .thread-row")
            rows = page.locator("#history .history-row")
            await expect(threads).to_have_count(6)
            await expect(threads.first).to_contain_text("列表任务 44")
            await page.locator('nav a[href="#robots"]').click()
            await follow_up(web, ids[-1], "舰队页面收到的更新")
            await expect(threads.first).to_contain_text("舰队页面收到的更新")
            await expect(rows).to_have_count(0)
            assert reads == ["limit=20"] and len(streams) == 1
            await page.get_by_role("link", name="任务", exact=True).click()
            await expect(rows).to_have_count(20)
            assert reads == ["limit=20"] and len(streams) == 1
            assert await rows.first.get_attribute("data-task-id") == ids[-1]
            await page.locator("#history-boundary").scroll_into_view_if_needed()
            await expect(rows).to_have_count(40)
            assert len(reads) == 2 and "before=" in reads[1]
            await rows.nth(23).scroll_into_view_if_needed()
            y = await page.evaluate("scrollY")
            unchanged = await rows.nth(23).element_handle()
            await follow_up(web, ids[-28], "翻页时追加的指令")
            await expect(page.locator(f'[data-task-id="{ids[-28]}"] .history-subject strong')).to_have_text("翻页时追加的指令")
            await submit(web, "其他用户任务", token="other")
            new_id = await submit(web, "翻页期间的新任务")
            banner = page.locator("#history-new")
            await expect(banner).to_contain_text("1 条新任务")
            await expect(threads.first).to_contain_text("翻页期间的新任务")
            assert await rows.count() == 40 and await page.evaluate("scrollY") == y
            assert await unchanged.evaluate("node => node.isConnected")

            # Observe a full former four-second polling period while on page two.
            await asyncio.sleep(4.3)
            assert len(reads) == 2
            anchor_y = await unchanged.evaluate("node => node.getBoundingClientRect().top")
            await context.set_offline(True)
            await expect(page.locator("#history-status")).to_contain_text("中断")
            await follow_up(web, ids[-29], "断网时追加的指令")
            await context.set_offline(False)
            await expect(page.locator(f'[data-task-id="{ids[-29]}"] .history-subject strong')).to_have_text("断网时追加的指令")
            assert abs(await unchanged.evaluate("node => node.getBoundingClientRect().top") - anchor_y) <= 1
            await expect(banner).to_contain_text("1 条新任务")
            await banner.click()
            assert await rows.first.get_attribute("data-task-id") == ids[-29]
            await page.locator("#history-boundary").scroll_into_view_if_needed()
            await expect(rows).to_have_count(46)
            displayed = await rows.evaluate_all("nodes => nodes.map(node => node.dataset.taskId)")
            assert displayed == [ids[-29], new_id, ids[-28], *(item for item in reversed(ids) if item not in {ids[-29], ids[-28]})]
            await page.locator('nav a[href="#settings"]').click()
            await expect(page.locator("#settings")).to_be_visible()
            assert len(streams) == 2
            await page.get_by_label("访问凭据").fill("other")
            await expect(threads).to_have_count(0)
            await expect(rows).to_have_count(0)
            await page.get_by_role("button", name="连接服务").click()
            await expect(threads).to_have_count(1)
            await expect(threads.first).to_contain_text("其他用户任务")
            assert len(streams) == 3
            assert not errors
        finally:
            await browser.close()


async def test_stream_reports_only_committed_visible_task_status(configuration, postgres_store):
    async with history_platform(configuration, postgres_store) as web:
        assert (await web.get(TASKS + "/stream", headers={"Authorization": ""})).status_code == 401
        old_id = await submit(web, "之前的任务")
        async with web.stream("GET", TASKS + "/stream") as response:
            response.raise_for_status()
            lines = response.aiter_lines()
            assert json.loads(await anext(lines)) == {"type": "ready"}
            await submit(web, "另一个用户的任务", token="other")
            task_id = await submit(web, "等待平台分配机器人")
            async with asyncio.timeout(8):
                async for line in lines:
                    if not line.strip():
                        continue
                    update = json.loads(line)
                    assert update["type"] == "updates"
                    assert all(row["task_id"] in {task_id, old_id} for row in update["tasks"])
                    if any(row["task_id"] == task_id and row["state"] == "BLOCKED" for row in update["tasks"]):
                        break
                else:
                    pytest.fail("Task stream closed before the scheduler's result")
        page = (await web.get(TASKS)).json()
        final = next(row for row in update["tasks"] if row["task_id"] == task_id)
        assert final == next(row for row in page["tasks"] if row["task_id"] == task_id)
        assert final["reason_code"] == "NO_ONLINE_ROBOT"
        assert sum(update["state_counts"].values()) == 2
