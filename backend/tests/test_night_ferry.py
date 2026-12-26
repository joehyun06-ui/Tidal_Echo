"""Synthetic owner + provider fixtures. No account, public posts, or external calls."""
import asyncio
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path
from threading import RLock
from types import SimpleNamespace
from unittest.mock import patch, AsyncMock

import httpx
from fastapi import FastAPI, HTTPException
from PIL import Image

from backend import night_ferry as nf, night_ferry_worker as worker, night_ferry_images as art
from backend import web_mcp_chat as mcp, codex_mcp_chat, codex_generation_store as jobs
from backend.tests import test_trace_inline_native as native, test_web_journal as book

DRAFT = {"title": "水线", "body": "海水为什么每天涨落？" * 12 + "\n\n【图：潮水 | 横向海景】\n\n水线在退。",
         "topic": "海洋", "background": "海浪", "note": "看那道光。"}
RESPONSES = [DRAFT, {"queries": ["tide", "ocean waves"]},
             {"pick": 1, "caption": "潮汐"}, {"approve": True, "caption": "岸边的潮水", "note": "水线在这儿。"}]


def jpeg():
    stream = io.BytesIO()
    Image.new("RGB", (900, 520), (33, 72, 114)).save(stream, "JPEG")
    return stream.getvalue()


def candidate(n=1):
    return {"title": "File:Wave%d.jpg" % n, "author": "Test", "license": "CC BY 4.0",
            "description": "Caption", "source_url": "https://commons.wikimedia.org/wiki/File:Wave.jpg"}


async def candidates(self, terms, seen):
    return [(candidate(), *art.render(jpeg()))]


def integration(provider):
    auth = SimpleNamespace(row_for_session=lambda s: dict(provider=provider), provider_for_session=lambda s: provider)
    return SimpleNamespace(session_authority=auth, _session_lock=RLock())


def command(provider="api", op="write", sid="a"):
    return dict(op=op, provider=provider, sid=sid, night=nf.tonight(), request=nf.uid())


