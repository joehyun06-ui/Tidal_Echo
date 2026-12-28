"""Only ordinary, current, explicitly requesting turns can issue a call."""

import hashlib
import json
import secrets
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from backend import codex_generation_store as jobs
from backend import codex_mcp_chat as native
from backend import homecoming
from backend import web_mcp_chat as mcp
from backend.tests import test_web_journal as jt


class TestHomeTool(unittest.IsolatedAsyncioTestCase):
    turn = jt.Journal.turn

    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "relay.db"
        self.turn("哥哥，喊我回家。")
        with closing(sqlite3.connect(self.path)) as db, db:
            homecoming.exchange(
                db,
                "a" * 64,
                {
                    "op": "configure",
                    "device": "a" * 64,
                    "enabled": True,
                    "quiet": False,
                },
            )

    async def test_api(self):
        ctx = mcp.prepare(self.path, "a", 1)
        self.assertIn(homecoming.NAME, {d["name"] for d in ctx.definitions()})
        for _ in range(2):
            r = json.loads(await ctx.invoke(homecoming.NAME, {"action": "call"}))
            self.assertEqual(r["state"], "on_final_reply")
        with closing(sqlite3.connect(self.path)) as db, db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM gt_home_request").fetchone()[0], 1
            )
            db.execute("UPDATE messages SET text='不要喊我回家。'")
        r = json.loads(await ctx.invoke(homecoming.NAME, {"action": "call"}))
        self.assertEqual(r["error"], "ask_first")

    async def test_codex(self):
        gen = self.path.with_name("jobs.db")
        jobs.initialize(gen)
        jobs.pin_session(
            gen,
            api_session="a",
            model="fixture",
            model_provider="openai",
            reasoning_effort=None,
            persona_hash=hashlib.sha256(b"fixture").hexdigest(),
        )
        jobs.enqueue_job(
            gen,
            api_session="a",
            canonical_message_id=1,
            input_digest="a" * 64,
            generation_id="codex-gen-1",
            client_message_id="client-1",
            callback_identity="callback-1",
        )
        job = jobs.claim_next_job(gen)
        jobs.begin_thread_dispatch(
            gen, job_id=job["id"], thread_attempt_id="try", cwd=str(self.path.parent)
        )
        jobs.bind_session_thread(
            gen,
            job_id=job["id"],
            thread_attempt_id="try",
            thread_id="t",
            cwd=str(self.path.parent),
        )
        jobs.begin_turn_dispatch(gen, job_id=job["id"])
        jobs.record_turn_started(gen, job_id=job["id"], turn_id="r")
        manager = native.Manager(self.path, gen)
        manager.record_thread("thread/start", {}, {"thread": {"id": "t"}})
        await manager.begin(job)
        self.addAsyncCleanup(manager.finish)

        async def invoke(args, thread="t"):
            return await manager.handle(
                {
                    "threadId": thread,
                    "turnId": "r",
                    "callId": secrets.token_hex(8),
                    "tool": "guiting_plugin_call",
                    "arguments": {"name": homecoming.NAME, "arguments": args},
                }
            )

        self.assertFalse((await invoke({"action": "call"}, "other"))["success"])
        self.assertTrue((await invoke({"action": "call"}))["success"])
        self.assertTrue((await invoke({"action": "status"}))["success"])
