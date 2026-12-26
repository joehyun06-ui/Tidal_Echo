"""Local providers only. Exercise the actual generation, stream and receipt boundaries."""
import json
import re
import sqlite3
import time
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from backend import chat_choices, private_inline, web_life_time as clock, web_private_room as room
from backend.tests import test_pending_thoughts as api, test_trace_inline_native as native
from backend.tests.test_autonomous_wake_canonical_relay import compat
from backend.web_worlds import Error

EDIT = dict(parts=1, draft_wall_ms=244000, active_typing_ms=97000)
TEA = dict(what="泡茶", minutes=5)


def settings(path, op="get", value=True, sid="s"):
    body = dict(op=op, sid=sid)
    if op != "get":
        body.update(value=value, rev=settings(path, sid=sid)["rev"])
    return chat_choices.settings(path, body)["time_sense"]


def answer(prompt, starts=(), done=()):
    ticket = re.search(r'"gt_life":"([a-f0-9]+)"', prompt)
    if not ticket:
        return "收到。"
    frame = dict(gt_life=ticket[1], start=list(starts), done=list(done))
    return "收到。\n<gt-life>" + json.dumps(frame, ensure_ascii=False) + "</gt-life>"


class API(unittest.IsolatedAsyncioTestCase):
    setUp = api.API.setUp
    asyncSetUp = api.API.asyncSetUp
    say = api.API.say

    async def post(self, text, sid="s", value=None, **extra):
        timing = value or dict(rev=settings(self.path, sid=sid)["rev"], **EDIT)
        return await self.say(text, sid, client_request_id=str(uuid.uuid4()), _time_request=timing, **extra)

    def test_numeric_boundary_and_projection(self):
        good = dict(rev=1, **EDIT)
        self.assertEqual(clock.receipt(good, 1), good)
        for bad in [dict(parts=True), dict(draft_wall_ms=86400001), dict(draft_wall_ms=4),
                    dict(active_typing_ms=-10), dict(parts=2), dict(text="extra"), dict(rev=1.5)]:
            self.assertIsNone(clock.receipt({**good, **bad}, 1))
        raw = answer('{"gt_life":"abcdef0123456789"}', [TEA])
        for i in range(3, len(raw)+1):
            self.assertEqual(private_inline.project(raw[:i], live=True)[0], "收到。")
        for broken in (raw[:-2], raw+raw, raw+"after", raw.replace("<gt-life>", ""),
                       raw.replace("gt-life", "gt_life"), raw.replace("<", "&lt;")):
            lives = []
            self.assertEqual(private_inline.project(broken, lives=lives)[0], "收到。")
            self.assertFalse(lives)
        self.assertTrue(private_inline.private_arguments({"query": raw}, "other"))

    async def test_defaults_revocation_and_aggregate_only(self):
        self.reply = lambda p: answer(p, [TEA])
        self.assertEqual(settings(self.path), dict(life=False, editing=False, rev=0))
        await self.post("泡茶", value=dict(rev=1, **EDIT))
        self.assertNotIn("活跃编辑", str(self.calls[-1]))
        self.assertNotIn("gt_life", str(self.calls[-1]))
        settings(self.path, "editing")
        with self.assertRaises(Error):
            chat_choices.settings(self.path, dict(op="life", sid="s", value=True, rev=0))
        await self.post("新消息")
        self.assertIn("4分4秒", str(self.calls[-1]))
        self.assertIn("1分37秒", str(self.calls[-1]))
        self.assertNotIn("gt_life", str(self.calls[-1]))
        settings(self.path, "editing", False)
        settings(self.path, "life")
        await self.post("旧设备", value=dict(rev=1, **EDIT))
        self.assertNotIn("gt_life", str(self.calls[-1]))
        await self.post("泡茶", pending_eligible=False)
        self.assertNotIn("gt_life", str(self.calls[-1]))
        await self.post("泡茶")
        self.assertNotIn("活跃编辑", str(self.calls[-1]))
        with room.transaction(self.path) as db:
            meta = [json.loads(r[0]) for r in db.execute("SELECT meta FROM messages WHERE direction='in'")]
            self.assertEqual([m["time_sense"] for m in meta if "time_sense" in m],
                [dict(provider="api", rev=1, **EDIT), dict(provider="api", rev=3)])
            self.assertNotIn("_time_request", str(meta))
            self.assertNotIn("activities", str(chat_choices.history_status(db, "s")))

    async def test_parallel_progress_confirm_clear_and_expiry(self):
        settings(self.path, "life")
        self.reply = lambda p: answer(p, [TEA, dict(what="煮饭", minutes=30)])
        await self.post("我在泡茶，顺便煮饭")
        self.assertEqual([i["what"] for i in settings(self.path)["activities"]], ["泡茶","煮饭"])
        self.assertEqual(clock.wake(self.path, "other", "api", "wrong"), "")
        self.assertEqual(clock.wake(self.path, "s", "codex", "wrong"), "")
        with room.transaction(self.path) as db:
            # Age only the inbound row. Delayed generation must not reset a clock.
            db.execute("UPDATE messages SET ts=datetime(ts,'-6 minutes') || '+00:00' WHERE direction='in'")
        hint = clock.wake(self.path, "s", "api", "ok")
        self.assertIn("已到估时", hint)
        self.assertIn("未到估时", hint)
        with room.transaction(self.path) as db:
            self.assertTrue(chat_choices.valid(db, "s", "ok"))
        self.reply = lambda p: "收到。"
        await self.post("今天好晴朗")
        self.assertIn("距发言", str(self.calls[-1]))
        self.assertEqual(len(settings(self.path)["activities"]), 2)
        self.reply = lambda p: answer(p, done=[1])
        await self.post("茶泡好了")
        self.assertEqual([i["what"] for i in settings(self.path)["activities"]], ["煮饭"])
        with room.transaction(self.path) as db:
            self.assertFalse(chat_choices.valid(db, "s", "ok"))
        self.assertNotIn("gt_life", str(self.events))
        self.assertNotIn("gt-life", str(self.events))
        with patch.object(clock.time, "time", return_value=time.time()+3601):
            self.assertEqual(clock.wake(self.path, "s", "api", "expired"), "")
        self.assertEqual(settings(self.path)["activities"], [])
        with room.transaction(self.path) as db:
            self.assertFalse(db.execute("SELECT * FROM gt_life_spans").fetchall())

    async def test_cap_duplicate_no_reset_and_persistent_window_isolation(self):
        settings(self.path, "life")
        settings(self.path, "life", sid="second")
        self.reply = lambda p: answer(p, [TEA, dict(what="备菜", minutes=6), dict(what="煮汤", minutes=15)])
        await self.post("泡茶、备菜、煮汤")
        self.reply = lambda p: answer(p, [dict(TEA, minutes=25), dict(what="做面", minutes=20)])
        await self.post("泡茶，还在做面")
        now = settings(self.path)["activities"]
        self.assertEqual([(i["what"],i["minutes"]) for i in now], [("泡茶",5), ("备菜",6), ("煮汤",15)])
        self.assertEqual(settings(self.path, sid="second")["activities"], [])
        self.assertEqual(clock.wake(self.path, "second", "api", "second-run"), "")
        self.reply = lambda p: "收到。"
        await self.post("现在呢", sid="second")
        self.assertNotIn("距发言", str(self.calls[-1]))
        with room.transaction(self.path) as db:
            clock.delete(db, "s")
            self.assertFalse(clock.state(db, "s")["life"])
            self.assertFalse(db.execute("SELECT * FROM gt_life_spans").fetchall())
            self.assertTrue(clock.state(db, "second")["life"])

    async def test_api_wake_sends_only_current_hint_and_rechecks_revocation(self):
        settings(self.path, "life")
        settings(self.path, "editing")
        self.reply = lambda p: answer(p, [TEA])
        await self.post("我去泡茶")
        with patch.object(compat, "_relay_database_path", return_value=self.path), patch.object(
                compat, "_active_api_session", return_value="s"), patch.object(
                compat, "_original_bridge", new=AsyncMock(return_value={"status":"ready", "_life_hint":"spoof"})), patch.object(
                compat, "_original_delivery_bridge", new_callable=AsyncMock) as send:
            body = {"op":"prepare", "run_id":"synthetic-run"}
            prepared = await compat._canonical_delivery_bridge(None, None, body)
            worker = compat.worker
            prompts = worker._build_model_messages(prepared, SimpleNamespace(timezone="UTC", min_minutes=10, max_minutes=180),
                                                   worker.sinus_wake.WakeState(), persona="fixture")
            self.assertIn("未到估时", str(prompts))
            self.assertNotIn("spoof", str(prompts))
            self.assertNotIn("活跃编辑", str(prompts))
            self.assertTrue(chat_choices.ready(self.path, "s", body["run_id"]))
            settings(self.path, "clear_life", False)
            with self.assertRaises(RuntimeError):
                await compat._canonical_delivery_bridge(None, None, dict(body, op="deliver", message="later", model="local"))
            send.assert_not_awaited()

    async def test_bad_label_boundaries_and_withdrawals(self):
        settings(self.path, "life")
        self.reply = lambda p: answer(p, [TEA])
        await self.post("没有这个词")
        self.assertFalse(settings(self.path)["activities"])
        for invalid in [dict(TEA, minutes=True), dict(TEA, minutes=0), dict(TEA, minutes=721),
                        dict(TEA, extra="bad")]:
            self.reply = lambda p: answer(p, [invalid])
            await self.post("泡茶")
        self.assertFalse(settings(self.path)["activities"])
        def revoke(prompt):
            settings(self.path, "clear_life", False)
            return answer(prompt, [TEA])
        self.reply = revoke
        await self.post("我去泡茶")
        self.assertFalse(settings(self.path)["activities"])
        self.reply = lambda p: answer(p, [TEA])
        await self.post("我去泡茶")
        self.assertIn("泡茶", clock.wake(self.path, "s", "api", "deleted"))
        with room.transaction(self.path) as db:
            db.execute("UPDATE messages SET meta=json_set(meta,'$.web_deleted',1) WHERE id IN (SELECT mid FROM gt_life_spans)")
            self.assertFalse(clock.valid(db, "s", "deleted"))
        self.assertFalse(settings(self.path)["activities"])
        await self.post("我去泡茶")
        self.assertIn("泡茶", clock.wake(self.path, "s", "api", "off"))
        settings(self.path, "life", False)
        with room.transaction(self.path) as db:
            self.assertFalse(chat_choices.valid(db, "s", "off"))
            self.assertFalse(db.execute("SELECT * FROM gt_life_spans").fetchall())
        self.assertFalse(settings(self.path, "life")["activities"])