class Ferry(unittest.IsolatedAsyncioTestCase):
    turn = book.Journal.turn

    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "relay.db"
        self.clock = datetime(2026, 12, 27, 22, 10, tzinfo=nf.TZ)
        self.enterContext(patch.object(nf, "now", side_effect=lambda: self.clock))
        self.enterContext(patch.object(art.Commons, "candidates", candidates))
        self.calls = []
        self.results = RESPONSES.copy()

        async def generate(messages, **kw):
            self.calls.append((messages, kw))
            return dict(outcome="success", text=json.dumps(self.results.pop(0)))

        self.legacy = SimpleNamespace(RELAY_DB=self.path, run_model=generate)
        self.worker = worker.Worker(self.legacy, integration("api"), None, None)

    def send(self, op, **kw):
        return nf.owner(self.path, dict(op=op, **kw))

    def items(self):
        return self.send("list", limit=60, before="")["entries"]

    def auto(self, enabled=True, rev=0):
        return self.send("auto", sid="a", provider="api", enabled=enabled, rev=rev)

    async def test_default_off_timezone_and_persistent_opt_in(self):
        self.assertFalse(self.send("status")["auto"])
        await self.worker.tick()
        self.assertFalse(self.calls)
        self.clock = self.clock.replace(hour=20)
        self.auto()
        with self.assertRaisesRegex(nf.Error, "changed"):
            self.auto(False, 0)
        await self.worker.tick()
        self.assertFalse(self.calls)
        self.clock = self.clock.replace(hour=21)
        await self.worker.tick()
        self.clock = self.clock.replace(day=28, hour=5)
        await self.worker.tick()
        self.assertEqual(self.send("status")["job"]["state"], "ready")
        self.clock = self.clock.replace(hour=6)
        self.assertIsNone(self.send("status")["job"])
        await self.worker.tick()
        self.assertEqual(len(self.calls), 4)
        self.auto(False, 1)
        self.clock = self.clock.replace(hour=22)
        await self.worker.tick()
        self.assertEqual(len(self.items()), 1)

    async def test_disable_during_auto_prevents_later_calls_or_publish(self):
        self.auto()
        async def disable(*a, **kw):
            self.auto(False, 1)
            return dict(outcome="success", text=json.dumps(DRAFT))
        self.legacy.run_model = AsyncMock(side_effect=disable)
        await self.worker.tick()
        self.assertEqual(self.legacy.run_model.await_count, 1)
        self.assertEqual(self.send("status")["job"]["state"], "cancelled")
        self.assertFalse(self.items())

    async def test_cancel_discards_incomplete_auto_artwork(self):
        self.auto()
        task = worker.claim(self.path)
        worker.save_draft(self.path, task, nf.article(DRAFT))
        worker.photos(self.path, task, (1, {"file": "old"}, jpeg()))
        self.auto(False, 1)
        self.send(**command())
        new = worker.claim(self.path)
        self.assertFalse(worker.photos(self.path, new))
        self.assertIsNone(new["draft"])
        with self.assertRaises(nf.Error):
            worker.photos(self.path, task, (1, {"file": "late"}, jpeg()))

    async def test_lifespan_processes_manual_request_and_shuts_down(self):
        app = FastAPI()
        worker.install_loop(app, self.legacy, integration("api"), None, None)
        self.send(**command())
        async with app.router.lifespan_context(app):
            async with asyncio.timeout(20):
                while not self.items():
                    await asyncio.sleep(.05)
        self.assertEqual(self.items()[0]["title"], DRAFT["title"])
        self.assertEqual(len(self.calls), 4)
        self.assertFalse(self.send("status")["auto"])

    async def test_authenticated_api_all_steps_and_deduplication(self):
        app = FastAPI()
        def auth(req):
            if req.headers["authorization"] != "Bearer owner":
                raise HTTPException(401)
        nf.install_relay(SimpleNamespace(app=app, check_auth=auth, DB_PATH=self.path))
        url = "/app/night-ferry"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local",
                trust_env=False) as c:
            for headers in ({}, {"Authorization":"Bearer other"}):
                denied = await c.post(url+"?token=owner", headers=headers, json={"op":"status"})
                self.assertEqual(denied.status_code, 401)
            c.headers["Authorization"] = "Bearer owner"
            wish = (await c.post(url, json=dict(op="wish", name="潮汐"))).json()["entry"]
            self.results[0] = dict(DRAFT, wish_id=wish["id"])
            self.send("theme", text="海洋")
            req = command()
            res = await c.post(url, json=req)
            self.assertEqual(res.json()["job"]["state"], "queued")
            self.assertEqual((await c.post(url, json=req)).json()["job"], res.json()["job"])
            self.assertEqual((await c.post(url, json=command("codex"))).status_code, 409)
            await asyncio.gather(self.worker.tick(), self.worker.tick())
            self.assertEqual(len(self.calls), 4)
            self.assertIn("潮汐", self.calls[0][0][1]["content"])
            for i in (2, 3):
                content = self.calls[i][0][-1]["content"]
                self.assertTrue(content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,"))
                self.assertFalse(self.calls[i][1]["allow_fallback"])
            r = await c.post(url, json=dict(op="list", before="", limit=1))
            data = r.json()
            self.assertIn("no-store", r.headers["cache-control"])
            self.assertTrue(data["wishes"][0]["done_at"])
            item, = data["entries"]
            self.assertEqual(item["images"][0]["caption"], "岸边的潮水")
            self.assertIn("CC BY 4.0", item["images"][0]["credit"])
            self.assertNotIn("base64", r.text)
            image = await c.post(url, json=dict(op="image", id=item["id"], n=1))
            self.assertEqual(image.headers["content-type"], "image/jpeg")
            self.assertIn("no-store", image.headers["cache-control"])
            self.assertEqual(Image.open(io.BytesIO(image.content)).size, (900,520))
            self.assertEqual((await c.post(url, json=dict(op="log", who="writer", text="X", entry_id=item["id"]))).status_code,400)
            note = self.send("log", entry_id=item["id"], text="船到哪里了？")["log"]
            self.assertEqual(note["who"], "reader")
            self.send("remove_log", id=note["id"])
            self.assertFalse(self.items()[0]["log"])
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("UPDATE web_relationship SET relationship_id=?", (nf.uid(),))
            self.assertFalse(self.items())
            self.assertEqual((await c.post(url, json=dict(op="image",id=item["id"],n=1))).status_code, 404)

    async def test_partial_retry_only_missing_artwork_and_overlapping_log(self):
        self.send(**command())
        with patch.object(art.Commons, "candidates", AsyncMock(return_value=[])):
            await self.worker.tick()
        original, = self.items()
        self.assertEqual(original["image_status"], "partial")
        self.send(**command(op="retry"))
        self.send("log",entry_id=original["id"],text="看到海了")
        self.assertEqual(self.items()[0]["id"], original["id"])
        self.results = RESPONSES[1:]
        await self.worker.tick()
        done, = self.items()
        self.assertEqual(done["image_status"], "ready")
        self.assertEqual(done["body"], original["body"])
        self.assertEqual(len(self.calls), 5)
        self.assertEqual(done["log"][0]["text"], "看到海了")
        self.clock = self.clock.replace(day=28)
        self.results = [dict(DRAFT,reply="我也看见了。"), *RESPONSES[1:]]
        self.send(**command())
        await self.worker.tick()
        self.assertIn("看到海了", self.calls[5][0][1]["content"])
        reply = self.items()[-1]["log"][-1]
        self.assertEqual(reply["who"], "writer")
        with self.assertRaises(nf.Error):
            self.send("remove_log",id=reply["id"])

    async def test_mismatch_no_fallback_and_malformed_draft_not_published(self):
        self.send(**command("codex"))
        await self.worker.tick()
        self.assertFalse(self.calls)
        self.assertEqual(self.send("status")["job"]["error"], "session")
        self.results = [{"body":"x"}]
        self.send(**command())
        await self.worker.tick()
        self.assertEqual(self.send("status")["job"]["state"], "failed")
        self.assertFalse(self.items())

    async def test_chat_request_only_and_session_guard(self):
        self.turn("不要写夜航船")
        tool = mcp.prepare(self.path, "a", 1)
        self.assertTrue(any(t["name"]==nf.NAME for t in tool.definitions()))
        write = dict(DRAFT,action="write")
        self.assertEqual(json.loads(await tool.invoke(nf.NAME,write))["error"], "request_required")
        for prompt in ("今天先不写夜航船", "夜航船写好了吗", "你在夜航船写了什么"):
            self.turn(prompt)
            ctx = mcp.prepare(self.path, "a", 1)
            self.assertEqual(json.loads(await ctx.invoke(nf.NAME,write))["error"], "request_required")
        self.turn("写今晚的夜航船")
        tool = mcp.prepare(self.path,"a",1)
        self.assertTrue(json.loads(await tool.invoke(nf.NAME,write))["queued"])
        self.turn("写今晚的夜航船",private=True)
        self.assertFalse(getattr(mcp.prepare(self.path,"a",1),"ferry",None))
        self.turn("写今晚的夜航船",world=True)
        self.assertFalse(getattr(mcp.prepare(self.path,"a",1),"ferry",None))
        self.turn("你好")
        self.assertFalse(getattr(mcp.prepare(self.path,"a",1),"ferry",None))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE api_web_generations SET status='completed'")
        self.assertEqual(json.loads(await tool.invoke(nf.NAME,{"action":"read"}))["status"],"error")
        self.results = RESPONSES[1:]
        await self.worker.tick()
        self.assertEqual(len(self.calls),3)
        self.assertEqual(self.items()[0]["title"], DRAFT["title"])

    async def test_codex_chat_requires_current_thread_and_turn(self):
        self.turn("写今晚的夜航船")
        gen = self.path.with_name("native.db")
        jobs.initialize(gen)
        jobs.pin_session(gen, api_session="a", model="fixture", model_provider="openai",
                         reasoning_effort=None, persona_hash="a"*64)
        jobs.enqueue_job(gen, api_session="a",canonical_message_id=1, input_digest="a"*64,
                         generation_id="codex-gen-1",client_message_id="client-1",callback_identity="callback-1")
        job = jobs.claim_next_job(gen)
        args = dict(job_id=job["id"],thread_attempt_id="try",cwd=str(self.path.parent))
        jobs.begin_thread_dispatch(gen, **args)
        jobs.bind_session_thread(gen, **args, thread_id="t")
        jobs.begin_turn_dispatch(gen, job_id=job["id"])
        jobs.record_turn_started(gen,job_id=job["id"],turn_id="r")
        manager=codex_mcp_chat.Manager(self.path,gen)
        manager.record_thread("thread/start",{},{"thread":{"id":"t"}})
        await manager.begin(job)
        self.addAsyncCleanup(manager.finish)
        async def call(thread):
            return await manager.handle({"threadId":thread,"turnId":"r","callId":nf.uid(),"tool":"guiting_plugin_call",
                 "arguments":{"name":nf.NAME,"arguments":dict(DRAFT,action="write")}})
        self.assertFalse((await call("other"))["success"])
        self.assertTrue((await call("t"))["success"])
        self.assertEqual(self.send("status")["job"]["provider"],"codex")

    async def test_review_rejection_four_round_limit_and_untrusted_hosts(self):
        self.assertFalse(art.media_url("https://thumb.wikimedia.org.invalid/abc"))
        self.assertFalse(art.media_url("https://upload.wikimedia.org@bad.example/foo"))
        self.assertTrue(art.media_url("https://thumb.wikimedia.org/file"))
        seen = []
        async def decline(prompt, data, photos=()):
            seen.append(prompt)
            if prompt == art.QUERY:
                return {"queries":["water","test@gmail.com","https://bad.example"]}
            if prompt == art.PICK:
                return {"pick":1}
            return {"approve":False,"reason":"并非潮汐"}
        source=SimpleNamespace(candidates=AsyncMock(return_value=[(candidate(),jpeg(),jpeg())]))
        self.assertIsNone(await art.illustrate(source,decline,DRAFT,"海",set()))
        self.assertEqual(seen.count(art.REVIEW),4)
        self.assertEqual(source.candidates.await_args.args[0],["water"])


class NativeFerry(unittest.IsolatedAsyncioTestCase):
    setUp = native.NativeCompanionTests.setUp
    native_fixture = native.NativeCompanionTests.native_fixture
    start_web_chat = native.NativeCompanionTests.start_web_chat
    start_companion = native.NativeCompanionTests.start_companion

    async def test_codex_real_app_server_with_loopback_text_and_images(self):
        def respond(request,n,reply):
            reply["phase"]="final_answer"
            reply["content"][0]["text"]=json.dumps(RESPONSES[n-1],ensure_ascii=False)
            return reply
        foundation,observed,_ = await self.start_companion("sail",respond)
        legacy=SimpleNamespace(RELAY_DB=self.relay,run_model=AsyncMock())
        service=worker.Worker(legacy,integration("codex"),self.runtime,None)
        nf.owner(self.relay,command("codex",sid="sail"))
        with patch.object(art.Commons,"candidates",candidates):
            await service.tick()
        legacy.run_model.assert_not_called()
        self.assertEqual(nf.owner(self.relay,{"op":"status"})["job"]["state"],"ready")
        self.assertEqual(len(observed),4)
        self.assertEqual([str(v).count("input_image") for v in observed],[0,0,1,1])
        await foundation.close()


class FerryAPITransport(unittest.IsolatedAsyncioTestCase):
    """Run both API serializers and completion readers against in-memory HTTP."""
    from backend.tests.test_api_loop_responses_transport import ApiLoopResponsesTransportTests as Fixture
    asyncSetUp = Fixture.asyncSetUp
    _client_factory = Fixture._client_factory

    async def test_responses_and_chat_images(self):
        self.enterContext(patch.object(art.Commons, "candidates", candidates))
        for model, path in [("gpt-5.6-sol","/v1/responses"), ("fixture-chat","/v1/chat/completions")]:
            seen = []
            def handler(request):
                value = json.dumps(RESPONSES[len(seen)])
                seen.append((request.url.path, json.loads(request.content)))
                if path.endswith("/responses"):
                    return httpx.Response(200,json={"status":"completed", "output":[{"type":"message",
                        "content":[{"type":"output_text","text":value}]}]})
                return httpx.Response(200,json={"choices":[{"finish_reason":"stop","message":{"content":value}}]})
            db = Path(self.temp.name) / (model+".db")
            route = {"model":model,"url":"https://provider.invalid/v1","key":"invalid-key"}
            with patch.object(self.module, "RELAY_DB", db), patch.object(self.module, "main_chain", return_value=[route]), \
                    patch.object(self.module, "_provider_client",side_effect=self._client_factory(handler)):
                service = worker.Worker(self.module,integration("api"),None,None)
                nf.owner(db,command())
                await service.tick()
                self.assertEqual(nf.owner(db,{"op":"status"})["job"]["state"], "ready")
                self.assertEqual([url for url,_ in seen], [path]*4)
                self.assertEqual(["data:image/jpeg;base64," in json.dumps(payload) for _,payload in seen],
                                 [False, False, True, True])
                self.assertNotIn("invalid-test-relay-secret", str(seen))
