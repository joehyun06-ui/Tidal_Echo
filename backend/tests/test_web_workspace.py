"""A disposable relay, fake model calls and a real archive. Never reads the user's files."""
import asyncio
import hashlib
import io
import json
import secrets
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI, HTTPException

from backend import codex_generation_store as jobs, codex_mcp_chat as native
from backend import web_mcp_chat as mcp, web_workspace as d, workspace_worker as worker
from backend.tests import test_web_journal as jt


class Workspace(unittest.IsolatedAsyncioTestCase):
    turn = jt.Journal.turn

    async def asyncSetUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "relay.db"
        app = FastAPI()

        def auth(req):
            if req.headers.get("authorization") != "Bearer fixture":
                raise HTTPException(401)

        d.install(SimpleNamespace(app=app, DB_PATH=self.path, check_auth=auth))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://local",
            headers={"Authorization": "Bearer fixture"}))
        self.provider = "api"
        self.model = AsyncMock(return_value={"outcome": "success", "text": "模拟成果"})
        self.native = self.enterContext(patch("backend.web_codex_rewrite.generate", new_callable=AsyncMock))
        self.native.return_value = self.model.return_value
        authority = SimpleNamespace(row_for_session=lambda sid: dict(provider=self.provider),
                                    provider_for_session=lambda sid: self.provider)
        self.worker = worker.Worker(SimpleNamespace(RELAY_DB=self.path, run_model=self.model),
                                    SimpleNamespace(_session_lock=threading.RLock(), session_authority=authority),
                                    SimpleNamespace(generation_enabled=True), None)
        self.pid, self.rev = "", 0

    async def post(self, op, code=200, **more):
        data = {"op": op, "id": self.pid, "sid": "a"}
        if op not in ("create", "read", "file", "download"):
            data["rev"] = self.rev
        r = await self.client.post("/app/workspace", json={**data, **more})
        self.assertEqual(r.status_code, code, r.content[:160])
        self.assertIn("no-store", r.headers["cache-control"])
        if code != 200:
            return r.json()["error"]
        if op == "download":
            self.assertIn("attachment", r.headers["content-disposition"])
            self.assertEqual(r.headers["x-content-type-options"], "nosniff")
            return r.content
        state = r.json()["state"]
        if p := state.get("current"):
            self.pid, self.rev = p["id"], p["rev"]
        return state

    async def create(self, title="模拟计划"):
        await self.post("create", id="", title=title, brief="目标")

    async def save(self, name="计划.md", body="一\n二"):
        p = (await self.post("save", name=name, file="", text=body))["current"]
        return p["files"][0]["id"]

    async def start(self, files=(), bundle=False, **args):
        self.ticket = d.new_id()
        return await self.post("start", ticket=self.ticket, provider="" if bundle else self.provider,
                               kind="bundle" if bundle else "draft", prompt="" if bundle else "汇总",
                               files=list(files), **args)

    async def control(self, op, code=200):
        return (await self.post(op, code, ticket=self.ticket))

    async def latest(self):
        return (await self.post("read"))["current"]["jobs"][0]

    async def test_auth_and_request_limits(self):
        for header in ("", "Bearer wrong"):
            r = await self.client.post("/app/workspace", json={"op": "notice"}, headers={"Authorization": header})
            self.assertEqual(r.status_code, 401)
        for url, body, status in [("/app/workspace?token=bad", {}, 400),
                                  ("/app/workspace", {"op": "notice", "code": "x"}, 400),
                                  ("/app/workspace", {"blob": "a"*390000}, 413)]:
            r = await self.client.post(url, json=body)
            self.assertEqual(r.status_code, status)
        self.assertFalse(self.path.exists())

    async def test_flat_files_edits_download_and_devices(self):
        await self.create()
        for bad in ("../x.md", "/x.json", "C:\\x.csv", "CON.txt", "bin.exe", "x.svg", "a.md\u202e.txt", ".env"):
            await self.post("save", 400, name=bad, file="", text="x")
        fid = await self.save("项目 A.md", "原始\r\n文本")
        self.assertEqual((await self.post("file", file=fid))["text"], "原始\n文本")
        await self.post("save", 409, file="", name="项目 a.md", text="")
        await self.post("save", 400, file="", name="x.json", text="x"*60001)
        await self.post("save", file=fid, name="新的.txt", text="<script>数据</script>")
        await self.post("remove", 409, rev=self.rev-1, file=fid)
        self.assertIn("数据".encode(), await self.post("download", file=fid))
        await self.post("edit", title="重新命名", brief="新计划")
        await self.post("remove", file=fid)
        await self.post("download", 404, file=fid)
        self.assertEqual((await self.post("read"))["current"]["title"], "重新命名")

    async def test_grants_revoked_and_messages_already_sent(self):
        await self.create()
        self.turn("读项目")
        self.assertIsNone(mcp.prepare(self.path, "a", 1).workspace)
        await self.post("share", token="", enabled=True)
        self.assertIsNone(mcp.prepare(self.path, "a", 1).workspace)
        self.assertEqual((await self.post("read", sid="b"))["linked"], "")

    async def test_other_project_and_cascade(self):
        await self.create()
        fid = await self.save()
        first = self.pid
        old = (await self.post("share", token="", enabled=True))["token"]
        await self.create("另外")
        await self.post("file", 404, file=fid)
        await self.post("share", 409, token="", enabled=True)
        await self.post("share", token=old, enabled=True)
        other = self.pid
        self.assertEqual((await self.post("delete"))["linked"], "")
        await self.post("read", 404, id=other)
        self.assertEqual((await self.post("read", id=first))["current"]["grants"], 0)
        await self.post("delete")
        with d.transaction(self.path) as (db, _):
            self.assertEqual(db.execute("SELECT count(*) FROM desk_files").fetchone()[0], 0)

    async def test_api_capability_only_selected_project(self):
        await self.create("隔离")
        await self.save("另一份.md", "不能暴露")
        await self.create()
        fid = await self.save()
        await self.post("share", token="", enabled=True)
        self.turn("读项目并保存到工作区")
        c = mcp.prepare(self.path, "a", 1)
        self.assertIn(d.NAME, [x["name"] for x in c.definitions()])
        listing = await c.invoke(d.NAME, {"action": "inspect"})
        self.assertIn("计划.md", listing)
        self.assertNotIn("另一份", listing)
        self.assertIn("一", await c.invoke(d.NAME, {"action": "read", "file": fid, "offset": 0}))
        self.assertIn("error", await c.invoke(d.NAME, {"action": "delete"}))
        save = {"action": "save", "name": "答案.md", "text": "结论"}
        self.assertIn("success", await c.invoke(d.NAME, save))
        self.assertIn("already_saved", await c.invoke(d.NAME, save))
        await self.post("read")
        await self.post("revoke")
        await self.post("share", token="", enabled=True)
        self.assertIn("revoked", await c.invoke(d.NAME, {"action": "inspect"}))

    async def test_chat_denials(self):
        await self.create()
        await self.post("share", token="", enabled=True)
        self.turn("你好")
        c = mcp.prepare(self.path, "a", 1)
        self.assertIn("ask_first", await c.invoke(d.NAME, {"action": "inspect"}))
        self.turn("不要保存到项目")
        self.assertIn("ask_first", await c.invoke(d.NAME, {"action": "save", "name": "a.md", "text": "b"}))
        for meta in [{"private": True}, {"world": 1}, {"synthetic": True}]:
            self.turn("看看项目", **meta)
            self.assertIsNone(getattr(mcp.prepare(self.path, "a", 1), "workspace", None))

    async def test_codex_chat_thread_guard(self):
        await self.create()
        await self.post("share", token="", enabled=True)
        self.turn("读一下项目")
        manager, invoke = await self.codex_tools()
        self.assertFalse((await invoke({"action": "inspect"}, "other"))["success"])
        result = await invoke({"action": "inspect"})
        self.assertTrue(result["success"])
        self.assertIn("模拟计划", str(result))

    async def codex_tools(self):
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

        return manager, invoke

    async def test_bundle_pause_restart_resume_and_notice(self):
        await self.create()
        a, b = await self.save(), await self.save("b.txt", "BBB")
        await self.start([a, b], bundle=True)
        await self.worker.tick()
        await self.control("pause")
        self.assertEqual((await self.latest())["step"], 1)
        await self.post("remove", 409, file=a)
        await self.post("delete", 409)
        await self.worker.tick()
        self.assertEqual((await self.latest())["step"], 1)
        await self.control("resume")
        for _ in range(3):
            worker.step(self.path)
        j = await self.latest()
        self.assertEqual(j["state"], "done")
        self.assertEqual(d.notice(self.path)["unread"], 1)
        await self.control("seen")
        self.assertEqual(d.notice(self.path)["unread"], 0)
        with zipfile.ZipFile(io.BytesIO(await self.post("download", file=j["output"]))) as z:
            self.assertEqual(z.read("files/b.txt"), b"BBB")
            self.assertEqual(json.loads(z.read("manifest.json"))[0]["sha256"],
                             hashlib.sha256("一\n二".encode()).hexdigest())
        await self.post("file", 400, file=j["output"])
        self.model.assert_not_awaited()
        self.native.assert_not_awaited()

    async def test_api_inputs_explicit_and_ticket_single_use(self):
        await self.create()
        a = await self.save()
        await self.save("private.txt", "不共享")
        await self.start([a])
        await self.worker.tick()
        await asyncio.gather(self.worker.tick(), self.worker.tick())
        await self.worker.tick()
        self.model.assert_awaited_once()
        self.assertNotIn("不共享", str(self.model.await_args))
        self.assertIn("计划.md", str(self.model.await_args))
        self.assertFalse(self.model.await_args.kwargs["allow_fallback"])
        self.assertTrue(self.model.await_args.kwargs["rewrite"])
        j = await self.latest()
        self.assertEqual((await self.post("file", file=j["output"]))["text"], "模拟成果")
        await self.post("start", 409, ticket=self.ticket, kind="draft", prompt="汇总", provider="api", files=[])

    async def test_limits(self):
        await self.create()
        fid = await self.save(body="字"*24001)
        await self.start([fid], code=413)
        await self.start([fid, fid], bundle=True, code=400)
        await self.start([], bundle=True, code=400)
        await self.start()
        await self.start(code=409)
        self.model.assert_not_awaited()

    async def test_provider_change_and_no_silent_retry(self):
        await self.create()
        await self.start()
        self.provider = "codex"
        await self.worker.tick()
        self.assertEqual((await self.latest())["reason"], "session")
        self.model.assert_not_awaited()
        await self.start()
        self.native.side_effect = TimeoutError("sensitive details")
        for _ in range(3):
            await self.worker.tick()
        self.native.assert_awaited_once()
        self.assertEqual((await self.latest())["reason"], "timeout")
        self.assertNotIn("sensitive details", str(await self.latest()))

    async def test_cancel_during_model(self):
        await self.create()
        await self.start()

        async def cancel(*a, **kw):
            await self.control("cancel")
            return {"outcome": "success", "text": "expired"}

        self.model.side_effect = cancel
        await self.worker.tick()
        self.assertEqual((await self.latest())["state"], "cancelled")
        self.assertEqual((await self.post("read"))["current"]["files"], [])
        await self.control("resume", 409)

    async def test_codex_pause_in_flight_then_resume_without_billing_twice(self):
        self.provider = "codex"
        await self.create()
        await self.start()

        async def pause(*_):
            await self.control("pause")
            self.assertEqual((await self.latest())["state"], "pausing")
            return {"outcome": "success", "text": "only once"}

        self.native.side_effect = pause
        await self.worker.tick()
        self.assertEqual((await self.latest())["state"], "paused")
        self.assertNotIn("only once", str(await self.post("read")))
        await self.control("resume")
        await self.worker.tick()
        self.assertEqual((await self.latest())["state"], "done")
        self.native.assert_awaited_once()
        self.model.assert_not_awaited()

    async def test_crash_during_paid_stage_fails_closed(self):
        await self.create()
        await self.start()
        self.assertIsNotNone(worker.step(self.path))
        with d.transaction(self.path) as (db, _):
            db.execute("UPDATE desk_jobs SET updated=0")
        await self.worker.tick()
        self.assertEqual((await self.latest())["reason"], "interrupted")
        self.model.assert_not_awaited()
