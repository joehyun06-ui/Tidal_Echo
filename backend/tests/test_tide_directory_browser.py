"""Offline DOM checks. Use a local X Reader 1.4.19 on PYTHONPATH and Playwright.

All requests are intercepted. No cookies, browser profiles or real accounts.
"""

import asyncio
import os
import unittest
from importlib.util import find_spec
from urllib.parse import urlsplit

from backend import tide_reader as bridge


def url(i):
    return f"https://www.xiaohongshu.com/user/profile/{i:024x}"


def cards(start, stop):
    return "".join(
        f'<div class="user-item"><a href="{url(i)}?xsec_token=PRIVATE"><b class="nickname">User {i}</b></a></div>'
        for i in range(start, stop)
    )


END = '<span class="no-more">没有更多了</span>'


@unittest.skipUnless(find_spec("xhs_runtime") and find_spec("playwright"), "needs the local VPS adapters")
class DirectoryBrowser(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from playwright.async_api import async_playwright
        from xhs_runtime import Runtime

        pw = await self.enterAsyncContext(async_playwright())
        engine = os.environ.get("TIDE_TEST_ENGINE", "chromium")
        options = {"executable_path": os.environ.get("TIDE_CHROMIUM")} if engine == "chromium" else {}
        browser = await getattr(pw, engine).launch(**options)
        self.addAsyncCleanup(browser.close)
        self.context = await browser.new_context(service_workers="block")
        self.search = self.follow = ""
        self.requests = []
        self.clicks = []
        await self.context.expose_function("trackClick", lambda value: self.clicks.append(value))
        await self.context.route("**/*", self.route)
        self.red = Runtime(self, asyncio.Lock())
        self.reader = bridge.Reader(self, self.red)
        self.addAsyncCleanup(self.red.stop)

    async def get_context(self):
        return self.context

    async def new_page(self, context, block_images=False):
        return await context.new_page()

    def _touch_owned_page(self, page):
        pass

    async def _close_owned_page(self, page):
        await page.close()

    async def route(self, route):
        self.requests.append(route.request.url)
        path = urlsplit(route.request.url).path
        html = """<!doctype html><meta charset=utf-8>
        <style>.user-item{display:block;height:44px}.user-list{overflow:auto;height:160px}</style>
        <script>document.addEventListener('click',e=>trackClick(e.target.id||'unexpected'),true)</script>"""
        if path == "/search_result":
            html += '<div class="tabs"><button id="users" role="tab">用户</button></div>' + self.search
        elif path == "/explore":
            html += '<nav class="side-bar"><a href="' + url(900) + '">我</a></nav>'
        elif path == urlsplit(url(900)).path:
            html += (
                """<div class="user-stats"><div onclick="panel.hidden=false">25<span id="count">关注</span></div>
            <button id="danger">关注</button></div><div id="panel" hidden>"""
                + self.follow
                + "</div>"
            )
        else:
            return await route.abort()
        await route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html)

    async def users(self, page=1, query="小红书"):
        return await self.reader.execute({"action": "xhs_users", "choice": f"{query}#{page}"})

    async def own(self, page=1):
        return await self.reader.execute({"action": "xhs_following", "choice": f"#{page}"})

    async def test_short_page_real_cursor_and_overscan(self):
        self.search = '<div class="user-list">' + cards(0, 6) + "</div>"
        first = await self.users()
        self.assertEqual(len(first), 6)
        self.assertTrue(first[0]["next_page_possible"])
        page = self.red.diagnostic["page"]
        await page.locator(".user-list").evaluate("(e,html)=>e.innerHTML=html", cards(4, 21) + END)
        second = await self.users(2)
        third = await self.users(3)
        self.assertEqual([r["url"] for r in first + second + third], [url(i) for i in range(21)])
        self.assertEqual([len(second), len(third)], [12, 3])
        self.assertFalse(third[0]["next_page_possible"])
        self.assertNotIn("PRIVATE", repr(second))
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.clicks, ["users"])
        self.assertIsNone(self.red.diagnostic)

    async def test_scroll_virtual_list_and_query_isolation(self):
        self.search = (
            '<div class="user-list" id="results">' + cards(0, 12) + "</div>"
            "<script>results.onscroll=()=>{if(results.scrollTop>100){results.onscroll=null;"
            "results.innerHTML=\x60" + cards(10, 24) + END + "\x60}}</script>"
        )
        first = await self.users()
        second = await self.users(2)
        self.assertEqual([r["url"] for r in first + second], [url(i) for i in range(24)])
        self.assertFalse(second[0]["next_page_possible"])
        self.assertEqual(len(self.requests), 1)
        await self.users(1, "test")
        old = self.red.diagnostic["page"]
        self.search = '<div class="user-list">' + cards(30, 45) + END + "</div>"
        different = await self.users(2, "another")
        self.assertTrue(old.is_closed())
        self.assertEqual([r["url"] for r in different], [url(i) for i in range(42, 45)])

    async def test_no_silent_replay_or_route_change(self):
        self.search = '<div class="user-list">' + cards(0, 12) + "</div>"
        await self.users()
        await (
            self.red.diagnostic["page"]
            .locator(".user-list")
            .evaluate("(e,end)=>e.insertAdjacentHTML('beforeend',end)", END)
        )
        with self.assertRaisesRegex(bridge.ReadError, "no_visible_matches"):
            await self.users(2)
        await self.users()
        page = self.red.diagnostic["page"]
        await page.evaluate("history.replaceState({}, '', '?keyword=changed')")
        with self.assertRaises(Exception) as error:
            await self.users(2)
        self.assertEqual(bridge.reason(error.exception), "search_query_changed")
        self.assertTrue(page.is_closed())

    async def test_own_visible_card_variants_no_recommendations_or_actions(self):
        self.follow = f"""<div role="dialog"><h3>我的关注</h3><div class="follow-list">
        <li><a href="{url(1)}?xsec_token=PRIVATE">One</a></li>
        <li data-user-id="{2:024x}"><span class="nickname">Two</span></li>
        <div class="user-card"><div data-href="/user/profile/{3:024x}">Three</div></div>
        <li><span class="nickname">Display only</span><button>已关注</button></li>
        <li><span class="nickname">Ignore me</span><button>关注</button></li>
        <li><a href="{url(88)}">Suggested</a><button>关注</button></li>
        <li><a href="https://invalid.example/user/profile/{7:024x}">External</a></li>
        <aside>{cards(100, 110)}</aside><div class="suggested-users">{cards(80, 85)}</div>
        <div class="recommend-list">{cards(20, 23)}</div><div class="fans-list">{cards(40, 42)}</div>
        <div hidden>{cards(24, 25)}</div><div aria-hidden="true">{cards(28, 30)}</div>
        {END}</div></div>"""
        rows = await self.own()
        self.assertEqual([r.get("url") for r in rows], [url(1), url(2), url(3), None])
        self.assertEqual(rows[-1], {"kind": "visible_name", "title": "Display only"})
        self.assertNotIn("PRIVATE", repr(rows))
        self.assertFalse(rows[0]["next_page_possible"])
        self.assertEqual(self.clicks, ["count"])
        self.assertEqual(len(self.requests), 2)

    async def test_paged_own_list_clicks_counter_once(self):
        self.follow = '<div role="dialog"><h2>关注</h2>' + cards(1, 18) + END + "</div>"
        a = await self.own()
        b = await self.own(2)
        self.assertEqual([r["url"] for r in a + b], [url(i) for i in range(1, 18)])
        self.assertEqual(self.clicks, ["count"])
        self.assertEqual(len(self.requests), 2)

    async def test_privacy_and_app_messages_take_precedence(self):
        for notice, code in (
            ("关注列表已隐藏", "following_private"),
            ("打开小红书 App 查看", "following_app_required"),
        ):
            self.follow = '<div role="dialog"><h3>关注</h3>' + notice + cards(1, 4) + "</div>"
            with self.assertRaisesRegex(bridge.ReadError, code):
                await self.own()
        self.assertEqual(self.clicks, ["count", "count"])

    async def test_short_explicit_next_button_only_on_request(self):
        self.search = (
            '<div class="user-list" id="results">'
            + cards(0, 8)
            + '<div class="pagination"><button id="next">下一页</button></div></div>'
            + '<script>document.getElementById("next").onclick=()=>{results.innerHTML=\x60'
            + cards(6, 15)
            + END
            + "\x60}</script>"
        )
        first = await self.users()
        self.assertEqual(self.clicks, ["users"])
        self.assertEqual(len(first), 8)
        second = await self.users(2)
        self.assertEqual(self.clicks, ["users", "next"])
        self.assertEqual([r["url"] for r in second], [url(i) for i in range(8, 15)])

    async def test_delayed_load_keeps_short_page_when_busy(self):
        self.search = (
            '<div class="user-list" id="results">'
            + cards(0, 5)
            + '<div role="progressbar">等待中</div></div>'
            + "<script>setTimeout(()=>{results.innerHTML=\x60"
            + cards(3, 13)
            + END
            + "\x60},3600)</script>"
        )
        first = await self.users()
        self.assertEqual(len(first), 12)
        self.assertTrue(first[0]["next_page_possible"])
        second = await self.users(2)
        self.assertEqual([r["url"] for r in second], [url(12)])
        self.assertFalse(second[0]["next_page_possible"])
