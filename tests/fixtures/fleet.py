from playwright.async_api import expect


async def open_fleet(page, token):
    await page.get_by_role("link", name="设置").click()
    await page.get_by_label("访问凭据").fill(token)
    await page.get_by_role("button", name="连接服务").click()
    await expect(page.locator("#connection-status")).to_contain_text("已连接")
    await page.get_by_role("link", name="舰队", exact=True).click()
