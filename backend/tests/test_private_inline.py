"""One-pass privacy checks with scripted replies, local SQLite and loopback Codex."""
import asyncio
from contextlib import closing
import json
import os
import re
from fastapi import HTTPException
from backend import web_message_quote as quotes
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from backend import api_mcp_model, api_web_generation, private_inline, trace_preferences
from backend import web_private_room as room, web_session_context as context
from backend.codex_generation_progress import ReplyProgress
from backend.tests import test_trace_inline_native as native
from backend.tests.test_web_private_room import draft, enable, frame

HEART = '<gt-heart>{"voice":"我把那一刻的光收进掌心。","summary":"温暖的午后"}</gt-heart>\n'
SECRET = "ONLY-ALPHA"


def with_quote(prompt, slot=1):
    nonce, = re.findall(r'"gt_quote":"([0-9a-f]{16})"', prompt)
    return '正文\n<gt-quote>' + json.dumps(dict(gt_quote=nonce, slot=slot)) + '</gt-quote>'


class Projection(unittest.TestCase):
    def test_native_every_delta_and_bad_frames(self):
        progress = ReplyProgress()
        progress.private_threads.add("child")
        job = dict(thread_id="child", turn_id="turn", thread_attempt_id="joint:parent",
                   api_session="session", generation_id="gen", canonical_message_id=1, created_at="now")
        base = dict(threadId="child", turnId="turn")
        candidate = json.dumps(draft())
        for suffix in ('<gt-quote>{"gt_quote":"abc","slot":1}</gt-quote>',
                       '<gt-quote>{"gt_quote":"abc","slot":', "<gt-private>"+candidate+"</gt-private>", "<gt-private>"+candidate,
                       "<GT-PRIVATE >"+candidate, "</gt-private>"+candidate,
                       "&lt;gt-private&gt;"+candidate, candidate, '{"paragraphs":["ONLY-ALPHA"]}'):
            raw = HEART + "正文\n" + suffix
            progress.turns.clear()
            progress.receive("item/started", dict(**base, item=dict(
                id="msg", type="agentMessage", phase="final_answer", text="")))
            for c in raw:
                progress.receive("item/agentMessage/delta", dict(**base, itemId="msg", delta=c))
                public = progress.snapshot(job)
                if public:
                    self.assertIn(public["text"], ("正", "正文"))
            self.assertEqual(progress.snapshot(job)["text"], "正文")
            self.assertEqual(private_inline.project(raw)[0], HEART + "正文")

    def test_no_recovery_after_boundary_or_duplicates(self):
        tagged = '<gt-private>{"write":{"paragraphs":["ONLY-ALPHA"]}}</gt-private>'
        for tail in (tagged+tagged, tagged+"extra", tagged[:-1], tagged+"ONLY-ALPHA",
                     "<gt-private>"+tagged, "<gt-private>"+("x"*12001)+"</gt-private>"):
            self.assertEqual(private_inline.project("OK\n"+tail), ("OK", None))
        self.assertIsNone(private_inline.project(tagged)[1])
        for text in ("5 < 10", "原样\n  第二行", '{"language":"zh"}'):
            self.assertEqual(private_inline.project(text), (text, None))


class ApiTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, GUITING_TRACE_ENGINE="full", GUITING_TRACE_SCORER="1",
                                     GUITING_INNER_TRACE="1"))
        self.enterContext(patch.object(api_mcp_model, "prepare", return_value=None))
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "relay.db"
        with room.transaction(self.path) as db:
            db.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY,ts,direction,kind,text,meta)")
        enable(self.path)
        self.calls, self.events, self.confirmations = [], [], []
        self.reply = lambda prompt: frame(prompt, draft())

    async def asyncSetUp(self):
        async def model(messages, **kw):
            if messages[0].get("content") == room.RECEIPT_INSTRUCTION:
                self.confirmations.append((messages, kw))
                if hasattr(self, "ack"):
                    return await self.ack()
                token = "UNSAVED" if "未保存" in messages[-1]["content"] else "SAVED"
                return dict(text=token, outcome="success")
            self.calls.append(messages)
            kw["on_route"](dict(model="offline"))
            raw = self.reply(str(messages))
            for c in raw:
                await kw["progress_sink"](c)
            if hasattr(self, "block"):
                self.block.set()
                await asyncio.Event().wait()
            return dict(text=raw, outcome="success", model="offline", usage={"output_tokens":100})

        async def relay(event):
            self.events.append(event)

        self.runtime = api_web_generation.ApiWebRuntime(SimpleNamespace(
            RELAY_DB=self.path, PERSONA="fixture", run_model=AsyncMock(side_effect=model),
            relay_out=relay, build_ingest_messages=lambda text, **kwargs: [dict(role="user",content=text)]))
        self.runtime.start()
        self.addAsyncCleanup(self.runtime.close)

    async def start(self, sid="s"):
        snap = context.snapshot(self.path, sid, "Asia/Singapore")
        msg = self.runtime.store.accept(sid, "有点想你", dict(api_session=sid,channel="web",
                                  source="relay",web_context_v1=snap, **getattr(self, "quote_meta", {})))
        ack = await self.runtime.ingest(dict(id=msg["id"], session_id=sid, text=msg["text"]))
        return msg["id"], ack["generation_id"], self.runtime.tasks[msg["id"]]

    async def send(self, sid="s"):
        mid, _, work = await self.start(sid)
        await work
        self.assertEqual(self.runtime.store.get(sid, mid)["status"], "completed")
        return self.runtime.store.notification(sid, mid)["message"]

    def assert_clean(self):
        with closing(sqlite3.connect(self.path)) as db:
            dump = "\n".join(db.iterdump())
        for forbidden in (SECRET, "GIVEN-BETA", "gt-private", "gt_private"):
            self.assertNotIn(forbidden, str(self.events) + dump)
        self.assertNotIn(SECRET, str(self.calls) + str(self.confirmations))
        for marker in ("SAVED", "私室写入回执"):
            self.assertNotIn(marker, str(self.events) + dump)

    async def test_bidirectional_quotes_and_private_receipt(self):
        self.reply = lambda _: "给你的一朵花"
        first = await self.send()
        self.quote_meta = dict(web_quote_enabled=True, _quote_id=first["id"])
        self.reply = lambda p: frame(p, draft(), with_quote(p))
        second = await self.send()
        self.assertIn("【用户引用的消息】", str(self.calls[-1]))
        self.assertIn("给你的一朵花", str(self.calls[-1]))
        self.assertEqual(second["text"], "正文")
        with closing(sqlite3.connect(self.path)) as db:
            rows = [(i, json.loads(m)) for i,m in db.execute("SELECT id,meta FROM messages ORDER BY id")]
            self.assertEqual(rows[-2][1]["web_quote_id"], first["id"])
            self.assertNotIn("_quote_id", rows[-2][1])
            self.assertEqual(rows[-1][1]["web_quote_id"], rows[-2][0])
            self.assertNotIn("gt-quote", str(self.events)+"".join(db.iterdump()))
        self.assertEqual(len(self.confirmations), 1)
        self.assert_clean()

    async def test_quote_visibility_and_forged_slot(self):
        self.reply = lambda _: "一段原文"
        first = await self.send()
        for sid,target in (("other", first["id"]), ("s", True), ("s", 9999)):
            self.quote_meta = dict(web_quote_enabled=True, _quote_id=target)
            with self.assertRaises(HTTPException) as e:
                await self.start(sid)
            self.assertEqual(e.exception.status_code, 409)
        self.quote_meta = dict(web_quote_enabled=True, _quote_id=first["id"])
        self.reply = lambda p: with_quote(p, 99)
        second = await self.send()
        self.assertEqual(second["text"], "正文")
        self.assertNotIn("web_quote_id", str(second))
        with closing(sqlite3.connect(self.path)) as db:
            mid = db.execute("SELECT MAX(id) FROM messages WHERE direction='in'").fetchone()[0]
            db.execute("UPDATE messages SET meta=json_set(meta,'$.web_recalled',1) WHERE id=?", (first["id"],))
            db.commit()
        self.assertNotIn("一段原文", quotes.attachment(self.path, "s", mid))
        self.assertEqual("", quotes.attachment(self.path, "other", mid))
        with self.assertRaises(HTTPException):
            await self.start()

    async def test_together_with_heart_review_and_next_turn_confirmation(self):
        trace_preferences.preference(self.path, dict(mode="companion", revision=0))
        self.reply = lambda p: frame(p, draft(), HEART+"正文")
        first = await self.send()
        self.assertEqual(first["text"], "正文")
        self.assertIn("thought_id", first["meta"])
        state = room.web(self.path)
        page, = state["entries"]
        self.assertEqual(set(page), {"owner","id","state","offered"})
        room.web(self.path,dict(action="knock",revision=state["revision"],
                               relationship_id=state["relationship_id"], id=page["id"]))
        self.reply = lambda p: frame(p, {"write":{"paragraphs":["SECOND-PRIVATE"]},
                                        "decisions":[dict(slot=1,access="excerpt")]}, HEART+"正文二")
        self.assertEqual((await self.send())["text"], "正文二")
        self.assertIn("私室写入回执：已保存", str(self.calls[1]))
        self.assertNotIn(page["id"], str(self.calls[1]))
        state = room.web(self.path)
        self.assertEqual([row["state"] for row in state["entries"]], ["closed","available"])
        self.assertEqual(state["entries"][1]["access"], "excerpt")
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.runtime.legacy.run_model.await_count, 4)
        self.assertEqual(len(self.confirmations), 2)
        self.assertNotIn("SECOND-PRIVATE", str(self.events))
        self.assert_clean()

    async def test_immediate_isolated_receipt_does_not_cross_windows_or_repeat(self):
        await self.send()
        (messages, kw), = self.confirmations
        self.assertEqual(messages, [{"role":"system","content":room.RECEIPT_INSTRUCTION},
                                    {"role":"user","content":"本轮私室写入回执：已保存。"}])
        self.assertEqual(kw["selected_route"], {"model":"offline"})
        self.assertFalse(kw["allow_fallback"] or kw["emit_stream"])
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM web_private_events WHERE action='receipt_confirmed'").fetchone()[0], 1)
        self.reply = lambda p: "正文"
        for sid in ("other","s","s"):
            await self.send(sid)
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(len(self.confirmations), 1)
        self.assertEqual(["私室写入回执" in str(x) for x in self.calls], [False,False,True,False])
        self.assertEqual(len(room.web(self.path)["entries"]),1)
        self.assert_clean()

    async def test_cancel_after_full_trailer_only_saves_visible_partial(self):
        self.block = asyncio.Event()
        mid, gid, task = await self.start()
        await asyncio.wait_for(self.block.wait(), 3)
        self.assertEqual(self.runtime.status("s")["snapshot"]["text"], "public reply")
        await self.runtime.stop("s", gid)
        await task
        self.assertEqual(self.runtime.store.get("s",mid)["status"],"interrupted")
        self.assertEqual(room.web(self.path)["entries"], [])
        self.assertEqual(self.runtime.store.notification("s",mid)["message"]["text"], "public reply")
        self.assertEqual(len(self.calls),1)
        self.assertFalse(self.confirmations)
        self.assert_clean()

    async def test_public_reply_and_committed_page_visible_while_receipt_pending(self):
        started, release = asyncio.Event(), asyncio.Event()
        async def wait_for_ack():
            started.set()
            await release.wait()
            return dict(text="SAVED", outcome="success")
        self.ack = wait_for_ack
        mid, _, work = await self.start()
        try:
            await asyncio.wait_for(started.wait(), 3)
            self.assertEqual(self.runtime.store.get("s", mid)["status"], "completed")
            self.assertEqual(self.runtime.store.notification("s", mid)["message"]["text"], "public reply")
            self.assertEqual(len(room.web(self.path)["entries"]), 1)
            self.assertTrue(any(e.get("type") == "reply" for e in self.events))
            self.assertFalse(work.done())
        finally:
            release.set()
            await work
        self.assert_clean()

    async def test_lost_or_wrong_ack_does_not_retry_or_modify_answer(self):
        self.ack = AsyncMock(side_effect=[TimeoutError, dict(text="UNSAVED",outcome="success")])
        for _ in range(2):
            self.assertEqual((await self.send())["text"], "public reply")
        self.assertEqual(len(self.confirmations), 2)
        self.assertEqual(len(room.web(self.path)["entries"]), 2)
        self.assertIn("私室写入回执：已保存", str(self.calls[1]))
        with closing(sqlite3.connect(self.path)) as db:
            self.assertFalse(db.execute("SELECT 1 FROM web_private_events WHERE action='receipt_confirmed'").fetchone())
        self.assert_clean()

    async def test_pause_invalidates_in_flight_and_no_write_means_no_ack(self):
        self.reply = lambda p: frame(p, {"decisions":[]})
        await self.send()
        self.reply = lambda p: '正文\n{"write":true}'
        await self.send()
        def pause(p):
            state = room.web(self.path)
            room.web(self.path, dict(action="pause",revision=state["revision"],
                                     relationship_id=state["relationship_id"]))
            return frame(p, draft())
        self.reply = pause
        await self.send()
        self.assertFalse(self.confirmations)
        self.assertEqual(room.web(self.path)["entries"], [])
        self.assert_clean()

    async def test_cipher_error_and_malformed_data_keep_answer_and_never_retry(self):
        with patch.object(room, "key", side_effect=ValueError(SECRET)):
            self.assertEqual((await self.send())["text"], "public reply")
        for invalid in (lambda p: frame(p,draft()).replace('"gt_private":', '"gt_private":"bad","gt_private":'),
                        lambda p: frame(p,draft()).replace('"gt_private": "', '"gt_private": "other'),
                        lambda p: frame(p,draft())[:-3],
                        lambda p: frame(p,draft()) + frame(p,draft()),
                        lambda p: "public reply\n" + json.dumps(draft()["write"]),
                        lambda p: "public reply\n" + json.dumps(draft())):
            self.reply = invalid
            self.assertEqual((await self.send())["text"], "public reply")
        self.assertIn("私室写入回执：未保存", str(self.calls[1]))
        self.assertEqual(len(self.calls),7)
        self.assertEqual(len(self.confirmations), 7)
        for msgs, _ in self.confirmations:
            self.assertEqual(msgs[-1]["content"], "本轮私室写入回执：未保存。")
        self.assertEqual(room.web(self.path)["entries"], [])
        self.assert_clean()

    async def test_tool_request_cannot_forward_an_early_diary(self):
        for responses in (True, False):
            for misplaced in (True,False):
                inline = private_inline.Joint(SimpleNamespace(nonce="nonce123"),"")
                ctx = SimpleNamespace(definitions=lambda:[],invoke=AsyncMock())
                text = "正文\n<gt-private>"+json.dumps(draft()) if misplaced else "正文"
                args = {} if misplaced else {"payload":draft()}
                async def trip(legacy, route, history, defs, emit, *, responses):
                    await emit(text)
                    return text, {}, [] if responses else {}, [("cid","tool",args)]
                with patch.object(api_mcp_model, "round_trip", side_effect=trip) as provider:
                    result = await api_mcp_model.run(SimpleNamespace(LOOP_ASSISTANT_MAX_CHARS=64000,
                        _uses_responses_api=lambda r:responses), dict(model="test"), [], ctx, AsyncMock(), inline=inline)
                self.assertNotEqual(result["outcome"],"success")
                self.assertNotIn(SECRET, str(result))
                provider.assert_awaited_once()
                ctx.invoke.assert_not_awaited()


