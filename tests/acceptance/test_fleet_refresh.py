"""Exercise fleet updates through real browser subscriptions and robot reports."""
import asyncio
import json
from contextlib import asynccontextmanager

from playwright.async_api import async_playwright, expect
import httpx
import pytest

from tests.acceptance.helpers import add_b, platform, robot_link
from tests.fixtures.fleet import open_fleet

pytestmark = pytest.mark.integration


@asynccontextmanager
async def fleet_page(configuration, store, tmp_path, *, skills=('move_to',)):
    add_b(configuration)
    configuration['users'].append(dict(customer_id='other',actor_id='other-user',roles=[],token_env='TOKEN_B'))
    async with platform(configuration,store,tmp_path) as (app,base,web,_), robot_link(app,base,skills=skills) as ws:
        async with async_playwright() as pw:
            browser=await pw.chromium.launch(channel='msedge')
            page=await browser.new_page()
            errors=[]
            page.on('pageerror',lambda e: errors.append(str(e)))
            try:
                await page.goto(base.replace('ws:','http:'))
                await open_fleet(page, 'web')
                await page.locator('[data-binding-id="test-binding"]').click()
                await expect(page.locator('#robot-fields')).to_contain_text('已就绪')
                # Wait for the selected robot's initial pushed view before changing DB state.
                await expect(page.locator('[data-binding-id="test-binding"]')).to_contain_text('机器人空闲')
                yield app,base,web,ws,page
                assert not errors
            finally:
                await browser.close()


async def test_reports_push_to_open_editor_and_expire_without_refresh(configuration, postgres_store, tmp_path):
    configuration["limits"]["freshness_seconds"] = 4
    async with platform(configuration, postgres_store, tmp_path) as (app, base, _, _):
        async with robot_link(app, base) as robot, async_playwright() as pw:
            browser = await pw.chromium.launch(channel="msedge")
            try:
                page = await browser.new_page()
                await page.goto(base.replace("ws:", "http:"))
                await open_fleet(page, "web")
                row = page.locator('[data-binding-id="test-binding"]')
                await expect(row).to_contain_text("机器人空闲")
                requests = []
                page.on("request", lambda r: requests.append(r.url))
                await page.locator("#workflow-new").click()
                await page.locator("#workflow-name").fill("保留输入中的方案")
                report = {"type":"readiness", "busy":False, "map":"模拟地图", "nav_server_ready":True,
                          "waypoint_names":["研发桌一"]}
                await robot.send(json.dumps(report))
                # Subsequent messages are FIFO on this robot connection. Changing
                # one field later gives a visible acknowledgement of both reports.
                await robot.send(json.dumps({**report, "nav_server_ready":False}))
                await expect(page.locator("#robot-fields")).to_contain_text("未就绪")
                await expect(page.locator("#workflow-name")).to_have_value("保留输入中的方案")
                await page.evaluate("window.originalFleetRow = document.querySelector('#robot-list button')")
                session = app.state.robot.sessions["test-customer", "test-binding"]
                received = session.observations["busy"]["received_at"]
                await robot.send(json.dumps({**report, "nav_server_ready":False}))
                async with asyncio.timeout(3):
                    while session.observations["busy"]["received_at"] == received:
                        await asyncio.sleep(.01)
                assert await row.evaluate("node => node === window.originalFleetRow")
                await expect(row).to_contain_text("离线", timeout=6500)
                await expect(page.locator("#workflow-new")).to_be_disabled()
                await robot.send(json.dumps(report))
                await expect(row).to_contain_text("机器人空闲")
                await expect(page.locator("#workflow-name")).to_have_value("保留输入中的方案")
                await robot.close()
                await expect(row).to_contain_text("离线")
                assert [url for url in requests if "/api/robot-agent/robots" in url] == []
            finally:
                await browser.close()



