import asyncio
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from backend.api_web_generation import ApiGenerationError, ApiWebRuntime, assert_idle


class ApiSteerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        db = self.db = Path(temp.name, "relay.db")
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("""CREATE TABLE messages(id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT,
                         direction TEXT,kind TEXT,text TEXT,meta TEXT)""")
        self.calls = []
        self.frames = []
        self.updated = asyncio.Event()
        self.allow_reset = asyncio.Event()
        self.reset_started = asyncio.Event()
        self.allow_reset.set()
        self.finish = asyncio.Event()
        self.route = {"model": "fixture"}
        self.plain = True

        async def relay_out(frame):
            self.frames.append(frame)
            if frame.get("snapshot") and frame.get("text") == "":
                self.reset_started.set()
                await self.allow_reset.wait()

        async def run(messages, selected_route, progress_sink, **options):
            self.calls.append((messages, selected_route, options))
            await progress_sink("第" + str(len(self.calls)) + "次的片段")
            self.updated.set()
            await self.finish.wait()
            return {"outcome":"success", "model":"fixture", "text":"修正后的单条回答"}

        async def generate(legacy, sid, mid, messages, sink, on_route, *, on_plain_route):
            (on_plain_route if self.plain else on_route)(self.route)
            return await run(messages, None, sink)

        self.enterContext(patch("backend.api_web_generation.input_messages",
                                return_value=[{"role":"user","content":"原问题"}]))
        self.enterContext(patch("backend.api_mcp_model.generate", generate))
        self.runtime = ApiWebRuntime(SimpleNamespace(RELAY_DB=db, run_model=run, relay_out=relay_out))
        self.runtime.start()
        self.addAsyncCleanup(self.runtime.close)
        self.addCleanup(self.allow_reset.set)

    async def start(self):
        job = self.runtime.store.accept("source", "原问题",
                    {"api_session":"source", "channel":"web", "source":"relay"})
        self.mid = job["id"]
        self.gid = "api-gen-" + str(self.mid)
        await self.runtime.ingest({"session_id":"source","id":self.mid,"text":"原问题"})
        await asyncio.wait_for(self.updated.wait(), 2)
        self.updated.clear()

    def steer(self, rid, text="限制为三句", revision=0, **options):
        return self.runtime.steer("source", self.gid, rid, text, revision=revision, **options)

    async def test_explicit_restarts_share_logical_generation_and_reject_stale_revision(self):
        await self.start()
        first = str(uuid.uuid4())
        with self.assertRaisesRegex(ApiGenerationError, "generation_steer_not_received"):
            await self.steer(first, check_only=True)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual((await self.steer(first))["state"], "acknowledged")
        await asyncio.wait_for(self.updated.wait(), 2)
        self.updated.clear()
        self.assertEqual((await self.steer(first, check_only=True))["state"], "acknowledged")
        with self.assertRaisesRegex(ApiGenerationError, "generation_steer_conflict"):
            await self.steer(first, text="不要限制长度")
        with self.assertRaisesRegex(ApiGenerationError, "generation_not_steerable"):
            await self.steer(str(uuid.uuid4()))
        await self.steer(str(uuid.uuid4()), text="先说重点", revision=1)
        await asyncio.wait_for(self.updated.wait(), 2)
        self.assertEqual([route for _, route, _ in self.calls], [None, self.route, self.route])
        self.assertFalse(self.calls[-1][2]["allow_fallback"])
        self.assertTrue(self.calls[-1][0][-1]["content"].endswith("限制为三句\n先说重点"))
        self.finish.set()
        await self.runtime.tasks[self.mid]
        self.assertEqual([frame["revision"] for frame in self.frames if frame.get("snapshot")], [1,2,3,4,5])
        with self.runtime.store.db() as db:
            self.assertEqual([r["text"] for r in db.execute("SELECT text FROM messages ORDER BY id")],
                             ["原问题","修正后的单条回答"])
            assert_idle(db, "source", deleting=True)
            self.assertEqual(db.execute("SELECT count(*) FROM api_web_steer_receipts").fetchone()[0], 0)

    async def test_stop_during_reset_prevents_replacement_dispatch(self):
        await self.start()
        self.allow_reset.clear()
        try:
            await self.steer(str(uuid.uuid4()))
            await asyncio.wait_for(self.reset_started.wait(), 2)
            await self.runtime.stop("source", self.gid)
        finally:
            self.allow_reset.set()
        await self.runtime.tasks[self.mid]
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.runtime.status("source")["generation"]["status"], "interrupted")

    async def test_tool_generation_is_ineligible(self):
        self.plain = False
        await self.start()
        self.assertFalse(self.runtime.status("source")["generation"]["can_steer"])
        with self.assertRaisesRegex(ApiGenerationError, "generation_not_steerable"):
            await self.steer(str(uuid.uuid4()))
        self.assertEqual(len(self.calls), 1)
