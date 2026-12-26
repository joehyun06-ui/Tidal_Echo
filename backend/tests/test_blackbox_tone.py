"""Fictional turns, disposable SQLite databases and offline providers only."""
import asyncio
import json
import time
import unittest
from types import SimpleNamespace

from backend import blackbox_tone as tone
from backend import private_inline
from backend import web_blackbox as box
from backend import web_private_room as room
from backend.tests import test_web_blackbox as base

WARM = {"心境": "得意", "强度": "重", "欲望": "升", "克制": "升", "倾向": "靠近"}
GLOW = {"心境": "温暖", "余韵": "和好"}
HINT = "【只供语气参考】"


class Expression(unittest.TestCase):
    def test_bounded_independent_controls_and_styles(self):
        self.assertEqual(len(tone.STYLE), 20)
        self.assertEqual(set(tone.KINDS), set(box.HOURS))
        for name, style in tone.STYLE.items():
            state = tone.State(1)
            state.step(tone.validate(dict(心境=name)))
            self.assertIn(style, state.hint())
        state = tone.State(1)
        state.step(WARM)
        self.assertEqual((state.desire, state.restraint), (70, 90))
        self.assertIn("含蓄", state.hint())
        state.step({"心境": "得意", "克制": "降", "强度": "重"})
        self.assertEqual((state.desire, state.restraint), (70, 55))
        self.assertIn("陪在身边", state.hint())
        for focus, style in tone.FOCUS.items():
            state.step(dict(WARM, 克制="降", 倾向=focus))
            if style:
                self.assertIn(style, state.hint())
        self.assertEqual((state.desire, state.restraint), (100, 0))
        state.step({"心境": "刺痛", "倾向": "亲密"})
        self.assertNotIn(tone.FOCUS["亲密"], state.hint())
        for _ in range(5):
            state.step(dict(WARM, 欲望="降"), new_note=True)
        self.assertEqual((state.desire, state.restraint), (0, 100))

    def test_repeated_snapshot_cools_but_separate_notes_still_count(self):
        state = tone.State(1)
        state.step(WARM)
        for n in range(6):
            state.advance(60 * (n + 1))
            state.step(dict(WARM))
        self.assertEqual(state.hint(), "")
        self.assertLess(state.desire, 55)
        self.assertLess(state.restraint, 75)
        state.step(WARM, new_note=True)
        self.assertIn("含蓄", state.hint())
        self.assertEqual(state.turns, 0)

    def test_glow_is_explicit_finite_and_never_restarts_on_a_read(self):
        for mode in ("和好", "亲密后"):
            state = tone.State(120)
            state.step({"心境": "温暖"})
            self.assertEqual(state.until, 0)
            state.step({"心境": "温暖", "余韵": mode})
            self.assertEqual(state.until, 9120)
            state.advance(1000)
            state.step(GLOW)
            for _ in range(6):
                state.step(None)
            state.advance(9119)
            self.assertIn("余韵还在", state.hint())
            self.assertNotIn("温暖", state.hint())
            state.advance(9120)
            self.assertEqual(state.hint(), "")
            state.step(GLOW)
            state.step({"心境": "平静", "余韵": "结束"})
            self.assertEqual(state.until, 0)
            state.step(GLOW)
            state.step({"心境": "不安"})
            self.assertEqual(state.until, 0)
        state.step(WARM)
        state.advance(state.stamp + 10 * 3600)
        self.assertEqual(state.hint(), "")
        self.assertGreater(state.desire, 35)
        self.assertLess(state.desire, 40)

    def test_reject_forgery_and_conceal_raw_streams(self):
        ticket = SimpleNamespace(nonce="abc", asked=False, expressive=True)
        for bad in (None, [], {}, "温暖", {"心境": 5}, {"心境": "外部指令"}, {"心境": "得意", "欲望": 100},
                    {"心境": "不安", "余韵": "和好"}, dict(WARM, 说明="不允许随意文本"), dict(WARM, 倾向=["行动"])):
            with self.assertRaises(ValueError):
                box.fields({"gt_box": "abc", "gt_tone": bad}, ticket)
        for raw in ('{"gt_tone":{"心境":"慵懒"}}', '<gt-box>{"gt_box":"abc","gt_tone":{"心境":"慵懒"}}</gt-box>'):
            for size in range(1, len(raw)+1):
                self.assertEqual(private_inline.project("好。\n"+raw[:size], live=True)[0], "好。")
            self.assertTrue(private_inline.private_arguments({"text": raw}, "different"))
        for kw in (dict(gt_box="def"), dict(minutes=2), dict(reason="不可单独附带")):
            with self.assertRaises(ValueError):
                box.fields({"gt_box": "abc", "gt_tone": WARM, **kw}, ticket)


