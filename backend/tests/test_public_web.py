"""No external network, credentials, or user chat data."""
import json
import sqlite3
import unittest
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace

import httpx
from backend import public_web as web, chat_choices, web_worlds, web_session_context as ctx
from backend.tests import test_trace_inline_native as fixture
from backend.vendor.engawa_mcp import net


class WebNative(unittest.IsolatedAsyncioTestCase):
    setUp = fixture.NativeCompanionTests.setUp
    native_fixture = fixture.NativeCompanionTests.native_fixture
    start_web_chat = fixture.NativeCompanionTests.start_web_chat
    start_companion = fixture.NativeCompanionTests.start_companion

    async def test_pinned_server_auto_off_always_social(self):
        sid, requests = "online-test", []
        def respond(request, n, reply):
            requests.append(request)
            return reply
        _, observed, send = await self.start_companion(sid, respond)
        def change(value, rev):
            return chat_choices.settings(self.relay, dict(sid=sid, op="web_search", value=value, rev=rev))["web_search"]
        self.assertEqual(chat_choices.settings(self.relay, dict(sid=sid, op="get"))["web_search"], {"mode":"auto","rev":0})
        await send("核实公开的新闻")
        self.assertEqual(change("off", 0), {"mode":"off","rev":1})
        with self.assertRaises(web_worlds.Error):
            change("always", 0)
        with self.assertRaises(web_worlds.Error):
            change("invalid", 1)
        await send("闲聊")
        change("always", 1)
        await send("打开这篇新闻")
        await send("看这篇 https://x.com/test/status/123")
        self.assertEqual(len(observed), 4)
        self.assertEqual([[t.get("external_web_access") for t in req["tools"] if t["type"] == "web_search"]
                          for req in requests], [[True], [], [True], []])
        for req in requests:
            self.assertFalse(any(t["type"] in ("shell", "local_shell", "computer_use") for t in req["tools"]))
        self.assertIn("guiting_web_read", json.dumps(requests[0], ensure_ascii=False))
        # Codex retains historical developer messages. Only the newest guide
        # controls this turn, and the native tool must be absent on the wire.
        current = [m for m in requests[1]["input"] if m.get("role") == "developer"][-1]
        self.assertNotIn("guiting_web_read", str(current))
        self.assertIn("本轮未开放", str(current))
        self.assertIn("务必先搜索", json.dumps(requests[2], ensure_ascii=False))


