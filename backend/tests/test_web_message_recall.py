"""Real SQLite rows and synthetic API/Codex sessions only."""
import json
import sqlite3
import unittest
from threading import RLock
from types import SimpleNamespace

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend import web_message_recall as recall, web_session_fork_routes, codex_generation_store
from backend.api_web_generation import Store
from backend.web_session_fork import ForkError
from backend.tests import test_web_session_fork as api, test_web_codex_fork as codex


class Recall(unittest.TestCase):
    setUp = api.WebSessionForkTests.setUp
    rows = api.WebSessionForkTests.rows
    fork = api.WebSessionForkTests.fork

    def withdraw(self, mid=3, sid="a", confirm=True):
        return recall.recall(self.authority, self.path, sid, mid, {"confirm":confirm})

    def test_one_in_place_even_when_a_later_reply_exists(self):
        with sqlite3.connect(self.path) as db:
            meta = {"api_session":"a","client_request_id":"receipt","chat_batch":["secret text"],
                    "attachments":[{"url":"/uploads/a.png","description":"private"}]}
            db.execute("UPDATE messages SET meta=?,kind='voice' WHERE id=3", (json.dumps(meta),))
        old = self.rows("a")
        result = self.withdraw()
        self.assertEqual(result, self.withdraw())
        after = self.rows("a")
        self.assertEqual(after[:2]+after[3:],old[:2]+old[3:])
        self.assertEqual(after[2][0], "你撤回了一条消息")
        self.assertEqual(json.loads(after[2][1]),dict(api_session="a",client_request_id="receipt",web_recalled=True))
        with sqlite3.connect(self.path) as db:
            self.assertEqual(recall.ids(db,"a"),[3])
            self.assertEqual(recall.ids(db,"b"),[])
            self.assertEqual(db.execute("SELECT id,kind FROM messages WHERE id=3").fetchone(),(3,"user"))
        child=self.fork()["created"]["id"]
        self.assertTrue(json.loads(self.rows(child)[2][1])["web_recalled"])

    def test_reject_reply_mismatched_session_unconfirmed_and_inflight(self):
        child = self.fork()["created"]["id"]
        for args in [(4,), (3,child), (3,"a",1), (3,"__legacy__")]:
            with self.assertRaises(ForkError):
                self.withdraw(*args)
        jobs=Store(self.path)
        jobs.initialize()
        jobs.accept("a","processing",{"api_session":"a"})
        with self.assertRaisesRegex(ForkError,"message_delete_busy"):
            self.withdraw()
        self.assertEqual(self.rows("a")[2][0],"typo")

    def test_auth_route_and_message_scope(self):
        def auth(request):
            if not request.headers.get("x-test"):
                raise HTTPException(401)
        async def read(request):
            return await request.json()
        app=FastAPI()
        legacy=SimpleNamespace(check_internal_auth=auth,read_internal_json=read,RELAY_DB=self.path)
        web_session_fork_routes.install(app,legacy,self.authority,RLock(),rewrite_runtime=object())
        with TestClient(app) as client:
            path="/loop/sessions/a/messages/3/recall"
            self.assertEqual(client.post(path,json={"confirm":True}).status_code,401)
            client.headers["x-test"]="yes"
            self.assertEqual(client.post(path,json={"confirm":True,"following":1}).status_code,400)
            self.assertEqual(client.post(path,json={"confirm":True}).json(),
                             dict(ok=True,api_session="a",message_id=3,recalled=True))


class CodexRecall(unittest.IsolatedAsyncioTestCase):
    setUp=codex.WebCodexForkTests.setUp
    rows=codex.WebCodexForkTests.rows

    async def test_keeps_native_session_and_later_answers(self):
        old=self.rows("source")
        recall.recall(self.authority,self.relay,"source",3,{"confirm":True},store_path=self.db)
        new=self.rows("source")
        self.assertEqual(new[2]["text"],recall.NOTICE)
        self.assertEqual(new[3:],old[3:])
        self.assertEqual(codex_generation_store.get_session(self.db,"source")["thread_id"],"native-source")
        self.assertFalse(self.calls)
