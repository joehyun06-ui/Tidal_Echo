import json
import secrets
import sqlite3
import tempfile
import unittest
import uuid
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import httpx
from fastapi import FastAPI

from backend import api_web_generation, inline_cards as cards, web_mcp_chat as mcp
from backend import codex_generation_store as jobs, codex_mcp_chat as native, codex_web_completion
from backend.tests import test_web_journal as jt
from backend.tests.test_web_session_provider_authority import FakeLegacy
from backend.web_session_provider_authority import WebSessionProviderAuthority
from backend.web_session_fork import fork_conversation

MENU = dict(title="今晚的小厨房", submit="按这个口味下厨", color="honey", open="kitchen", items=[
    dict(kind="single", label="晚饭", options=["番茄炒蛋", "饭团"]),
    dict(kind="range", label="份量", min=1, max=5, start=2, unit="份"),
    dict(kind="multi", label="加料", options=["香葱", "芝麻"]),
    dict(kind="text", label="叮嘱"),
])
TICKET = dict(title="出锅啦", items=[dict(kind="flip", label="揭晓", detail="请慢用")])
STATE = ["番茄炒蛋", 3, ["芝麻"], "留一份当夜宵"]


class Cards(unittest.IsolatedAsyncioTestCase):
    turn = jt.Journal.turn

    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "relay.db"
        self.turn("做张菜单")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DROP TABLE api_web_generations")
        self.store = api_web_generation.Store(self.path)
        self.store.initialize()
        with self.store.db() as db:
            db.execute("INSERT INTO api_web_generations(message_id,session_id,status,created_at) VALUES(1,'a','running',1)")

    def read(self, mid=2, sid="a"):
        return cards.operate(self.path, dict(op="read", sid=sid, ids=[mid]))["cards"]

    def write(self, c, state=None, sid="a"):
        args = {k: c[k] for k in ("mid", "id", "via", "rev")}
        if state is None:
            return cards.operate(self.path, dict(op="prepare", sid=sid, **args))
        return cards.operate(self.path, dict(op="save", sid=sid, state=state, **args))["card"]

    async def invoke(self, spec, mid=1):
        context = mcp.prepare(self.path, "a", mid)
        self.assertIn(cards.NAME, [x["name"] for x in context.definitions()])
        return json.loads(await context.invoke(cards.NAME, spec))

    async def complete(self):
        for _ in range(2):
            self.assertEqual((await self.invoke(MENU))["status"], "success")
        self.assertFalse(self.read())
        self.store.finish("a", 1, status="completed", text="想吃什么？")
        msg = self.store.notification("a", 1)["message"]
        self.assertEqual(msg["meta"]["interactive_cards"], ["main"])
        self.assertNotIn("番茄", str(msg))
        return self.read()[0]

    def next_turn(self, intent):
        with self.store.db() as db:
            meta = json.loads(db.execute("SELECT meta FROM messages WHERE id=1").fetchone()[0])
        meta["client_request_id"] = intent["nonce"]
        new = self.store.accept("a", intent["text"], meta)
        self.store.claim("a", new["id"], intent["text"])
        return new["id"]

    async def test_api_save_restart_conflict_submit_and_replace(self):
        original = await self.complete()
        with self.assertRaisesRegex(cards.Error, "choose_first"):
            self.write(original)
        updated = self.write(original, STATE)
        self.assertEqual(self.write(original, STATE), updated)
        self.assertEqual(self.read()[0]["state"], STATE)
        with self.assertRaisesRegex(cards.Error, "changed"):
            self.write(original, [None, 2, [], "old"])
        intent = self.write(updated)
        self.assertEqual(intent, self.write(updated))
        self.assertIn("番茄炒蛋", intent["text"])
        self.assertIn("3份", intent["text"])
        mid = self.next_turn(intent)
        with self.assertRaisesRegex(cards.Error, "already_sent"):
            self.write(updated)
        self.assertEqual((await self.invoke(dict(TICKET, replace=True), mid))["status"], "success")
        self.store.finish("a", mid, status="completed", text="好啦")
        self.assertEqual(self.store.notification("a", mid)["message"]["meta"]["card_refresh"], [2])
        self.assertEqual(self.read()[0]["spec"]["title"], "出锅啦")
        with self.assertRaisesRegex(cards.Error, "changed"):
            self.write(updated, STATE)
        with self.store.db() as db:
            db.execute("DELETE FROM messages WHERE id=4")
        self.assertEqual(self.read()[0]["state"], STATE)

    async def test_concurrent_edit_wins_over_late_replacement(self):
        old = self.write(await self.complete(), STATE)
        mid = self.next_turn(self.write(old))
        self.assertEqual((await self.invoke(dict(TICKET, replace=True), mid))["status"], "success")
        self.write(old, ["饭团", 1, [], "换一个"])
        self.store.finish("a", mid, status="completed", text="好啦")
        self.assertEqual(self.read()[0]["state"][0], "饭团")
        self.assertEqual(self.read(4)[0]["spec"]["title"], "出锅啦")

    async def test_forks_scoped_and_deletion_purges_state(self):
        card = self.write(await self.complete(), STATE)
        self.assertFalse(self.read(sid="b"))
        with self.assertRaisesRegex(cards.Error, "missing"):
            self.write(card, STATE, "b")
        authority = WebSessionProviderAuthority(FakeLegacy({"sessions":[{"id":"a","title":"厨房","provider":"api"}],"active_session":"a"}))
        fork = fork_conversation(authority, "a", dict(request_id=str(uuid.uuid4()), message_id=2, mode="branch"), relay_db=str(self.path))
        sid = fork["created"]["id"]
        copied = self.read(4, sid)[0]
        self.assertEqual(copied["state"], STATE)
        self.write(copied, ["饭团", 1, [], "新分支"], sid)
        self.assertEqual(self.read()[0]["state"], STATE)
        with self.store.db() as db:
            db.execute("UPDATE messages SET meta=json_set(meta,'$.web_deleted',1) WHERE id=2")
            self.assertFalse(db.execute("SELECT 1 FROM gt_card_view WHERE mid=2").fetchone())
        self.assertFalse(self.read())
        self.assertEqual(self.read(4, sid)[0]["state"][0], "饭团")

    async def test_reject_scripts_malformed_overflow_and_unsubmitted_replacement(self):
        for spec in (dict(MENU, script="alert()"), dict(MENU, open="http://bad.invalid"),
                     dict(MENU, items=[dict(kind="html", label="raw")]), dict(MENU, replace=True),
                     dict(MENU, submit="ok\nunexpected"), dict(MENU, items=[dict(kind="range",label="x",step=0)])):
            self.assertEqual((await self.invoke(spec))["status"], "error")
        card = await self.complete()
        for state in (["<unknown>", 1, [], ""], [None, 6, [], ""], [None, 1, ["芝麻","芝麻"], ""],
                      [None, 1, [], "a"*321], [None, True, [], ""], []):
            with self.assertRaises(cards.Error):
                self.write(card, state)

    async def test_multiple_local_cards_interrupted_and_cancelled(self):
        for slot in ("one","two","three"):
            self.assertEqual((await self.invoke(dict(TICKET, id=slot)))["status"], "success")
        self.assertEqual((await self.invoke(dict(TICKET, id="four")))["error"], "card_limit")
        self.store.finish("a", 1, status="interrupted", text="停")
        self.assertEqual(self.read(), [])

    async def test_auth_and_drawing_bounds(self):
        self.assertEqual((await self.invoke(dict(title="涂鸦",items=[dict(kind="draw",label="画一画")])))["status"], "success")
        self.store.finish("a", 1, status="completed", text="试试")
        card = self.read()[0]
        self.assertEqual(self.write(card, [[[1, 222, 345]]])["rev"], 1)
        for state in ([[[2, 1001, 45]]], [[[5, 20, 20]]], [[[0, 2]]]):
            with self.assertRaises(cards.Error):
                self.write(self.read()[0], state)
        with self.assertRaisesRegex(cards.Error, "local_only"):
            self.write(self.read()[0])
        app = FastAPI()
        cards.install(SimpleNamespace(app=app, DB_PATH=self.path, check_auth=lambda req:None))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="https://test") as client:
            data = dict(op="read", sid="a", ids=[2])
            self.assertEqual((await client.post("/app/cards",json=data)).status_code,401)
            client.headers["Authorization"]="Bearer synthetic"
            r=await client.post("/app/cards",json=data)
            self.assertIn("no-store",r.headers["Cache-Control"])
            self.assertEqual(r.json()["cards"][0]["state"],[[[1,222,345]]])
            self.assertEqual((await client.post("/app/cards",json=dict(data, x="s"*61000))).status_code,413)

    async def test_codex(self):
        gen = self.path.with_name("jobs.db")
        jobs.initialize(gen)
        jobs.pin_session(
            gen,
            api_session="a",
            model="fixture",
            model_provider="openai",
            reasoning_effort=None,
            persona_hash=cards.digest("fixture"),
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
        listing = await manager.handle({
            "threadId": "t", "turnId": "r", "callId": secrets.token_hex(8),
            "tool": "guiting_plugin_list", "arguments": {},
        })
        self.assertTrue(listing["success"])
        self.assertIn(cards.definition(), json.loads(listing["contentItems"][0]["text"])["tools"])

        async def invoke(args, thread="t"):
            return await manager.handle(
                {
                    "threadId": thread,
                    "turnId": "r",
                    "callId": secrets.token_hex(8),
                    "tool": "guiting_plugin_call",
                    "arguments": {"name": cards.NAME, "arguments": args},
                }
            )

        self.assertFalse((await invoke(MENU, "other"))["success"])
        self.assertTrue((await invoke(MENU))["success"])
        args = dict(callback_identity="codex-callback-1", generation_id="codex-gen-1",
                    client_message_id="codex-client-1", api_session="a", reply_to=1,
                    text="选一下吧", ts="2026-12-28T12:00:00+00:00")
        result = codex_web_completion.complete_codex_web_generation(self.path, **args)
        self.assertEqual(result["message"]["meta"]["interactive_cards"], ["main"])
        self.assertTrue(codex_web_completion.complete_codex_web_generation(self.path, **args)["duplicate"])
        self.assertEqual(self.write(self.read()[0], STATE)["state"], STATE)