class PublicReader(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.job = dict(thread_id="test", turn_id="t", api_session="a", canonical_message_id=17)
        self.url = "https://news.example/a"
        self.reader = web.Turn("a", 17, "auto", "阅读 "+self.url+"。")
        self.reader.thread = "test"

    async def read(self, page=1, url=None, porch=None):
        return await self.reader.invoke(dict(page=page, url=url or self.url), self.job, porch, lambda: True)

    async def test_page_cache_html_links_and_scope(self):
        html = '<title>安全标题</title><article><p>'+'文字。'*2400+'</p><a href="./article">更多</a><a href="http://127.0.0.1/">内部</a></article>'
        resp = httpx.Response(200, text=html, headers={"Content-Type":"text/html"})
        resp.logical_url = self.url
        with patch.object(net, "guarded_get", AsyncMock(return_value=(resp,""))) as get:
            self.assertEqual((await self.read(1,"https://other.example"))["status"],"not_in_this_turn")
            first, second = await self.read(), await self.read(2)
            self.assertTrue(first["has_more"])
            self.assertFalse(second["has_more"])
            self.assertEqual(len(first["text"]), web.PAGE)
            self.assertIn("https://news.example/article",self.reader.allowed)
            self.assertEqual(len(first["links"]),1)
            self.assertEqual(get.await_count,1)
            self.assertEqual((await self.read(True))["status"], "unavailable")
            self.assertEqual((await self.read(3))["status"], "end_of_article")
            self.assertEqual(self.reader.finish(self.job, ""),[
                dict(url=self.url,kind="read",title="安全标题",total_lines=len((first["text"]+second["text"]).splitlines()))])

    def test_public_result_allowlist_and_enrichment_at_limit(self):
        entries = [dict(url=self.url, title="  番茄\n 做法 ", published_date="2026-12-18T09:01:00Z",
                        query="private", snippet="private", favicon="https://pixel.example/")]
        entries.extend(dict(url=f"https://news.example/{n}") for n in range(10))
        self.reader.receive("item/completed", dict(threadId="test",turnId="t",item=dict(
            type="webSearch",action=dict(type="search"),results=entries)))
        self.reader.source(self.url,"read",dict(title="duplicate",total_lines=42))
        rows = self.reader.finish(self.job,"")
        self.assertEqual(len(rows),10)
        self.assertEqual(rows[0],dict(url=self.url,kind="result",title="番茄 做法",
                                      published_at="2026-12-18",total_lines=42))
        self.assertEqual(web.validated_sources(rows),rows)
        self.assertNotIn("private",str(rows))

    def test_invalid_or_private_details_leave_plain_links(self):
        plain = dict(url=self.url,kind="result")
        for bad in ["<script>", "hello\u202eevil", "https://test.example", "token=private", {}, None]:
            row = dict(plain,title=bad,query="private",published_at="2026-02-31",total_lines=True)
            self.assertEqual(web.validated_sources([row]),[plain])
        for n in [-1,0,1.5,"12",10_000_001]:
            self.assertEqual(web.source_details({"total_lines":n}),{})
        self.assertEqual(len(web.source_details({"title":"文"*800})["title"]),200)
        self.assertEqual(web.validated_sources([dict(plain,kind="citation",title="model text")]),
                         [dict(plain,kind="citation")])

    def test_input_safety_and_github(self):
        for url in ("file:///a","http://example.org","https://example.org:80","https://localhost","https://user:p@example.com",
                    "https://example.com/?access_token=key","https://example.com/?%73ig=k","https://example.net\\@local/",
                    "https://x.com/test","https://www.xiaohongshu.com/a","https://api.ouoalways.com/",
                    "https://10.0.0.1/","https://[::1]","https://test.local"):
            self.assertEqual(web.public(url),"")
        self.assertEqual(web.github("https://github.com/org/project"),"https://raw.githubusercontent.com/org/project/HEAD/README.md")
        self.assertEqual(web.github("https://github.com/org/project/blob/main/docs/file.md"),
                         "https://raw.githubusercontent.com/org/project/main/docs/file.md")

        repo = web.Turn("a",1,"auto","https://github.com/org/repo")
        self.assertTrue(repo.repository_file("https://github.com/org/repo/blob/HEAD/hello.js"))
        for link in ("https://github.com/org/other/blob/HEAD/a", "https://github.com/org/repo/blob/HEAD/../a",
                     "https://github.com/org/repo/blob/HEAD/a?token=x", "https://example.org/org/repo/blob/HEAD/a"):
            self.assertFalse(repo.repository_file(link))
        self.assertFalse(web.Turn("a",1,"auto","https://example.net/?token=a").native)

    async def test_redirect_guard_dns_and_size(self):
        calls = []
        def handle(req):
            calls.append((req.url.host, req.headers["Host"], req.extensions["sni_hostname"]))
            return httpx.Response(302, headers={"location":"https://x.com/post"})
        async def lookup(host, *_):
            return [(0,0,0,"",(ip,0)) for ip in (["8.8.8.8"] if host=="news.example" else ["8.8.8.8","127.0.0.1"])]
        import asyncio
        with patch.object(asyncio.get_running_loop(),"getaddrinfo",lookup), patch.object(net.config,"ALLOW_PRIVATE_URLS",True):
            async def get(url, fn):
                resp, err = await net.guarded_get(url, permit=web.public, max_bytes=12, transport=httpx.MockTransport(fn))
                self.assertIsNone(resp)
                self.assertTrue(err)
            await get(self.url,handle)
            await get("https://local.example/",handle)
            self.assertEqual(calls,[("8.8.8.8","news.example","news.example")])
            await get(self.url,lambda _:httpx.Response(200, content=b"a"*13))

    async def test_social_only_paired(self):
        for url,site in (("https://x.com/test/status/1?s=20","x"), ("https://www.xiaohongshu.com/explore/"+"a"*24,"xhs"),
                         ("https://xhslink.cn/o/abcd12345","xhs")):
            self.reader=web.Turn("a",17,"auto",url)
            self.reader.thread="test"
            self.assertFalse(self.reader.native)
            porch=SimpleNamespace(nav=SimpleNamespace(posts={}),invoke=AsyncMock(return_value={"status":"success"}))
            with patch.object(web,"fetch",AsyncMock()) as direct, patch.object(web,"resolve_note",AsyncMock(return_value="https://www.xiaohongshu.com/explore/"+"a"*24)):
                reply=await self.read(1,url,porch)
                direct.assert_not_called()
                self.assertEqual(reply["status"],"success")
                self.assertEqual(porch.invoke.await_args.args[0]["action"],site+"_read")
                self.assertNotIn("?",porch.nav.posts[reply["post_ref"]][1])

    def test_bound_sources_never_export_queries(self):
        event=dict(threadId="test",turnId="t",item=dict(type="webSearch",query="secret",action=dict(type="search")))
        self.reader.receive("item/started",dict(event,threadId="wake"))
        self.assertEqual(self.reader.activity,"")
        self.reader.receive("item/started",event)
        self.assertEqual(self.reader.activity,"searching")
        event["item"]["action"]=dict(type="openPage",url=self.url)
        self.reader.receive("item/completed",event)
        self.assertEqual(self.reader.activity,"reading")
        self.assertFalse(self.reader.finish(dict(self.job,turn_id="x"),""))
        sources=self.reader.finish(self.job,"[链接](https://example.org/info)")
        self.assertEqual(sources,[dict(kind="native",url=self.url),dict(kind="citation",url="https://example.org/info")])
        self.assertEqual(web.validated_sources(sources+[dict(kind="read",url="javascript:alert(1)")]),sources)

    def test_gate(self):
        import tempfile
        with tempfile.NamedTemporaryFile() as f, sqlite3.connect(f.name) as db:
            db.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY, direction,kind,text,meta)")
            for i, (extra, ok) in enumerate([({},True),({"provider":"api"},False),({"sensitive":True},False),
                                             ({"private":True},False),({"autonomous":True},False),({"whisper":True},False),
                                             ({"web_deleted":True},False),({"channel":"elsewhere"},False)]):
                meta={"source":"relay","channel":"web","api_session":"s",ctx.META_KEY:{"version":ctx.CURRENT_VERSION},**extra}
                db.execute("INSERT INTO messages VALUES(?,'in','user','hi',?)",(i,json.dumps(meta)))
                db.commit()
                self.assertEqual(bool(web.bind(f.name,"s",i)),ok)
                self.assertIsNone(web.bind(f.name,"wrong",i))
