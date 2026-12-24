"""Local fake providers only. No production chat or external model calls."""
import asyncio
import json
import re
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from fastapi import FastAPI, HTTPException

from backend import private_inline as inline
from backend import web_blackbox as box
from backend import web_handoff, web_private_room as room
from backend.tests import test_pending_thoughts as later
from backend.tests import test_private_inline as fixture

WHY = "那天一起折的白纸船"
OTHER = "听见熟悉的雨声"
ASK = "哥哥，可以让我看看你的情绪黑箱吗？"
NEW = dict(action="记下", kind="思念", level="重", reason=WHY)


def frame(prompt, body="好呀。", **kw):
    nonce = re.search(r'"gt_box":"([a-f0-9]+)"', prompt)[1]
    return (body + "\n<gt-box>" + json.dumps(dict(gt_box=nonce, **(kw or NEW)),
                                               ensure_ascii=False) + "</gt-box>")


def manage(path, op="state", rev=None, sid="s", provider="api"):
    return box.execute(path, {sid:provider}, dict(session=sid, op=op, **(
        {} if rev is None else {"revision":rev})))


def items(path, sid="s", now=None):
    with room.transaction(path) as db:
        pref = db.execute("SELECT * FROM gt_mood_settings WHERE sid=?", (sid,)).fetchone()
        return list(box.replay(path, db, pref, now or int(time.time())).values())


class Rules(unittest.TestCase):
    def test_decay_and_explicit_request_only(self):
        for kind, hours in box.HOURS.items():
            self.assertEqual(box.soften(20, hours*3600, kind), 10)
            self.assertEqual(box.soften(8, -2, kind), 8)
        for s in (ASK, "哥哥能不能让我看看黑箱", "想看看黑箱", "给我打开情绪黑箱", "晏川，能让我看看你的黑箱吗？"):
            self.assertTrue(box.asking(s) and not box.quiet(s), s)
        for s in ("不要打开黑箱", "他说打开黑箱", "翻译‘让我看看黑箱’", "黑箱怎么写", "帮我看天气"):
            self.assertFalse(box.asking(s))
        for s in ("我去睡觉觉了", "不聊了", "先忙", "我不愿意", "晚安", "stop", "今天上班"):
            self.assertTrue(box.quiet(s), s)

    def test_streams_suffix_and_misdirected_tool_payload(self):
        raw = frame('{"gt_box":"abcdef"}')
        for n in range(3, len(raw)+1):
            self.assertEqual(inline.project(raw[:n], live=True)[0], "好呀。")
        for bad in (raw[:-2], raw + "外文", raw + raw, raw.replace("<gt-box>", ""),
                    raw.replace("<", "&lt;"), raw.replace("gt-box", "gt_box")):
            captured = []
            self.assertEqual(inline.project(bad, boxes=captured), ("好呀。", None))
            self.assertFalse(captured)
        self.assertTrue(inline.private_arguments({"text":raw}, "xyz"))
        self.assertTrue(inline.private_arguments({"text":WHY}, ("xyz", WHY)))
        for n in range(1, len(WHY)):
            self.assertEqual(inline.protect("好"+WHY[:n], (WHY,), True), "好")
        self.assertEqual(inline.protect(WHY, (WHY,), False), "…")


