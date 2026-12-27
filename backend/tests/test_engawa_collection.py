"""Exercise all four real MCP mutations against temporary catalogs and offline feeds."""

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from backend import engawa as e
from backend import engawa_wake as wake

# Only replace network I/O. The child still parses RSS and runs the production
# MCP server, its actual tools, disk validation, deduplication and file locks.
OFFLINE = """
import sys, runpy, httpx
from urllib.parse import urlsplit, parse_qs
sys.path.insert(0,sys.argv.pop())
from engawa_mcp import net
async def check(url):
    return ""
async def sample(url, *args, **kwargs):
    if url.startswith("https://www.bing.com/news/search?"):
        query=parse_qs(urlsplit(url).query)
        assert query["q"][0] in ("astronomy","天文学","建筑","园艺","摄影","sourdough","Timber roofs","陶艺","鲸鱼","海洋")
    else:
        assert url in ("https://news.mongabay.com/feed/", "https://architizer.com/blog/feed/", "https://www.quantamagazine.org/feed/", "https://paper.example/")
    content=b'<rss version="2.0"><channel><title>Public feed</title><item><title>Timber roofs in winter</title><link>https://paper.example/trees?track=unwanted</link></item></channel></rss>'
    return httpx.Response(200, content=content), ""
net.url_public_ok=check
net.guarded_get=sample
runpy.run_module("engawa_mcp",run_name="__main__")
"""


def call(reader, action, choice=""):
    return reader.invoke({"action": action, "choice": choice})


