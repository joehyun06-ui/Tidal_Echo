"""Synthetic worlds, no provider traffic."""
import asyncio
import re
from threading import Lock
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import unittest

from backend import web_worlds as w, web_session_context as ctx, web_elsewhere as story
from backend import private_inline, web_au_draft, api_web_generation
from backend.tests.test_web_worlds import A, B, sample
from backend.tests import test_web_session_context as fixture, test_trace_inline_native as native


def world(key=A, mode="none", rev=0):
    return {**sample(key), "rev": rev, "profile": {**story.EMPTY, "mode": mode,
        "opening": "船铃响了。", "meeting": "初遇在渡口", "recall": "现实代号",
        "lore": "铃声、铜铃｜三声换班\n甲板|船帆是白色"}}


class Elsewhere(unittest.TestCase):
    setUp = fixture.SessionContextTests.setUp
    message = fixture.SessionContextTests.message

    def room(self, key=A, provider="api", mode="none"):
        w.save(self.db, world(key, mode))
        return w.reserve(self.db, key, provider, 1)[0]

    def deliver(self, sid, q="铜铃", answer="我敲了一下。", event="轮班", provider="api", **extra):
        snap = ctx.snapshot(self.db, sid, text=q)
        mid = self.message(sid=sid, snapshot=snap, text=q)
        joint = asyncio.run(private_inline.prepare(self.db, sid, mid, provider, "现实底稿", None, None))
        self.assertIn("gt-au", joint.instruction)
        board = {**dict.fromkeys(story.BOARD, ""), "place": "海岸", "event": event, "gt_au": joint.guard[0]}
        raw = answer + "\n<gt-au>" + w.dump(board) + "</gt-au>"
        for n in range(len(raw)+1):
            self.assertTrue(answer.startswith(private_inline.project(raw[:n], live=True)[0]))
        self.assertEqual(joint.finish(raw), answer)
        meta = dict(channel="web", api_session=sid, reply_to=str(mid), provider=provider,
                    source=provider+"_generation", finish_reason="completed")
        with sqlite3.connect(self.db) as db:
            rid = db.execute("INSERT INTO messages(ts,direction,kind,text,meta) VALUES(?,'out','reply',?,?)",
                             ("2030-01-01", answer, w.dump({**meta, **extra}))).lastrowid
        joint.commit(rid)
        return rid

    def test_legacy_saves_preserve_profile_and_bad_fields_fail_closed(self):
        sid = self.room()
        saved = w.save(self.db, {**sample(), "rev": 1, "title": "改名"})
        self.assertEqual(saved["profile"], world()["profile"])
        self.assertEqual(w.shelf(self.db, sid)["active"], A)
        self.assertNotIn("现实代号", w.dump(w.shelf(self.db, sid)))
        for change in (dict(mode="all"), dict(opening="字"*1201), dict(lore="没有分隔"), dict(other=1)):
            with self.assertRaises(w.Error):
                w.save(self.db, {**world(B), "profile": {**story.EMPTY, **change}})
        with self.assertRaisesRegex(w.Error, "changed"):
            w.save(self.db, world(mode="ai", rev=1))

    def test_modes_and_keyword_boundaries(self):
        sid = self.room()
        ctx.save(self.db, sid, {"revision": 0, "config": {**self.config, "relationship_enabled": True}})
        for rev, mode in enumerate(("ai", "user", "both", "none"), 1):
            w.save(self.db, world(mode=mode, rev=rev))
            snap = ctx.snapshot(self.db, sid, text="铜铃响起", defer_documents=True)
            self.assertEqual(set(snap), {"version","revision","world","state","relationship","time"})
            self.assertIsNone(snap["relationship"])
            self.assertNotIn("船帆是白色", w.dump(snap))
            body = ctx.prompt({ctx.META_KEY: snap})
            self.assertIn("三声换班", body)
            self.assertIn(story.MODES[mode], body)
            self.assertEqual("现实代号" in w.dump(snap), mode in ("ai", "both"))
            self.assertNotIn("测试称呼", body)
            self.assertNotIn("代号", w.dump(ctx.snapshot(self.db, "main")))
            mid = self.message(sid=sid, snapshot=snap)
            legacy = SimpleNamespace(RELAY_DB=self.db, build_messages=lambda text, **kw:[
                {"role":"system","content":"现实底稿"},{"role":"user","content":text}])
            items = api_web_generation.input_messages(legacy, sid, mid, "合成问题")
            self.assertEqual(items[0]["content"], story.PERSONA)
            self.assertNotIn("现实底稿", w.dump(items))
            self.assertIn("三声换班", items[-2]["content"])

    def test_delivered_only_no_crossing_or_future_in_branch(self):
        sid = self.room()
        other = self.room(B)
        native = self.room(A, "codex")
        first = self.deliver(sid)
        self.deliver(sid, q="后来", answer="海浪很大", event="起风了")
        self.deliver(sid, event="中断", finish_reason="interrupted")
        self.deliver(sid, event="不可见", private=True)
        self.deliver(native, provider="codex", event="另一个夏天")
        self.deliver(other, event="异世界")
        points = story.timeline(self.db, A, "api")
        self.assertEqual([r["summary"] for r in points["points"]], ["起风了","轮班"])
        self.assertEqual(points["state"]["place"], "海岸")
        with self.assertRaises(w.Error):
            story.timeline(self.db, A, "api", sid=native)
        earlier = story.timeline(self.db, A, "api", before=points["points"][0]["id"])
        self.assertEqual(len(earlier["points"]), 1)
        now = w.dump(ctx.snapshot(self.db, sid))
        self.assertIn("起风了", now)
        for omitted in ("另一个夏天", "异世界", "中断", "不可见", "船铃响了"):
            self.assertNotIn(omitted, now)
        self.assertEqual(story.timeline(self.db, A, "codex")["state"]["event"], "另一个夏天")
        with self.assertRaises(w.Error):
            story.branch(self.db, B, {"sid": sid, "point": first})
        branch = story.branch(self.db, A, {"sid": sid, "point": first})
        self.assertNotIn("起风了", w.dump(branch))
        self.assertIn("轮班", branch["fields"]["events"])
        self.assertEqual(len(w.shelf(self.db,sid)["books"]), 2)
        with sqlite3.connect(self.db) as db:
            db.execute("UPDATE messages SET meta=json_set(meta,'$.web_deleted',1) WHERE id=?", (first,))
        self.assertNotIn("轮班", w.dump(story.timeline(self.db, A, "api")))
        self.assertNotIn("轮班", w.dump(ctx.snapshot(self.db,sid)))
        with self.assertRaises(w.Error):
            story.branch(self.db, A, {"sid":sid, "point":first})

    def test_no_forged_frames_or_stale_summaries(self):
        sid = self.room()
        turn = story.turn(self.db, sid, 1)
        joint = private_inline.Joint(turn, "", story=turn)
        for frame in ("no", "{}", '{"gt_au":"other"}', '{"gt_au":"'+turn.nonce+'"}'):
            self.assertEqual(joint.finish("一\n<gt-au>"+frame+"</gt-au>"), "一")
            self.assertIsNone(turn.change)
        rid = self.deliver(sid)
        with sqlite3.connect(self.db) as db:
            db.execute("UPDATE messages SET text='新回答' WHERE id=?", (rid,))
        point = story.timeline(self.db, A, "api")["points"][0]
        self.assertFalse(point["derived"])
        self.assertIn("新回答", point["summary"])

    def test_one_shot_drafts_on_both_providers(self):
        obj = dict(title="新港", setting="海面", first="旅人", second="守灯人", meeting="同行", opening="我来了")
        data = {"outcome": "success", "text": "```json\n"+w.dump(obj)+"\n```"}
        for provider, request in (("api", A), ("codex", B)):
            b = web_au_draft.validate(dict(idea="港口", provider=provider, sid="main", request=request))
            authority = SimpleNamespace(row_for_session=lambda sid: {"provider":provider})
            loop = SimpleNamespace(_session_lock=Lock(), session_authority=authority)
            legacy = SimpleNamespace(RELAY_DB=self.db, run_model=AsyncMock(return_value=data))
            with patch("backend.web_codex_rewrite.generate", new=AsyncMock(return_value=data)) as native:
                result = asyncio.run(web_au_draft.generate(b, legacy, loop, object(), None))
                self.assertEqual(result["draft"]["profile"]["mode"], "none")
                self.assertEqual(legacy.run_model.await_count, int(provider=="api"))
                self.assertEqual(native.await_count, int(provider=="codex"))
                with self.assertRaises(w.Error):
                    asyncio.run(web_au_draft.generate(b, legacy, loop, object(), None))
        self.assertEqual(w.shelf(self.db, "main")["books"], [])
        with sqlite3.connect(self.db) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM messages").fetchone()[0], 0)