class NativeTests(unittest.IsolatedAsyncioTestCase):
    setUp = native.NativeCompanionTests.setUp
    native_fixture = native.NativeCompanionTests.native_fixture
    start_web_chat = native.NativeCompanionTests.start_web_chat
    start_companion = native.NativeCompanionTests.start_companion

    async def test_codex_bidirectional_quote(self):
        prompts = []
        def respond(request, n, reply):
            prompts.append(str(request["input"]))
            reply["phase"] = "final_answer"
            reply["content"][0]["text"] = "给你的花" if n == 1 else with_quote(prompts[-1], 2)
            return reply
        _, _, send = await self.start_companion("quote-native", respond)
        previous = await send("记得回家")
        with closing(sqlite3.connect(self.relay)) as db:
            original = db.execute("SELECT id FROM messages WHERE direction='out' ORDER BY id DESC").fetchone()[0]
        mid = await send("记得我刚才说的吗", quote=original)
        self.assertEqual(len(prompts), 2)
        self.assertIn("【用户引用的消息】", prompts[-1])
        self.assertIn("给你的花", prompts[-1])
        with closing(sqlite3.connect(self.relay)) as db:
            self.assertEqual(json.loads(db.execute("SELECT meta FROM messages WHERE id=?", (mid,)).fetchone()[0])["web_quote_id"],original)
            text,data = db.execute("SELECT text,meta FROM messages WHERE direction='out' ORDER BY id DESC").fetchone()
            self.assertEqual(text, "正文")
            self.assertEqual(json.loads(data)["web_quote_id"],previous)
        self.assertNotIn("gt-quote", str(self.runtime.progress.turns))

    async def test_one_pass_lost_ack_restart_and_no_replay(self):
        requests = []
        def respond(request, n, reply):
            prompts = str(request["input"])
            requests.append(prompts)
            reply["phase"] = "final_answer"
            reply["content"][0]["text"] = frame(prompts,draft(),HEART+"正文一") if n==1 else ("SAVED" if n==2 else "正文二")
            return reply
        enable(self.relay)
        sid = "private-and-companion"
        foundation, _, send = await self.start_companion(sid,respond)
        trace_preferences.preference(self.relay,dict(mode="companion",revision=0))
        worker = self.runtime.worker
        complete = worker.completion_callback
        def lost(*args):
            complete(*args)
            raise TimeoutError
        with patch.object(worker, "completion_callback", new=lost):
            await send("我回来啦")
        self.assertEqual(len(room.web(self.relay)["entries"]),1)
        self.assertEqual(len(requests), 2)
        self.assertIn("本轮私室写入回执：已保存",requests[1])
        for value in ("我回来啦", "正文一", "<gt-private>", "<gt-heart>"):
            self.assertNotIn(value, requests[1])
        self.assertNotIn(SECRET, str(self.runtime.progress.turns))
        await foundation.runtime._fail_process("codex_app_server_unavailable", owner=foundation.runtime._process)
        await send("嗯")
        await foundation.close()
        self.assertEqual(len(requests),3)
        self.assertIn("<gt-heart>", requests[0])
        self.assertIn("<gt-private>", requests[0])
        self.assertIn("正文一", requests[2])
        self.assertIn("私室写入回执：已保存", requests[2])
        self.assertEqual(requests[2].count("<gt-private>"),1)
        self.assertNotIn(SECRET, str(requests))
        self.assertNotIn("收进掌心", requests[2])
        with closing(sqlite3.connect(self.relay)) as db:
            self.assertNotIn(SECRET, "\n".join(db.iterdump()))

    async def test_invalid_entry_gets_same_turn_negative_receipt(self):
        requests = []
        def respond(request, n, reply):
            prompts = str(request["input"])
            requests.append(prompts)
            reply["phase"] = "final_answer"
            reply["content"][0]["text"] = frame(prompts, draft(paragraphs=[])) if n==1 else "UNSAVED"
            return reply
        enable(self.relay)
        foundation, _, send = await self.start_companion("private-failed", respond)
        await send("仅供测试")
        self.assertEqual(len(requests), 2)
        self.assertIn("本轮私室写入回执：未保存", requests[1])
        self.assertNotIn("仅供测试", requests[1])
        self.assertEqual(room.web(self.relay)["entries"], [])
        with closing(sqlite3.connect(self.relay)) as db:
            self.assertNotIn("UNSAVED", str(db.execute("SELECT * FROM messages").fetchall()))
            self.assertTrue(db.execute("SELECT 1 FROM web_private_events WHERE action='receipt_confirmed'").fetchone())
        await foundation.close()