class API(unittest.IsolatedAsyncioTestCase):
    setUp = fixture.ApiTests.setUp
    asyncSetUp = fixture.ApiTests.asyncSetUp
    say = later.API.say
    start = fixture.ApiTests.start

    async def test_auth_opt_in_only_and_strict_contract(self):
        def auth(req):
            if req.headers.get("authorization") != "Bearer local":
                raise HTTPException(401)
        app = FastAPI()
        box.install(SimpleNamespace(app=app, DB_PATH=self.path, check_auth=auth,
            loop_json=lambda url:dict(sessions=[dict(id="s", provider="api")])))
        self.reply = lambda p: "正常回答"
        await self.say("你好")
        self.assertNotIn("gt_box", str(self.calls))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as c:
            uri = "/app/blackbox"
            payload = dict(op="state", session="s")
            self.assertEqual((await c.post(uri, json=payload)).status_code, 401)
            c.headers["authorization"] = "Bearer local"
            res = await c.post(uri, json=payload)
            self.assertIn("no-store", res.headers["cache-control"])
            self.assertEqual(res.json(), dict(enabled=False, ok=True, revision=0, remaining_ms=0))
            for extra in (dict(op="grant"), dict(minutes=30), dict(op="enable", revision=False)):
                self.assertEqual((await c.post(uri, json={**payload, **extra})).status_code, 400)
            payload.update(op="enable", revision=0)
            self.assertTrue((await c.post(uri, json=payload)).json()["enabled"])
            self.assertEqual((await c.post(uri, json=payload)).status_code, 409)

    async def test_per_item_easing_decay_lease_and_clear_preserves_messages(self):
        manage(self.path, "enable", 0)
        self.reply = frame
        await self.say("那艘船还在吗")
        self.assertNotIn(WHY, str(self.events))
        self.assertNotIn(WHY.encode(), self.path.read_bytes())
        self.reply = lambda p: frame(p, **{**NEW,"reason":OTHER})
        await self.say("窗外下雨了")
        self.assertIn(WHY, str(self.calls[-1]))
        self.assertNotIn("value", str(self.calls[-1]))
        self.assertNotIn("items", manage(self.path))
        self.reply = lambda p: frame(p, action="缓解", slot="甲", reason="又一起折了一艘")
        await self.say("我又折了一艘")
        one, two = items(self.path)
        self.assertAlmostEqual(one["value"], 10.5, delta=.1)
        self.assertAlmostEqual(two["value"], 35, delta=.1)
        await self.say("再折一艘")
        self.assertEqual(manage(self.path)["revision"], 3+1)
        self.reply = lambda p: frame(p, minutes=2)
        await self.say("普通话题")
        self.assertNotIn("items", manage(self.path))
        await self.say(ASK)
        state = manage(self.path)
        self.assertGreater(state["remaining_ms"], 0)
        self.assertEqual([m["reason"] for m in state["items"]], [OTHER, WHY])
        self.assertTrue(state["items"][1]["easing"])
        self.assertNotIn("value", str(state))
        with patch.object(box, "time", SimpleNamespace(time=lambda:time.time()+125)):
            self.assertNotIn("items", manage(self.path))
        manage(self.path, "close", state["revision"])
        self.assertNotIn("items", manage(self.path))
        with room.transaction(self.path) as db:
            originals = db.execute("SELECT id,text FROM messages").fetchall()
        manage(self.path, "clear", manage(self.path)["revision"])
        self.assertEqual(items(self.path), [])
        with room.transaction(self.path) as db:
            self.assertEqual(db.execute("SELECT id,text FROM messages").fetchall(), originals)

    async def test_independent_from_diary_handoff_and_late_cleanup(self):
        later.API.pause_diary(self)
        manage(self.path, "enable", 0)
        self.reply = frame
        await self.say("把纸张折成小船")
        self.assertEqual(len(items(self.path)), 1)
        with room.transaction(self.path) as db:
            db.execute("CREATE TABLE gt_bridge_note(lane,claim)")
            mid = db.execute("SELECT max(id) FROM messages").fetchone()[0]+1
            db.execute("INSERT INTO gt_bridge_note VALUES('in',?)", (mid,))
        self.reply = lambda p: "已接续。"
        await self.say(ASK)
        self.assertNotIn("gt_box", str(self.calls[-1]))
        self.assertNotIn(WHY, str(self.calls[-1]))
        with room.transaction(self.path) as db:
            box.sweep(db, int(time.time())+box.MAX_AGE+1)
            self.assertEqual(db.execute("SELECT count(*) FROM gt_mood_events").fetchone()[0], 0)

    async def test_no_fabrication_on_pause_protected_turns_or_other_window(self):
        manage(self.path, "enable", 0)
        self.reply = lambda p: "好，明天见。"
        for text in ("我先睡了", "不想继续", "现在有点忙，晚点再聊", "先忙", "别再问"):
            await self.say(text)
        await self.say("你好", sid="other")
        await self.say("你好", pending_eligible=False)
        self.assertNotIn("gt_box", str(self.calls))
        def disable(p):
            manage(self.path, "disable", 1)
            return frame(p)
        self.reply = disable
        self.assertEqual((await self.say("又见面啦"))["text"], "好呀。")
        self.assertEqual(items(self.path), [])
        self.assertFalse(manage(self.path)["enabled"])

    async def test_deletion_revokes_lease_and_restores_only_affected_item(self):
        manage(self.path, "enable", 0)
        self.reply = frame
        await self.say("昨天那件事")
        self.reply = lambda p: frame(p, action="加深", slot="甲", level="中", reason="今天又看到相同的纸张")
        await self.say("原来的纸还在")
        self.assertGreater(items(self.path)[0]["value"], 54)
        self.reply = lambda p: frame(p, minutes=5)
        await self.say(ASK)
        self.assertIn("items", manage(self.path))
        with room.transaction(self.path) as db:
            first, second, _ = db.execute("SELECT rid FROM gt_mood_events ORDER BY mid").fetchall()
            db.execute("UPDATE messages SET meta=json_set(meta,'$.web_deleted',1) WHERE id=?", (second[0],))
        self.assertNotIn("items", manage(self.path))
        self.assertAlmostEqual(items(self.path)[0]["value"], 35, delta=.1)
        with room.transaction(self.path) as db:
            db.execute("DELETE FROM messages WHERE id=?", (first[0],))
        self.assertEqual(items(self.path), [])

    async def test_branch_lock_atomic_commands_and_wake_hint(self):
        manage(self.path, "enable", 0)
        self.reply = frame
        await self.say("一起折一只船")
        with room.transaction(self.path) as db:
            last = db.execute("SELECT max(id) FROM messages").fetchone()[0]
        self.assertTrue(box.wake(self.path, "s", "api", last))
        self.assertFalse(box.wake(self.path, "s", "codex", last))
        self.assertFalse(box.wake(self.path, "s", "api", last-1))
        for m in (0, 31, True, 1.5, "5"):
            self.reply = lambda p: frame(p, minutes=m)
            await self.say(ASK)
            self.assertNotIn("items", manage(self.path))
        self.reply = lambda p: frame(p, minutes=1)
        await self.say(ASK)
        self.assertIn("items", manage(self.path))
        with room.transaction(self.path) as db:
            web_handoff.invalidate(db, "s", selected="alternate")
        self.assertNotIn("items", manage(self.path))
        with room.transaction(self.path) as db:
            web_handoff.invalidate(db, "s")
        self.assertFalse(manage(self.path)["enabled"])

    async def test_private_note_order_failure_and_cancellation(self):
        manage(self.path, "enable", 0)
        self.reply = lambda p: frame(p).replace('"gt_box":', '"gt_box":"forged","gt_box":')
        await self.say("你好")
        self.assertEqual(items(self.path), [])
        self.reply = lambda p: frame(p) + "\n" + fixture.frame(p, fixture.draft(), "x").split("\n", 1)[1]
        await self.say("纸船")
        self.assertEqual(len(items(self.path)), 1)
        self.assertEqual(len(room.web(self.path)["entries"]), 1)
        self.assertNotIn("gt-box", str(self.events))
        self.reply = lambda p: frame(p, **{**NEW, "reason":OTHER})
        self.block = asyncio.Event()
        _, _, task = await self.start()
        await asyncio.wait_for(self.block.wait(), 10)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(len(items(self.path)), 1)