class NativeTime(unittest.IsolatedAsyncioTestCase):
    setUp = native.NativeCompanionTests.setUp
    native_fixture = native.NativeCompanionTests.native_fixture
    start_web_chat = native.NativeCompanionTests.start_web_chat
    start_companion = native.NativeCompanionTests.start_companion

    async def test_native_clock_single_pass_resumption_and_isolation(self):
        prompts = []

        def respond(req, n, reply):
            prompt = str(req["input"])
            prompts.append(prompt)
            reply["phase"] = "final_answer"
            reply["content"][0]["text"] = answer(prompt, [TEA] if len(prompts)==1 else [])
            return reply

        foundation, _, send = await self.start_companion("s", respond)
        try:
            settings(self.relay, "life")
            settings(self.relay, "editing")
            await send("现在去泡茶", time_sense=dict(rev=2, **EDIT))
            self.assertIn("活跃编辑约1分37秒", prompts[-1])
            self.assertIn("泡茶", clock.wake(self.relay, "s", "codex", "codex-1"))
            self.assertFalse(clock.wake(self.relay, "s", "api", "api-1"))
            await send("我还在", time_sense=dict(rev=2))
            self.assertIn("距发言", prompts[-1])
            self.assertNotIn("活跃编辑", prompts[-1])
            settings(self.relay, "life", False)
            await send("早上好")
            self.assertNotIn("gt_life", prompts[-1])
            self.assertNotIn("距发言", prompts[-1])
            self.assertEqual(len(prompts), 3)
            with sqlite3.connect(self.relay) as db:
                self.assertNotIn("gt-life", str(db.execute("SELECT text,meta FROM messages").fetchall()))
        finally:
            await foundation.close()
