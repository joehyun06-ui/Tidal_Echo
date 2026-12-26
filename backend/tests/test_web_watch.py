"""Isolated HTTP, player and household fixtures. No external traffic."""

import json
import sqlite3
import tempfile
import uuid
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase

import httpx
from backend import bili_read as bili
from backend import web_mcp_chat as mcp
from backend import web_relationship as rel
from backend import web_session_context as ctx
from backend import web_watch as w
from fastapi import FastAPI, HTTPException

BV = "BV1234Test88"
UID = "100112233"
SESSION = "dummy-session-for-local-tests"


class Watch(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "relay.db"
        self.app = FastAPI()
        self.events = []
        self.code = 0
        self.scan_url = (
            "https://account.bilibili.com/h5/account-h5/auth/scan-web"
            "?navhide=1&callback=close&qrcode_key=key12345&from="
        )

        def auth(req):
            if req.headers.get("authorization") != "Bearer fixture":
                raise HTTPException(401)

        self.source = w.install(SimpleNamespace(app=self.app, DB_PATH=self.path, check_auth=auth))
        self.source.transport = httpx.MockTransport(self.upstream)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="https://home.test",
            headers={"Authorization": "Bearer fixture"},
        )
        self.addAsyncCleanup(self.client.aclose)
        self.movie = {"bv": BV, "part": 1}
        self.line = dict(
            **self.movie,
            title="晚霞",
            point=71,
            text="看这里",
            nonce=str(uuid.uuid4()),
            sid="a",
            cue="水面",
            frame=False,
            manual=False,
        )
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY,direction,kind,text,meta)")
            db.execute("CREATE TABLE api_web_generations(session_id,message_id,status)")

    def upstream(self, req):
        self.events.append(req)
        self.assertEqual(req.method, "GET")
        path = req.url.path

        def result(data):
            return httpx.Response(200, json={"code": self.code, "data": data})

        item = {"bvid": BV, "title": "<em>晚霞</em>", "pic": "https://i0.hdslb.com/test.jpg", "cid": 222}
        if path.endswith("/generate"):
            self.assertEqual(req.url.host, "passport.bilibili.com")
            return result({"url": self.scan_url, "qrcode_key": "key12345"})
        if path.endswith("/poll"):
            self.assertEqual(req.url.host, "passport.bilibili.com")
            self.assertEqual(req.url.params["qrcode_key"], "key12345")
            return httpx.Response(
                200,
                json={"code": 0, "data": {"code": 0, "url": "hidden"}},
                headers=[
                    ("set-cookie", "SESSDATA=" + SESSION + "; Secure"),
                    ("set-cookie", "DedeUserID=" + UID + "; Secure"),
                ],
            )
        if path.endswith("/cursor"):
            self.assertIn(SESSION, req.headers["cookie"])
            return result({"list": [{"history": {"bvid": BV}, "title": "上次", "progress": 22}]})
        if path.endswith("feed/all"):
            return result({"items": [{"modules": {"module_dynamic": {"major": {"archive": item}}}}]})
        if path.endswith("/followings"):
            self.assertEqual(req.url.params["vmid"], UID)
            return result({"list": [{"uname": "测试频道"}], "total": 1})
        if path.endswith("/list-all"):
            return result({"list": [{"id": 7, "title": "风景"}]})
        if path.endswith("resource/list"):
            return result({"medias": [item]})
        if path.endswith("/view"):
            return result(item)
        if path.endswith("/playurl"):
            return result(
                {"format": "mp4", "durl": [{"url": "https://cdn.bilivideo.com/clip.mp4", "size": 4096}]}
            )
        if path.endswith("clip.mp4"):
            self.assertNotIn("cookie", req.headers)
            self.assertEqual(req.headers["Range"], "bytes=10-15")
            return httpx.Response(206, content=b"sample", headers={"Content-Range": "bytes 10-15/4096"})
        if path.endswith("/popular"):
            return result({"list": [item]})
        if path.endswith("/v2"):
            return result(
                {"subtitle": {"subtitles": [{"lan": "zh", "subtitle_url": "https://i0.hdslb.com/sub.json"}]}}
            )
        if path.endswith("sub.json"):
            self.assertNotIn("cookie", req.headers)
            return httpx.Response(200, json={"body": [{"from": 1, "to": 2, "content": "一行"}]})
        raise AssertionError(path)

    async def call(self, op, status=200, **kw):
        r = await self.client.post("/app/watch", json={"op": op, **kw})
        self.assertEqual(r.status_code, status, r.text[:120])
        self.assertIn("no-store", r.headers["cache-control"])
        self.assertNotIn(SESSION, r.text)
        return r.content if r.headers["content-type"] == "video/mp4" else r.json()

    async def test_inaccessible_and_no_remote_mutations(self):
        for op in ("thread", "qr", "piece", "line", "status", "shelf"):
            r = await self.client.post(
                "/app/watch?token=fixture", headers={"Authorization": ""}, json={"op": op}
            )
            self.assertEqual(r.status_code, 401)
        self.assertFalse(self.path.with_suffix(".db.watch.sqlite3").exists())
        for op in (
            "like",
            "coin",
            "favorite",
            "public_dm",
            "follow",
            "heartbeat",
            "later",
            "logout",
            "proxy",
        ):
            await self.call(op, 400, url="https://example.invalid")
        self.assertEqual((await self.client.get("/app/watch")).status_code, 405)
        self.assertEqual(self.events, [])
        for url in (
            "https://localhost/a",
            "https://i.bilivideo.com.bad.invalid/a",
            "http://user@x.bilivideo.com/",
            "https://i.bilivideo.com:8081/a",
            "file:///path",
        ):
            self.assertFalse(bili.safe_asset(url))

    async def login(self):
        qr = await self.call("qr")
        self.assertTrue(qr["png"].startswith("iVBOR"))
        self.assertNotIn("key12345", str(qr))
        self.assertEqual((await self.call("status"))["pending"], qr["flow"])
        args = {"flow": qr["flow"]}
        await self.call("poll", 409, flow="a" * 32)
        self.assertEqual((await self.call("poll", **args))["phase"], "bind")
        self.assertFalse((await self.call("status"))["signed"])
        await self.call("bind", **args)
        self.assertFalse((await self.call("status"))["pending"])
        self.assertNotIn(SESSION.encode(), bili.secret_file(self.path).read_bytes())
        self.assertEqual((await self.call("status"))["suffix"], UID[-4:])

    async def test_legacy_passport_qr(self):
        self.scan_url = "https://passport.bilibili.com/h5-app/passport/login/scan?qrcode_key=key12345"
        await self.login()

    async def test_untrusted_or_mismatched_qr_never_starts_a_flow(self):
        url = self.scan_url
        for candidate in (
            url.replace("https://", "http://"),
            url.replace("account.bilibili.com", "account.bilibili.com.example.invalid"),
            url.replace("account.bilibili.com", "passport.bilibili.com"),
            url.replace("/auth/scan-web", "/redirect"),
            url.replace("key12345", "other-key"),
            url + "&qrcode_key=",
            url + "#fragment",
        ):
            self.scan_url = candidate
            result = await self.call("qr", 409)
            self.assertEqual(result["error"], "login_failed")
            self.assertNotIn("png", result)
            self.assertFalse((await self.call("status"))["pending"])
        self.assertFalse(bili.secret_file(self.path).exists())

    async def test_owner_login_commit_read_unlink(self):
        await self.call("catalog", 409, page=1, q="", tab="history")
        await self.login()
        for tab, q in [("history", ""), ("following", ""), ("favorites", "7")]:
            result = await self.call("catalog", tab=tab, page=1, q=q)
            self.assertEqual(result["items"][0]["bv"], BV)
        self.assertEqual((await self.call("catalog", tab="follows", page=1, q=""))["authors"], ["测试频道"])
        self.assertEqual((await self.call("catalog", tab="folders", q="", page=1))["folders"][0]["id"], "7")
        count = len(self.events)
        await self.call("unlink")
        self.assertEqual(count, len(self.events))
        self.assertFalse((await self.call("status"))["signed"])
        await self.call("catalog", 409, page=1, q="", tab="following")

    async def test_media_range_is_owner_only_and_revocable(self):
        await self.login()
        await self.call("play", 409, **self.movie)
        self.assertEqual((await self.call("info", bv=BV))["item"]["title"], "晚霞")
        self.assertEqual((await self.call("subtitles", **self.movie))["cues"][0][2], "一行")
        stream = await self.call("play", **self.movie)
        key = stream["media"]
        self.assertEqual(await self.call("piece", media=key, start=10, end=15), b"sample")
        await self.call("piece", 400, media=key, start=10, end=10000)
        await self.call("unlink")
        await self.call("piece", 409, media=key, start=10, end=15)

    async def test_platform_pause_and_qr_cancel(self):
        qr = await self.call("qr")
        await self.call("cancel", flow=qr["flow"])
        await self.call("poll", 409, flow=qr["flow"])
        self.code = -352
        await self.call("catalog", 429, tab="hot", page=1, q="")
        before = len(self.events)
        await self.call("info", 429, bv=BV)
        self.assertEqual(len(self.events), before)
        self.assertGreater((await self.call("status"))["paused"], 0)

    def turn(self, question, **values):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            meta = dict(
                channel="web", source="relay", api_session="a", client_request_id=self.line["nonce"], **values
            )
            meta[ctx.META_KEY] = {"version": ctx.CURRENT_VERSION, "remarks": rel.freeze(db)}
            db.execute(
                "INSERT OR REPLACE INTO messages VALUES(1,'in','user',?,?)", (question, json.dumps(meta))
            )
            db.execute("INSERT INTO api_web_generations VALUES('a',1,'running')")
        return mcp.prepare(self.path, "a", 1)

    async def test_dm_chosen_turn_only(self):
        note = dict(self.line, sid="", text="只留在这里", nonce=str(uuid.uuid4()))
        self.assertEqual((await self.call("line", **note))["question"], "")
        self.assertFalse((await self.call("thread", **self.movie))["pending"])
        d = await self.call("line", **self.line)
        self.assertTrue((await self.call("thread", **self.movie))["pending"])
        self.assertIn("01:11", d["question"])
        self.assertIsNone(self.turn("另一条消息").watch)
        self.assertIsNone(self.turn(d["question"], private=True).watch)
        self.assertIsNone(self.turn(d["question"], whisper=True).watch)
        tools = self.turn(d["question"])
        self.assertIn(w.NAME, [x["name"] for x in tools.definitions()])

        async def call(action, text="", bv=""):
            return json.loads(await tools.invoke(w.NAME, {"action": action, "text": text, "bv": bv}))

        self.assertEqual((await call("where"))["seconds"], 71)
        self.assertEqual(len((await call("where"))["lines"]), 1)
        self.assertEqual((await call("danmaku", "一起看海。"))["status"], "success")
        self.assertNotEqual((await call("danmaku", "第二条"))["status"], "success")
        thread = await self.call("thread", **self.movie)
        self.assertFalse(thread["pending"])
        self.assertEqual(thread["lines"][-1]["answer"], "一起看海。")
        self.assertTrue((await call("queue", "晚霞", BV))["local_only"])
        self.assertTrue((await self.call("shelf"))["items"][0]["saved"])
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE api_web_generations SET status='done'")
        self.assertEqual((await call("where"))["status"], "stale")
        self.assertEqual(self.events, [])

    async def test_only_matched_completed_reply_private_playlist_and_erase(self):
        d = await self.call("line", **self.line)
        self.turn(d["question"])
        meta = {
            "provider": "api",
            "source": "api_generation",
            "finish_reason": "completed",
            "channel": "web",
            "api_session": "other",
            "reply_to": "1",
        }
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO messages VALUES(2,'out','reply','其他窗',?)", (json.dumps(meta),))
        self.assertFalse((await self.call("thread", **self.movie))["lines"][0]["answer"])
        with closing(sqlite3.connect(self.path)) as db, db:
            meta["api_session"] = "a"
            db.execute("INSERT INTO messages VALUES(3,'out','reply','在看',?)", (json.dumps(meta),))
        self.assertEqual((await self.call("thread", **self.movie))["lines"][0]["answer"], "在看")
        await self.call("save", title="晚霞", point=71, saved=True, **self.movie)
        await self.call("clear", **self.movie)
        self.assertFalse((await self.call("thread", **self.movie))["lines"])
        self.assertTrue((await self.call("shelf"))["items"][0]["saved"])
        await self.call("save", title="晚霞", point=71, saved=False, **self.movie)
        self.assertFalse((await self.call("shelf"))["items"])
        self.assertEqual(self.events, [])
