"""Only synthetic receipts, no network or account access."""
import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from backend import web_private_room as room, engawa, daybook, codex_wake as wake
from backend.web_worlds import Error


class Day(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(tmp)/"relay.db"
        self.enterContext(patch.dict(os.environ, RELAY_DB=str(self.path), GUITING_ENGAWA_ENABLED="1"))
        self.scope = room.web(self.path)["relationship_id"]
        self.switch("enable")

    def switch(self, action):
        state = room.web(self.path)
        return room.web(self.path, dict(relationship_id=self.scope, revision=state["revision"], action=action))

    def call(self, op="list", **extra):
        return daybook.manage(self.path, dict(op=op, scope=self.scope, **extra))

    def test_filter_revoke_clear(self):
        self.assertFalse(self.call()["enabled"])
        daybook.visited("apod", {"ok": True}, True)
        self.assertFalse(self.call("start", rev=0)["entries"])
        for action in ("web_read", "shelf_add", "arbitrary"):
            daybook.visited(action, {"ok": False, "title": "test"}, True)
        daybook.visited("shelf_add", {"ok": True, "saved": False}, False)
        self.assertFalse(self.call()["entries"])
        daybook.visited("web_read", {"ok": True, "title": "Wind on Mars", "text": "hidden body"}, True)
        daybook.visited("shelf_add", {"ok": True, "saved": True, "url": "sensitive"}, False)
        entries = self.call()["entries"]
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[1], dict(at=entries[1]["at"], wake=True, detail="Wind on Mars", event="读了网页"))
        self.assertFalse(entries[0]["detail"])
        self.assertNotIn(b"Wind on Mars", self.path.read_bytes())
        with self.assertRaises(Error):
            self.call("stop", rev=0)
        with self.assertRaises(Error):
            self.call("start", rev=1, text="forged")
        self.switch("pause")
        with self.assertRaises(Error):
            self.call()
        self.switch("enable")
        self.assertFalse(self.call()["enabled"])
        self.call("start", rev=2)
        self.switch("clear")
        self.switch("enable")
        self.assertFalse(self.call()["entries"])

    def test_real_reader_reaches_receipt_only_after_success(self):
        self.call("start", rev=0)
        with patch.object(engawa, "_call", AsyncMock(return_value={"ok": True, "title": "Test sample"})):
            r = engawa.Reader(lambda: True, wake=True)
            self.assertTrue(asyncio.run(r.invoke(dict(action="apod")))["ok"])
            self.assertFalse(asyncio.run(r.invoke(dict(action="apod")))["ok"])
            r = engawa.Reader(lambda: False)
            self.assertFalse(asyncio.run(r.invoke(dict(action="daily_art")))["ok"])
        self.assertEqual(len(self.call()["entries"]), 1)
        self.assertTrue(self.call()["entries"][0]["wake"])
        self.assertFalse(self.call("clear", rev=1)["enabled"])

    def test_rollbacks_and_caps(self):
        self.call("start", rev=0)
        with self.assertRaises(ValueError), room.transaction(self.path) as db:
            daybook.receipt(db, self.path, "bubble")
            raise ValueError
        self.assertFalse(self.call()["entries"])
        with patch.object(daybook, "LIMIT", 2), room.transaction(self.path) as db:
            for action in ("comment", "bubble", "note"):
                daybook.receipt(db, self.path, action)
        self.assertEqual([v["event"] for v in self.call()["entries"]], ["在信箱里留了东西", "珍藏了一颗泡泡"])

    def test_authority_and_native_revoke(self):
        target = wake.settings(self.path)
        self.assertFalse(target["surf"])
        self.assertIsNone(daybook.grant(self.path))
        runtime = SimpleNamespace(relay_db=self.path, config=SimpleNamespace(store_path="unused"))
        t = dict(pref={"sid":"a"}, run_id="trial")
        with patch.object(wake, "idle", return_value=True), patch.object(wake, "verify"), patch(
                "backend.web_codex_rewrite.generate", new_callable=AsyncMock) as generate:
            def turn():
                asyncio.run(wake.while_idle(runtime, t, "", "", {}))
                return generate.call_args.kwargs.get("wake_active")
            self.assertIsNone(turn())
            saved = wake.settings(self.path, {"surf": True, "surf_rev": 0})
            self.assertEqual(target["target"], saved["target"])
            active = turn()
            self.assertTrue(active())
            with self.assertRaises(Error):
                wake.settings(self.path, {"surf": False, "surf_rev": 0})
            wake.settings(self.path, {"surf": False, "surf_rev": 1})
            self.assertFalse(active())
            wake.settings(self.path, {"surf": True, "surf_rev": 2})
            self.assertFalse(active())
