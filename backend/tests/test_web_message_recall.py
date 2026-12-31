"""Real SQLite rows and synthetic API/Codex sessions only."""
import json
import sqlite3
import unittest
from contextlib import closing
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
    rows=codex.WebCodexForkTests.rows

    fork = codex.WebCodexForkTests.fork

    def setUp(self):
        codex.WebCodexForkTests.setUp(self)
        self.restored = []
        async def start(**kw):
            self.calls.append(("start", kw))
            return SimpleNamespace(thread_id="fresh-"+kw["attempt_id"], cwd=self.root / kw["attempt_id"],
                                   model_provider="openai")
        async def append(thread, pairs):
            self.restored.append((thread, list(pairs)))
        generation = self.runtime.foundation.generation
        generation.start_thread = start
        generation.append_text_history = append

    def thread(self):
        return codex_generation_store.get_session(self.db, "source")["thread_id"]

    async def withdraw(self, mid=3):
        return await recall.recall_codex(self.authority, self.relay, "source", mid,
                                         {"confirm":True}, runtime=self.runtime, lock=RLock())

    async def test_corrections_are_visible_on_rebuild_and_removed_on_source_recall(self):
        from backend.web_message_correction import correct, notes
        with sqlite3.connect(self.relay) as db:
            db.execute("""UPDATE messages SET meta=json_set(meta,'$.channel','web','$.source','relay')
                          WHERE id IN (1,3)""")
        for mid, text in ((1,"first fixed"), (3,"withdrawn typo")):
            correct(self.authority, self.relay, "source", mid, {"text":text,"revision":0}, "codex", self.runtime)
        self.assertFalse(self.calls)
        await self.withdraw()
        self.assertEqual(self.restored[0][1], [("first fixed",None), (None,"answer1"),
                          (None,"answer2"), ("later",None), (None,"answer3")])
        self.assertNotIn("withdrawn typo", str(self.rows("source")))
        self.assertFalse(notes(self.relay,"source",6))

    async def test_single_selection_legacy_table_and_branch_after_recall(self):
        with sqlite3.connect(self.relay) as db:
            db.execute("""CREATE TABLE web_message_recalls(session_id TEXT NOT NULL, message_id INTEGER NOT NULL,
                       uploads TEXT NOT NULL, PRIMARY KEY(session_id,message_id))""")
            db.execute("INSERT INTO messages(ts,direction,kind,text,meta) VALUES('t','out','reply','wake',?)",
                (json.dumps(dict(api_session="source",autonomous=True,source="autonomous_wake",wake_provider="codex")),))
        old = self.rows("source")
        result = await self.withdraw()
        self.assertEqual(result, await self.withdraw())
        new = self.rows("source")
        self.assertEqual(new[2]["text"],recall.NOTICE)
        self.assertEqual(new[:2]+new[3:],old[:2]+old[3:])
        self.assertNotEqual(self.thread(), "native-source")
        pairs = [("first",None), (None,"answer1"), (None,"answer2"), ("later",None),
                 (None,"answer3"), (None,"wake")]
        self.assertEqual(self.restored, [(self.thread(),pairs)])
        self.assertEqual(self.calls[0][1]["selection"].pinned_provider, "openai")
        self.assertEqual(self.calls[0][1]["persona"], "persona")
        child = (await self.fork(message_id=4))["created"]["id"]
        self.assertEqual(self.restored[-1][1], pairs[:3])
        self.assertEqual(self.rows(child)[2]["text"], recall.NOTICE)
        self.assertFalse(any(name=="fork" for name, _ in self.calls))
        codex_generation_store.initialize(self.db)

    async def test_invalid_or_busy_never_dispatches_and_sync_api_path_cannot_bypass_rebuild(self):
        from backend.codex_generation_protocol import CodexGenerationError
        with self.assertRaises(ForkError):
            recall.recall(self.authority, self.relay, "source", 3, {"confirm":True})
        with self.assertRaises(ForkError):
            await self.withdraw(4)
        async with self.runtime.foundation.activity_gate.generation():
            with self.assertRaisesRegex(CodexGenerationError, "codex_generation_busy"):
                await self.withdraw()
        self.assertFalse(self.calls)
        self.assertEqual(self.rows("source")[2]["text"], "typo")

    async def test_incomplete_copy_and_concurrent_edits_keep_original_thread(self):
        from backend import web_codex_message_cutover as switch
        old = self.rows("source")
        async def failed(*args):
            raise TimeoutError()
        self.runtime.foundation.generation.append_text_history = failed
        with self.assertRaises(TimeoutError):
            await self.withdraw()
        self.assertEqual(old,self.rows("source"))
        self.assertEqual(self.thread(),"native-source")
        async def mutate(*args):
            with sqlite3.connect(self.relay) as db:
                db.execute("UPDATE messages SET text='concurrent' WHERE id=6")
        self.runtime.foundation.generation.append_text_history = mutate
        with self.assertRaisesRegex(ForkError, "message_delete_changed"):
            await self.withdraw()
        self.assertEqual(self.thread(), "native-source")
        self.assertEqual(self.rows("source")[2]["text"], "typo")
        self.assertEqual(self.rows("source")[5]["text"], "concurrent")
        with closing(codex_generation_store.connect(self.db)) as db:
            self.assertFalse(switch._busy(db, "source"))

    async def test_restart_resolves_committed_switch_without_another_native_request(self):
        from unittest.mock import patch
        from backend import web_codex_message_cutover as switch
        with patch.object(switch, "recover", side_effect=OSError()):
            with self.assertRaises(OSError):
                await self.withdraw()
        self.assertEqual(self.thread(), "native-source")
        self.assertEqual(self.rows("source")[2]["text"], recall.NOTICE)
        with closing(codex_generation_store.connect(self.db)) as db:
            self.assertTrue(codex_generation_store.message_cutover_pending(db, "source"))
        switch.recover(self.relay, self.db)
        switch.recover(self.relay, self.db)
        self.assertEqual(self.thread(), self.restored[0][0])
        self.assertEqual(len(self.restored),1)

    async def test_only_prompt_becomes_empty_and_previous_recall_is_never_injected(self):
        with sqlite3.connect(self.relay) as db:
            db.execute("UPDATE messages SET meta=json_set(meta,'$.web_recalled',json('true')),text=? WHERE id=1",
                       (recall.NOTICE,))
            db.execute("DELETE FROM messages WHERE id NOT IN (1,3)")
        await self.withdraw()
        self.assertIsNone(self.thread())
        self.assertEqual(self.restored, [])
        self.assertEqual([r["text"] for r in self.rows("source")],[recall.NOTICE, recall.NOTICE])

    async def test_route_fails_closed_without_remaining_media_and_preserves_verified_voice(self):
        import hashlib
        import httpx
        audio = self.root / "voice-abcdefghijklmn.ogg"
        self.runtime.upload_dir = self.root
        self.legacy.RELAY_DB = self.relay
        self.legacy.check_internal_auth = lambda req: None
        self.legacy.read_internal_json = lambda req: req.json()
        data = b"OggS-local-fixture"
        info = dict(api_session="source", transcribed=True, voice=True, recording_sha256=hashlib.sha256(data).hexdigest(),
                    attachments=[dict(kind="audio", mime="audio/ogg", size=len(data), url="/uploads/"+audio.name)])
        with sqlite3.connect(self.relay) as db:
            db.execute("UPDATE messages SET kind='voice',meta=? WHERE id=1", (json.dumps(info),))
        with closing(codex_generation_store.connect(self.db)) as jobs:
            jobs.execute("UPDATE codex_generation_jobs SET input_digest=? WHERE canonical_message_id=1",
                         (hashlib.sha256(b"first").hexdigest(),))
        app = FastAPI()
        web_session_fork_routes.install(app, self.legacy, self.authority, RLock(), runtime=self.runtime, rewrite_runtime=object())
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loop") as client:
            path = "/loop/sessions/source/messages/3/recall"
            failed = await client.post(path, json={"confirm":True})
            self.assertEqual(failed.status_code,409)
            self.assertEqual(failed.json()["error"],"message_delete_attachment_unavailable")
            self.assertEqual(self.thread(),"native-source")
            self.assertEqual(self.rows("source")[2]["text"],"typo")
            audio.write_bytes(data)
            response = await client.post(path, json={"confirm":True})
            self.assertEqual(response.json(), dict(ok=True,api_session="source",message_id=3,recalled=True))
            self.assertEqual(self.restored[0][1][0], ("first",None))
            self.assertNotIn("typo",str(self.restored))
            self.assertEqual(self.thread(), self.restored[0][0])
