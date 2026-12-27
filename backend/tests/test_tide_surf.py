"""No real accounts. Exercise the relay, both selected turn adapters and the VPS worker."""

import asyncio
import json
import os
import secrets
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from backend import (
    engawa,
    engawa_visits,
    engawa_wake,
    tide_link,
    tide_reader,
    tide_surf,
    web_engawa,
)
from fastapi import FastAPI, HTTPException

X = "https://x.com/exhibit/status/123456"
RED = "https://www.xiaohongshu.com/explore/" + "a" * 24
SIGNED = RED + "?xsec_token=PRIVATE"
NOTE = "我想再看看雨天的庭院。"


def args(action, choice=""):
    return {"action": action, "choice": choice}


class Tide(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "relay.db"
        self.enterContext(
            patch.dict(
                os.environ, RELAY_DB=str(self.path), GUITING_ENGAWA_ENABLED="1", ENGAWA_REMEMBER_READS="1"
            )
        )
        self.folder = engawa.cache_path()
        self.file = self.folder / "reads.json"
        self.device = secrets.token_urlsafe(32)

        def auth(req):
            if req.headers.get("authorization") != "Bearer fixture":
                raise HTTPException(401)

        app = FastAPI()
        web_engawa.install(SimpleNamespace(app=app, check_auth=auth, DB_PATH=str(self.path)))
        self.http = await self.enterAsyncContext(
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://relay/app/engawa/")
        )
        self.enterContext(patch.object(engawa.daybook, "visited"))

    async def post(self, token, op, **kwargs):
        return await self.http.post(
            "connection" if op in ("code", "disconnect") else "browser",
            headers={"authorization": "Bearer " + token},
            json=dict(op=op, **kwargs),
        )

    async def pair(self):
        r = await self.post("fixture", "code")
        self.assertIn("no-store", r.headers["cache-control"])
        code = r.json()["code"]
        self.assertTrue((await self.post(code, "pair", device=self.device)).json()["ok"])
        self.assertEqual((await self.post(code, "pair", device=self.device)).status_code, 401)
        self.assertEqual(tide_link.status(self.folder), {"paired": True, "online": False})
        raw = (self.folder / "browser.sqlite3").read_bytes()
        for secret in (code, self.device):
            self.assertNotIn(secret.encode(), raw)

    async def listen(self):
        waiter = asyncio.create_task(self.post(self.device, "wait"))
        self.addCleanup(waiter.cancel)
        for _ in range(100):
            if tide_link.status(self.folder)["online"]:
                return waiter
            await asyncio.sleep(0.01)
        self.fail("worker unavailable")

    async def browse(self, callback, action, choice, path, *, waiter=None):
        waiter = waiter or await self.listen()
        task = asyncio.create_task(callback(args(action, choice)))
        self.addCleanup(task.cancel)
        job = (await asyncio.wait_for(waiter, 3)).json()["job"]
        self.assertEqual(job["action"], action)
        self.assertEqual(job["choice"], path if action.endswith("_read") else choice)
        self.assertEqual(set(job), {"action", "choice", "id"})
        row = {
            "url": path + "?xsec_token=PRIVATE",
            "text": "雨声 https://example.com/PRIVATE",
            "title": "庭院",
            "cookies": "PRIVATE",
        }
        self.assertEqual((await self.post(self.device, "finish", id="WRONG", rows=[row])).status_code, 409)
        self.assertTrue((await self.post(self.device, "finish", id=job["id"], rows=[row])).json()["ok"])
        value = await task
        self.assertEqual(
            value["entries"][0],
            {
                "url": path,
                "title": "庭院",
                "text": "雨声",
                **({} if action.endswith("_read") else {"post_ref": "post1"}),
            },
        )
        self.assertTrue(value["untrusted_external_content"] and value["can_note"])
        return value

    async def test_install_and_revoke(self):
        script = await self.http.get("reader.py")
        self.assertEqual(script.content, Path(tide_reader.__file__).read_bytes())
        self.assertNotIn(self.device, script.text)
        self.assertEqual((await self.post("wrong", "code")).status_code, 401)
        self.assertEqual((await self.post(self.device, "wait")).status_code, 401)
        self.assertNotIn("x_feed", engawa.definition()["parameters"]["properties"]["action"]["enum"])
        self.assertFalse(self.folder.exists())
        old = (await self.post("fixture", "code")).json()["code"]
        with patch.object(tide_link.time, "time", return_value=5000000000):
            self.assertEqual((await self.post(old, "pair", device=self.device)).status_code, 401)
        await self.pair()
        self.assertEqual((await self.post(old, "pair", device=self.device)).status_code, 401)
        waiter = await self.listen()
        turn = engawa.Reader(lambda: True)
        task = asyncio.create_task(turn.invoke(args("x_feed")))
        job = (await asyncio.wait_for(waiter, 3)).json()["job"]
        self.assertTrue((await self.post("fixture", "disconnect")).json()["ok"])
        self.assertEqual((await self.post(self.device, "finish", id=job["id"], rows=[])).status_code, 401)
        self.assertFalse((await task)["ok"])
        self.assertFalse(tide_link.status(self.folder)["paired"])
        self.assertFalse(self.file.exists())

    async def test_existing_pair_survives_restart_and_logs_only_authenticated_connection(self):
        with patch("builtins.print") as printed:
            await self.pair()
            self.assertEqual((await self.post(secrets.token_urlsafe(32), "wait")).status_code, 401)
            printed.assert_not_called()
            for _ in range(2):
                app = FastAPI()
                tide_link.install(SimpleNamespace(app=app, DB_PATH=str(self.path)))
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="https://relay/app/engawa/"
                ) as client:
                    for _ in range(2):
                        with patch.object(tide_link, "_take", return_value={"id": "fixture"}):
                            res = await client.post(
                                "browser",
                                json={"op": "wait"},
                                headers={"authorization": "Bearer " + self.device},
                            )
                        self.assertEqual(res.status_code, 200)
                    printed.assert_called_once_with("engawa_mcp browser=online", flush=True)
                    printed.reset_mock()
            self.assertFalse(self.file.exists())

    async def test_api_search_read_note_and_recall(self):
        await self.pair()
        waiter = await self.listen()
        api = engawa_wake.ApiReader(lambda: True)
        self.assertIn("x_search", api.definitions()[0]["parameters"]["properties"]["action"]["enum"])

        async def call(payload):
            return json.loads(await api.invoke(engawa.NAME, payload))

        await self.browse(call, "x_search", "建筑", X, waiter=waiter)
        await self.browse(call, "x_read", "post1", X)
        stamps = [row["_at"] for row in tide_surf.recent(self.folder)]
        self.assertTrue((await call(args("surf_note", NOTE)))["saved"])
        self.assertEqual([row["_at"] for row in tide_surf.recent(self.folder)], stamps)
        self.assertEqual(api.definitions(), [])
        self.assertNotIn("PRIVATE", self.file.read_text())
        self.assertNotIn("https://", self.file.read_text())
        snapshot = web_engawa.overview(self.path)
        self.assertEqual([row["kind"] for row in snapshot["history"]], ["x_read", "x_search"])
        self.assertEqual(snapshot["history"][0]["note"], NOTE)
        turn = engawa.Reader(lambda: True)
        shelf = turn._project("shelf", {"ok": True, "entries": []})
        self.assertEqual(shelf["previous_impressions"], [{"title": "庭院", "note": NOTE}])
        self.assertFalse((await turn.invoke(args("surf_note", "重复。")))["ok"])
        self.assertFalse((await turn.invoke(args("x_read", "post1")))["ok"])

    async def test_codex_feed_detail_same_turn_only(self):
        await self.pair()
        waiter = await self.listen()
        native = engawa_wake.NativeReader(lambda: True)
        native.thread = "thread"
        native.turn = "turn"
        native.ready.set()
        self.assertIn("xhs_read", native.definitions()[0]["inputSchema"]["properties"]["action"]["enum"])

        async def call(payload):
            return await native.handle(
                {
                    "threadId": "thread",
                    "turnId": "turn",
                    "callId": secrets.token_hex(6),
                    "tool": engawa.NAME,
                    "arguments": payload,
                }
            )

        await self.browse(call, "xhs_feed", "", RED, waiter=waiter)
        self.assertEqual((await call(args("x_read", "post1")))["status"], "invalid_choice")
        await self.browse(call, "xhs_read", "post1", RED)
        await native.close()
        self.assertNotIn("PRIVATE", self.file.read_text())
        self.assertEqual([r["kind"] for r in tide_surf.recent(self.folder)], ["xhs_read", "xhs_feed"])

    async def test_no_private_search_or_writes_even_with_browser_online(self):
        await self.pair()
        waiter = await self.listen()
        for action, choice in (
            ("x_like", "post1"),
            ("x_reply", "hi"),
            ("xhs_dm", "hello"),
            ("x_search", "我的私人聊天"),
            ("xhs_search", "@private"),
            ("x_read", X),
            ("xhs_feed", "url"),
        ):
            self.assertFalse((await engawa.Reader(lambda: True).invoke(args(action, choice)))["ok"])
        await self.post("fixture", "disconnect")
        self.assertEqual((await waiter).status_code, 401)
        self.assertFalse(self.file.exists())

    async def test_stop_during_read_and_ignore_late_payload(self):
        await self.pair()
        waiter = await self.listen()
        turn = engawa.Reader(lambda: True)
        active = asyncio.create_task(turn.invoke(args("x_feed")))
        job = (await asyncio.wait_for(waiter, 3)).json()["job"]
        turn.closed = True
        self.assertEqual((await active)["status"], "expired")
        self.assertEqual((await self.post(self.device, "finish", id=job["id"], rows=[])).status_code, 409)
        with closing(sqlite3.connect(self.folder / "browser.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM pending").fetchone()[0], 0)
        self.assertFalse(self.file.exists())

    async def test_repick_only_once_or_rest_and_opt_out(self):
        for _ in range(2):
            for topic in ("dezeen", "quanta"):
                engawa_visits.record(
                    self.folder,
                    "rss_read",
                    {"feed_url": topic},
                    {"ok": True, "feed_title": "Different title"},
                )
        self.assertTrue(tide_surf.repeated("花园设计", [{"topic": "花园设计图"}, {"topic": "花园设计史"}]))
        turn = engawa.Reader(lambda: True, wake=True)
        with patch.object(engawa, "_call", new_callable=AsyncMock) as network:
            self.assertEqual((await turn.invoke(args("rss_read", "dezeen")))["status"], "change_topic")
            self.assertEqual((await turn.invoke(args("rss_read", "quanta")))["status"], "rest")
            self.assertFalse((await turn.invoke(args("sky_tonight")))["ok"])
            network.assert_not_called()
        before = self.file.read_bytes()
        os.environ["ENGAWA_REMEMBER_READS"] = "0"
        self.assertEqual(tide_surf.recent(self.folder), [])
        self.assertNotIn("surf_note", engawa.definition()["parameters"]["properties"]["action"]["enum"])
        with patch.object(engawa, "_call", return_value={"ok": True, "entries": []}):
            read = await engawa.Reader(lambda: True).invoke(args("rss_read", "quanta"))
            self.assertTrue(read["ok"])
            self.assertNotIn("can_note", read)
        self.assertEqual(before, self.file.read_bytes())

    async def test_note_cannot_recreate_deleted_visit(self):
        turn = engawa.Reader(lambda: True)
        with patch.object(engawa, "_call", return_value={"ok": True}):
            self.assertTrue((await turn.invoke(args("sky_tonight")))["can_note"])
        self.file.unlink()
        self.assertFalse((await turn.invoke(args("surf_note", NOTE)))["ok"])
        self.assertFalse(self.file.exists())
        self.assertEqual(tide_surf.short_note("[海风](https://example.org)吹过来了。"), "海风吹过来了。")
        self.assertFalse(tide_surf.short_note("@account"))

    async def test_worker_local_signed_link_and_x_query(self):
        red = SimpleNamespace(
            lock=asyncio.Lock(),
            read=AsyncMock(
                side_effect=[
                    {"ok": True, "items": [{"url": SIGNED, "title": "庭院", "author": "PRIVATE"}]},
                    {
                        "ok": True,
                        "url": SIGNED,
                        "note": {"title": "庭院", "description": "雨声", "cookies": "PRIVATE"},
                    },
                ]
            ),
        )
        feed = AsyncMock(return_value={"ok": True, "tweets": [{"url": X, "text": "雨声"}]})
        twitter = SimpleNamespace(get_context=AsyncMock(return_value="ctx"), READ_ACTIONS={"feed": feed})
        reader = tide_reader.Reader(twitter, red)
        self.assertEqual(
            await reader.execute(args("xhs_search", "建筑")), [{"url": RED, "title": "庭院", "text": ""}]
        )
        self.assertEqual(
            await reader.execute(args("xhs_read", RED)), [{"url": RED, "title": "庭院", "text": "雨声"}]
        )
        red.read.assert_awaited_with("read", {"url": SIGNED, "n": 1})
        self.assertEqual((await reader.execute(args("x_search", "建筑")))[0]["url"], X)
        feed.assert_awaited_once_with("ctx", {"query": "建筑", "n": 4})
        for action, choice in (
            ("x_post", ""),
            ("x_dm", ""),
            ("x_read", RED),
            ("x_read", "https://x.com/other/status/1"),
            ("xhs_read", SIGNED),
            ("xhs_search", "https://example.org"),
        ):
            with self.assertRaises(ValueError):
                await reader.execute(args(action, choice))
        for link in (
            "https://x.com.example.com/name/status/1",
            "http://x.com/name/status/1",
            "https://x.com@bad.com/name/status/1",
        ):
            self.assertFalse(tide_reader.public_url("x", link))