class Catalog(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(
            patch.dict(os.environ, GUITING_ENGAWA_ENABLED="1", RELAY_DB=str(Path(tmp.name) / "relay.db"))
        )
        self.enterContext(patch.object(e, "_RUN", OFFLINE))
        self.root = e.cache_path()
        self.root.mkdir()
        self.hobbies = self.root / "hobbies.json"
        self.shelf = self.root / "shelf.json"

    def reader(self):
        return e.Reader(lambda: True)

    async def test_one_time_provider_checks_do_not_modify_real_files(self):
        existing = '{"topics":[{"topic":"astronomy","picked_by":"manual"}]}'
        manual = '{"mongabay":{"url":"https://example.org/user"}}'
        self.hobbies.write_text(existing)
        self.shelf.write_text(manual)
        with patch("builtins.print") as log:
            for _ in range(2):
                await e._call("sky_tonight", {}, check=True, first_feed=True)
            calls = [c.args[0] for c in log.call_args_list]
            self.assertEqual(
                calls,
                [
                    "engawa_mcp rss_check=ready",
                    "engawa_mcp sandbox=hobby status=ready",
                    "engawa_mcp sandbox=shelf status=ready",
                ],
            )
        self.assertEqual(self.shelf.read_text(), manual)
        self.assertEqual(self.hobbies.read_text(), existing)
        self.assertFalse(list(self.root.glob(".install-*")))
        with self.assertRaises(ValueError):
            await e._exchange(self.root, "hobby_remove", {"topic": "astronomy"})

    async def test_shelf_round_trip_no_builtin_or_manual_loss(self):
        manual = {
            "original": {"title": "Personal pick", "url": "https://example.org/custom", "extra": "keep me"}
        }
        self.shelf.write_text(json.dumps(manual))
        turn = self.reader()
        suggested = await call(turn, "shelf_suggest", "architecture")
        self.assertIn("architizer", [row["name"] for row in suggested["entries"]])
        self.assertNotIn("https://", str(suggested))
        saved = await call(turn, "shelf_add", "architizer")
        self.assertTrue(saved["saved"])
        self.assertNotIn("feed_url", saved)
        self.assertFalse((await call(turn, "hobby_add", "园艺"))["ok"])
        self.assertFalse(self.hobbies.exists())
        self.assertEqual(json.loads(self.shelf.read_text())["original"], manual["original"])
        fresh = self.reader()
        current = await call(fresh, "shelf")
        self.assertEqual(current["my_sources"], ["architizer"])
        self.assertIn("dezeen", [row["name"] for row in current["entries"]])
        self.assertFalse((await call(fresh, "shelf_remove", "original"))["ok"])
        self.assertTrue((await call(fresh, "shelf_remove", "architizer"))["saved"])
        self.assertEqual(json.loads(self.shelf.read_text()), manual)
        self.assertFalse((await call(self.reader(), "shelf_remove", "dezeen"))["ok"])
        self.assertFalse(list(self.root.glob(".catalog-*")))

    async def test_hobby_persists_across_readers_and_survives_offline_listing(self):
        worker = wake.ApiReader(lambda: True)
        data = json.loads(await worker.invoke(e.NAME, {"action": "hobby_add", "choice": "天文学"}))
        self.assertTrue(data["saved"])
        self.assertEqual(data["topic"], "天文学")
        self.assertNotIn("sample", data)
        fresh = self.reader()
        self.assertEqual((await call(fresh, "hobby_corner"))["hobbies"][0]["topic"], "天文学")
        self.assertFalse((await call(self.reader(), "hobby_add", "天文学"))["ok"])
        self.assertEqual((await call(fresh, "shelf"))["my_hobbies"], ["天文学"])
        self.assertFalse((await call(self.reader(), "hobby_remove", "天文学"))["ok"])
        self.assertTrue((await call(fresh, "hobby_remove", "天文学"))["saved"])
        self.assertEqual(json.loads(self.hobbies.read_text())["topics"], [])

    async def test_discovery_uses_public_article_origin_or_headline_without_forwarding_query(self):
        turn = self.reader()
        listing = await call(turn, "rss_read", "quanta")
        ref = listing["entries"][0]["article_ref"]
        self.assertFalse((await call(self.reader(), "shelf_add", ref))["ok"])
        self.assertTrue((await call(turn, "shelf_add", ref))["saved"])
        self.assertEqual(json.loads(self.shelf.read_text())["paper"]["url"], "https://paper.example/")
        other = self.reader()
        await call(other, "rss_read", "quanta")
        self.assertTrue((await call(other, "hobby_add", "Timber roofs"))["saved"])
        self.assertFalse((await call(self.reader(), "hobby_add", "Timber roofs"))["ok"])

    async def test_bad_or_private_arguments_never_dispatch(self):
        with patch.object(e, "_exchange", AsyncMock()) as server:
            for args in (
                {"action": "hobby_add", "choice": "private message"},
                {"action": "hobby_add", "choice": "user@example.org"},
                {"action": "shelf_add", "choice": "architizer"},
                {"action": "shelf_add", "choice": "https://example.org/feed"},
                {"action": "shelf_add", "choice": "example.org"},
                {"action": "shelf_remove", "choice": "quanta"},
                {"action": "hobby_add", "choice": "园艺", "picked_by": "manual"},
                {"action": "hobby_add", "choice": "摄影", "url": "https://example.org"},
                {"action": "hobby_add", "choice": "建筑", "exclude": "private"},
            ):
                self.assertFalse((await self.reader().invoke(args))["ok"])
            server.assert_not_called()
        with self.assertRaises(ValueError):
            await e._call("shelf_remove", {"name": "quanta"})

    async def test_only_verified_exact_edit_is_committed(self):
        readonly = {"topics": [{"topic": "摄影", "picked_by": "human", "custom": "keep"}]}
        self.hobbies.write_text(json.dumps(readonly))
        index = await call(self.reader(), "shelf")
        self.assertEqual(index["my_hobbies"], [])
        self.assertFalse((await call(self.reader(), "hobby_add", "摄影"))["ok"])
        self.assertFalse((await call(self.reader(), "hobby_remove", "摄影"))["ok"])
        with patch.object(e, "_exchange", AsyncMock(return_value={"ok": True, "topic": "鲸鱼"})):
            self.assertFalse((await call(self.reader(), "hobby_add", "鲸鱼"))["ok"])
        self.assertEqual(json.loads(self.hobbies.read_text()), readonly)
        self.hobbies.write_text("{broken")
        self.assertFalse((await call(self.reader(), "hobby_add", "鲸鱼"))["ok"])
        self.assertEqual(self.hobbies.read_text(), "{broken")

    async def test_changed_file_or_interrupted_turn_discards_real_staged_writes(self):
        active = iter([True, False])
        result = await call(e.Reader(lambda: next(active)), "hobby_add", "园艺")
        self.assertEqual(result["status"], "expired")
        self.assertFalse(self.hobbies.exists())
        other = '{"topics":[{"topic":"handmade"}]}'
        original = e._exchange

        async def concurrent(*args):
            result = await original(*args)
            self.hobbies.write_text(other)
            return result

        with patch.object(e, "_exchange", concurrent):
            self.assertEqual((await call(self.reader(), "hobby_add", "园艺"))["status"], "changed")
        self.assertEqual(self.hobbies.read_text(), other)
        self.assertFalse(list(self.root.glob(".catalog-*")))

    async def test_cancel_during_probe_does_not_change_the_original(self):
        started = asyncio.Event()

        async def stall(folder, action, params):
            (folder / "hobbies.json").write_text("{}")
            started.set()
            await asyncio.Event().wait()

        with patch.object(e, "_exchange", stall):
            task = asyncio.create_task(call(self.reader(), "hobby_add", "园艺"))
            await asyncio.wait_for(started.wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertFalse(self.hobbies.exists())
        self.assertFalse(list(self.root.glob(".catalog-*")))
        with e._slot(self.root):
            pass

    def test_builtin_tools_and_private_note_visible_to_both_wake_modes(self):
        self.assertEqual(len(set(e.ACTIONS)), 15)
        self.assertEqual(set(e.EDITS), {"shelf_add", "shelf_remove", "hobby_add", "hobby_remove"})
        schemas = [
            e.definition()["parameters"],
            wake.ApiReader(lambda: True).definitions()[0]["parameters"],
            wake.NativeReader(lambda: True).definitions()[0]["inputSchema"],
        ]
        for schema in schemas:
            self.assertEqual(set(schema["properties"]["action"]["enum"]), {*e.ACTIONS, "surf_note"})
            self.assertNotIn("url", schema["properties"])