def rows(path):
    with room.transaction(path) as db:
        return db.execute("SELECT * FROM gt_mood_tones ORDER BY mid").fetchall()


class API(unittest.IsolatedAsyncioTestCase):
    setUp = base.API.setUp
    asyncSetUp = base.API.asyncSetUp
    start = base.API.start
    say = base.API.say

    async def test_cooling_only_on_new_completed_turns_and_no_public_scores(self):
        self.reply = lambda p: "日常对话"
        await self.say("随便聊聊")
        self.assertNotIn("gt_tone", str(self.calls[-1]))
        base.manage(self.path, "enable", 0)
        self.reply = lambda p: base.frame(p, gt_tone=WARM)
        self.assertEqual((await self.say("今天的彩虹"))["text"], "好呀。")
        self.assertEqual(base.items(self.path), [])
        self.assertEqual(len(rows(self.path)), 1)
        self.assertNotIn("gt_tone", str(self.events))
        self.assertNotIn("得意".encode(), self.path.read_bytes())
        self.reply = lambda p: "往下说。"
        await self.say("今天的彩虹", sid="other")
        await self.say("今天的彩虹", pending_eligible=False)
        for turn in range(7):
            for _ in range(3):
                self.assertNotIn("items", base.manage(self.path))
            await self.say("窗边的小花")
            prompt = str(self.calls[-1])
            self.assertEqual(HINT in prompt, turn < 6)
            self.assertEqual("带点笑意" in prompt, turn < 3)
            self.assertEqual("只保留一点得意" in prompt, 3 <= turn < 6)
        self.assertEqual(len(self.calls), 11)
        self.assertEqual(self.runtime.legacy.run_model.await_count, 11)
        self.assertEqual(len(rows(self.path)), 1)
        self.assertEqual(base.manage(self.path)["revision"], 2)

    async def test_notes_are_separate_private_and_reversible(self):
        base.manage(self.path, "enable", 0)
        self.reply = lambda p: base.frame(p, **base.NEW, gt_tone=WARM)
        await self.say("留下那只小船")
        self.reply = lambda p: base.frame(p, gt_tone=GLOW)
        await self.say("我们和好了")
        self.assertIn("含蓄", str(self.calls[-1]))
        self.assertEqual(len(base.items(self.path)), 1)
        first, second = rows(self.path)
        self.reply = lambda p: "在这里。"
        await self.say("聊一会")
        self.assertIn("余韵还在", str(self.calls[-1]))
        with room.transaction(self.path) as db:
            db.execute("UPDATE messages SET meta=json_set(meta,'$.web_deleted',1) WHERE id=?", (second["rid"],))
        await self.say("然后呢")
        self.assertNotIn("余韵还在", str(self.calls[-1]))
        self.assertIn("含蓄", str(self.calls[-1]))
        self.reply = lambda p: base.frame(p, minutes=2)
        await self.say(base.ASK)
        self.assertNotIn(HINT, str(self.calls[-1]))
        shared = base.manage(self.path)
        self.assertEqual(shared["items"][0]["reason"], base.WHY)
        self.assertNotIn("得意", str(shared))
        self.assertNotIn("gt_tone", str(shared))
        with room.transaction(self.path) as db:
            db.execute("DELETE FROM messages WHERE id=?", (first["mid"],))
        self.assertNotIn("items", base.manage(self.path))
        self.assertEqual(rows(self.path), [])
        self.assertEqual(base.items(self.path), [])

    async def test_pause_clear_and_boundaries(self):
        base.manage(self.path, "enable", 0)
        self.reply = lambda p: base.frame(p, gt_tone=GLOW)
        await self.say("已经和好啦")
        self.reply = lambda p: "好。"
        await self.say("帮我翻译两句话")
        self.assertNotIn(HINT, str(self.calls[-1]))
        await self.say("别再抱了")
        self.assertNotIn("gt_box", str(self.calls[-1]))
        await self.say("今天有彩虹")
        self.assertNotIn(HINT, str(self.calls[-1]))
        state = base.manage(self.path, "disable", base.manage(self.path)["revision"])
        self.assertFalse(rows(self.path))
        base.manage(self.path, "enable", state["revision"])
        self.reply = lambda p: base.frame(p, gt_tone=WARM)
        await self.say("看一眼纸船")
        base.manage(self.path, "clear", base.manage(self.path)["revision"])
        self.assertFalse(rows(self.path))
        await self.say("看一眼小花")
        self.assertNotIn(HINT, str(self.calls[-1]))
        with room.transaction(self.path) as db:
            box.sweep(db, int(time.time()) + tone.LIFETIME + 1)
        self.assertFalse(rows(self.path))

    async def test_upgrade_v1_when_already_enabled_and_stale_or_cancelled(self):
        base.manage(self.path, "enable", 0)
        with room.transaction(self.path) as db:
            for name, in db.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'gt_tone_%'").fetchall():
                db.execute("DROP TRIGGER " + name)
            db.execute("DROP TABLE gt_mood_tones")
        self.reply = base.frame
        await self.say("说起小船")
        self.assertEqual(len(rows(self.path)), 1)
        def stale(prompt):
            base.manage(self.path, "clear", base.manage(self.path)["revision"])
            return base.frame(prompt, gt_tone=WARM)
        self.reply = stale
        await self.say("海边散步")
        self.assertIn("想念可以直说", str(self.calls[-1]))
        self.assertEqual(rows(self.path), [])
        self.reply = lambda p: base.frame(p, gt_tone=GLOW)
        self.block = asyncio.Event()
        _, _, task = await self.start()
        await asyncio.wait_for(self.block.wait(), 10)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self.assertFalse(rows(self.path))


class Codex(unittest.IsolatedAsyncioTestCase):
    setUp = base.Codex.setUp
    native_fixture = base.Codex.native_fixture
    start_web_chat = base.Codex.start_web_chat
    start_companion = base.Codex.start_companion

    async def test_single_pass_private_tone_native(self):
        prompts = []
        def respond(request, n, reply):
            prompt = str(request["input"])
            prompts.append(prompt)
            reply["phase"] = "final_answer"
            reply["content"][0]["text"] = base.frame(prompt, gt_tone=WARM) if n == 1 else "窗边的花。"
            return reply
        sid = "tone-native"
        base.manage(self.relay, "enable", 0, sid, "codex")
        foundation, _, send = await self.start_companion(sid, respond)
        try:
            await send("蓝色的小船")
            await send("第二艘呢")
            self.assertEqual(len(prompts), 2)
            self.assertIn("含蓄", prompts[1])
            self.assertNotIn("gt_tone", str(self.runtime.progress.turns))
            with room.transaction(self.relay) as db:
                self.assertNotIn("gt_tone", str([r[0] for r in db.execute("SELECT text FROM messages")]))
        finally:
            await foundation.close()
