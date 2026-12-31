"""Edits never send a message, change upstream receipts or leak across windows."""
from contextlib import closing
import importlib
import json
import sqlite3
from threading import RLock
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from backend import web_message_correction as fix, web_message_recall as recall, web_session_fork_routes
from backend.api_web_generation import input_messages, Store
from backend.tests import test_web_session_fork as fixture
from backend.web_session_fork import ForkError


class Corrections(unittest.TestCase):
    rows = fixture.WebSessionForkTests.rows
    fork = fixture.WebSessionForkTests.fork

    def setUp(self):
        fixture.WebSessionForkTests.setUp(self)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""UPDATE messages SET meta=json_set(meta,'$.source','relay','$.channel','web')
                WHERE direction='in'""")

    def update(self, text="周日", revision=0, mid=3, sid="a"):
        return fix.correct(self.authority, self.path, sid, mid, dict(text=text, revision=revision), "api")

    def add(self, text, sid="a"):
        with closing(sqlite3.connect(self.path)) as db, db:
            return db.execute("INSERT INTO messages(ts,direction,kind,text,meta) VALUES('t','in','user',?,?)",
                (text, json.dumps(dict(api_session=sid, channel="web", source="relay")))).lastrowid

    def history(self, mid, text):
        with patch.dict("os.environ", {"API_LOOP_INTERNAL_TOKEN":"test-internal-loop-token-1234567890",
                                        "RENDER_TELEGRAM_MVP":"false"}):
            loop = importlib.import_module("examples.api_loop")
            with patch.multiple(loop, RELAY_DB=self.path, TRANSIENT_CONTINUITY_ENABLED=False, history_n=lambda:20):
                return [m["content"] for m in input_messages(loop, "a", mid, text) if m["role"]=="user"]

    def test_one_note_in_current_and_future_input_at_stable_position(self):
        self.assertEqual(self.update(), self.update())
        self.assertEqual(self.update("周六", 1)["revision"], 2)
        with self.assertRaisesRegex(ForkError,"message_delete_changed"):
            self.update("stale")
        self.assertEqual([r[0] for r in self.rows("a")], ["before","old answer","typo","answer","after"])
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(fix.changes(db,"a",5),[dict(message_id=3,revision=2,text="周六")])
            self.assertEqual(fix.changes(db,"b",5),[])
        other = self.add("different", "b")
        self.assertFalse(fix.notes(self.path,"b",other))
        first=self.add("几点？")
        initial=self.history(first,"几点？")
        self.assertEqual(initial[:-1],["before","typo","after"])
        self.assertIn("周六",initial[-1])
        self.assertNotIn("周日",initial[-1])
        self.assertTrue(initial[-1].endswith("几点？"))
        second=self.add("好")
        self.assertEqual(self.history(second,"好"), initial+["好"])
        child=self.fork()["created"]["id"]
        self.assertEqual(self.rows(child)[2][0],"周六")
        recall.recall(self.authority,self.path,"a",first,{"confirm":True})
        self.assertIn("周六",self.history(second,"好")[-1])
        recall.recall(self.authority,self.path,"a",3,{"confirm":True})
        self.assertEqual(self.history(second,"好"),["before","after","好"])
        self.assertFalse(fix.notes(self.path,"a",second))
        with self.assertRaises(ForkError):
            self.update("recalled", 2)

    def test_invalid_busy_and_wrong_source(self):
        for body in ({},dict(text="",revision=0),dict(text="ok",revision=True),
                     dict(text="x"*12001,revision=0),dict(text="ok",revision=0,provider="codex")):
            with self.assertRaises(ForkError):
                fix.parse(body)
        for mid,sid in ((4,"a"),(3,"b"),(3,"__legacy__")):
            with self.assertRaises(ForkError):
                self.update(mid=mid,sid=sid)
        jobs=Store(self.path)
        jobs.initialize()
        jobs.accept("a","ongoing",dict(api_session="a"))
        with self.assertRaisesRegex(ForkError,"message_delete_busy"):
            self.update()

    def test_loop_auth_and_scope(self):
        def check(request):
            if not request.headers.get("x-test"):
                raise HTTPException(401)
        async def read(request):
            return await request.json()
        app = FastAPI()
        legacy = SimpleNamespace(check_internal_auth=check, read_internal_json=read, RELAY_DB=self.path)
        web_session_fork_routes.install(app,legacy,self.authority,RLock(),rewrite_runtime=object())
        with TestClient(app) as client:
            path="/loop/sessions/a/messages/3/correct"
            body=dict(text="改好了", revision=0)
            self.assertEqual(client.post(path,json=body).status_code,401)
            client.headers["x-test"]="yes"
            self.assertEqual(client.post(path,json={}).status_code,400)
            self.assertEqual(client.post(path,json=body).json(),
                dict(ok=True,api_session="a",message_id=3,text="改好了",revision=1))
