"""One-pass privacy checks with scripted replies, local SQLite and loopback Codex."""
import asyncio
from contextlib import closing
import json
import os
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


class Projection(unittest.TestCase):
    def test_native_every_delta_and_bad_frames(self):
        progress = ReplyProgress()
        progress.private_threads.add("child")
        job = dict(thread_id="child", turn_id="turn", thread_attempt_id="joint:parent",
                   api_session="session", generation_id="gen", canonical_message_id=1, created_at="now")
        base = dict(threadId="child", turnId="turn")
        candidate = json.dumps(draft())
        for suffix in ("<gt-private>"+candidate+"</gt-private>", "<gt-private>"+candidate,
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
        self.calls, self.events = [], []
        self.reply = lambda prompt: frame(prompt, draft())

    async def asyncSetUp(self):
        async def model(messages, **kw):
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
                                  source="relay",web_context_v1=snap))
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
        self.assertNotIn(SECRET, str(self.calls))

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
        self.assertEqual(self.runtime.legacy.run_model.await_count, 2)
        self.assertNotIn("SECOND-PRIVATE", str(self.events))
        self.assert_clean()

    async def test_one_natural_call_and_receipt_does_not_cross_windows_or_repeat(self):
        await self.send()
        self.reply = lambda p: "正文"
        for sid in ("other","s","s"):
            await self.send(sid)
        self.assertEqual(len(self.calls), 4)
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
        self.assert_clean()

    async def test_cipher_error_and_malformed_data_keep_answer_and_never_retry(self):
        with patch.object(room, "key", side_effect=ValueError(SECRET)):
            self.assertEqual((await self.send())["text"], "public reply")
        for invalid in (lambda p: frame(p,draft()).replace('"gt_private":', '"gt_private":"bad","gt_private":'),
                        lambda p: frame(p,draft()).replace('"gt_private": "', '"gt_private": "other'),
                        lambda p: frame(p,draft())[:-3],
                        lambda p: frame(p,draft()) + frame(p,draft()),
                        lambda p: "public reply\n" + json.dumps(draft())):
            self.reply = invalid
            self.assertEqual((await self.send())["text"], "public reply")
        self.assertIn("私室写入回执：未保存", str(self.calls[1]))
        self.assertEqual(len(self.calls),6)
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

    async def test_one_pass_lost_ack_restart_and_no_replay(self):
        requests = []
        def respond(request, n, reply):
            prompts = str(request["input"])
            requests.append(prompts)
            reply["phase"] = "final_answer"
            reply["content"][0]["text"] = frame(prompts,draft(),HEART+"正文一") if n==1 else "正文二"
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
        self.assertNotIn(SECRET, str(self.runtime.progress.turns))
        await foundation.runtime._fail_process("codex_app_server_unavailable", owner=foundation.runtime._process)
        await send("嗯")
        await foundation.close()
        self.assertEqual(len(requests),2)
        self.assertIn("<gt-heart>", requests[0])
        self.assertIn("<gt-private>", requests[0])
        self.assertIn("正文一", requests[1])
        self.assertIn("私室写入回执：已保存", requests[1])
        self.assertEqual(requests[1].count("<gt-private>"),1)
        self.assertNotIn(SECRET, str(requests))
        self.assertNotIn("收进掌心", requests[1])
        with closing(sqlite3.connect(self.relay)) as db:
            self.assertNotIn(SECRET, "\n".join(db.iterdump()))