async def test_waypoint_change_updates_open_draft_and_invalidates_removed_target(configuration, postgres_store, tmp_path):
    async with fleet_page(configuration, postgres_store, tmp_path) as (_, _, _, ws, page):
        await page.locator("#workflow-new").click()
        name = page.locator("#workflow-name")
        target = page.locator("#workflow-target")
        await name.fill("保留我的工作流")
        await target.select_option("研发桌一")
        await page.locator("#workflow-confirm").click()
        await ws.send(json.dumps({"type":"readiness", "waypoint_names":["冰箱","门口"]}))
        await expect(target.locator("option")).to_have_text(["冰箱", "门口", "原地顺时针旋转 90°", "原地逆时针旋转 90°"])
        await expect(name).to_have_value("保留我的工作流")
        await expect(page.locator("#workflow-steps")).to_contain_text("研发桌一")
        await expect(page.locator("#workflow-save")).to_be_disabled()
        await expect(page.locator("#workflow-editor-status")).to_contain_text("第 1 步")
        await page.locator("#workflow-steps").get_by_role("button", name="修改").click()
        await target.select_option("门口")
        await page.locator("#workflow-confirm").click()
        await expect(page.locator("#workflow-save")).to_be_enabled()
        await ws.send(json.dumps({"type":"readiness", "map":"第二张地图"}))
        await expect(target.locator("option")).to_have_text(["原地顺时针旋转 90°", "原地逆时针旋转 90°"])
        await expect(page.locator("#workflow-save")).to_be_disabled()
        await expect(name).to_have_value("保留我的工作流")


async def test_stream_sends_only_a_when_b_is_selected(configuration, postgres_store, tmp_path):
    add_b(configuration)
    async with platform(configuration, postgres_store, tmp_path) as (app, base, web, _):
        async with robot_link(app, base) as a, robot_link(app, base, name="robot-b", token="device-b", binding="binding-b"):
            async with web.stream("GET", "/api/robot-agent/fleet/stream?selected=binding-b",
                                  headers={"X-Fleet-Updates":"per-robot"}) as response:
                response.raise_for_status()
                lines = response.aiter_lines()
                first = json.loads(await anext(lines))
                assert len(first["robots"]) == 2 and first["detail"]["robot"]["binding_id"] == "binding-b"
                await a.close()
                async with asyncio.timeout(4):
                    async for line in lines:
                        if line.strip():
                            update = json.loads(line)
                            break
                assert [r["binding_id"] for r in update["updates"]] == ["test-binding"]
                assert not update["updates"][0]["connected"]
                assert not ({"detail", "robots"} & update.keys())


async def test_fleet_subscription_reconnect_and_customer_scope(configuration, postgres_store, tmp_path):
    configuration["users"].append({"customer_id":"elsewhere", "actor_id":"other", "roles":["user"],
                                   "token_env":"TOKEN_B"})
    async with platform(configuration, postgres_store, tmp_path) as (app, base, web, _):
        path = "/api/robot-agent/fleet/stream?selected=test-binding"
        assert (await web.get(path, headers={"Authorization":"Bearer invalid"})).status_code == 401
        async with robot_link(app, base) as robot:
            async with web.stream("GET", path) as first:
                first.raise_for_status()
                initial = json.loads(await anext(first.aiter_lines()))
                assert initial["robots"][0]["busy"] is False
            await robot.close()
            async with asyncio.timeout(3):
                while (await web.get("/api/robot-agent/robots/test-binding")).json()["robot"]["connected"]:
                    await asyncio.sleep(.01)
            async with web.stream("GET", path) as second:
                second.raise_for_status()
                current = json.loads(await anext(second.aiter_lines()))
                assert not current["robots"][0]["connected"]
                assert current["detail"]["snapshot"] is None
            async with httpx.AsyncClient(base_url=web.base_url, trust_env=False) as peer:
                async with peer.stream("GET", path, headers={"Authorization":"Bearer device-b"}) as response:
                    response.raise_for_status()
                    assert json.loads(await anext(response.aiter_lines())) == {"robots":[], "detail":None}