class NativeStory(unittest.IsolatedAsyncioTestCase):
    setUp = native.NativeCompanionTests.setUp
    native_fixture = native.NativeCompanionTests.native_fixture
    start_web_chat = native.NativeCompanionTests.start_web_chat
    start_companion = native.NativeCompanionTests.start_companion

    async def test_native_au_dispatch_and_resume(self):
        prompts = []

        def respond(req, n, reply):
            prompts.append(req)
            text = str(req["input"])
            ticket = re.search(r'"gt_au":"([a-f0-9]+)"', text)
            line = "我把灯点亮。" + str(n)
            if "灯船草稿" in text:
                line = w.dump(dict(title="出海", setting="冬天", first="船长", second="报务员",
                                   meeting="第一次出航", opening="我扶稳电台。"))
            if ticket:
                line += "\n<gt-au>" + w.dump({**dict.fromkeys(story.BOARD, ""),
                    "gt_au":ticket[1], "event":"灯塔亮了"+str(n)}) + "</gt-au>"
            reply["phase"] = "final_answer"
            reply["content"][0]["text"] = line
            return reply

        w.save(self.relay, world())
        sid = w.reserve(self.relay, A, "codex", 1)[0]
        foundation, _, send = await self.start_companion(sid, respond)
        try:
            await send("铜铃响起")
            await send("后来呢")
            self.assertEqual(len(prompts), 2)
            self.assertIn(story.PERSONA, str(prompts[0]))
            self.assertNotIn("persona", str(prompts[0]))
            self.assertIn("三声换班", str(prompts[0]["input"]))
            self.assertIn("我把灯点亮。1", str(prompts[1]["input"]))
            self.assertNotIn("现实代号", str(prompts))
            self.assertNotIn("<gt-private>", str(prompts))
            self.assertIn("灯塔亮了1", str(prompts[1]["input"]))
            points = story.timeline(self.relay, A, "codex")["points"]
            self.assertEqual([p["summary"] for p in points], ["灯塔亮了2", "灯塔亮了1"])
            self.assertNotIn("gt_au", str(points))
            authority = SimpleNamespace(row_for_session=lambda sid: {"provider":"codex"})
            loop = SimpleNamespace(_session_lock=Lock(), session_authority=authority)
            data = dict(idea="灯船草稿", provider="codex", request=B, sid=sid)
            draft = await web_au_draft.generate(data, SimpleNamespace(RELAY_DB=self.relay), loop, self.runtime, None)
            self.assertEqual(draft["draft"]["title"], "出海")
            self.assertEqual(len(prompts), 3)
            self.assertNotIn("灯塔亮了", str(prompts[-1]))
            self.assertNotIn("铜铃", str(prompts[-1]))
            self.assertEqual(story.timeline(self.relay, A, "codex")["points"], points)
        finally:
            await foundation.close()