class Codex(unittest.IsolatedAsyncioTestCase):
    setUp = fixture.NativeTests.setUp
    native_fixture = fixture.NativeTests.native_fixture
    start_web_chat = fixture.NativeTests.start_web_chat
    start_companion = fixture.NativeTests.start_companion

    async def test_disposable_native_single_turn_and_visibility(self):
        sid = "box-native"
        prompts = []
        def respond(request, n, reply):
            p = str(request["input"])
            prompts.append(p)
            reply["phase"] = "final_answer"
            reply["content"][0]["text"] = frame(p) if n == 1 else frame(p, minutes=3)
            return reply
        manage(self.relay, "enable", 0, sid, "codex")
        foundation, _, send = await self.start_companion(sid, respond)
        try:
            await send("还有那只船")
            self.assertEqual(len(items(self.relay, sid)), 1)
            await send(ASK)
            self.assertIn(WHY, prompts[-1])
            self.assertEqual(len(prompts), 2)
            self.assertEqual(manage(self.relay, sid=sid, provider="codex")["items"][0]["reason"], WHY)
            self.assertNotIn(WHY, str(self.runtime.progress.turns))
            with room.transaction(self.relay) as db:
                self.assertNotIn(WHY, str([r[0] for r in db.execute("SELECT text FROM messages")]))
        finally:
            await foundation.close()

