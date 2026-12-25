"""Optional ordinary Web build against the same fresh installation. No API mocks."""

import asyncio
import os
import re
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlsplit

import uvicorn
from starlette.responses import Response

from app.main import app
from tests.release.initial_exports import check_workbook
from tools.ops.policy_preparation_assets import PreparationAssets


@asynccontextmanager
async def serve_console(assets):
    async def bridge(scope, receive, send):
        path = scope["path"]
        if path.startswith("/api/"):
            upstream = dict(scope, path=path[4:], raw_path=scope["raw_path"][4:])
            return await app(upstream, receive, send)
        name = (
            "index.html"
            if path in ("/", "/login", "/system/user", "/home")
            else path.lstrip("/")
        )
        try:
            content, mime = assets.read(name)
            if name == "index.html":
                # PreparationAssets injects this marker after verifying the
                # original build. Serve the ordinary console, without admission.
                content = content.replace(
                    b'<meta name="hohu-admission" content="field-management/2">', b""
                )
            response = Response(content, media_type=mime)
            response.headers["Content-Security-Policy"] = "connect-src 'self'"
        except KeyError:
            response = Response(status_code=404)
        await response(scope, receive, send)

    config = uvicorn.Config(
        bridge,
        host="127.0.0.1",
        port=0,
        lifespan="off",
        ws="none",
        access_log=False,
        log_level="warning",
    )
    server = uvicorn.Server(config)
    worker = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(10):
            while not server.started:
                if worker.done():
                    await worker
                    raise RuntimeError("Console server exited during startup")
                await asyncio.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await asyncio.wait_for(worker, timeout=15)


async def login(browser, url, username, password):
    page = await browser.new_page(
        locale="zh-CN", viewport={"width": 1600, "height": 1000}
    )
    await page.goto(url + "/login")
    assert not await page.locator('meta[name="hohu-admission"]').count()
    await page.get_by_placeholder("请输入用户名").fill(username)
    await page.get_by_placeholder("请输入密码").fill(password)
    async with page.expect_response("**/auth/login") as login_response:
        await page.get_by_role("button", name="确认").click()
    assert (await login_response.value).ok
    await page.wait_for_url(re.compile(r"/(home|ai/chat|system/user|403)(?:[/?#]|$)"))
    menu = page.locator(".n-menu")
    group = menu.get_by_text("权限管理", exact=True).first
    await group.wait_for()
    users = menu.get_by_text("用户管理", exact=True).first
    if not await users.is_visible():
        await group.click()
    await users.click()
    await page.wait_for_url("**/system/user")
    await (
        page.locator(".n-collapse-item__header").get_by_text("搜索", exact=True).click()
    )
    return page


async def check_page(page, visible, exported):
    prefix = "qa" if exported else "pilot"
    await page.get_by_placeholder("请输入用户名").fill(prefix)

    def search(response):
        parts = urlsplit(response.url)
        return parts.path == "/api/system/user/list" and parse_qs(parts.query).get(
            "userName"
        ) == [prefix]

    async with page.expect_response(search) as result:
        await (
            page.get_by_test_id("user-search-actions")
            .get_by_role("button", name="搜索")
            .click()
        )
    response = await result.value
    assert response.ok and (await response.json())["data"]["total"] == len(visible)
    table = page.locator(".n-data-table-tbody")
    for name in visible:
        await table.get_by_text(name, exact=True).first.wait_for()
    if exported:
        await page.get_by_role("button", name="导出", exact=True).click()
        modal = page.locator(".n-modal")
        await modal.locator("textarea").fill("Verify filtered user export")
        async with page.expect_download() as event:
            await modal.get_by_role("button", name="确认导出").click()
        path = await (await event.value).path()
        check_workbook(path.read_bytes(), exported)


@asynccontextmanager
async def console_browser():
    directory = os.getenv("HOHU_INSTALL_WEB_DIST")
    commit = os.getenv("HOHU_INSTALL_WEB_SHA")
    if directory is None and commit is None:
        yield None
        return
    if not directory or not commit:
        raise ValueError("Supply both the Web distribution directory and source SHA")
    from playwright.async_api import async_playwright  # noqa: PLC0415

    assets = PreparationAssets(directory, commit)
    async with serve_console(assets) as url, async_playwright() as driver:
        browser = await driver.chromium.launch(
            channel=os.getenv("HOHU_INSTALL_CHROME_CHANNEL")
        )
        pages = {}

        async def check(*, username, password, visible, exported=None):
            if username not in pages:
                pages[username] = await login(browser, url, username, password)
            await check_page(pages[username], visible, exported)

        try:
            yield check
        finally:
            await browser.close()
