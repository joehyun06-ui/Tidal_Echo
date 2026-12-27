"""No production credentials, books or generation. Both live tool dispatch paths are exercised."""
import base64
import json
import sqlite3
import tempfile
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI, HTTPException

from backend import web_tasogare as shelf, tasogare_worker as auto
from backend import web_mcp_chat as mcp, codex_mcp_chat, codex_generation_store as jobs
from backend.tests import test_web_journal as journal
from backend.tests.test_night_ferry import integration


class Reading(IsolatedAsyncioTestCase):
    turn = journal.Journal.turn

    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "relay.db"
        self.clock = shelf.shared.now()
        self.enterContext(patch.object(shelf.shared, "now", side_effect=lambda: self.clock))
        self.calls = []
        self.note = {"id": "n1", "paragraph_id": 1, "text": "A garden", "type": "highlight", "author": "reader",
                     "created_at": (self.clock + timedelta(seconds=1)).isoformat()}
        self.notes = [self.note]
        self.books = [{"id": "abc", "annotation_count": 1, "title": "A book", "progress": {"page": 2}}]
        self.vocab = [{"id": "v", "word": "garden", "note": "my note"}]
        self.page = {"page": 2, "paragraphs": [{"id": 1, "text": "A garden path."}]}
        self.upstream = self.enterContext(patch.object(shelf, "request", side_effect=self.request))
        self.model = AsyncMock(return_value={"outcome": "success", "text": '{"text":"Hello there"}'})
        self.legacy = SimpleNamespace(RELAY_DB=self.path, run_model=self.model)
        self.worker = auto.Worker(self.legacy, integration("api"), None, None)

        def auth(req):
            if req.headers.get("authorization") != "Bearer owner":
                raise HTTPException(401)

        app = FastAPI()
        shelf.install_relay(SimpleNamespace(app=app, DB_PATH=self.path, check_auth=auth))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                                  base_url="https://relay", headers={"authorization": "Bearer owner"}))

    async def request(self, key, path, method="GET", body=None, **kw):
        self.assertEqual(key, "only-test-credential")
        self.calls.append((method, path, body))
        if method == "POST" and path == "/upload-book":
            name, mode, handle = kw["upload"]
            headers, content = shelf.multipart(name, mode, handle)
            payload = b"".join([part async for part in content])
            self.assertIn(b"filename*=UTF-8''%E6%97%A5%E8%90%BD.txt", payload)
            self.assertEqual(len(payload), int(headers["Content-Length"]))
            return {"ok": True, "size": handle.tell()}
        if method in ("POST", "PUT"):
            return {**body, "id": "fixture"}
        return {"/books": self.books, "/books/abc": self.books[0], "/books/abc/annotations": self.notes,
                "/books/abc/vocab": self.vocab, "/books/abc/pages/2": self.page,
                "/books/abc/page-for/1": {"page": 2}, "/books/abc/pdf": (b"%PDF-", 5)}[path]

    async def post(self, op, expected=200, **kwargs):
        response = await self.client.post("/app/tasogare", json=dict(op=op, **kwargs))
        self.assertEqual(response.status_code, expected, response.text[:200])
        self.assertIn("no-store", response.headers["cache-control"])
        self.assertNotIn("only-test-credential", response.text)
        return response.json()

    async def pair(self):
        await self.post("connect", rev=0, key="only-test-credential")

    async def enable(self, provider="api"):
        await self.post("auto", rev=1, enabled=True, provider=provider, sid="a")
        self.clock += timedelta(minutes=1)

    async def test_pair_and_revoke(self):
        self.assertEqual((await self.client.post("/app/tasogare", headers={"Authorization": "Bearer other"},
            json={"op": "status"})).status_code, 401)
        self.assertFalse((await self.post("status"))["connected"])
        await self.pair()
        self.assertFalse((await self.post("status"))["auto"])
        for path in self.path.parent.glob("*"):
            self.assertNotIn(b"only-test-credential", path.read_bytes())
        req = dict(method="GET", path="/books", body=None, rev=1, offset=None)
        self.assertEqual((await self.post("reader", **req))["data"], self.books)
        await self.post("disconnect", rev=0, expected=409)
        await self.post("disconnect", rev=1)
        await self.post("reader", expected=409, **req)
        self.assertFalse((await self.post("status"))["auto"])
        self.assertEqual(len(self.calls), 2)

    async def test_boundary_and_pdf(self):
        await self.pair()
        req = dict(method="GET", rev=1, body=None, offset=None)
        for path in ("//example.org/books", "/books/../upload", "/books?key=x", "/books/abc/search?q=t&key=x",
                     "/books/ab%2fcd", "/reindex", "/books/abc/pdf", "/books/abc/annotations?a=b"):
            await self.post("reader", **req, path=path, expected=400)
        await self.post("reader", method="POST", path="/books/abc/annotations", rev=1,
                        body={"author": "other"}, offset=None, expected=400)
        self.assertEqual(len(self.calls), 1)
        pdf = await self.client.post("/app/tasogare", json={**req, "op": "reader", "path": "/books/abc/pdf", "offset": 0})
        self.assertEqual(pdf.content, b"%PDF-")
        self.assertIn("no-store", pdf.headers["cache-control"])

    async def test_upload_sequence_and_size(self):
        await self.pair()
        data = dict(rev=1, mode="reflow", name="../book.txt", size=shelf.CHUNK+2, upload="", offset=0,
                    chunk=base64.b64encode(b"a"*shelf.CHUNK).decode())
        await self.post("upload", expected=400, **data)
        data["name"] = "日落.txt"
        upload = (await self.post("upload", **data))["data"]
        data.update(offset=shelf.CHUNK, upload=upload["upload"], chunk="YWI=")
        self.assertEqual((await self.post("upload", **data))["data"]["size"], data["size"])
        await self.post("upload", expected=409, **data)

    async def test_api_turn_and_anchors(self):
        self.turn("【黄昏共读】\n> 帮我写批注\n聊聊看")
        async def call(action, **args):
            return json.loads(await tool.invoke("tasogare", dict(action=action, book_id="abc", **args)))
        tool = mcp.prepare(self.path, "a", 1)
        self.assertIn("tasogare", [x["name"] for x in tool.definitions()])
        self.assertEqual((await call("list_books"))["error"], "unpaired")
        await self.pair()
        tool = mcp.prepare(self.path, "a", 1)
        self.assertEqual((await call("write_comment", text="test"))["error"], "request_required")
        self.turn("黄昏共读，帮我划线、写批注并给生词补释义")
        tool = mcp.prepare(self.path, "a", 1)
        params = dict(paragraph_id=1, page=2, quote="A garden")
        self.assertEqual((await call("highlight_text", **params))["error"], "read_page_first")
        self.assertEqual((await call("read_pages", page=2))["data"], self.page)
        self.assertEqual((await call("highlight_text", **{**params, "quote": "missing"}))["error"], "quote_mismatch")
        self.assertEqual((await call("highlight_text", **params))["data"]["author"], shelf.AUTHOR)
        self.assertEqual((await call("highlight_text", **params))["error"], "already_requested")
        await call("read_annotations")
        self.assertEqual((await call("write_comment", highlight_id="n1", text="你好"))["data"]["highlight_id"], "n1")
        await call("read_vocab")
        self.assertIn("my note", (await call("annotate_vocab", vocab_id="v", text="花园"))["data"]["note"])
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE api_web_generations SET status='completed'")
        self.assertEqual((await call("list_books"))["error"], "stale")

    async def test_context_exclusions(self):
        for kw in ({"private": True}, {"world": True}, {"synthetic": True}, {"autonomous": True}):
            self.turn("黄昏共读", **kw)
            self.assertFalse(getattr(mcp.prepare(self.path, "a", 1), "dusk", None))
        self.turn("明天吃什么")
        self.assertFalse(getattr(mcp.prepare(self.path, "a", 1), "dusk", None))

    async def test_auto_new_activity_once_and_cancellation(self):
        await self.pair()
        self.calls.clear()
        await self.worker.tick()
        self.assertFalse(self.calls)
        await self.enable()
        await self.worker.tick()
        await self.worker.tick()
        self.model.assert_awaited_once()
        self.assertEqual([c[2]["highlight_id"] for c in self.calls if c[0] == "POST"], ["n1"])
        self.clock += timedelta(days=1)
        await self.worker.tick()
        self.assertEqual(self.model.await_count, 1)
        self.note["created_at"] = self.clock.isoformat()
        async def stop(*a, **kw):
            await self.post("auto", rev=2, enabled=False, provider="", sid="")
            return {"outcome": "success", "text": '{"text":"Skip"}'}
        self.model.side_effect = stop
        with self.assertRaisesRegex(shelf.Error, "changed"):
            await self.worker.tick()
        self.assertEqual(len([c for c in self.calls if c[0]=="POST"]), 1)

    async def test_codex_auto_no_fallback(self):
        await self.pair()
        await self.enable("codex")
        native = auto.Worker(self.legacy, integration("codex"), SimpleNamespace(
            generation_enabled=True, config=SimpleNamespace(store_path="native")), None)
        with patch("backend.web_codex_fork._pin"), patch.object(auto.web_codex_rewrite, "generate",
                    new=AsyncMock(return_value={"outcome": "success", "text": '{"text":"A garden."}'})) as model:
            await native.tick()
            model.assert_awaited_once()
        self.model.assert_not_awaited()
        self.assertEqual(self.calls[-1][2]["author"], shelf.AUTHOR)

    async def test_codex_requires_originating_thread(self):
        await self.pair()
        self.turn("黄昏共读，请读这一页，帮我写批注")
        gen = self.path.with_name("native.db")
        jobs.initialize(gen)
        jobs.pin_session(gen, api_session="a", model="fixture", model_provider="openai",
                         reasoning_effort=None, persona_hash="a"*64)
        jobs.enqueue_job(gen, api_session="a", canonical_message_id=1, input_digest="a"*64,
                         generation_id="codex-gen-1", client_message_id="client-1", callback_identity="callback-1")
        job = jobs.claim_next_job(gen)
        args = dict(job_id=job["id"], thread_attempt_id="try", cwd=str(self.path.parent))
        jobs.begin_thread_dispatch(gen, **args)
        jobs.bind_session_thread(gen, **args, thread_id="t")
        jobs.begin_turn_dispatch(gen, job_id=job["id"])
        jobs.record_turn_started(gen, job_id=job["id"], turn_id="r")
        manager = codex_mcp_chat.Manager(self.path, gen)
        manager.record_thread("thread/start", {}, {"thread": {"id": "t"}})
        await manager.begin(job)
        self.addAsyncCleanup(manager.finish)
        async def call(thread, action, **kw):
            return await manager.handle({"threadId": thread, "turnId": "r", "callId": shelf.shared.uid(),
                "tool": "guiting_plugin_call", "arguments": {"name": "tasogare",
                "arguments": dict(action=action, book_id="abc", page=2, **kw)}})
        self.assertFalse((await call("other", "read_pages"))["success"])
        self.assertTrue((await call("t", "read_pages"))["success"])
        self.assertTrue((await call("t", "write_comment", paragraph_id=1, quote="garden", text="Hello"))["success"])
        self.assertEqual(self.calls[-1][2]["author"], shelf.AUTHOR)
