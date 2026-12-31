"""Synthetic, in-process app requests. No network, live chats or provider credentials."""
import asyncio
import hashlib
import hmac
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
import uuid
from unittest.mock import AsyncMock, patch

from backend.tests._support import load_app, request
from backend import web_handoff as h, web_session_context_routes, api_web_generation_relay
from backend import web_message_versions, web_continuation
from backend.api_web_generation import Store

AUTH = {"Authorization":"Bearer test-relay-secret"}


class Handoff(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.gen = Path(root.name)/"native.db"
        env = patch.dict(os.environ, {h.ENV:"7"*64, "CODEX_GENERATION_DB": str(self.gen)})
        env.start()
        self.addCleanup(env.stop)
        self.a = a = load_app(root.name, telegram=False, brain="loop")
        self.db = a.DB_PATH
        self.sid = "room"
        self.sessions = {"room":"api","next":"codex"}
        a.loop_json = lambda path: {"sessions":[dict(id=k,provider=v) for k,v in self.sessions.items()]}
        self.calls = []
        async def dispatch(msg):
            self.calls.append(msg)
        a.forward_to_loop = dispatch
        a.broadcast = AsyncMock()
        api_web_generation_relay.install(a)
        web_session_context_routes.install_relay(a)
        with sqlite3.connect(self.gen) as c:
            c.execute("""CREATE TABLE codex_generation_jobs (api_session TEXT, canonical_message_id INT,
                generation_id TEXT, status TEXT, assistant_message_id INT)""")

    async def web(self, op, status=200, **kw):
        r = await request(self.a,"POST","/app/handoff",headers=AUTH,json={"op":op,"session":self.sid,**kw})
        self.assertEqual(r.status_code,status,r.text)
        self.assertIn("no-store",r.headers["cache-control"])
        return r.json()

    async def mcp(self, op, status=200, nonce=None, skew=0, **kw):
        pkt = json.dumps({"ts":int(time.time())+skew,"nonce":nonce or uuid.uuid4().hex,
                          "body":{"op":op,**kw}},ensure_ascii=False).encode()
        tag = hmac.digest(b"7"*64,b"guiting/owner/handoff/v1\n"+pkt,"sha256").hex()
        r = await request(self.a, "POST","/bridge/v1",content=pkt,headers={"x-guiting-signature":tag})
        self.assertEqual(r.status_code,status,r.text)
        self.assertIn("no-store", r.headers["cache-control"])
        return r.json()

    async def activate(self, revision=0, receive=True, share=True):
        return await self.web("configure", revision=revision, receive=receive, share=share)

    async def sent(self):
        v = await self.activate()
        return await self.mcp("send", revision=v["revision"], request_id="notes-000000001",summary="synthetic::note")

    async def send(self, note=None, status=200):
        q = {"session_id": self.sid, "text":"用户原话","client_request_id":str(uuid.uuid4())}
        if note:
            q["handoff"] = {k:note[k] for k in ("revision","receipt")}
        r = await request(self.a,"POST","/app/send",headers=AUTH,json=q)
        self.assertEqual(r.status_code,status,r.text)
        return r.json().get("id")

    def finish(self, mid):
        if self.sessions[self.sid] == "api":
            store = Store(self.db)
            store.claim(self.sid,mid,"用户原话")
            store.finish(self.sid,mid,status="completed",text="合成回答")
            return store.get(self.sid,mid)["reply_id"]
        meta = dict(api_session=self.sid, channel="web", source="codex_generation",provider="codex",
                    reply_to=str(mid),finish_reason="completed", generation_id=f"codex-gen-{mid}")
        rid = self.a.save_message("out","reply","合成回答",meta)["id"]
        with sqlite3.connect(self.gen) as c:
            c.execute("INSERT INTO codex_generation_jobs VALUES (?,?,?,'completed',?)",
                      (self.sid,mid,meta["generation_id"],rid))
        return rid

    async def roundtrip(self):
        provider = self.sessions[self.sid]
        sent = await self.sent()
        v = await self.web("state")
        self.assertEqual(v["incoming"]["receipt"],sent["receipt"])
        mid = await self.send(sent)
        self.assertEqual((await self.web("state"))["delivery"],"reserved")
        before = [{"role":"system","content":"fixed"},{"role":"user","content":"用户原话"}]
        if provider == "api":
            payload = h.api_input(self.db,self.sid,mid,before)
            self.assertEqual(payload[0],before[0])
            self.assertEqual(payload[-1],before[-1])
            self.assertEqual(payload[1]["role"],"user")
            self.assertIn("synthetic::note",payload[1]["content"])
        else:
            text = h.codex_input(self.db,self.sid,mid,"canonical")
            self.assertTrue(text.endswith("canonical"))
            self.assertIn("synthetic::note",text)
        rid = self.finish(mid)
        with self.a.db() as c:
            row = c.execute("SELECT text,meta FROM messages WHERE id=?",(mid,)).fetchone()
            self.assertEqual(row[0],"用户原话")
            self.assertNotIn("synthetic::note",row[1])
            self.assertNotIn(sent["receipt"],row[1])
        self.assertNotIn("synthetic::note",web_continuation.preview(self.db,self.sid,"测试")["text"])
        self.assertFalse(h.attachment(self.db,"other",mid,provider))
        self.assertFalse(h.attachment(self.db,self.sid,rid,provider))
        self.assertEqual((await self.web("state"))["delivery"],"provided")
        await self.send(sent,409)
        v = await self.web("publish",revision=2,reply_id=rid,summary="只有这条摘要",request_id="synthetic-out-1")
        resume = await self.mcp("read")
        self.assertEqual(resume["from_guiting"]["summary"],"只有这条摘要")
        self.assertNotIn("合成回答",json.dumps(resume, ensure_ascii=False))
        self.assertNotIn("synthetic::note",str(resume))
        self.assertNotIn("session",str(resume))
        await self.web("revoke",revision=v["revision"],lane="out")
        self.assertIsNone((await self.mcp("read"))["from_guiting"])
        await self.web("pause",revision=4)
        self.assertFalse(h.attachment(self.db,self.sid,mid,provider))
        self.assertFalse((await self.mcp("read"))["can_send"])
        with self.a.db() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM messages").fetchone()[0],2)

    async def test_send_quote_roundtrip(self):
        for sid in self.sessions:
            self.sid = sid
            rid = self.finish(await self.send())
            q = dict(session_id=sid, text="用户原话", quote_id=rid, client_request_id=str(uuid.uuid4()),
                     still_true=True, pending_windows=list(self.sessions))
            posted = await request(self.a, "POST", "/app/send", headers=AUTH, json=q)
            self.assertEqual(posted.status_code, 200, posted.text)
            history = await request(self.a, "GET", "/app/history?session_id="+sid, headers=AUTH)
            msg = history.json()["messages"][-1]
            self.assertEqual(msg["text"], q["text"])
            self.assertEqual(msg["meta"]["web_quote_id"], rid)
            self.assertNotIn("_quote_id", msg["meta"])
            with sqlite3.connect(self.db) as c:
                meta = json.loads(c.execute("SELECT meta FROM messages WHERE id=?", (msg["id"],)).fetchone()[0])
                self.assertTrue(meta["web_quote_enabled"])
            self.finish(msg["id"])
            for target in (True, 0, rid+10000, "1"):
                res = await request(self.a, "POST", "/app/send", headers=AUTH,
                                    json=dict(q, quote_id=target, client_request_id=str(uuid.uuid4())))
                self.assertEqual(res.status_code, 409, res.text)
                self.assertIn("quote_unavailable", res.text)

    async def test_api(self):
        await self.roundtrip()

    async def test_codex(self):
        self.sid="next"
        await self.roundtrip()

    async def test_wrong_signature_ttl_and_replay(self):
        r=await request(self.a,"POST","/bridge/v1",headers=AUTH,json={})
        self.assertEqual(r.status_code,401)
        for url in ("/app/handoff","/app/handoff?token=test-relay-secret"):
            self.assertEqual((await request(self.a,"POST",url,json={})).status_code,401)
        await self.mcp("read",401,skew=-91)
        nonce=uuid.uuid4().hex
        v=await self.mcp("read",nonce=nonce)
        self.assertFalse(v["can_read"] or v["can_send"])
        await self.mcp("read",401,nonce=nonce)
        await self.mcp("configure",400)
        await self.mcp("read",400,session="room")
        await self.mcp("send",403,revision=0,request_id=nonce,summary="synthetic")
        await self.web("send",400,revision=0,request_id=nonce,summary="synthetic")

    async def test_receipt_idempotency_concurrency_revoke_and_expiry(self):
        await self.activate(share=False)
        rid=uuid.uuid4().hex
        kw=dict(revision=1,request_id=rid,summary="synthetic")
        one,two=await asyncio.gather(self.mcp("send",**kw),self.mcp("send",**kw))
        self.assertEqual(one,two)
        self.assertEqual((await self.mcp("receipt",request_id=rid))["status"],"saved")
        await self.mcp("send",409,**{**kw,"summary":"other"})
        await self.mcp("send",400,**{**kw,"summary":"x"*301})
        await self.mcp("send",400,**kw,session="forbidden")
        await self.web("revoke",revision=2,lane="in")
        await self.mcp("send",409,**kw)
        self.assertEqual((await self.mcp("receipt",request_id=rid))["status"],"inactive")
        await self.mcp("send",revision=3,request_id=uuid.uuid4().hex,summary="second")
        h.execute(self.db,self.sessions,dict(op="state",session=self.sid),now=int(time.time()+h.TTL))
        self.assertIsNone((await self.web("state"))["incoming"])

    async def test_window_change_old_ticket_and_sensitive_lock(self):
        sent=await self.sent()
        await self.send(dict(sent,receipt="bad"),409)
        self.sid="next"
        self.assertIsNone((await self.web("state"))["incoming"])
        await self.activate(2)
        await self.send(sent,409)
        await self.web("lock")
        self.assertFalse((await self.mcp("read"))["can_send"])

    async def test_paused_in_queue_still_keeps_prompt(self):
        mid=await self.send(await self.sent())
        await self.web("pause",revision=2)
        self.assertFalse(h.attachment(self.db,self.sid,mid,"api"))
        self.assertEqual(Store(self.db).get(self.sid,mid)["status"],"queued")

    async def test_switch_version_never_reactivates(self):
        await self.sent()
        with web_message_versions.connect(self.db) as c:
            c.execute("INSERT INTO web_version_selections VALUES ('room','other')")
        self.assertFalse((await self.mcp("read"))["can_send"])
        with self.a.db() as c:
            c.execute("DELETE FROM web_version_selections")
        self.assertFalse((await self.web("state"))["receive"])

    async def test_source_removed_or_private(self):
        await self.activate(receive=False)
        mid=await self.send()
        rid=self.finish(mid)
        kw=dict(summary="示例",reply_id=rid,revision=1,request_id=uuid.uuid4().hex)
        with self.a.db() as c:
            c.execute("UPDATE messages SET meta=json_set(meta,'$.private',1) WHERE id=?",(mid,))
        await self.web("publish",409,**kw)
        with self.a.db() as c:
            c.execute("UPDATE messages SET meta=json_remove(meta,'$.private') WHERE id=?",(mid,))
        await self.web("publish",**kw)
        with self.a.db() as c:
            c.execute("UPDATE messages SET meta=json_set(meta,'$.web_deleted',1) WHERE id=?",(rid,))
        self.assertIsNone((await self.mcp("read"))["from_guiting"])
        await self.web("publish",409,**kw)

    async def test_provider_and_au(self):
        await self.sent()
        self.sessions["room"]="codex"
        self.assertFalse((await self.mcp("read"))["can_send"])
        with self.a.db() as c:
            c.execute("CREATE TABLE IF NOT EXISTS web_au_rooms(sid TEXT PRIMARY KEY,wid TEXT,channel TEXT)")
            c.execute("INSERT INTO web_au_rooms VALUES('room','world',NULL)")
        await self.web("configure",409,receive=True,share=True,revision=3)
        self.assertFalse((await self.web("state"))["eligible"])


    async def test_failed_before_delivery_requires_new_confirmation(self):
        sent=await self.sent()
        mid=await self.send(sent)
        with self.a.db() as c:
            c.execute("UPDATE api_web_generations SET status='failed' WHERE message_id=?", (mid,))
        state=await self.web("state")
        self.assertIsNone(state["delivery"])
        self.assertGreater(state["revision"],sent["revision"])
        await self.send(sent,409)
        new=await self.send(dict(sent,revision=state["revision"]))
        self.assertFalse(h.attachment(self.db,self.sid,mid,"api"))
        self.assertTrue(h.attachment(self.db,self.sid,new,"api"))
        with self.a.db() as c:
            c.execute("UPDATE api_web_generations SET status='failed' WHERE message_id=?", (new,))
        self.assertEqual((await self.web("state"))["delivery"],"provided")

    async def test_failed_codex_and_unrelated_message(self):
        self.sid="next"
        sent=await self.sent()
        mid=await self.send(sent)
        self.assertEqual((await self.web("state"))["delivery"],"reserved")
        with sqlite3.connect(self.gen) as c:
            c.execute("INSERT INTO codex_generation_jobs VALUES (?,?,?,'failed',NULL)",(self.sid,mid,"fake"))
        self.assertIsNone((await self.web("state"))["delivery"])
        with sqlite3.connect(self.db) as c:
            r=c.execute("INSERT INTO messages(ts,direction,kind,text,meta) VALUES('2000','in','user','unrelated','{}')")
            c.execute("UPDATE messages SET meta='invalid' WHERE id=?",(r.lastrowid,))
            h.invalidate(c,self.sid)
        self.assertFalse((await self.mcp("read"))["can_send"])

