"""Independent databases. No model calls or actual push subscriptions."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend import web_companion as service, web_session_context as ctx, web_turn_sources as sources
from backend.web_worlds import dump, Error

T = 1800000000000
DAY = 86400000


class Companion(unittest.TestCase):
    def setUp(self):
        root=tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path=Path(root.name)/"relay.db"
        with service.store(self.path) as db:
            db.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY,ts TEXT,direction TEXT,kind TEXT,text TEXT,meta TEXT)")
            for sid,value in (("a","常喝热茶"),("a","喜欢热茶"),("b","只喝咖啡")):
                db.execute("INSERT INTO messages VALUES(NULL,'','in','user',?,?)",
                           (value,dump(dict(source="relay",channel="web",api_session=sid))))
        self.date=dict(id="a"*32,rev=0,title="看词表",due=T+1000,every=0)

    def op(self,op,sid="a",stamp=T,**kw):
        return service.operate(self.path,dict(op=op,sid=sid,**kw),stamp)

    def test_once_parallel_restart_push_failure_and_exact_branch(self):
        self.op("set_date",**self.date)
        self.op("set_date",**self.date)
        with ThreadPoolExecutor(4) as pool:
            batch=sum(pool.map(lambda _:service.fire(self.path,T+1200),range(4)),[])
        self.assertEqual(len(batch),1)
        self.assertEqual(batch[0]["meta"]["api_session"],"a")
        self.assertEqual(set(batch[0]["meta"]),{"api_session","source","autonomous","appointment","channel"})
        self.assertEqual(self.op("dates")["items"][0]["state"],"done")
        self.assertEqual(self.op("dates",sid="b")["history"],[])
        self.assertEqual(service.fire(self.path,T+DAY),[])

    def test_queued_push_is_generic_data_only(self):
        self.op("set_date",**self.date)
        relay=SimpleNamespace(DB_PATH=self.path,broadcast=AsyncMock(),app_subs=set(),
            app_payload=lambda m:m,notification_from_message=lambda m:dict(body=m["text"]),
            push_to_all=AsyncMock(side_effect=OSError("unavailable")))
        asyncio.run(service.dispatch(relay,T+1100))
        asyncio.run(service.dispatch(relay,T+1200))
        relay.push_to_all.assert_awaited_once()
        self.assertNotIn("看词表",relay.push_to_all.await_args.args[0]["body"])
        self.assertNotIn("看词表",relay.push_to_all.await_args.kwargs["message"]["text"])
        relay.broadcast.assert_awaited_once()
        self.assertIn("看词表",relay.broadcast.await_args.args[1]["text"])
        self.assertEqual(len(self.op("dates")["history"]),1)

    def test_pause_missed_cycle_and_cancel(self):
        event=self.date["id"]
        self.op("set_date",**{**self.date,"every":DAY})
        self.op("pause",id=event,rev=1)
        self.assertFalse(service.fire(self.path,T+DAY))
        self.op("resume",id=event,rev=2,stamp=T+DAY)
        self.assertEqual(len(service.fire(self.path,T+DAY*6)),1)
        self.assertEqual(self.op("dates")["items"][0]["due"],T+DAY*6+1000)
        with self.assertRaises(Error):
            self.op("cancel",id=event,rev=2)
        self.op("cancel",id=event,rev=4)
        self.assertFalse(service.fire(self.path,T+DAY*9))

    def create(self,n,value):
        return self.op("suggest",id=str(n)*32,topic="饮品",content=value,mid=n,
                       digest=hashlib.sha256(value.encode()).hexdigest())

    def test_merge_conflict_recheck_and_receipt(self):
        self.create(1,"常喝热茶")
        self.create(2,"喜欢热茶")
        with service.store(self.path) as db:
            self.assertFalse(service.freeze(db,"a"))
        self.op("combine",id="1"*32,rev=1,other="2"*32,version=1,content="喜欢喝热茶",topic="饮品")
        row=next(x for x in self.op("accept",id="1"*32,rev=2,topic="饮品",content="喜欢喝热茶")["items"] if x["state"]=="active")
        self.assertEqual(row["sources"],[1,2])
        with service.store(self.path) as db:
            self.assertFalse(service.freeze(db,"b"))
            self.assertEqual(len(service.freeze(db,"a")),1)
            meta={"source":"relay","api_session":"a","channel":"web",
                  ctx.META_KEY:dict(version=ctx.CURRENT_VERSION,core_pending=True,revision=0,state=None,relationship=None,time=None)}
            outgoing=ctx.finalize_documents(db,"a","现在",meta)
            self.assertIn("喜欢喝热茶",ctx.prompt(outgoing,db))
            proof=sources.receipt(db,"api","a",1,outgoing,{"assembled":True})
            self.assertIn("confirmed",str(proof))
            self.assertNotIn("喜欢喝热茶",str(proof))
            for k in ("whisper","private","group_chat","branch_origin","temporary"):
                self.assertNotIn("confirmed_notes",ctx.finalize_documents(db,"a","现在",{**meta,k:True})[ctx.META_KEY])
            db.execute("UPDATE messages SET text='changed' WHERE id=2")
            self.assertEqual(service.freeze(db,"a"),[])
        self.assertFalse(self.op("suggestions")["items"][0]["available"])

    def test_review_and_archive(self):
        for n,value in [(1,"常喝热茶"),(2,"喜欢热茶")]:
            self.create(n,value)
            self.op("accept",id=str(n)*32,rev=1,topic="饮品",content="喜欢" if n==1 else "不喜欢")
        with service.store(self.path) as db:
            self.assertEqual(len(service.freeze(db,"a")),2)
        self.op("edit",id="2"*32,rev=2,topic="饮品",content="还好")
        with self.assertRaises(Error):
            self.op("reject",sid="b",id="2"*32,rev=3)
        self.op("reject",id="2"*32,rev=3)
        self.op("archive",id="1"*32,rev=2)
        with service.store(self.path) as db:
            self.assertFalse(service.freeze(db,"a"))

    def test_draft_offline_conflict_and_delete(self):
        self.op("save_draft",content="初稿",rev=0)
        self.op("save_draft",content="电脑",rev=1)
        c=self.op("save_draft",content="手机",rev=1)
        self.assertEqual((c["conflict"],c["content"]),(True,"电脑"))
        chosen=self.op("choose_draft",rev=2,content="手机",other="电脑")
        self.assertEqual(chosen["copies"][0]["content"],"电脑")
        self.assertEqual(self.op("draft")["content"],"手机")
        self.assertEqual(self.op("draft",sid="b")["content"],"")
        self.op("set_date",**self.date)
        with service.store(self.path) as db:
            service.forget(db,"a")
        self.assertFalse(self.op("dates")["items"])
        self.assertFalse(self.op("draft")["copies"])

    def test_unauthorized_and_query_rejected(self):
        def auth(req):
            if req.headers.get("authorization")!="Bearer test":
                raise HTTPException(401)
        app=FastAPI()
        service.install(SimpleNamespace(app=app,DB_PATH=self.path,check_auth=auth))
        with TestClient(app) as test:
            url="/app/companion"
            req=dict(op="draft",sid="a")
            self.assertEqual(test.post(url,json=req).status_code,401)
            test.headers["authorization"]="Bearer test"
            self.assertEqual(test.post(url+"?secret=x",json=req).status_code,400)
            result=test.post(url,json=req)
            self.assertEqual(result.status_code,200)
            self.assertIn("no-store",result.headers["cache-control"])
