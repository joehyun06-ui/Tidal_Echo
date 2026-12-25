"""Isolated Engawa reader and desktop contract. No production data or external requests."""

import json
import os
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from backend import engawa, engawa_collection, engawa_visits, engawa_wake, web_engawa
from backend.vendor.engawa_mcp import reads, store
from fastapi import FastAPI, HTTPException


class EngawaPage(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        scratch = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(scratch) / "relay.db"
        self.enterContext(
            patch.dict(
                os.environ,
                RELAY_DB=str(self.path),
                GUITING_ENGAWA_ENABLED="1",
                ENGAWA_REMEMBER_READS="1",
            )
        )
        self.folder = engawa.cache_path()
        self.file = self.folder / "reads.json"
        self.now = datetime.now(UTC)
        self.app = FastAPI()

        def authenticate(req):
            if req.headers.get("authorization") != "Bearer fixture":
                raise HTTPException(401)

        web_engawa.install(SimpleNamespace(app=self.app, check_auth=authenticate, DB_PATH=str(self.path)))

    def snapshot(self):
        return web_engawa.overview(self.path)

    async def test_auth_no_query_token_no_writes_or_network(self):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://local"
        ) as client:
            for path in ("", "?token=fixture"):
                res = await client.get("/app/engawa" + path)
                self.assertEqual(res.status_code, 401)
                self.assertIn("no-store", res.headers["cache-control"])
            client.headers["Authorization"] = "Bearer wrong"
            self.assertEqual((await client.get("/app/engawa")).status_code, 401)
            client.headers["Authorization"] = "Bearer fixture"
            for query in (
                "?token=fixture",
                "?before=2&before=1",
                "?before=-1",
                "?before=x",
                "?path=shelf",
            ):
                self.assertEqual((await client.get("/app/engawa" + query)).status_code, 400)
            self.assertEqual((await client.post("/app/engawa")).status_code, 405)
            with patch.object(engawa, "_call", new_callable=AsyncMock) as call:
                res = await client.get("/app/engawa")
                call.assert_not_awaited()
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.headers["cache-control"], "private, no-store")
            self.assertEqual(
                [res.json()[k] for k in ("subscriptions", "hobbies", "history")],
                [[], [], []],
            )
            self.assertTrue(res.json()["builtins"])
            self.assertFalse(self.folder.exists())

    def test_owned_only_and_partial_corruption(self):
        self.folder.mkdir()
        mine = engawa_collection.OWNER
        (self.folder / "shelf.json").write_text(
            json.dumps(
                {
                    "mine": {
                        "url": "https://www.paper.example/feed?private=hidden",
                        "title": "The Paper",
                        "tags": ["science"],
                        "picked_by": mine,
                    },
                    "quanta": {"url": "https://hidden.example", "picked_by": mine},
                    "manual": {"url": "https://hidden.example", "picked_by": "manual"},
                }
            )
        )
        (self.folder / "hobbies.json").write_text(
            json.dumps(
                {
                    "topics": [
                        {
                            "topic": "天文学",
                            "picked_by": mine,
                            "added": "2026-12-18",
                            "exclude": ["hidden"],
                        },
                        {"topic": "hidden", "picked_by": "manual"},
                    ]
                }
            )
        )
        result = self.snapshot()
        self.assertEqual(result["hobbies"], [{"topic": "天文学", "added": "2026-12-18"}])
        self.assertEqual(
            result["subscriptions"],
            [{"title": "The Paper", "site": "paper.example", "tags": ["science"]}],
        )
        self.assertNotIn("hidden", str(result))
        (self.folder / "hobbies.json").write_text("{")
        self.file.write_text("[]")
        result = self.snapshot()
        self.assertIsNone(result["hobbies"])
        self.assertIsNone(result["history"])
        self.assertEqual(len(result["subscriptions"]), 1)
        self.assertEqual(self.file.read_text(), "[]")

    def test_native_store_dedup_expiry_and_data_minimization(self):
        journal = store.CappedStore(self.file, 2000, 180)
        reads.record_article(
            journal,
            "https://public.example/initial?token=hidden",
            "https://www.end.example/post?tracking=hidden#hidden",
            "On water",
        )
        for key, row in [
            (
                "art:5",
                {
                    "kind": "art",
                    "title": "In the garden",
                    "page_url": "https://museum.example/5",
                },
            ),
            (
                "apod:day",
                {
                    "kind": "apod",
                    "title": "Orion",
                    "page_url": "https://nasa.example/p",
                },
            ),
            (
                "poem:line",
                {
                    "kind": "poem",
                    "title": "小诗",
                    "sentence": "风起",
                    "author": "甲",
                    "full": "hidden",
                },
            ),
        ]:
            journal.put(key, row)
        raw = json.loads(self.file.read_bytes())
        raw["old"] = {
            "kind": "poem",
            "sentence": "hidden",
            "_at": (self.now - timedelta(days=181)).isoformat(),
        }
        raw["broken"] = {"kind": "art", "title": "hidden", "_at": "invalid"}
        raw["other"] = {"kind": ["art"], "_at": self.now.isoformat(), "title": "hidden"}
        self.file.write_text(json.dumps(raw))
        prior = self.file.read_bytes()
        items = self.snapshot()["history"]
        self.assertEqual(self.file.read_bytes(), prior)
        self.assertEqual([v["kind"] for v in items], ["poem", "apod", "art", "article"])
        self.assertEqual(items[-1]["url"], "https://www.end.example/post")
        self.assertEqual(items[-1]["site"], "end.example")
        self.assertNotIn("hidden", str(items))

    def test_links(self):
        for unsafe in (
            "javascript:alert(1)",
            "data:,hello",
            "https://127.0.0.1",
            "https://[::1]/",
            "https://a.local",
            "https://me:pass@x.test/",
            "https://x.test:90/path",
            "https://x.test\\@y.test/",
            "https://[",
            "http://a.test/",
        ):
            self.assertEqual(web_engawa._link(unsafe), "")
        self.assertEqual(web_engawa._link("https://a.test/path#frag"), "https://a.test/path")

    async def test_actual_wake_and_chat_tools_but_not_preflight(self):
        await engawa._call("sky_tonight", {}, check=True)
        self.assertEqual(self.snapshot()["history"], [])
        wake = engawa_wake.ApiReader(lambda: True)
        response = json.loads(await wake.invoke(engawa.NAME, {"action": "sky_tonight", "choice": ""}))
        self.assertTrue(response["ok"])
        self.assertTrue(
            (await engawa.Reader(lambda: True).invoke({"action": "shelf", "choice": "ocean"}))["ok"]
        )
        items = self.snapshot()["history"]
        self.assertEqual([i["kind"] for i in items], ["shelf", "sky_tonight"])
        self.assertTrue(items[0]["headlines"])
        self.assertNotIn("location", self.file.read_text())
        self.assertNotIn("observer", self.file.read_text())
        self.assertNotIn("https:", self.file.read_text())

    async def test_only_successful_authorized_lists_and_no_copy_of_private_data(self):
        payload = {
            "ok": True,
            "feed_title": "Ocean",
            "entries": [
                {
                    "title": "Waves",
                    "link": "https://example.org/hidden",
                    "summary": "hidden",
                }
            ],
        }
        with patch.object(engawa, "_call", AsyncMock(return_value=payload)):
            checks = iter((True, False))
            value = await engawa.Reader(lambda: next(checks)).invoke({"action": "rss_read", "choice": "aeon"})
            self.assertEqual(value["status"], "expired")
            self.assertFalse(self.file.exists())
            await engawa.Reader(lambda: True).invoke({"action": "rss_read", "choice": "aeon"})
            items = self.snapshot()["history"]
            self.assertEqual(items[0]["headlines"], ["Waves"])
            self.assertEqual(items[0]["kind"], "rss_read")
            self.assertNotIn("hidden", self.file.read_text())
            with patch.object(engawa_visits, "record", side_effect=OSError):
                self.assertTrue(
                    (await engawa.Reader(lambda: True).invoke({"action": "rss_read", "choice": "aeon"}))["ok"]
                )
        with patch.object(engawa, "_call", AsyncMock(side_effect=ValueError)):
            self.assertFalse((await engawa.Reader(lambda: True).invoke({"action": "sky_tonight"}))["ok"])
        self.assertEqual(self.snapshot()["history"], items)

    def test_catalog_hobby_papers_history_and_opt_out(self):
        for action, params, data in [
            ("shelf_suggest", {"tag": "science"}, {"entries": [{"title": "A"}]}),
            (
                "hobby_corner",
                {},
                {
                    "hobbies": [
                        {"ok": True, "items": [{"title": "B"}]},
                        {"ok": False, "items": [{"title": "hidden"}]},
                    ]
                },
            ),
            (
                "arxiv_new",
                {"category": "math"},
                {"papers": [{"title": "C", "summary": "hidden"}]},
            ),
            ("on_this_day", {}, {"events": [{"year": 1944, "text": "D"}]}),
        ]:
            engawa_visits.record(self.folder, action, params, {"ok": True, **data})
        items = self.snapshot()["history"]
        self.assertEqual([i["headlines"][0] for i in items], ["1944 年 · D", "C", "B", "A"])
        self.assertNotIn("hidden", self.file.read_text())
        prior = self.file.read_bytes()
        for flag in ("0", "OFF", "false", "no"):
            with patch.dict(os.environ, ENGAWA_REMEMBER_READS=flag):
                engawa_visits.record(self.folder, "sky_tonight", {}, {"ok": True})
                self.assertFalse(self.snapshot()["remember"])
                self.assertEqual(self.snapshot()["history"], [])
                self.assertEqual(self.file.read_bytes(), prior)

    async def test_relay_mount_and_isolated_home(self):
        from backend import web_session_context_routes
        from backend.tests._support import load_app, request

        with tempfile.TemporaryDirectory() as root:
            relay = load_app(root, telegram=False)
            web_session_context_routes.install_relay(relay)
            web_session_context_routes.install_relay(relay)
            self.assertEqual(sum(r.path == "/app/engawa" for r in relay.app.routes), 1)
            engawa_visits.record(
                engawa.cache_path(),
                "shelf",
                {},
                {"ok": True, "entries": [{"title": str(i)} for i in range(8)]},
            )
            self.assertEqual((await request(relay, "GET", "/app/engawa")).status_code, 401)
            res = await request(
                relay, "GET", "/app/engawa", headers={"Authorization": "Bearer test-relay-secret"}
            )
            self.assertEqual(res.status_code, 200, res.text)
            visit = res.json()["history"][0]
            self.assertTrue(visit["partial"])
            self.assertEqual(visit["headlines"], ["0", "1", "2", "3", "4"])
            self.assertFalse(self.file.exists())

    def test_pagination_even_with_matching_stamps(self):
        self.folder.mkdir()
        rows = {
            str(i): {"kind": "art", "title": str(i), "_at": self.now.isoformat()}
            for i in range(web_engawa.PAGE + 3)
        }
        self.file.write_text(json.dumps(rows))
        first = self.snapshot()
        rest = web_engawa.overview(self.path, int(first["next"]))
        self.assertEqual(len(first["history"]), web_engawa.PAGE)
        self.assertEqual(len(rest["history"]), 3)
        self.assertEqual(rest["next"], "")
        self.assertNotIn("builtins", rest)
        self.assertEqual(len({x["title"] for x in first["history"] + rest["history"]}), len(rows))
