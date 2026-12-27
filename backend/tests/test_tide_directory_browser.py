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


def search_cards(start, stop):
    def item(i):
        name = f'<span class="user-name">Result {i}</span>'
        if i % 2:
            name = f'<a href="{url(i)}?xsec_token=PRIVATE">{name}</a>'
        return f"""<div class="user-list-item"><div class="user-item-box">
            <div class="avatar-container"><div class="avatar">photo</div></div>
            <div class="user-info"><div class="user-name-box">{name}<span class="user-tag">tag</span></div>
            <span class="user-desc">not a name</span></div>
            <button id="danger" class="follow-button">关注</button></div></div>"""

    return "".join(item(i) for i in range(start, stop))


def relations(start, stop):
    def row(i):
        name = f'<span class="xhs-relation-name">Name {i}</span>'
        if i % 2:
            name = f'<a href="{url(i)}?xsec_token=PRIVATE">{name}</a>'
        return f"""<div class="xhs-relation-item">
        <div class="xhs-relation-avatar-img">photo</div><div class="xhs-relation-name-row">{name}</div>
        <div class="xhs-follow-action"><div id="danger" class="xhs-follow-action-btn">互相关注</div></div></div>"""

    return "".join(row(i) for i in range(start, stop))


def panel(content, fans=False):
    return f"""<div class="reds-modal reds-modal-open">
    <div class="xhs-panel-tabs">
     <div class="xhs-panel-tab{"" if fans else " active"}"><span class="xhs-tab-label">关注</span></div>
     <div class="xhs-panel-tab{" active" if fans else ""}"><span class="xhs-tab-label">粉丝</span></div>
    </div><div class="xhs-following-list"><div class="xhs-following-toolbar">
    <div class="xhs-relation-search"><input class="xhs-search-input"></div></div>
    <div class="xhs-following-scroll" style="max-height:120px;overflow:auto">{content}</div></div></div>"""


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
        self.tabs = '<div class="tabs"><button id="users" role="tab">用户</button></div>'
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
            html += self.tabs + self.search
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

    async def test_cold_channel_ignores_first_click_and_keeps_fifteen_linked_cards(self):
        self.tabs = """<div class="search-layout__top"><div class="scroll-container channel-scroll-container">
        <div class="content-container"><div class="channel active" id="notes">全部</div>
        <div class="channel" id="users">用户</div></div></div></div>"""
        results = "".join(
            f'<div class="user-list-item"><div><a href="{url(i)}?xsec_token=PRIVATE">'
            '<div class="user-item-box"><div class="user-info"><div class="user-name-box">'
            f'<div class="user-name">Result {i}</div></div></div></div></a></div></div>'
            for i in range(15)
        )
        self.search = (
            '<div class="search-layout__bottom" id="results">'
            f'<section class="note-item"><a class="author" href="{url(99)}">小红书</a></section></div>'
            "<script>users.onclick=()=>{let tab=users.cloneNode(true); users.replaceWith(tab);"
            'tab.onclick=()=>{notes.classList.remove("active");tab.classList.add("active");results.innerHTML=`'
            + results
            + END
            + "`}};</script>"
        )
        first = await self.users()
        second = await self.users(2)
        self.assertEqual([len(first), len(second)], [12, 3])
        self.assertEqual([row["url"] for row in first + second], [url(i) for i in range(15)])
        self.assertEqual(self.clicks, ["users", "users"])
        self.assertEqual(len(self.requests), 1)
        self.assertNotIn(url(99), self.reader.links)

    async def test_no_retry_for_active_or_ambiguous_tabs_or_controls(self):
        page = await self.context.new_page()
        await page.goto(url(900))
        opts = {
            "op": "users",
            "own": False,
            "advance": 1,
            "turn": False,
            "fallback": True,
            "retryChannel": True,
        }
        for tab in (
            '<div class="channel active">用户</div>',
            '<div class="channel">用户</div><div class="channel">用户</div>',
            '<div class="channel"><a href="/not-a-tab">用户</a></div>',
            '<div class="channel"><button>用户</button></div>',
            '<div class="channel" role="button">用户</div>',
            '<div class="channel" aria-disabled="true">用户</div>',
        ):
            await page.set_content(
                '<div class="search-layout__top"><div class="channel-scroll-container">'
                + tab
                + '</div></div><div class="search-layout__bottom">'
                + f'<section class="note-item"><a class="author" href="{url(99)}">小红书</a></section></div>'
            )
            snap = await page.evaluate(bridge.PEOPLE_SNAPSHOT, opts)
            self.assertTrue(snap["channel"])
            self.assertFalse(snap.get("retried"))
            self.assertEqual(snap["rows"], [])
        self.assertFalse(self.clicks)

    async def test_search_channel_mixed_rows_scroll_without_clicking_cards(self):
        self.tabs = """<div class="search-layout__top"><div class="channel-scroll-container">
        <div class="channel">图文</div><div class="channel">视频</div>
        <div class="channel" id="users" onclick="results.hidden=false">用户</div></div></div>"""
        self.search = (
            '<div class="search-layout__bottom" id="results" hidden style="max-height:160px;overflow:auto">'
            + search_cards(0, 12)
            + '<div class="note-item">'
            + search_cards(101, 103)
            + "</div>"
            + '<div class="suggested-users">'
            + search_cards(104, 106)
            + "</div>"
            + "<script>results.onscroll=()=>{if(results.scrollTop>100){results.onscroll=null;"
            + "results.innerHTML=`"
            + search_cards(10, 21)
            + END
            + "`}}</script></div>"
        )
        a = await self.users()
        b = await self.users(2)
        self.assertEqual([len(a), len(b)], [12, 9])
        self.assertEqual([r["title"] for r in a + b], [f"Result {i}" for i in range(21)])
        self.assertEqual([r.get("url") for r in a + b], [url(i) if i % 2 else None for i in range(21)])
        self.assertEqual(a[0]["kind"], "visible_name")
        self.assertFalse(b[0]["next_page_possible"])
        self.assertNotIn("PRIVATE", repr(a + b))
        self.assertEqual(self.clicks, ["users"])
        self.assertEqual(len(self.requests), 1)

    async def test_own_relation_panel_mixed_rows_and_action_exclusions(self):
        self.follow = panel(
            relations(0, 14)
            + relations(20, 22).replace("互相关注", "关注")
            + relations(22, 24).replace("互相关注", "回关")
            + '<div class="recommend-list">'
            + relations(30, 32)
            + "</div>"
            + '<div class="fans-list">'
            + relations(32, 34)
            + "</div>"
            + END
        )
        a = await self.own()
        b = await self.own(2)
        self.assertEqual([r["title"] for r in a + b], [f"Name {i}" for i in range(14)])
        self.assertEqual([r.get("url") for r in a + b], [url(i) if i % 2 else None for i in range(14)])
        self.assertFalse(b[0]["next_page_possible"])
        self.assertEqual(self.clicks, ["count"])
        self.assertEqual(len(self.requests), 2)

    async def test_fans_tab_and_other_profile_never_grant_display_names(self):
        page = await self.context.new_page()
        await page.goto(url(900))
        opts = {"op": "following", "own": True, "advance": 0, "turn": False, "fallback": False}
        await page.set_content(panel(relations(0, 3), fans=True))
        self.assertEqual((await page.evaluate(bridge.PEOPLE_SNAPSHOT, opts))["rows"], [])
        await page.set_content(panel(relations(0, 3)))
        snap = await page.evaluate(bridge.PEOPLE_SNAPSHOT, {**opts, "own": False})
        self.assertEqual(len(snap["rows"]), 1)
        self.assertTrue(snap["rows"][0]["url"].startswith(url(1)))
        self.assertFalse(self.clicks)

    async def test_directory_self_check_names_only_two_pages_and_own_list(self):
        self.tabs = '<div class="channel-scroll-container"><div class="channel active">用户</div></div>'
        self.search = (
            '<div class="search-layout__bottom"><div class="user-list-item">'
            + "".join(
                f'<div class="user-item-box"><div class="user-info"><span class="user-name">Label {i}</span>'
                '<button class="follow-button" id="danger">关注</button></div></div>'
                for i in range(16)
            )
            + "</div>"
            + END
            + "</div>"
        )
        self.follow = panel(relations(0, 1) + END)
        receipt = []

        async def report(step, state, total=0, offset=0):
            receipt.append((step, state, total, offset))

        await bridge.check_directory(self.reader, report)
        self.assertEqual(
            receipt,
            [
                ("users", "names_only", 12, 0),
                ("users_next", "names_only", 4, 12),
                ("own_list", "names_only", 1, 0),
            ],
        )
        self.assertEqual(self.requests[0].split("?")[0], "https://www.xiaohongshu.com/search_result")
        self.assertEqual(self.requests[1:], ["https://www.xiaohongshu.com/explore", url(900)])
        self.assertEqual(self.clicks, ["count"])
        self.assertFalse(self.reader.links)

    async def test_late_user_cards_displace_note_author_fallback(self):
        self.search = (
            f'<section class="note-item"><a class="author" href="{url(100)}">小红书</a></section>'
            + '<div class="search-layout__bottom" id="results"></div>'
            + "<script>setTimeout(()=>{results.innerHTML=`"
            + search_cards(0, 4)
            + END
            + "`},8700)</script>"
        )
        rows = await self.users()
        self.assertEqual([r["title"] for r in rows], [f"Result {i}" for i in range(4)])
        self.assertFalse(any(r.get("source") for r in rows))
        self.assertEqual(self.clicks, ["users"])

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
