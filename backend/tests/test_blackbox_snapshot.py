"""Only the opted-in current state is readable outside a black box lease."""
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from fastapi import FastAPI, HTTPException

from backend import web_blackbox as box
from backend import web_private_room as room
from backend.tests import test_blackbox_tone as tone
from backend.tests import test_web_blackbox as base

BASELINE = dict(mood="平静", desire=35, restraint=55, focus="无", afterglow=False, baseline=True)
CURRENT = dict(mood="得意", desire=70, restraint=90, focus="靠近", afterglow=False, baseline=False)


def read(path, sid="s", provider="api"):
    return base.manage(path, "tone", sid=sid, provider=provider)


class Snapshot(unittest.IsolatedAsyncioTestCase):
    setUp = base.API.setUp
    asyncSetUp = base.API.asyncSetUp
    say = base.API.say

    async def test_same_state_as_chat_read_does_not_cool_or_change_revision(self):
        with self.assertRaises(box.Error):
            read(self.path)
        base.manage(self.path, "enable", 0)
        self.assertEqual(read(self.path), {"ok": True, "tone": BASELINE})
        self.reply = lambda p: base.frame(p, **base.NEW, gt_tone=tone.WARM)
        await self.say("今日的纸船")
        revision = base.manage(self.path)["revision"]
        for _ in range(8):
            self.assertEqual(read(self.path), {"ok": True, "tone": CURRENT})
        self.assertEqual(base.manage(self.path), dict(ok=True, enabled=True, revision=revision, remaining_ms=0))
        self.reply = lambda p: "小船漂远了。"
        for _ in range(6):
            await self.say("水面有风")
        self.assertIn("含蓄", str(self.calls[1]))
        cooled = read(self.path)["tone"]
        self.assertEqual((cooled["mood"], cooled["focus"]), ("平静", "无"))
        self.assertLess(cooled["desire"], CURRENT["desire"])
        self.assertEqual(len(self.calls), 7)
        self.assertEqual(len(tone.rows(self.path)), 1)
        base.manage(self.path, "clear", revision)
        self.assertEqual(read(self.path)["tone"], BASELINE)

    async def test_no_access_to_reasons_even_during_a_lease_and_no_renewal(self):
        base.manage(self.path, "enable", 0)
        self.reply = lambda p: base.frame(p, **base.NEW, gt_tone=tone.GLOW)
        await self.say("我们和好了")
        self.assertTrue(read(self.path)["tone"]["afterglow"])
        self.assertNotIn("items", base.manage(self.path))
        self.reply = lambda p: base.frame(p, minutes=1)
        await self.say(base.ASK)
        before = base.manage(self.path)
        self.assertEqual(before["items"][0]["reason"], base.WHY)
        with patch.object(box, "replay", side_effect=AssertionError("note ledger accessed")):
            reading = read(self.path)
            self.assertEqual(set(reading), {"ok", "tone"})
            self.assertEqual(set(reading["tone"]), set(BASELINE))
            self.assertNotIn(base.WHY, str(reading))
        after = base.manage(self.path)
        self.assertEqual(before["revision"], after["revision"])
        self.assertLessEqual(after["remaining_ms"], before["remaining_ms"])
        self.assertEqual(after["items"], before["items"])
        now = int(time.time())
        with patch.object(box, "time", SimpleNamespace(time=lambda: now + 91)):
            self.assertNotIn("items", base.manage(self.path))
            self.assertTrue(read(self.path)["tone"]["afterglow"])
        with patch.object(box, "time", SimpleNamespace(time=lambda: now + 9001)):
            self.assertFalse(read(self.path)["tone"]["afterglow"])

    async def test_strict_route_and_opt_in_isolation(self):
        def auth(request):
            if request.headers.get("authorization") != "Bearer fixture":
                raise HTTPException(401)
        app = FastAPI()
        box.install(SimpleNamespace(app=app, DB_PATH=self.path, check_auth=auth,
            loop_json=lambda url: dict(sessions=[dict(id="s", provider="api")])))
        uri = "/app/blackbox"
        q = dict(op="tone", session="s")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as c:
            self.assertEqual((await c.post(uri, json=q)).status_code, 401)
            c.headers["authorization"] = "Bearer fixture"
            self.assertEqual((await c.post(uri, json=q)).status_code, 409)
            base.manage(self.path, "enable", 0)
            for extra in (dict(minutes=1), dict(revision=1), dict(items=[]), dict(lease=True)):
                self.assertEqual((await c.post(uri, json={**q, **extra})).status_code, 400)
            res = await c.post(uri, json=q)
            self.assertEqual(res.json(), {"ok": True, "tone": BASELINE})
            self.assertIn("no-store", res.headers["cache-control"])
            self.assertIn("private", res.headers["cache-control"])
            self.assertEqual((await c.post(uri, json=dict(q, session="other"))).status_code, 409)
        with self.assertRaises(box.Error):
            read(self.path, provider="codex")
        self.reply = lambda p: base.frame(p, gt_tone=tone.WARM)
        await self.say("纸船在哪儿")
        with room.transaction(self.path) as db:
            db.execute("CREATE TABLE web_version_selections(root_id PRIMARY KEY,version_id)")
            db.execute("INSERT INTO web_version_selections VALUES('s','another')")
        with self.assertRaises(box.Error):
            read(self.path)
        with room.transaction(self.path) as db:
            db.execute("DELETE FROM web_version_selections")
            db.execute("DELETE FROM messages WHERE id=(SELECT rid FROM gt_mood_tones LIMIT 1)")
        self.assertEqual(read(self.path)["tone"], BASELINE)
        base.manage(self.path, "disable", base.manage(self.path)["revision"])
        with self.assertRaises(box.Error):
            read(self.path)


class Codex(unittest.IsolatedAsyncioTestCase):
    setUp = base.Codex.setUp
    native_fixture = base.Codex.native_fixture
    start_web_chat = base.Codex.start_web_chat
    start_companion = base.Codex.start_companion

    async def test_existing_native_state_is_visible_without_generation(self):
        sid = "tone-native"
        calls = []
        def respond(request, n, reply):
            calls.append(n)
            reply["phase"] = "final_answer"
            reply["content"][0]["text"] = base.frame(str(request["input"]), gt_tone=tone.WARM)
            return reply
        base.manage(self.relay, "enable", 0, sid, "codex")
        foundation, _, send = await self.start_companion(sid, respond)
        try:
            await send("彩色玻璃")
            self.assertEqual(read(self.relay, sid, "codex")["tone"], CURRENT)
            self.assertEqual(calls, [1])
        finally:
            await foundation.close()
