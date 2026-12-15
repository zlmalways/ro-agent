"""Fleet workflow editing through the deployed API, browser, real storage and robot protocol."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import json
import multiprocessing
import os
import socket

import httpx
import pytest
import pytest_asyncio
from playwright.async_api import async_playwright, expect
from websockets.asyncio.client import connect

from robot_agent.deployment import build_app
from robot_agent.domain.models import Plan, PlanStep, Task
from tests.acceptance.test_scheduling import add_b, platform, robot_link
from tests.fixtures.submission import wait_for_task
from tests.fixtures.fleet import open_fleet
from tests.integration.test_robot_ws import live_app

pytestmark = pytest.mark.integration


async def test_reserve_from_two_pages_and_release(configuration, postgres_store, tmp_path):
    add_b(configuration)
    configuration["users"].append({"customer_id": "peer-customer", "actor_id": "peer", "roles": ["user"],
                                   "token_env": "PEER"})
    configuration["database"]["schema"] = await postgres_store.pool.fetchval("SELECT current_schema()")
    configuration["resources"] = {"use_reported_waypoints": True}
    configuration["deployment"].update(execution_enabled=True, host_id=socket.gethostname(),
                                       lock_path=str(tmp_path / "owner.lock"), advisory_key=490053)
    env = {"TEST_DSN": os.environ["RO_AGENT_TEST_DSN"], "TEST_USER_TOKEN": "web",
           "TEST_ROBOT_TOKEN": "device", "TOKEN_B": "device-b", "PEER": "peer"}
    app = build_app(configuration, environment=env)
    async with app.router.lifespan_context(app), live_app(app) as address, httpx.AsyncClient(
        base_url=address.replace("ws:", "http:"), headers={"Authorization": "Bearer web"}, trust_env=False
    ) as web, robot_link(app, address) as robot, async_playwright() as pw:
        url = "/api/robot-agent/robots/test-binding"
        source = {"name": "测试工作流", "steps": [{"action": "move_to", "args": {"location": "研发桌一"}}]}
        created = await web.post(url + "/workflows", json=source)
        assert created.status_code == 201
        flow = created.json()
        item = url + "/workflows/" + flow["workflow_id"]
        browser = await pw.chromium.launch(channel="msedge")
        try:
            pages = [await browser.new_page() for _ in range(2)]
            for page in pages:
                await page.goto(str(web.base_url))
                await open_fleet(page, "web")
                await page.locator('[data-binding-id="test-binding"]').click()
                await expect(page.get_by_role("button", name="选用此方案")).to_be_enabled()

            # Let both pages submit before either can observe the other page's reservation.
            submitted = asyncio.Barrier(2)
            async def send_together(route):
                await asyncio.wait_for(submitted.wait(), 5)
                await route.continue_()

            async def choose(page):
                await page.route("**/reserve", send_together, times=1)
                async with page.expect_response(lambda r: r.url.endswith("/reserve")) as response:
                    await page.get_by_role("button", name="选用此方案").click()
                return await response.value

            responses = await asyncio.gather(*(choose(p) for p in pages))
            assert sorted(r.status for r in responses) == [200, 409]
            success = next(r for r in responses if r.status == 200)
            task_id = (await success.json())["task_id"]
            retry = await web.post(item + "/reserve", json={"expected_version": 1},
                                   headers={"Idempotency-Key": success.request.headers["idempotency-key"]})
            assert retry.json()["task_id"] == task_id
            assert await postgres_store.pool.fetchval("SELECT count(*) FROM ra_execution_guard") == 1
            assert await postgres_store.pool.fetchval("SELECT count(*) FROM ra_tasks") == 1
            assert (await web.get(url + "/workflow-availability", headers={"Authorization": "Bearer peer"})).status_code == 404
            pending = (await web.get(url + "/workflow-availability")).json()["pending"]
            assert pending["workflow_id"] == flow["workflow_id"]
            denied = await web.post("/api/robot-agent/tasks/" + task_id + "/cancel",
                                    headers={"Authorization": "Bearer peer", "Idempotency-Key": "peer-cancel"},
                                    json={"expected_turn_id": task_id, "expected_version": pending["version"]})
            assert denied.status_code in (403, 404)
            assert (await web.put(item, json={"name": "后改的模板", "steps": source["steps"] * 2,
                                               "expected_version": 1})).status_code == 200
            forbidden = await web.post(url + "/workflow-tasks/" + task_id + "/start",
                                       json={"expected_version": pending["version"]},
                                       headers={"Idempotency-Key": "unauthorized"})
            assert forbidden.status_code == 403
            page = pages[0]
            await page.reload()
            await open_fleet(page, "web")
            await page.locator('[data-binding-id="test-binding"]').click()
            held = page.locator("#workflow-list .workflow-row.is-held")
            await expect(page.locator("#workflow-list .workflow-row")).to_have_count(1)
            await expect(held.locator("strong")).to_have_text(source["name"])
            await expect(held.locator("p")).to_have_text("移动到 · 研发桌一")
            await expect(held).to_contain_text("已占用")
            await expect(held.get_by_role("button", name="编辑")).to_have_count(0)
            await expect(held.get_by_role("button", name="选用此方案")).to_have_count(0)
            await expect(held.get_by_role("button", name="取消占用")).to_be_enabled()
            await expect(page.locator("#workflow-selection-status")).to_be_empty()
            assert (await web.get("/api/robot-agent/tasks/" + task_id)).json()["state"] == "WAITING_START"
            await expect(page.get_by_role("button", name="开始执行")).to_be_disabled()
            await page.get_by_role("button", name="取消占用").click()
            await expect(held).to_have_count(0)
            await expect(page.locator("#workflow-list")).to_contain_text("后改的模板")
            await expect(page.get_by_role("button", name="选用此方案")).to_be_enabled()
            assert (await web.get("/api/robot-agent/tasks/" + task_id)).json()["state"] == "CANCELLED"

            again = await web.post(item + "/reserve", json={"expected_version": 2},
                                   headers={"Idempotency-Key": "second-reservation"})
            assert again.status_code == 200
            ordinary = await web.post("/api/robot-agent/tasks", json={"text": "去研发桌一"},
                                      headers={"Idempotency-Key": "while-reserved"})
            ordinary.raise_for_status()
            async with asyncio.timeout(5):
                while (await web.get("/api/robot-agent/tasks/" + ordinary.json()["task_id"])).json()["state"] != "QUEUED":
                    await asyncio.sleep(.03)
            assert await postgres_store.pool.fetchval("SELECT count(*) FROM ra_commands") == 0
            await robot.close()
            async with asyncio.timeout(5):
                while await postgres_store.pool.fetchval("SELECT count(*) FROM ra_execution_guard"):
                    await asyncio.sleep(.03)
            assert (await web.get("/api/robot-agent/tasks/" + again.json()["task_id"])).json()["state"] == "CANCELLED"
        finally:
            await browser.close()


@pytest_asyncio.fixture
async def reserved_workflow(configuration, postgres_store, tmp_path, request):
    configuration["users"][0]["roles"].extend(["approver", "maintainer"])
    configuration["users"].append({"customer_id": "other-customer", "actor_id": "other-approver",
                                   "roles": ["approver"], "token_env": "OTHER_TOKEN"})
    configuration["database"]["schema"] = await postgres_store.pool.fetchval("SELECT current_schema()")
    configuration["resources"] = {"use_reported_waypoints": True}
    configuration["policy"]["actions"]["test-customer"]["vla_skill"] = getattr(request, "param", "require_confirmation")
    configuration["deployment"].update(execution_enabled=True, host_id=socket.gethostname(),
                                       lock_path=str(tmp_path / "owner.lock"), advisory_key=490054)
    app = build_app(configuration, environment={"TEST_DSN": os.environ["RO_AGENT_TEST_DSN"], "TEST_USER_TOKEN": "web",
                                               "TEST_ROBOT_TOKEN": "device", "OTHER_TOKEN": "other"})
    async with app.router.lifespan_context(app), live_app(app) as address, httpx.AsyncClient(
        base_url=address.replace("ws:", "http:"), headers={"Authorization": "Bearer web"}, trust_env=False
    ) as web, connect(address + "/api/voice/robot/ws?robot_id=test-robot",
                      additional_headers={"x-robot-token": "device"}, proxy=None) as robot:
        await robot.recv()
        await robot.send(json.dumps({"type": "hello", "robot_id": "test-robot", "skills": ["move_to", "vla_skill"]}))
        await robot.recv()
        await robot.send(json.dumps({"type": "readiness", "map": "测试地图", "waypoint_names": ["冰箱"], "busy": False,
                                     "brain_skills": ["pick_cola"], "brain_server_ready": True, "brain_engine": "ready",
                                     "nav_server_ready": True}))
        (await web.post("/api/robot-agent/resources/capabilities/versions?binding_id=test-binding",
                        json={"entries": {"pick_cola": "拿可乐"}, "base_version": 0, "source_refs": ["TEST"]})).raise_for_status()
        url = "/api/robot-agent/robots/test-binding"
        async with asyncio.timeout(5):
            while "pick_cola" not in (await web.get(url)).json()["snapshot"]["brain_skills"]:
                await asyncio.sleep(.02)
        steps = [{"action": "move_to", "args": {"location": "冰箱"}}, {"action": "vla_skill", "args": {"skill_id": "pick_cola"}}]
        created = await web.post(url + "/workflows", json={"name": "取可乐", "steps": steps})
        created.raise_for_status()
        item = url + "/workflows/" + created.json()["workflow_id"]
        selected = await web.post(item + "/reserve", json={"expected_version": 1}, headers={"Idempotency-Key": "reserve"})
        selected.raise_for_status()
        held = (await web.get(url + "/workflow-availability")).json()["pending"]
        yield web, robot, url, item, held


async def test_saved_workflows_recheck_each_step_on_fleet_updates(reserved_workflow, postgres_store):
    web, robot, url, item, _ = reserved_workflow
    capabilities = "/api/robot-agent/resources/capabilities/versions?binding_id=test-binding"
    skills = {"pick_cola": "拿可乐", "open_door": "开门"}

    async def report(available, waypoints):
        await robot.send(json.dumps({"type": "readiness", "brain_skills": available, "waypoint_names": waypoints}))

    (await web.post(capabilities, json={"entries": skills, "base_version": 1, "source_refs": ["TEST"]})).raise_for_status()
    await report(list(skills), ["冰箱"])
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(channel="msedge")
        try:
            page = await browser.new_page()
            await page.goto(str(web.base_url))
            await open_fleet(page, "web")
            await page.locator("#workflow-release").click()
            await expect(page.locator("#robot-fields")).to_contain_text("open_door")
            await page.locator("#workflow-new").click()
            await page.locator("#workflow-name").fill("开门方案")
            await page.locator("#workflow-action").select_option("vla_skill")
            await page.locator("#workflow-target").select_option("open_door")
            await page.locator("#workflow-confirm").click()
            await page.locator("#workflow-save").click()

            rows = page.locator("#workflow-list .workflow-row")
            cola = rows.filter(has_text="取可乐")
            door = rows.filter(has_text="开门方案")
            use = cola.get_by_role("button", name="选用此方案")
            other = door.get_by_role("button", name="选用此方案")
            await expect(use).to_be_enabled()
            await expect(other).to_be_enabled()
            requests = []
            page.on("request", lambda r: requests.append(r.url) if r.url.endswith("/reserve") else None)

            # The registered label survives loss of the skill in the live report.
            await report(["open_door"], ["冰箱"])
            await expect(cola).to_contain_text("拿可乐")
            await expect(cola.locator(".workflow-issue")).to_have_text("技能已失效")
            await expect(use).to_be_disabled()
            await expect(other).to_be_enabled()
            await use.dispatch_event("click")
            await expect(cola.get_by_role("button", name="编辑")).to_be_enabled()
            denied = await web.post(item + "/reserve", json={"expected_version": 1},
                                    headers={"Idempotency-Key": "invalid-skill"})
            assert denied.status_code == 422 and denied.json()["detail"] == "SKILL_UNVERIFIED"
            assert not await postgres_store.pool.fetchval("SELECT count(*) FROM ra_execution_guard")

            await report(list(skills), [])
            await expect(cola.locator(".workflow-issue")).to_have_text("航点已失效")
            await expect(use).to_be_disabled()
            await expect(other).to_be_enabled()
            await report(list(skills), ["冰箱"])
            await expect(cola.locator(".workflow-issue")).to_have_count(0)
            await expect(use).to_be_enabled()

            # Removing the registration must also invalidate the step and preserve its original ID.
            (await web.post(capabilities, json={"entries": {"open_door": "开门"}, "base_version": 2,
                                                "source_refs": ["TEST"]})).raise_for_status()
            await expect(cola).to_contain_text("pick_cola")
            await expect(use).to_be_disabled()
            await expect(other).to_be_enabled()
            await cola.get_by_role("button", name="编辑").click()
            await expect(page.locator("#workflow-editor-status")).to_contain_text("第 2 步")
            await expect(page.locator("#workflow-save")).to_be_disabled()
            await page.locator("#workflow-steps li").nth(1).get_by_role("button", name="修改").click()
            await page.locator("#workflow-target").select_option("open_door")
            await page.locator("#workflow-confirm").click()
            await page.locator("#workflow-save").click()
            await expect(cola).to_contain_text("开门")
            await expect(use).to_be_enabled()
            assert not requests

            await other.click()
            await expect(door.locator(".workflow-held-label")).to_contain_text("已占用")
            await expect(rows).to_have_count(2)
            await expect(page.locator("#workflow-selection-status")).to_be_empty()
            await expect(door.get_by_role("button", name="选用此方案")).to_have_count(0)
            await expect(door.get_by_role("button", name="取消占用")).to_be_enabled()
            await page.set_viewport_size({"width": 390, "height": 844})
            await expect(door.get_by_role("button", name="开始执行")).to_be_visible()
            assert await door.evaluate("row => row.scrollWidth <= row.clientWidth")
            await expect(use).to_have_attribute("aria-disabled", "true")
            await use.dispatch_event("click")
            await expect(page.locator("#workflow-selection-status")).to_have_text("机器人在忙")
            await door.get_by_role("button", name="开始执行").click()
            command = await next_command(robot)
            assert command["args"] == {"skill_id": "open_door"}
            await feedback(robot, command, "succeeded")
            await expect(other).to_be_enabled()
            assert len(requests) == 1
            assert not await postgres_store.pool.fetchval("SELECT count(*) FROM ra_execution_guard")
        finally:
            await browser.close()


async def test_two_start_clicks_execute_reserved_steps_once(reserved_workflow, postgres_store):
    web, robot, url, item, held = reserved_workflow
    task_id = held["task_id"]
    start = url + "/workflow-tasks/" + task_id + "/start"
    body = {"expected_version": held["version"]}
    assert (await web.post(start, json=body, headers={"Authorization": "Bearer other",
                                                     "Idempotency-Key": "other-start"})).status_code == 404
    (await web.put(item, json={"expected_version": 1, "name": "只导航",
                               "steps": [{"action": "move_to", "args": {"location": "冰箱"}}]})).raise_for_status()
    assert await postgres_store.pool.fetchval("SELECT count(*) FROM ra_decisions WHERE kind='approval'") == 0
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(robot.recv(), .3)
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(channel="msedge")
        try:
            pages = [await browser.new_page() for _ in range(2)]
            for page in pages:
                await page.goto(str(web.base_url))
                await open_fleet(page, "web")
                held_row = page.locator("#workflow-list .workflow-row.is-held")
                await expect(held_row.locator("strong")).to_have_text("取可乐")
                await expect(held_row.locator("p")).to_have_text("移动到 · 冰箱 → 调用技能 · 拿可乐")
                await expect(held_row.get_by_role("button", name="开始执行")).to_be_enabled()

            async def start_from(page):
                async with page.expect_response(lambda r: r.url.endswith("/start")) as sent:
                    await page.get_by_role("button", name="开始执行").click()
                return await sent.value

            responses = await asyncio.gather(*(start_from(page) for page in pages))
            assert sorted(r.status for r in responses) == [202, 409]
            ok = next(r for r in responses if r.status == 202)
            first = json.loads(await asyncio.wait_for(robot.recv(), 5))
            assert first["skill"] == "move_to" and first["args"] == {"location": "冰箱"}
            retry = await web.post(start, json=body, headers={"Idempotency-Key": ok.request.headers["idempotency-key"]})
            assert retry.status_code == 202 and retry.json()["task_id"] == task_id
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(robot.recv(), .35)
            assert not (await web.get(url + "/workflow-availability")).json()["available"]
            await robot.send(json.dumps({"type": "cmd_status", "cmd_id": first["cmd_id"], "state": "succeeded"}))
            second = json.loads(await asyncio.wait_for(robot.recv(), 5))
            assert second["skill"] == "vla_skill" and second["args"] == {"skill_id": "pick_cola"}
            await robot.send(json.dumps({"type": "cmd_status", "cmd_id": second["cmd_id"], "state": "succeeded"}))
            async with asyncio.timeout(5):
                while not (await web.get(url + "/workflow-availability")).json()["available"]:
                    await asyncio.sleep(.03)
            result = (await web.get("/api/robot-agent/tasks/" + task_id)).json()
            assert result["state"] == "SUCCEEDED" and result["allocation_robot_binding_id"] is None
            assert [m["content"] for m in result["messages"] if m["role"] == "user"] == ["取可乐", "开始执行这个工作流。"]
            assert [c["command_id"] for c in result["result_summary"]] == [first["cmd_id"], second["cmd_id"]]
            assert await postgres_store.pool.fetchval("SELECT count(*) FROM ra_decisions WHERE kind='approval'") == 1
        finally:
            await browser.close()


@pytest.mark.parametrize("scenario,reserved_workflow", [("cancel", "require_confirmation"), ("disconnect", "require_confirmation"),
                                                        ("not_ready", "require_confirmation"), ("denied", "deny")],
                         indirect=["reserved_workflow"])
async def test_stale_or_blocked_workflow_sends_no_command(reserved_workflow, postgres_store, scenario):
    web, robot, url, _, held = reserved_workflow
    task_id = held["task_id"]
    task_url = "/api/robot-agent/tasks/" + task_id
    if scenario == "cancel":
        (await web.post(task_url + "/cancel", json={"expected_version": held["version"], "expected_turn_id": task_id},
                        headers={"Idempotency-Key": "cancel-first"})).raise_for_status()
    elif scenario == "disconnect":
        await robot.close()
        async with asyncio.timeout(5):
            while (await web.get(task_url)).json()["state"] != "CANCELLED":
                await asyncio.sleep(.02)
    elif scenario == "not_ready":
        await robot.send(json.dumps({"type": "readiness", "nav_server_ready": False}))
        async with asyncio.timeout(5):
            while (await web.get(url)).json()["snapshot"]["readiness"]["nav_server_ready"]:
                await asyncio.sleep(.02)

    start = await web.post(url + "/workflow-tasks/" + task_id + "/start", json={"expected_version": held["version"]},
                           headers={"Idempotency-Key": "stale-start"})
    if scenario in {"cancel", "disconnect"}:
        assert start.status_code == 409
        assert (await web.get(task_url)).json()["state"] == "CANCELLED"
    else:
        assert start.status_code == 202
        async with asyncio.timeout(5):
            while (view := (await web.get(task_url)).json())["state"] != "BLOCKED":
                await asyncio.sleep(.03)
        assert view["error"]["code"] == ("AUTHORIZATION_DENY" if scenario == "denied" else "READINESS_UNKNOWN")
        assert view["allocation_robot_binding_id"] is None
    if scenario != "disconnect":
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(robot.recv(), .3)
    assert await postgres_store.pool.fetchval("SELECT count(*) FROM ra_commands") == 0



async def test_observer_sees_reservation_and_release_without_refresh(reserved_workflow):
    web, _, url, item, held = reserved_workflow
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(channel="msedge")
        try:
            page = await browser.new_page()
            await page.goto(str(web.base_url))
            await open_fleet(page, "web")
            row = page.locator('[data-binding-id="test-binding"]')
            await expect(row).to_contain_text("平台已占用")
            await expect(row).to_contain_text("机器人空闲")
            task_id = held["task_id"]
            cancel = await web.post("/api/robot-agent/tasks/" + task_id + "/cancel",
                                    json={"expected_version":held["version"], "expected_turn_id":task_id},
                                    headers={"Idempotency-Key":"release-for-viewer"})
            cancel.raise_for_status()
            await expect(row).not_to_contain_text("平台已占用")
            await expect(page.locator("#workflow-list .workflow-row.is-held")).to_have_count(0)
            again = await web.post(item + "/reserve", json={"expected_version":1},
                                   headers={"Idempotency-Key":"reserve-for-viewer"})
            again.raise_for_status()
            await expect(row).to_contain_text("平台已占用")
            await expect(page.locator("#workflow-list .workflow-row.is-held")).to_be_visible()
        finally:
            await browser.close()


async def test_first_workflow_action_reports_failure(reserved_workflow, postgres_store):
    web, robot, url, _, held = reserved_workflow
    task_id = held["task_id"]
    (await web.post(f"{url}/workflow-tasks/{task_id}/start", json={"expected_version": held["version"]},
                    headers={"Idempotency-Key": "start"})).raise_for_status()
    command = await next_command(robot)
    assert command["skill"] == "move_to" and command["args"] == {"location": "冰箱"}
    await feedback(robot, command, "failed")
    ended = await wait_for_task(web, task_id, states={"BLOCKED"})
    assert ended["error"]["code"] == "ACTION_FAILED" and ended["error"]["execution_status"] == "FAILED"
    assert [(c["command_id"], c["outcome"]) for c in ended["result_summary"]] == [(command["cmd_id"], "FAILED")]
    assert ended["allocation_robot_binding_id"] is None
    assert (await web.get(url + "/workflow-availability")).json()["available"]
    assert await postgres_store.pool.fetchval("SELECT count(*) FROM ra_commands WHERE task_id=$1", task_id) == 1
    await no_command(robot)


async def next_command(robot):
    frame = json.loads(await asyncio.wait_for(robot.recv(), 6))
    assert frame["type"] == "command"
    return frame


async def no_command(robot):
    # Covers multiple passes of the 0.1s dispatch loop.
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(robot.recv(), .45)


async def feedback(robot, command, state):
    await robot.send(json.dumps({"type": "cmd_status", "cmd_id": command["cmd_id"], "state": state}))


ROBOT_URL = "/api/robot-agent/robots/test-binding"


async def save_navigation_workflow(web):
    step = {"action": "move_to", "args": {"location": "研发桌一"}}
    created = await web.post(ROBOT_URL + "/workflows", json={"name": "测试两次导航", "steps": [step, step]})
    created.raise_for_status()
    return ROBOT_URL + "/workflows/" + created.json()["workflow_id"]


async def reserve(web, item):
    response = await web.post(item + "/reserve", json={"expected_version": 1}, headers={"Idempotency-Key": "reserve"})
    response.raise_for_status()
    held = (await web.get(ROBOT_URL + "/workflow-availability")).json()["pending"]
    assert held["task_id"] == response.json()["task_id"]
    return held


async def start(web, held):
    response = await web.post(ROBOT_URL + "/workflow-tasks/" + held["task_id"] + "/start",
                              json={"expected_version": held["version"]}, headers={"Idempotency-Key": "start"})
    assert response.status_code == 202, response.text


async def send_chat(page):
    await page.locator("#sidebar-new").click()
    await page.get_by_label("任务指令").fill("去研发桌一")
    async with page.expect_response(lambda r: r.url.endswith("/messages")) as sent:
        await page.locator("#send").click()
    response = await sent.value
    assert response.status == 202
    return (await response.json())["task_id"]


@pytest.mark.parametrize("order", ["ordinary_first", "workflow_cancel", "workflow_complete"])
async def test_workflow_and_ordinary_chat_share_robot(configuration, postgres_store, tmp_path, order):
    configuration["users"][0]["roles"].append("approver")
    async with platform(configuration, postgres_store, tmp_path, execute=True) as (app, address, web, prompts):
        async with robot_link(app, address) as robot, async_playwright() as pw:
            browser = await pw.chromium.launch(channel="msedge")
            try:
                page = await browser.new_page()
                await page.goto(str(web.base_url))
                await open_fleet(page, "web")
                item = await save_navigation_workflow(web)
                if order == "ordinary_first":
                    ordinary = await send_chat(page)
                    navigation = await next_command(robot)
                    running = await wait_for_task(web, ordinary, states={"RUNNING"})
                    assert running["allocation_robot_binding_id"] == "test-binding"
                    await page.get_by_role("link", name="舰队", exact=True).click()
                    await page.wait_for_function("() => selectedFleetDetail()?.availability?.reason === '机器人在忙'")
                    await expect(page.locator("#robot-status")).to_contain_text("本次读取")
                    use = page.get_by_role("button", name="选用此方案")
                    await expect(use).to_have_attribute("aria-disabled", "true")
                    await use.click(force=True)
                    await expect(page.locator("#workflow-selection-status")).to_have_text("机器人在忙")
                    refused = await web.post(item + "/reserve", json={"expected_version": 1},
                                             headers={"Idempotency-Key": "while-running"})
                    assert refused.status_code == 409 and refused.json()["detail"] == "机器人在忙"
                    assert await postgres_store.pool.fetchval("SELECT count(*) FROM ra_tasks") == 1
                else:
                    held = await reserve(web, item)
                    await robot.send(json.dumps({"type": "readiness", "busy": False}))
                    ordinary = await send_chat(page)
                    waiting = await wait_for_task(web, ordinary, states={"QUEUED"})
                    assert waiting["allocation_robot_binding_id"] is None
                    assert await postgres_store.pool.fetchval("SELECT task_id FROM ra_execution_guard") == held["task_id"]
                    assert not prompts
                    await no_command(robot)
                    if order == "workflow_cancel":
                        cancelled = await web.post("/api/robot-agent/tasks/" + held["task_id"] + "/cancel",
                                                   json={"expected_turn_id": held["task_id"], "expected_version": held["version"]},
                                                   headers={"Idempotency-Key": "cancel"})
                        cancelled.raise_for_status()
                        assert cancelled.json()["state"] == "CANCELLED"
                    else:
                        await start(web, held)
                        for _ in range(2):
                            command = await next_command(robot)
                            assert command["skill"] == "move_to"
                            assert await postgres_store.pool.fetchval("SELECT task_id FROM ra_execution_guard") == held["task_id"]
                            await feedback(robot, command, "succeeded")
                        await wait_for_task(web, held["task_id"], states={"SUCCEEDED"})
                    navigation = await next_command(robot)
                    assert await postgres_store.pool.fetchval("SELECT task_id FROM ra_execution_guard") == waiting["turn_id"]
                assert navigation["skill"] == "move_to" and navigation["args"] == {"location": "研发桌一"}
                await feedback(robot, navigation, "succeeded")
                done = await wait_for_task(web, ordinary, states={"SUCCEEDED"})
                assert [c["command_id"] for c in done["result_summary"]] == [navigation["cmd_id"]]
                assert len(prompts) == 1 and done["allocation_robot_binding_id"] is None
                assert (await web.get(ROBOT_URL + "/workflow-availability")).json()["available"]
                await no_command(robot)
            finally:
                await browser.close()


def serve_restart_test(configuration, report_port):
    # A dedicated loopback process allows a real restart with its robot still connected.
    import uvicorn
    app = build_app(configuration, environment={"TEST_DSN": os.environ["RO_AGENT_TEST_DSN"],
                    "TEST_USER_TOKEN": "web", "TEST_ROBOT_TOKEN": "device"})
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        report_port.send(sock.getsockname()[1])
        report_port.close()
        uvicorn.Server(uvicorn.Config(app, log_level="error", ws="websockets-sansio")).run(sockets=[sock])


@asynccontextmanager
async def restart_test_server(configuration):
    ctx = multiprocessing.get_context("spawn")
    reader, writer = ctx.Pipe(duplex=False)
    proc = ctx.Process(target=serve_restart_test, args=(configuration, writer))
    proc.start()
    writer.close()
    try:
        assert await asyncio.to_thread(reader.poll, 10), "test server did not report its port"
        address = f"127.0.0.1:{reader.recv()}"
        async with httpx.AsyncClient(base_url="http://" + address, trust_env=False,
                                     headers={"Authorization": "Bearer web"}) as web:
            async with asyncio.timeout(10):
                while proc.is_alive():
                    try:
                        response = await web.get("/api/robot-agent/session")
                    except httpx.ConnectError:
                        await asyncio.sleep(.04)
                        continue
                    response.raise_for_status()
                    break
                else:
                    pytest.fail(f"test platform exited during startup: {proc.exitcode}")
            yield web, "ws://" + address
    finally:
        reader.close()
        if proc.is_alive():
            proc.kill()
        await asyncio.to_thread(proc.join, 10)
        assert not proc.is_alive()
        proc.close()


async def connect_test_robot(web, address):
    robot = await connect(address + "/api/voice/robot/ws?robot_id=test-robot",
                          additional_headers={"x-robot-token": "device"}, proxy=None)
    try:
        await robot.recv()
        await robot.send(json.dumps({"type": "hello", "robot_id": "test-robot", "skills": ["move_to"]}))
        await robot.recv()
        await robot.send(json.dumps({"type": "readiness", "busy": False, "nav_server_ready": True,
                                     "map": "测试地图", "waypoint_names": ["研发桌一"]}))
        async with asyncio.timeout(5):
            while "研发桌一" not in ((await web.get(ROBOT_URL)).json().get("snapshot") or {}).get("waypoints", {}):
                await asyncio.sleep(.02)
        return robot
    except BaseException:
        await robot.close()
        raise


@pytest.mark.parametrize("dispatched", [False, True], ids=["waiting_start", "awaiting_receipt"])
async def test_workflow_survives_restart_as_history(configuration, postgres_store, tmp_path, dispatched):
    configuration["users"][0]["roles"].append("approver")
    configuration["database"]["schema"] = await postgres_store.pool.fetchval("SELECT current_schema()")
    configuration["resources"] = {"use_reported_waypoints": True}
    configuration["deployment"].update(execution_enabled=True, host_id=socket.gethostname(),
                                       lock_path=str(tmp_path / "owner.lock"), advisory_key=490055)
    async with restart_test_server(configuration) as (web, address):
        first_link = await connect_test_robot(web, address)
        item = await save_navigation_workflow(web)
        held = await reserve(web, item)
        task_id = held["task_id"]
        if dispatched:
            await start(web, held)
            first = await next_command(first_link)
            assert first["args"] == {"location": "研发桌一"}
        await no_command(first_link)
        before = (await web.get("/api/robot-agent/tasks/" + task_id)).json()
        assert before["state"] == ("RUNNING" if dispatched else "WAITING_START")
        assert before["allocation_robot_binding_id"] == "test-binding"
    await first_link.wait_closed()
    async with restart_test_server(configuration) as (web, address):
        ended = (await web.get("/api/robot-agent/tasks/" + task_id)).json()
        assert (ended["state"], ended["reason_code"]) == ("CANCELLED", "RESTART_TASK_LOST")
        assert ended["allocation_robot_binding_id"] is None
        assert ended["error"]["execution_status"] == ("UNKNOWN" if dispatched else "NOT_SENT")
        events = await postgres_store.pool.fetchval(
            "SELECT public_payload->>'step_outcomes' FROM ra_task_events WHERE task_id=$1 AND event_type='task_abandoned'",
            task_id)
        assert json.loads(events) == {"s1": "RESULT_UNKNOWN" if dispatched else "NOT_SENT", "s2": "NOT_SENT"}
        fresh_link = await connect_test_robot(web, address)
        try:
            await no_command(fresh_link)
            assert (await web.get(ROBOT_URL + "/workflow-availability")).json()["available"]
        finally:
            await fresh_link.close()


@pytest.mark.parametrize("race", [False, True], ids=["waiting", "competing"])
async def test_queue_and_pinned_plan_do_not_reserve_the_robot(configuration, postgres_store, race):
    # Use real queue records and robot reports. Read inside the same transaction
    # so the background scheduler cannot advance the fixture between assertions.
    add_b(configuration)
    configuration["database"]["schema"] = await postgres_store.pool.fetchval("SELECT current_schema()")
    configuration["resources"] = {"use_reported_waypoints": True}
    env = {"TEST_DSN": os.environ["RO_AGENT_TEST_DSN"], "TEST_USER_TOKEN": "web",
           "TEST_ROBOT_TOKEN": "device", "TOKEN_B": "device-b"}
    app = build_app(configuration, environment=env)
    async with app.router.lifespan_context(app), live_app(app) as address, robot_link(app, address):
        service = app.state.service
        context = await app.state.identity.resolve_web("web")
        async with service.store.system_unit_of_work() as tx:
            task = Task("test-queue", context.customer_id, "user", context.actor_id, "去研发桌一",
                        state="QUEUED", unit_id="queue-unit")
            await tx.insert_task(task)
            reason, _, _ = await service._workflow_availability(tx, context, "test-binding")
            assert not reason
            # A plan can name A before the task actually takes its lock.
            binding = await tx.get_binding(context.customer_id, "test-binding")
            snap = await service.resources.snapshot_for_binding(tx, context, binding)
            step = PlanStep("s1", "move_to", {"location": "研发桌一"}, (), (snap.waypoints["研发桌一"],))
            await tx.save_task(replace(task, version=2, plan=Plan("queued-plan", 1, (step,), snap.snapshot_id),
                                       snapshot=snap))
        async with robot_link(app, address, name="robot-b", token="device-b", binding="binding-b"), httpx.AsyncClient(
            base_url=address.replace("ws:", "http:"), headers={"Authorization": "Bearer web"}, trust_env=False
        ) as web:
            url = "/api/robot-agent/robots/"
            assert (await web.get(url + "test-binding/workflow-availability")).json()["available"]
            assert (await web.get(url + "binding-b/workflow-availability")).json()["available"]
            flow = await web.post(url + "test-binding/workflows", json={
                "name": "测试等待中的机器人", "steps": [{"action":"move_to", "args":{"location":"研发桌一"}}]})
            flow.raise_for_status()
            reserve_request = web.post(url + "test-binding/workflows/" + flow.json()["workflow_id"] + "/reserve",
                                       headers={"Idempotency-Key": "while-queued"}, json={"expected_version": 1})
            async def claim_for_dispatch():
                async with service.store.system_unit_of_work() as tx:
                    waiting = await tx.load_task(task.task_id, for_update=True)
                    return await service._claim_first_action(tx, waiting, waiting.snapshot)

            if race:
                response, ordinary_won = await asyncio.gather(reserve_request, claim_for_dispatch())
            else:
                response, ordinary_won = await reserve_request, False
            if ordinary_won:
                assert response.status_code == 409, response.text
                owner = task.task_id
            else:
                assert response.status_code == 200, response.text
                owner = response.json()["task_id"]
            holders = await postgres_store.pool.fetch("SELECT binding_id, task_id FROM ra_execution_guard")
            assert [tuple(row) for row in holders] == [("test-binding", owner)]
            assert app.state.robot.sessions[context.customer_id, "test-binding"].allocation.task_id == owner
            assert await postgres_store.pool.fetchval("SELECT count(*) FROM ra_commands") == 0


async def test_workflow_editor_persists_scoped_steps_without_dispatch(configuration, postgres_store):
    add_b(configuration)
    configuration["users"][0]["roles"].append("maintainer")
    configuration["users"].append({"customer_id": "another", "actor_id": "other", "roles": ["user"],
                                   "token_env": "TEST_OTHER_USER"})
    configuration["database"]["schema"] = await postgres_store.pool.fetchval("SELECT current_schema()")
    configuration["resources"] = {"use_reported_waypoints": True}
    app = build_app(configuration, environment={
        "TEST_DSN": os.environ["RO_AGENT_TEST_DSN"], "TEST_USER_TOKEN": "web", "TEST_OTHER_USER": "other",
        "TEST_ROBOT_TOKEN": "device", "TOKEN_B": "device-b",
    })
    async with app.router.lifespan_context(app), live_app(app) as ws_address, httpx.AsyncClient(
        base_url=ws_address.replace("ws:", "http:"), headers={"Authorization": "Bearer web"}, trust_env=False
    ) as web, connect(ws_address + "/api/voice/robot/ws?robot_id=test-robot",
                      additional_headers={"x-robot-token": "device"}, proxy=None) as robot:
        await robot.recv()
        await robot.send(json.dumps({"type": "hello", "robot_id": "test-robot", "skills": ["move_to", "vla_skill"]}))
        await robot.recv()
        await robot.send(json.dumps({"type": "readiness", "map": "测试地图", "waypoint_names": ["冰箱", "研发桌一"],
                                     "brain_skills": ["pick_cola"], "busy": False, "nav_server_ready": True}))
        response = await web.post("/api/robot-agent/resources/capabilities/versions?binding_id=test-binding",
                                  json={"entries": {"pick_cola": "拿一罐可乐"}, "base_version": 0, "source_refs": ["TEST"]})
        assert response.status_code == 201
        url = "/api/robot-agent/robots/test-binding/workflows"
        async with asyncio.timeout(5):
            while "pick_cola" not in (await web.get("/api/robot-agent/robots/test-binding")).json()["snapshot"]["brain_skills"]:
                await asyncio.sleep(.02)

        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="msedge")
            try:
                page = await browser.new_page()
                await page.goto(str(web.base_url))
                await open_fleet(page, "web")
                await page.locator('[data-binding-id="test-binding"]').click()
                await page.locator("#workflow-new").click()
                fleet_reads = []
                page.on("request", lambda r: fleet_reads.append(r.url) if r.method == "GET"
                        and any(path in r.url for path in ("/api/robot-agent/robots", "/fleet/stream")) else None)
                await page.locator("#workflow-name").fill("测试取可乐")
                await page.locator("#workflow-target").select_option("冰箱")
                await page.locator("#workflow-confirm").click()
                await page.locator("#workflow-action").select_option("vla_skill")
                await page.locator("#workflow-target").select_option("pick_cola")
                await page.locator("#workflow-confirm").click()
                await robot.send(json.dumps({"type": "readiness", "brain_skills": []}))
                await expect(page.locator("#workflow-save")).to_be_disabled()
                await expect(page.locator("#workflow-editor-status")).to_contain_text("第 2 步")
                await expect(page.locator("#workflow-name")).to_have_value("测试取可乐")
                invalid = await web.post(url, json={
                    "name": "已失效的方案", "steps": [{"action": "vla_skill", "args": {"skill_id": "pick_cola"}}]})
                assert invalid.status_code == 422 and "技能已不可用" in invalid.json()["detail"]
                assert (await web.get(url)).json() == []
                await robot.send(json.dumps({"type": "readiness", "brain_skills": ["pick_cola"]}))
                await expect(page.locator("#workflow-save")).to_be_enabled()
                await page.locator("#workflow-save").click()
                await expect(page.locator("#workflow-list")).to_contain_text("拿一罐可乐")

                assert fleet_reads == []
                original, = (await web.get(url)).json()
                assert original["steps"] == [{"action": "move_to", "args": {"location": "冰箱"}},
                                             {"action": "vla_skill", "args": {"skill_id": "pick_cola"}}]
                await page.reload()
                await open_fleet(page, "web")
                await page.locator('[data-binding-id="test-binding"]').click()
                await page.locator("#workflow-list").get_by_role("button", name="编辑").click()
                await page.locator("#workflow-steps li").first.get_by_text("修改").click()
                await page.locator("#workflow-target").select_option("研发桌一")
                await page.locator("#workflow-confirm").click()
                await page.locator("#workflow-save").click()
                await expect(page.locator("#workflow-list")).to_contain_text("研发桌一")
                await page.locator('[data-binding-id="binding-b"]').click()
                await expect(page.locator("#workflow-list")).to_be_empty()
            finally:
                await browser.close()

        saved, = (await web.get(url)).json()
        assert saved["version"] == original["version"] + 1
        assert saved["steps"][0]["args"] == {"location": "研发桌一"}
        assert saved["steps"][1] == original["steps"][1]
        path = url + "/" + saved["workflow_id"]
        body = {"name": saved["name"], "steps": saved["steps"]}
        assert (await web.post(url, json=body)).status_code == 409
        assert (await web.put(path, json={**body, "expected_version": original["version"]})).status_code == 409
        assert (await web.get(url.replace("test-binding", "binding-b"))).json() == []
        assert (await web.get(url, headers={"Authorization": "Bearer other"})).status_code == 403
        assert (await web.post(url, json=body, headers={"Authorization": "Bearer other"})).status_code == 403
        response = await web.put(path, json={**body, "expected_version": saved["version"], "steps": [
            saved["steps"][0], {"action": "vla_skill", "args": {"skill_id": "unknown"}}]})
        assert response.status_code == 422 and "第 2 步" in response.json()["detail"]
        assert (await web.get(url)).json() == [saved]
        for table in ("ra_tasks", "ra_commands", "ra_execution_guard"):
            assert await postgres_store.pool.fetchval(f"SELECT count(*) FROM {table}") == 0
