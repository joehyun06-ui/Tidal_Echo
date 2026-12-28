"""Pinned App Server against a loopback provider, without a ChatGPT account."""
from contextlib import closing
import json
import os
import sqlite3
import unittest
from unittest.mock import AsyncMock, patch

from backend import codex_generation_store as store, trace_preferences
from backend.codex_generation_live_reliability import ReliableSharedCodexProviderFoundation
from backend.codex_generation_progress import ReplyProgress, PROGRESS_NOTIFICATIONS
from backend.tests import test_codex_image_deletion_native as fixture


class NativeCompanionTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixture.NativeImageDeletionTests.setUp
    native_fixture = fixture.NativeImageDeletionTests.native_fixture
    start_web_chat = fixture.NativeImageDeletionTests.start_web_chat

    async def start_companion(self, sid, respond):
        self.enterContext(patch.dict(os.environ, GUITING_TRACE_ENGINE="full", GUITING_INNER_TRACE="1",
                                     GUITING_TRACE_SCORER="0"))
        self.enterContext(patch.object(fixture, "SharedCodexProviderFoundation", ReliableSharedCodexProviderFoundation))
        foundation, _, observed, send = await self.start_web_chat(sid, respond)
        progress = self.runtime.progress = ReplyProgress()
        foundation.runtime.scope(methods=frozenset(), notifications=PROGRESS_NOTIFICATIONS, handler=progress.receive)
        return foundation, observed, send

    async def check_history(self, with_anchor):
        sid = "one-pass"
        requests = []

        def respond(request, n, reply):
            requests.append(json.dumps(request["input"], ensure_ascii=False))
            reply["phase"] = "final_answer"
            if "<gt-heart>" in requests[-1]:
                reply["content"][0]["text"] = '<gt-heart>{"voice":"我把灯光收进了掌心。","summary":"手心的光"}</gt-heart>\n正文' + str(n)
            else:
                reply["content"][0]["text"] = "正文" + str(n)
            return reply

        foundation, observed, send = await self.start_companion(sid, respond)
        if with_anchor:
            await send("开场白")
        trace_preferences.preference(self.relay, dict(mode="companion", revision=0))
        pin = None
        for label in ("回来了呀", "嗯"):
            mid = await send(label)
            with closing(store.connect(self.db)) as jobs:
                job = dict(jobs.execute("SELECT * FROM codex_generation_jobs WHERE canonical_message_id=?", (mid,)).fetchone())
            parent = store.get_session(self.db, sid)["thread_id"]
            self.assertEqual(job["status"], "completed", job.get("error_category"))
            self.assertNotEqual(job["thread_id"], parent)
            self.assertEqual(job["thread_attempt_id"], "joint:" + parent)
            self.assertEqual(parent, pin or parent)
            pin = parent
            self.assertEqual(requests[-1].count("<gt-heart>"), 1)
            self.assertEqual(requests[-1].count(label), 1)
            snapshot = self.runtime.progress.snapshot(job)
            if snapshot is not None:
                self.assertEqual(snapshot["text"], "正文" + str(len(observed)))
            with sqlite3.connect(self.relay) as db:
                row = db.execute("SELECT text,meta FROM messages WHERE id=?", (job["assistant_message_id"],)).fetchone()
                self.assertEqual(row[0], "正文" + str(len(observed)))
                self.assertIn("thought_id", json.loads(row[1]))
                self.assertNotIn("掌心", row[1])
                self.assertEqual(db.execute("SELECT content FROM thoughts WHERE message_id=?",
                    (job["assistant_message_id"],)).fetchone()[0], "我把灯光收进了掌心。")
            # Force a real process restart. The next resume must still work.
            await foundation.runtime._fail_process("codex_app_server_unavailable", owner=foundation.runtime._process)
        trace_preferences.preference(self.relay, dict(mode="natural", revision=1))
        await send("今天几号")
        self.assertEqual(len(observed), 3 + int(with_anchor))
        self.assertNotIn("gt-heart",requests[-1])
        for i, request in enumerate(requests):
            self.assertNotIn("掌心", request)
            self.assertNotIn("手心的光", request)
            self.assertNotIn("turn_aborted", request)
            for j in range(1, i + 1):
                self.assertEqual(request.count("正文" + str(j)), 1)

    async def test_new_parent_restart_and_return_to_natural(self):
        await self.check_history(False)

    async def test_native_anchor_and_projected_tail(self):
        await self.check_history(True)

    async def test_no_body_no_inference_retry_and_next_turn_resumes(self):
        def respond(request, n, reply):
            reply["content"][0]["text"] = '<gt-heart>{"voice":"没有写完的心迹"}' if n == 1 else '第二轮正文'
            return reply
        sid = "empty-header"
        foundation, observed, send = await self.start_companion(sid, respond)
        trace_preferences.preference(self.relay, dict(mode="companion", revision=0))
        await send("回来啦")
        self.assertEqual(len(observed), 1)
        with closing(store.connect(self.db)) as jobs:
            first = jobs.execute("SELECT * FROM codex_generation_jobs WHERE api_session=?", (sid,)).fetchone()
            self.assertEqual(first["status"], "failed")
            self.assertIsNone(first["assistant_message_id"])
        await foundation.runtime._fail_process("codex_app_server_unavailable", owner=foundation.runtime._process)
        mid = await send("今天散步啦")
        self.assertEqual(len(observed), 2)
        self.assertNotIn("没有写完的心迹", str(observed[-1]))
        with closing(store.connect(self.db)) as jobs:
            job = jobs.execute("SELECT * FROM codex_generation_jobs WHERE canonical_message_id=?", (mid,)).fetchone()
            self.assertEqual(job["status"], "completed")

    async def test_lost_callback_ack_uses_delivery_receipt_without_second_call(self):
        sid = "lost-ack"
        foundation, observed, send = await self.start_companion(sid, None)
        trace_preferences.preference(self.relay, dict(mode="companion", revision=0))
        worker = self.runtime.worker
        complete = worker.completion_callback
        def lost(*args):
            complete(*args)
            raise TimeoutError
        with patch.object(worker, "completion_callback", new=lost):
            await send("回来了呀")
        with closing(store.connect(self.db)) as jobs:
            job = dict(jobs.execute("SELECT * FROM codex_generation_jobs WHERE api_session=?", (sid,)).fetchone())
            self.assertEqual(job["status"], "completed")
            jobs.execute("UPDATE codex_generation_jobs SET status='callback_pending',assistant_message_id=NULL WHERE id=?",
                         (job["id"],))
        with patch.object(worker.protocol, "append_exchange", new=AsyncMock()) as inject:
            await worker._recover(store.get_job(self.db, job["id"]))
            inject.assert_not_awaited()
        recovered = store.get_job(self.db, job["id"])
        self.assertEqual(recovered["assistant_message_id"], job["assistant_message_id"])
        self.assertEqual(len(observed), 1)

    async def test_native_lookup_and_unsolicited_header_after_opt_out(self):
        sid, requests = "lookup", []
        def respond(request, n, reply):
            requests.append(request)
            reply["phase"] = "final_answer"
            reply["content"][0]["text"] = '<gt-heart>{"voice":"我想起窗台的灯。"}</gt-heart>\n正文' + str(n)
            return reply

        _, observed, send = await self.start_companion(sid, respond)
        trace_preferences.preference(self.relay, dict(mode="companion", revision=0))
        for n, question in enumerate(("查一下今年的新闻", "搜索新书，别写心迹"), 1):
            mid = await send(question)
            with closing(store.connect(self.db)) as jobs:
                job = jobs.execute("SELECT * FROM codex_generation_jobs WHERE canonical_message_id=?", (mid,)).fetchone()
            self.assertEqual(job["status"], "completed")
            self.assertEqual(job["thread_attempt_id"].startswith("joint:"), n == 1)
            self.assertEqual([t.get("external_web_access") for t in requests[-1]["tools"]
                              if t["type"] == "web_search"], [True])
            with closing(sqlite3.connect(self.relay)) as db:
                text, raw = db.execute("SELECT text,meta FROM messages WHERE id=?",
                                       (job["assistant_message_id"],)).fetchone()
            self.assertEqual(text, "正文" + str(n))
            self.assertEqual("thought_id" in json.loads(raw), n == 1)
        self.assertEqual(len(observed), 2)

    def test_plain_progress_filters_partial_tags(self):
        progress = ReplyProgress()
        job = dict(thread_id="parent", turn_id="turn", thread_attempt_id="attempt-1",
                   api_session="session", generation_id="gen", canonical_message_id=1, created_at="now")
        base = dict(threadId="parent", turnId="turn")
        progress.receive("item/started", dict(**base, item=dict(id="id", type="agentMessage", text="")))
        for c in '<gt-heart>{"voice":"不能进正文"}</gt-heart>\n正文':
            progress.receive("item/agentMessage/delta", dict(**base, itemId="id", delta=c))
            visible = progress.snapshot(job)
            if visible:
                self.assertIn(visible["text"], ("正", "正文"))
        self.assertEqual(progress.snapshot(job)["text"], "正文")

    def test_progress_splits_partial_tags_before_any_snapshot(self):
        progress = ReplyProgress()
        job = dict(thread_id="child", turn_id="turn", thread_attempt_id="joint:parent",
                   api_session="session", generation_id="gen", canonical_message_id=1, created_at="now")
        base = dict(threadId="child", turnId="turn")
        progress.receive("item/started", dict(**base, item=dict(id="id", type="agentMessage", phase="final_answer", text="")))
        raw = '<gt-heart>{"voice":"不该出现在正文里"}</gt-heart>\n正文'
        for c in raw:
            progress.receive("item/agentMessage/delta", dict(**base, itemId="id", delta=c))
            snapshot = progress.snapshot(job)
            if snapshot:
                self.assertIn(snapshot["text"], ("正", "正文"))
        self.assertEqual(progress.snapshot(job)["text"], "正文")