@asynccontextmanager
async def delayed_subscription(page, pattern="**/fleet/stream*"):
    arrived, release = asyncio.Event(), asyncio.Event()

    async def hold(route):
        arrived.set()
        await release.wait()
        await route.continue_()

    await page.route(pattern, hold)
    try:
        yield arrived, release
    finally:
        release.set()
        await page.unroute_all(behavior="wait")


def record_fleet_reads(page):
    reads = []
    def record(request):
        if request.method == "GET" and "/api/robot-agent/" in request.url:
            endpoint = request.url.split("/api/robot-agent/", 1)[1]
            if endpoint.startswith(("robots", "fleet/stream")):
                reads.append(endpoint)
    page.on("request", record)
    return reads


async def test_reselect_escape_and_home_share_the_same_live_view(configuration, postgres_store, tmp_path):
    async with fleet_page(configuration, postgres_store, tmp_path) as (_, _, _, _, page):
        reads = record_fleet_reads(page)
        row = page.locator('[data-binding-id="test-binding"]')
        await row.evaluate("""node => {
            window.originalRow = node;
            window.listChanges = [];
            new MutationObserver(() => window.listChanges.push(node.parentElement?.textContent || ''))
                .observe(node.parentElement, {childList:true, characterData:true, subtree:true});
        }""")
        await row.click()
        await page.keyboard.press("Escape")
        await page.get_by_role("link", name="首页", exact=True).click()
        await expect(page.locator("#home")).to_be_visible()
        await page.get_by_role("link", name="舰队", exact=True).click()
        await expect(page.locator("#robot-fields")).to_contain_text("已就绪")
        assert await row.evaluate("node => node === window.originalRow")
        assert all("历史" not in s and "机器人空闲" in s for s in await page.evaluate("window.listChanges"))
        assert reads == []


async def test_approval_setting_updates_from_push_after_write(configuration, postgres_store, tmp_path):
    configuration["users"][0]["roles"].append("approver")
    async with fleet_page(configuration, postgres_store, tmp_path) as (_, _, web, _, page):
        toggle = page.locator("#robot-approval-toggle")
        await expect(toggle).to_be_enabled()
        previous = await toggle.get_attribute("aria-checked")
        reads = record_fleet_reads(page)
        async with page.expect_response(lambda r: r.url.endswith("/approval-bypass")) as saved:
            await toggle.click()
        assert (await saved.value).ok
        expected = "false" if previous == "true" else "true"
        await expect(toggle).to_have_attribute("aria-checked", expected)
        await expect(toggle).to_be_enabled()
        robot = (await web.get("/api/robot-agent/robots/test-binding")).json()
        assert robot["approval_settings"]["enabled"] == (expected == "true")
        assert reads == []


async def test_manual_refresh_preserves_visible_state_until_complete_frame(configuration, postgres_store, tmp_path):
    async with fleet_page(configuration, postgres_store, tmp_path) as (app, _, _, ws, page):
        reads = record_fleet_reads(page)
        row = page.locator('[data-binding-id="test-binding"]')
        other = page.locator('[data-binding-id="binding-b"]')
        async with delayed_subscription(page) as (arrived, _):
            await page.locator("#refresh-robot").click()
            await asyncio.wait_for(arrived.wait(), 5)
            await postgres_store.pool.execute("UPDATE ra_robot_bindings SET enabled=false WHERE binding_id='binding-b'")
            await ws.send(json.dumps({"type":"readiness", "nav_server_ready":False}))
            async with asyncio.timeout(3):
                while app.state.robot.sessions["test-customer","test-binding"].observations["nav_server_ready"]["value"]:
                    await asyncio.sleep(.01)
            await expect(row).to_contain_text("机器人空闲")
            await expect(row).not_to_contain_text("历史")
            await expect(other).not_to_contain_text("已停用")
            await expect(page.locator("#robot-fields")).to_contain_text("已就绪")
        await expect(other).to_contain_text("已停用")
        await expect(page.locator("#robot-fields")).to_contain_text("未就绪")
        assert reads == ["fleet/stream?selected=test-binding"]


