"""No remote calls. Use a temporary relationship, simulated voice and generation."""
import asyncio
import hashlib
import json
import secrets
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI, HTTPException

from backend import codex_generation_store as jobs, codex_mcp_chat as native
from backend import web_dossier as d, web_elevenlabs as el, web_mcp_chat as mcp
from backend.tests import test_web_journal as jt


class Dossier(unittest.IsolatedAsyncioTestCase):
    turn = jt.Journal.turn

    async def asyncSetUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "relay.db"
        app = FastAPI()

        def auth(r):
            if r.headers.get("authorization") != "Bearer test":
                raise HTTPException(401)

        d.install(SimpleNamespace(app=app, DB_PATH=self.path, check_auth=auth))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://local",
            headers={"Authorization": "Bearer test"}))
        self.synth = self.enterContext(patch.object(el, "synthesize", new_callable=AsyncMock))
        self.synth.return_value = b"ID3fixture"
        self.rev = 0

    async def post(self, op, code=200, **extra):
        data = {} if op == "read" else {"id": "folio01", "rev": self.rev}
        r = await self.client.post("/app/dossier", json={**data, "op": op, **extra})
        self.assertEqual(r.status_code, code, r.text[:80])
        self.assertIn("no-store", r.headers["cache-control"])
        if code != 200:
            return r.json()["error"]
        if op == "audio":
            self.assertEqual(r.headers["content-type"], "audio/mpeg")
            return r.content
        state = r.json()["state"]
        self.rev = state["rev"]
        return state

    async def test_private(self):
        for auth in ("", "Bearer wrong"):
            r = await self.client.post("/app/dossier", json={"op": "read"}, headers={"authorization": auth})
            self.assertEqual(r.status_code, 401)
        self.assertFalse(self.path.exists())
        await self.post("read", 400, title=True)
        await self.post("open", 400, id="missing")
        await self.post("open", 400, rev=False)
        await self.post("open", 400, unlocked=4)
        await self.post("open", 413, note="a"*21000)

    async def test_only_revealed_pages_across_devices(self):
        state = await self.post("read")
        self.assertNotIn("pages", state)
        self.assertFalse(state["auto"])
        for ref, case in d.CASES.items():
            state = await self.post("open", id=ref)
            await self.post("reveal", 409, id=ref)
            await self.post("next", 409, id=ref, rev=self.rev-1)
            for n in range(1, len(case["leaves"])):
                state = d.owner(self.path, {"op": "read"})
                self.assertEqual(state["pages"][-1]["text"], case["leaves"][n-1][1])
                for leaf in case["leaves"][n:]:
                    for value in leaf:
                        self.assertNotIn(value, str(state))
                self.assertNotIn("sources", state)
                self.assertNotIn("https:", str(state))
                if n == len(case["leaves"])-1:
                    self.assertEqual(await self.post("next", 409, id=ref), "sealed")
                else:
                    await self.post("next", id=ref)
            state = await self.post("reveal", id=ref)
            self.assertEqual(state["pages"][-1]["text"], case["leaves"][-1][1])
            self.assertEqual(state["sources"][0][1], case["sources"][0][1])
            await self.post("reveal", 409, id=ref)
        self.synth.assert_not_called()

    async def test_notes_and_conflicting_turn(self):
        await self.post("open")
        await self.post("note", note="我的想法")
        await self.post("note", 400, note="x"*3001)
        await self.post("note", 409, rev=1, note="旧窗口")
        results = await asyncio.gather(*[self.client.post("/app/dossier", json={
            "op": "next", "rev": self.rev, "id": "folio01"}) for _ in range(2)])
        self.assertEqual(sorted(r.status_code for r in results), [200,409])
        self.assertEqual(len((await self.post("read"))["pages"]), 2)
        self.assertNotIn("我的想法", str(await self.post("open", id="folio02")))
        await self.post("next", 409)
        self.assertEqual((await self.post("open"))["note"], "我的想法")

    def connect(self):
        vault = el.cipher(el.key_file(self.path), create=True)
        el.save(self.path, el.current(self.path), token=vault.encrypt(b"fixturekeyonly12345"), verified=1,
                config=json.dumps(dict(el.DEFAULT, voice_id="testenglish", voice_zh="testchinese", voice_en="")))

    async def test_opt_in_cache_and_credential_reset(self):
        await self.post("open")
        await self.post("auto", 409, enabled=True)
        self.connect()
        await self.post("read")
        await self.post("audio", 403, page=1, retry=False)
        await self.post("auto", enabled=True)
        await self.post("note", note="不应朗读")
        await self.post("audio", 403, page=4, retry=False)
        await self.post("audio", 400, page=1, text="xxx", retry=False)
        self.synth.assert_not_called()
        for _ in range(2):
            self.assertEqual(await self.post("audio", page=1, retry=False), b"ID3fixture")
        self.synth.assert_awaited_once()
        key, cfg, text = self.synth.await_args.args
        self.assertEqual(text, d.CASES["folio01"]["leaves"][0][1])
        self.assertEqual(cfg["voice_id"], "testchinese")
        self.assertEqual(cfg["model_id"], el.performance.MODEL)
        self.assertNotIn(b"ID3fixture", self.path.read_bytes())
        el.save(self.path, el.current(self.path), token=None, config=None, verified=0)
        self.assertFalse((await self.post("read"))["auto"])
        with d.transaction(self.path) as (db, _):
            self.assertEqual(db.execute("SELECT count(*) FROM dossier_clips").fetchone()[0], 0)

    async def test_failed_audio_needs_manual_retry(self):
        self.connect()
        await self.post("open")
        await self.post("auto", enabled=True)
        self.synth.side_effect = TimeoutError("secret")
        self.assertEqual(await self.post("audio", 502, page=1, retry=False), "confirm_retry")
        await self.post("audio", 409, page=1, retry=False)
        self.synth.assert_awaited_once()
        self.synth.side_effect = None
        await self.post("audio", page=1, retry=True)
        self.assertEqual(self.synth.await_count, 2)

    async def test_in_flight_and_off(self):
        self.connect()
        await self.post("open")
        await self.post("auto", enabled=True)
        started, done = asyncio.Event(), asyncio.Event()

        async def hold(*args):
            started.set()
            await done.wait()
            return b"ID3fixture"

        self.synth.side_effect = hold
        task = asyncio.create_task(self.post("audio", 403, page=1, retry=False))
        await asyncio.wait_for(started.wait(), 3)
        self.assertEqual(await self.post("audio", 409, page=1, retry=True), "busy")
        await self.post("auto", enabled=False)
        done.set()
        await task
        self.synth.assert_awaited_once()

    async def test_api_redaction(self):
        await self.post("open")
        await self.post("note", note="私密猜测")
        self.turn("我们来讨论卷宗线索")
        c = mcp.prepare(self.path, "a", 1)
        self.assertIn(d.NAME, [x["name"] for x in c.definitions()])
        result = await c.invoke(d.NAME, {"action": "inspect"})
        self.assertIn("没来得及下笔", result)
        for word in ("私密猜测", "木箱", "https", "sources"):
            self.assertNotIn(word, result)
        self.assertIn("error", await c.invoke(d.NAME, {"action": "reveal"}))
        self.turn("晚安")
        c = mcp.prepare(self.path, "a", 1)
        self.assertIn("ask_first", await c.invoke(d.NAME, {"action": "inspect"}))
        self.turn("讨论卷宗", private=True)
        self.assertIsNone(getattr(mcp.prepare(self.path, "a", 1), "dossier", None))

    async def test_native_read_only_and_thread_proof(self):
        await self.post("open")
        self.turn("讨论雾中卷宗的线索")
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
                    "arguments": {"name": d.NAME, "arguments": args},
                }
            )

        self.assertFalse((await invoke({"action": "inspect"}, "other"))["success"])
        result = await invoke({"action": "inspect"})
        self.assertTrue(result["success"])
        self.assertIn("没来得及下笔", str(result))
        self.assertNotIn("木箱", str(result))
        self.assertFalse((await invoke({"action": "next"}))["success"])