@pytest.mark.parametrize("manual_retry", [False, True])
async def test_lost_stream_marks_last_view_and_recovers(configuration, postgres_store, tmp_path, manual_retry):
    async with fleet_page(configuration, postgres_store, tmp_path) as (_, _, _, _, page):
        row = page.locator('[data-binding-id="test-binding"]')
        await page.route("**/fleet/stream*", lambda route: route.abort())
        await page.locator("#refresh-robot").click()
        await expect(page.locator("#robot-status")).to_contain_text("实时连接中断")
        await expect(row).to_contain_text("历史")
        await expect(page.locator("#robot-fields")).not_to_contain_text("已就绪")
        await expect(page.locator("#workflow-new")).to_be_disabled()
        await expect(page.locator("#robot-approval-toggle")).to_be_disabled()
        await page.unroute_all(behavior="wait")
        if manual_retry:
            await page.locator("#refresh-robot").click()
        await expect(page.locator("#robot-fields")).to_contain_text("已就绪")
        await expect(row).not_to_contain_text("历史")


async def test_slow_switch_preserves_list_and_never_shows_other_robot_controls(configuration, postgres_store, tmp_path):
    async with fleet_page(configuration, postgres_store, tmp_path) as (_, _, _, _, page):
        reads = record_fleet_reads(page)
        a = page.locator('[data-binding-id="test-binding"]')
        b = page.locator('[data-binding-id="binding-b"]')
        async with delayed_subscription(page, "**/fleet/stream?selected=binding-b") as (arrived, _):
            await b.click()
            await asyncio.wait_for(arrived.wait(), 5)
            await expect(a).to_contain_text("机器人空闲")
            await expect(page.locator("#robot-list")).not_to_contain_text("历史")
            await expect(b).to_have_attribute("aria-pressed", "true")
            await expect(page.locator("#robot-status")).to_contain_text("正在读取 binding-b")
            await expect(page.locator("#robot-fields")).to_be_empty()
            await expect(page.locator("#workflows")).to_be_hidden()
            await expect(page.locator("#robot-approval")).to_be_hidden()
            await a.click()
            await expect(page.locator("#robot-fields")).to_contain_text("已就绪")
        await expect(a).to_have_attribute("aria-pressed", "true")
        await expect(page.locator("#robot-fields")).to_contain_text("研发桌一")
        assert reads == ["fleet/stream?selected=binding-b", "fleet/stream?selected=test-binding"]


async def test_pending_stream_cannot_restore_previous_customer(configuration, postgres_store, tmp_path):
    async with fleet_page(configuration, postgres_store, tmp_path) as (_, _, _, _, page):
        async with delayed_subscription(page, "**/fleet/stream?selected=test-binding") as (arrived, _):
            await page.locator("#refresh-robot").click()
            await asyncio.wait_for(arrived.wait(), 5)
            await open_fleet(page, "device-b")
            await expect(page.locator("#robot-status")).to_contain_text("尚未登记")
        await expect(page.locator("#robot-fields")).to_be_empty()
        await expect(page.locator("#robot-list")).to_be_empty()


async def test_robot_reconnect_publishes_matching_list_and_detail(configuration, postgres_store, tmp_path):
    async with fleet_page(configuration, postgres_store, tmp_path) as (app, base, web, ws, page):
        old_generation = (await web.get("/api/robot-agent/robots/test-binding")).json()["robot"]["generation"]
        async with delayed_subscription(page) as (arrived, release):
            await page.locator("#refresh-robot").click()
            await asyncio.wait_for(arrived.wait(), 5)
            await ws.close()
            async with robot_link(app, base):
                release.set()
                await expect(page.locator("#robot-fields")).to_contain_text("已就绪")
                detail = (await web.get("/api/robot-agent/robots/test-binding")).json()
                assert detail["robot"]["generation"] > old_generation
                assert detail["robot"]["generation"] == detail["snapshot"]["generation"]


async def test_bad_report_only_affects_its_robot_and_recovers(configuration, postgres_store, tmp_path):
    async with fleet_page(configuration, postgres_store, tmp_path) as (app, base, _, ws, page):
        a = page.locator('[data-binding-id="test-binding"]')
        b = page.locator('[data-binding-id="binding-b"]')
        await expect(b).to_contain_text("离线")
        await b.evaluate("""button => {
            window.otherRowChanges = 0;
            new MutationObserver(records => window.otherRowChanges += records.length)
                .observe(button, {attributes:true, childList:true, characterData:true, subtree:true});
        }""")
        # Corrupt only A's stored observation in the isolated session.
        app.state.robot.sessions["test-customer","test-binding"].observations["nav_server_ready"]["value"] = 7
        await ws.send(json.dumps({"type":"readiness", "busy":False}))
        await expect(a).to_contain_text("上报资料有误")
        assert await page.evaluate("window.otherRowChanges") == 0
        await a.evaluate("node => window.rowA = node")
        async with robot_link(app, base, name="robot-b", token="device-b", binding="binding-b") as other:
            await expect(a).to_contain_text("上报资料有误")
            await expect(b).to_contain_text("机器人空闲")
            assert await a.evaluate("node => window.rowA === node")
            await expect(page.locator("#robot-fields")).not_to_contain_text("已就绪")
            await expect(page.locator("#workflow-new")).to_be_disabled()
            await other.send(json.dumps({"type":"readiness", "nav_server_ready":False}))
            await b.click()
            await expect(page.locator("#robot-fields")).to_contain_text("未就绪")
            await expect(page.locator("#robot-fields")).to_contain_text("B的地点")
            await a.click()
            await expect(page.locator("#robot-fields")).to_contain_text("上报资料有误")
            await expect(page.locator("#robot-list")).not_to_contain_text("历史")
        await expect(b).to_contain_text("离线")
        await ws.send(json.dumps({"type":"readiness", "nav_server_ready":True}))
        await expect(page.locator("#robot-fields")).to_contain_text("已就绪")
        await expect(a).not_to_contain_text("上报资料有误")


async def test_removed_selected_action_falls_back_to_remaining_action(configuration, postgres_store, tmp_path):
    configuration["users"][0]["roles"] = ["maintainer"]
    configuration["policy"]["actions"]["test-customer"]["vla_skill"] = "allow"
    async with fleet_page(configuration, postgres_store, tmp_path, skills=("move_to", "vla_skill")) as (_, _, web, ws, page):
        res = await web.post(
            "/api/robot-agent/resources/capabilities/versions?binding_id=test-binding",
            json={"entries": {"grasp": "抓取"}, "source_refs": ["ref"], "base_version": 0},
        )
        assert res.status_code == 201
        await ws.send(json.dumps({"type": "readiness", "busy": False, "brain_skills": ["grasp"]}))
        await page.locator("#workflow-new").click()
        action = page.locator("#workflow-action")
        target = page.locator("#workflow-target")
        await expect(action.locator("option")).to_have_count(2)
        await action.select_option("vla_skill")
        await expect(target).to_have_value("grasp")
        await ws.send(json.dumps({"type": "readiness", "brain_skills": []}))
        await expect(action.locator("option")).to_have_count(1)
        await expect(action).to_have_value("move_to")
        await expect(target.locator("option")).to_have_text(["研发桌一", "原地顺时针旋转 90°", "原地逆时针旋转 90°"])
        await expect(page.locator("#workflow-editor-status")).to_contain_text("原先选择的目标已不可用")
        await target.select_option("研发桌一")
        await expect(page.locator("#workflow-confirm")).to_be_enabled()

