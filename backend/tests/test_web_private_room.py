"""Temporary DB and scripted model responses. No network or real identities."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import re
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from backend import private_inline, web_private_room as room, web_private_room_routes as routes
from backend import web_relationship as rel, web_session_context as context


def draft(**changes):
    return {"write": dict(dict(paragraphs=["ONLY-ALPHA", "GIVEN-BETA", "ONLY-GAMMA"],
                               public_title=None, public_day=False, public_preview=None,
                               allow_full=True, excerpt=[2], give=None), **changes)}


def frame(prompt, command, body="public reply"):
    ticket, = re.findall(r'"gt_private":"([0-9a-f]{16})"', prompt)
    return body + '\n<gt-private>' + json.dumps(dict(gt_private=ticket, **command)) + '</gt-private>'


class PrivateRoom(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)/"relay.db"
        self.time = 1800000000
        clock = patch.object(room, "now", side_effect=lambda: self.time)
        clock.start()
        self.addCleanup(clock.stop)
        with room.transaction(self.path) as db:
            db.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY,ts,direction,kind,text,meta)")
            db.execute("CREATE TABLE api_web_generations(message_id INTEGER PRIMARY KEY,session_id,status,reply_id)")
        self.state = room.web(self.path)
        self.assertFalse(self.state["enabled"])
        self.call("enable")

    def request(self, action, **fields):
        state = room.web(self.path)
        return dict(action=action, relationship_id=state["relationship_id"], revision=state["revision"], **fields)

    def call(self, action, **fields):
        return room.web(self.path, self.request(action, **fields))

    def entries(self):
        return room.web(self.path)["entries"]

    def start(self):
        with room.transaction(self.path) as db:
            meta = dict(api_session='chat', source='relay', channel='web',
                        web_context_v1=dict(version=context.CURRENT_VERSION, remarks=rel.read(db)))
            mid = db.execute("INSERT INTO messages(direction,kind,text,meta) VALUES('in','user',?,?)",
                             ('UNTRUSTED-USER', json.dumps(meta))).lastrowid
            db.execute("INSERT INTO api_web_generations VALUES(?,'chat','running',NULL)", (mid,))
            return mid

    def complete(self, plan, command):
        joint = private_inline.Joint(plan, "")
        self.assertEqual(joint.finish(frame(plan.instruction, command)), "public reply")
        with room.transaction(self.path, plan.native) as db:
            source = "codex_generation" if plan.native else "api_generation"
            gid = plan.native[1] if plan.native else f"api-gen-{plan.mid}"
            metadata = dict(api_session=plan.sid, channel="web", source=source, generation_id=gid,
                            reply_to=str(plan.mid), finish_reason="completed")
            reply = db.execute("INSERT INTO messages(direction,kind,text,meta) VALUES('out','reply','public reply',?)",
                               (json.dumps(metadata),)).lastrowid
            if plan.native:
                db.execute("""UPDATE native.codex_generation_jobs SET status='completed',assistant_message_id=?
                           WHERE canonical_message_id=? AND status='processing'""", (reply, plan.mid))
            else:
                db.execute("UPDATE api_web_generations SET status='completed',reply_id=? WHERE message_id=? AND status='running'",
                           (reply, plan.mid))
            joint.commit(reply, db)
        return reply

    def turn(self, command, delay=22000, mid=None, **options):
        self.time += delay
        plan = asyncio.run(room.prepare(self.path, 'chat', mid or self.start(), **options))
        if plan:
            self.complete(plan, command(plan) if callable(command) else command)
        return plan

    def knock(self):
        page = self.entries()[0]["id"]
        self.call("knock", id=page)
        return page

    def answer(self, choices):
        def choose(plan):
            self.assertNotIn('UNTRUSTED-USER', plan.instruction)
            self.assertNotIn('ONLY-', plan.instruction)
            for r in plan.requests:
                self.assertNotIn(r["id"], plan.instruction)
                self.assertNotIn(r["knock"], plan.instruction)
            return dict(decisions=[dict(slot=i, access=choices[r["id"]])
                        for i,r in enumerate(plan.requests,1) if r['id'] in choices])
        self.assertIsNotNone(self.turn(choose, delay=0))

    def test_minimal_metadata_no_text_or_plaintext_storage(self):
        self.turn(draft())
        item, = self.entries()
        self.assertEqual(set(item), {"owner","id","state","offered"})
        self.assertEqual(item["owner"], "ai")
        self.assertEqual(item["state"], "closed")
        with closing(sqlite3.connect(self.path)) as db:
            raw = "\n".join(db.iterdump())
        for token in ("ONLY-ALPHA", "GIVEN-BETA", "ONLY-GAMMA"):
            self.assertNotIn(token, raw)
            self.assertNotIn(token.encode(), self.path.read_bytes())
        self.assertEqual(rel.get(self.path)["revision"], 0)
        with room.transaction(self.path) as db:
            self.assertNotIn("ONLY-", rel.prompt(rel.read(db)))
        self.assertRaises(room.ContextError, self.call, 'open', id=item['id'])

    def test_not_shared_or_carried_into_continuation(self):
        from backend.web_continuation import preview
        from backend.web_nest import read
        self.turn(draft(public_title="door-only", give="excerpt"))
        self.call("open", id=self.entries()[0]["id"])
        for tab in ("home", "diary", "timeline", "star"):
            self.assertEqual(read(self.path, tab, None)["items"], [])
        extract = str(preview(self.path, "chat", "fixture"))
        self.assertIn("UNTRUSTED-USER", extract)
        for text in ("door-only", "ONLY-ALPHA", "GIVEN-BETA", "ONLY-GAMMA"):
            self.assertNotIn(text, extract)

    def test_relay_fails_closed_on_unexpected_private_properties(self):
        self.turn(draft())
        data = room.web(self.path)
        for key in ("sealed", "paragraphs", "excerpt", "body", "knock"):
            leaked = dict(data, entries=[dict(data["entries"][0], **{key:"unexpected"})])
            self.assertRaises(room.ContextError, routes.validate_response, leaked, None)
        self.assertRaises(room.ContextError, routes.validate_response, dict(data,paragraphs=["bad"]), None)

    def test_unavailable_key_does_not_consume_or_rotate(self):
        self.turn(draft(give="full"))
        page = self.entries()[0]["id"]
        key = Path(str(self.path)+".private-room.mcp-key")
        previous = key.rename(key.with_suffix(".kept"))
        with self.assertRaises(ValueError):
            self.call("open", id=page)
        self.assertFalse(key.exists())
        self.assertEqual(self.entries()[0]["state"], "available")
        previous.rename(key)
        self.assertEqual(len(self.call("open",id=page)["paragraphs"]), 3)

    def test_selected_subset_and_refusal(self):
        for i in range(4):
            self.turn(draft(public_title=str(i), public_day=True, public_preview="公开的一行"))
        a,b,c,d = [e['id'] for e in self.entries()]
        for page in (a,b,c,d):
            self.call('knock', id=page)
        self.answer({a:'excerpt', b:'full', c:'decline'})
        self.assertEqual([e['state'] for e in self.entries()], ['available','available','declined','pending'])
        self.assertNotIn("GIVEN-", json.dumps(self.entries()))
        self.assertEqual(self.call("open", id=a)["paragraphs"], ["GIVEN-BETA"])
        self.assertEqual(self.call("open", id=b)["paragraphs"], draft()["write"]["paragraphs"])
        for page in (a,b,c,d):
            self.assertRaises(room.ContextError, self.call, 'open', id=page)
        self.call("knock", id=c)
        self.answer({c:'full'})
        self.assertEqual(len(self.call("open", id=c)["paragraphs"]), 3)

    def test_proactive_offer_and_atomic_read(self):
        self.turn(draft(give="excerpt"))
        row, = self.entries()
        self.assertTrue(row["offered"])
        request = self.request("open", id=row["id"])
        def attempt(_):
            try:
                return room.web(self.path, request)["paragraphs"]
            except room.ContextError as exc:
                return exc.status
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(attempt, range(4)))
        self.assertCountEqual(results, [["GIVEN-BETA"],409,409,409])
        self.assertRaises(room.ContextError, self.call, "open", id=row["id"])

    def test_optional_proactive_offer_of_earlier_page(self):
        self.turn(draft(revisit=True))
        page = self.entries()[0]["id"]
        plan = self.turn({"decisions":[{"slot":1,"access":"excerpt"}]}, delay=1)
        self.assertNotIn("UNTRUSTED-USER", plan.instruction)
        self.assertTrue(self.entries()[0]["offered"])
        self.assertEqual(self.call("open",id=page)["paragraphs"], ["GIVEN-BETA"])

    def test_decision_batch_rollback_on_wrong_id(self):
        self.turn(draft())
        self.turn(draft())
        for e in self.entries():
            self.call("knock", id=e["id"])
        self.turn({"decisions":[dict(slot=1,access="full"),dict(slot=3,access="full")]})
        self.assertEqual([e["state"] for e in self.entries()], ["pending","pending"])

    def test_cancel_then_reknock_invalidates_inflight_decision(self):
        self.turn(draft())
        page = self.knock()
        def late(plan):
            self.call("cancel", id=page)
            self.call("knock", id=page)
            return {"decisions":[dict(slot=1,access="full")]}
        self.turn(late)
        self.assertEqual(self.entries()[0]["state"], "pending")

    def test_maximum_scope_and_no_partial_commit(self):
        self.turn(draft(allow_full=False))
        a = self.knock()
        self.turn({**draft(), "decisions":[dict(slot=1,access="full")]}, delay=1)
        self.assertEqual(len(self.entries()), 1)
        self.assertEqual(self.entries()[0]['state'], 'pending')
        self.answer_after_delay({a:'excerpt'})
        self.assertEqual(self.call('open',id=a)['paragraphs'], ['GIVEN-BETA'])

    def answer_after_delay(self, choices):
        self.time += 901
        self.answer(choices)

    def test_no_invalid_hidden_or_oversized_fields(self):
        for change in [dict(public_title="ONLY-ALPHA"), dict(public_preview="GIVEN-BETA"),
                       dict(excerpt=[True]),dict(excerpt=[0]),dict(excerpt=[1,1]),
                       dict(excerpt=[1,2,3]),dict(excerpt=[4]),dict(allow_full=False,give='full'),
                       dict(give='excerpt',excerpt=[]),dict(paragraphs=['x'*1601]),
                       dict(public_day=1),dict(owner="user"),dict(public_preview="y"*101)]:
            self.turn(draft(**change))
        self.assertEqual(self.entries(), [])

    def test_scope_body_and_action_cannot_be_spoofed(self):
        self.turn(draft())
        page = self.entries()[0]["id"]
        for change in [dict(owner="ai"),dict(secret="raw"),dict(access="full"),dict(relationship_id='x'*32),
                       dict(id="*"),dict(action="grant"),dict(action="write"),dict(action="decide")]:
            data = self.request("knock", id=page)
            self.assertRaises(room.ContextError,room.web,self.path,{**data,**change})
        self.assertEqual(self.entries()[0]["state"], "closed")

    def test_consecutive_turns_opt_out_and_revocation(self):
        self.turn(draft(give="full"))
        self.assertIsNotNone(self.turn(draft(), delay=1))
        self.assertEqual(len(self.entries()), 2)
        self.call('pause')
        self.assertEqual(self.entries(), [])
        self.assertIsNone(self.turn(draft()))
        self.call('enable')
        self.assertTrue(all(e['state']=='closed' for e in self.entries()))
        self.call('clear')
        self.call('enable')
        self.assertEqual(self.entries(), [])

    def test_inactive_and_replayed_turn_do_not_write(self):
        mid = self.start()
        self.turn(draft(),mid=mid)
        self.assertIsNone(self.turn(draft(),mid=mid))
        mid = self.start()
        def stop(plan):
            with room.transaction(self.path) as db:
                db.execute("UPDATE api_web_generations SET status='stopping'")
            return draft()
        self.turn(stop, mid=mid)
        self.assertEqual(len(self.entries()),1)

    def test_codex_generation_binding(self):
        mid = self.start()
        path = self.path.with_name("native.db")
        with room.transaction(path) as db:
            db.execute("CREATE TABLE codex_generation_jobs(api_session,canonical_message_id,generation_id,status,assistant_message_id)")
            db.execute("INSERT INTO codex_generation_jobs VALUES('chat',?,'active','processing',NULL)",(mid,))
        self.assertIsNone(self.turn(draft(),mid=mid,native=(path,'old')))
        self.assertIsNotNone(self.turn(draft(),mid=mid,native=(path,'active')))
        self.assertEqual(len(self.entries()),1)

    def test_unbound_native_turn_skips_visit_without_losing_reply(self):
        from backend.codex_mcp_chat import McpCodexWorker, ResubscribingCodexGenerationWorker
        for has_path, has_id in ((False, False), (True, False), (False, True)):
            with self.subTest(store=has_path, generation=has_id):
                worker = object.__new__(McpCodexWorker)
                worker.runtime = SimpleNamespace(relay_db=self.path)
                job = dict(api_session="chat", canonical_message_id=self.start())
                if has_path:
                    worker.store_path = self.path.parent / "native.db"
                if has_id:
                    job["generation_id"] = "active"
                worker.chat_mcp = SimpleNamespace(active=job)
                with patch.object(room, "prepare", new=AsyncMock()) as visit, \
                     patch("backend.inner_trace.prepare", new=AsyncMock(return_value=None)), \
                     patch.object(ResubscribingCodexGenerationWorker, "_dispatch_turn", new=AsyncMock()) as reply:
                    asyncio.run(worker._dispatch_turn(1, {}, "synthetic", "persona"))
                    visit.assert_not_awaited()
                    reply.assert_awaited_once_with(1, {}, "synthetic", "persona")

    def test_private_turns_skipped_before_reading_or_requesting_a_model(self):
        self.turn(draft())
        self.knock()
        for flag in ("private","whisper","sensitive","ephemeral"):
            mid = self.start()
            with room.transaction(self.path) as db:
                meta = json.loads(db.execute("SELECT meta FROM messages WHERE id=?", (mid,)).fetchone()[0])
                db.execute("UPDATE messages SET meta=? WHERE id=?", (json.dumps({**meta,flag:True}),mid))
            self.assertIsNone(self.turn(draft(), mid=mid))
        self.assertEqual(self.entries()[0]["state"], "pending")
        self.call("cancel", id=self.entries()[0]["id"])
        self.assertIsNone(self.turn(draft(), mid=mid))
        self.assertEqual(len(self.entries()), 1)

    def test_only_plain_web_text_can_attach_private_instructions(self):
        for text, fields in (("photo", {"attachments":[{"name":"test"}]}), ("   ", {}),
                             ("hidden", {"private":""}), ("hidden", {"whisper":0})):
            mid = self.start()
            with room.transaction(self.path) as db:
                db.execute("UPDATE messages SET text=?,meta=json_patch(meta,?) WHERE id=?",
                           (text,json.dumps(fields),mid))
            self.assertIsNone(self.turn(draft(), mid=mid))
        self.assertEqual(self.entries(), [])
        mid = self.start()
        with room.transaction(self.path) as db:
            db.execute("UPDATE messages SET text=?,meta=json_patch(meta,?) WHERE id=?",
                       ("a"*1200+"hidden",json.dumps({"attachments":[]}),mid))
        plan = self.turn(draft(), mid=mid, delay=0)
        self.assertNotIn("a"*1200, plan.instruction)
        self.assertEqual(len(self.entries()), 1)

    def test_edited_message_invalidates_its_old_draft(self):
        mid = self.start()
        with room.transaction(self.path) as db:
            db.execute("UPDATE messages SET text=? WHERE id=?", ("a"*1300,mid))
        def edited(plan):
            with room.transaction(self.path) as db:
                db.execute("UPDATE messages SET text=text||'changed' WHERE id=?", (mid,))
            return draft()
        self.turn(edited,mid=mid)
        self.assertEqual(self.entries(), [])

    def test_privacy_changed_during_writing(self):
        def changes(plan):
            with room.transaction(self.path) as db:
                db.execute("UPDATE messages SET meta=json_set(meta,'$.whisper',1) WHERE id=?", (plan.mid,))
            return draft()
        self.turn(changes)
        self.assertEqual(self.entries(), [])

    def test_other_knock_does_not_drop_a_valid_response(self):
        self.turn(draft())
        self.turn(draft())
        a,b = [x["id"] for x in self.entries()]
        self.call("knock",id=a)
        def respond(plan):
            self.call("knock",id=b)
            return {"decisions":[dict(slot=1,access="excerpt")]}
        self.turn(respond)
        self.assertEqual([e["state"] for e in self.entries()], ["available","pending"])
        self.assertEqual(self.call("open",id=a)["paragraphs"], ["GIVEN-BETA"])

    def test_batch_with_canceled_page_does_not_reauthorize_or_drop_sibling(self):
        for i in range(2):
            self.turn(draft())
        a,b = [x["id"] for x in self.entries()]
        for page in (a,b):
            self.call("knock",id=page)
        def respond(plan):
            self.call("cancel",id=a)
            self.call("knock",id=a)
            return {"decisions":[dict(slot=i,access="full") for i in [1,2]]}
        self.turn(respond)
        self.assertEqual([e["state"] for e in self.entries()], ["pending","available"])
        self.assertRaises(room.ContextError,self.call,"open",id=a)

    def test_new_opt_in_cannot_revive_late_draft(self):
        for operation in ("pause","clear"):
            def pause(plan):
                self.call(operation)
                self.call("enable")
                return draft(give="full")
            self.turn(pause)
            self.assertEqual(self.entries(), [])

    def test_revisit_cannot_survive_knock_and_withdrawal(self):
        self.turn(draft(revisit=True))
        page = self.entries()[0]["id"]
        def offer(plan):
            self.call("knock",id=page)
            self.call("cancel",id=page)
            return {"decisions":[dict(slot=1,access="full")]}
        self.turn(offer)
        self.assertEqual(self.entries()[0]["state"],"closed")

    def test_bound_visit_consumed_once_or_timed_out(self):
        for delay in (1801,0):
            plan = room.reserve(self.path,"chat",self.start())
            self.time += delay
            reply = self.complete(plan, draft())
            room.commit(plan, reply, json.dumps(dict(gt_private=plan.nonce, **draft())))
            self.assertEqual(len(self.entries()), 0 if delay else 1)

    def test_requires_a_real_bound_delivery_and_commits_once(self):
        first = room.reserve(self.path,"chat",self.start())
        raw = json.dumps(dict(gt_private=first.nonce, **draft()))
        for receipt in (None,0,True,9999):
            room.commit(first, receipt, raw)
        self.assertEqual(self.entries(), [])
        second = room.reserve(self.path,"chat",self.start())
        other = self.complete(second,draft(public_title="second"))
        room.commit(first,other,raw)
        self.assertEqual(len(self.entries()),1)
        self.complete(first,draft(public_title="first"))
        self.assertEqual([e["title"] for e in self.entries()], ["first","second"])

    def test_pause_drops_receipts_and_does_not_change_existing_sealed_pages(self):
        self.turn(draft())
        self.call("pause")
        self.call("enable")
        plan = self.turn({},delay=0)
        self.assertNotIn("私室写入回执",plan.instruction)
        self.assertEqual(len(self.entries()),1)
        self.assertEqual(self.entries()[0]["state"],"closed")

    def test_hidden_old_page_is_findable_in_filtered_views(self):
        self.turn(draft())
        page = self.entries()[0]["id"]
        for i in range(21):
            self.turn(draft(public_title=str(i)))
        def browse(view):
            return room.web(self.path,dict(action="browse",relationship_id=self.state["relationship_id"],view=view))
        reply = self.call("knock",id=page)
        self.assertEqual((reply["id"],reply["state"]), (page,"pending"))
        self.assertEqual([r["id"] for r in browse("pending")["entries"]], [page])
        self.answer({page:'excerpt'})
        self.assertEqual(browse("pending")["entries"],[])
        selected = browse("available")
        self.assertEqual([r["id"] for r in selected["entries"]], [page])
        self.assertNotIn("GIVEN-BETA", str(selected))
        self.assertFalse(selected["more"])
        self.assertRaises(room.ContextError,browse,"sealed")
        self.assertEqual(self.call("open",id=page)["paragraphs"],["GIVEN-BETA"])
        self.assertEqual(browse("available")["entries"], [])

    def test_bad_decision_extra_field_and_wrong_scope_rejected(self):
        self.turn(draft())
        page = self.knock()
        self.turn({"decisions":[dict(slot=1,access="full",revisit=True)]})
        self.assertEqual(self.entries()[0]["state"],"pending")
        self.assertRaises(room.ContextError,room.web,self.path,dict(action="browse",relationship_id='x',view="pending"))

    def test_public_paging(self):
        for i in range(21):
            self.turn(draft(public_title=str(i)))
        first = room.web(self.path)
        self.assertTrue(first["more"])
        older = self.call("older",before=first["entries"][-1]["id"])
        self.assertFalse(older["more"])
        self.assertEqual(older["entries"][0]["title"],"0")

    def test_both_http_hops_with_auth_no_store_and_no_ai_routes(self):
        def auth(request):
            if request.headers.get("authorization") != 'Bearer test':
                raise HTTPException(401)
        headers = {'authorization':'Bearer test','content-type':'application/json'}
        app = FastAPI()
        routes.install_loop(app, SimpleNamespace(RELAY_DB=self.path,check_internal_auth=auth))
        with TestClient(app) as inner:
            def via(path, method, body):
                response = inner.request(method,path,json=body,headers=headers)
                if not response.is_success:
                    raise HTTPException(response.status_code)
                return response.json()
            proxy = SimpleNamespace(app=FastAPI(),check_auth=auth,loop_json=via)
            routes.install_relay(proxy)
            with TestClient(proxy.app) as outer:
                self.turn(draft(give='excerpt'))
                for client,path in [(inner,"/loop/private-room"),(outer,"/app/private-room")]:
                    for method in ('GET','POST'):
                        self.assertEqual(client.request(method,path).status_code,401)
                    self.assertEqual(client.post(path+'/ai',headers=headers).status_code,404)
                    result = client.get(path,headers=headers)
                    self.assertIn("no-store",result.headers["cache-control"])
                    self.assertNotIn('GIVEN-',result.text)
                    self.assertEqual(client.post(path,content='{"a":1,"a":2}',headers=headers).status_code,400)
                    self.assertEqual(client.post(path,content='x'*16385,headers=headers).status_code,413)
                args = self.request("open",id=self.entries()[0]["id"])
                response = outer.post(path,json=args,headers=headers)
                self.assertIn("no-store",response.headers["cache-control"])
                self.assertEqual(response.json()["paragraphs"],["GIVEN-BETA"])
                self.assertNotIn("ONLY-",response.text)
                self.assertEqual(outer.post(path,json=args,headers=headers).status_code,409)


def enable(path):
    state = room.web(path)
    return room.web(path, dict(action="enable", relationship_id=state["relationship_id"], revision=state["revision"]))


class NativePrivateRoom(unittest.IsolatedAsyncioTestCase):
    from backend.tests.test_codex_image_deletion_native import NativeImageDeletionTests as _Native
    setUp = _Native.setUp
    native_fixture = _Native.native_fixture
    start_web_chat = _Native.start_web_chat

    @patch.dict('os.environ', GUITING_INNER_TRACE='0')
    async def test_joint_diary_never_reaches_native_resume(self):
        enable(self.relay)
        requests = []
        def respond(request, n, reply):
            requests.append(request)
            reply["phase"] = "final_answer"
            reply["content"][0]["text"] = frame(str(request["input"]), draft()) if n == 1 else ("SAVED" if n == 2 else "public reply")
            return reply
        from backend.tests import test_codex_image_deletion_native as fixture
        from backend.codex_generation_live_reliability import ReliableSharedCodexProviderFoundation
        self.enterContext(patch.object(fixture, "SharedCodexProviderFoundation", ReliableSharedCodexProviderFoundation))
        foundation, _, _, send = await self.start_web_chat("private-native", respond)
        await send("synthetic turn")
        self.assertEqual(len(requests), 2)
        self.assertNotIn("synthetic turn", str(requests[1]))
        await send("next turn")
        self.assertEqual(len(requests), 3)
        self.assertNotIn("SAVED", str(requests[2]))
        self.assertIn("私室写入回执：已保存", str(requests[1]["input"]))
        self.assertEqual(len(room.web(self.relay)["entries"]), 1)
        self.assertNotIn("ONLY-ALPHA", json.dumps(requests[1:]))
        with closing(sqlite3.connect(self.relay)) as db:
            self.assertNotIn("ONLY-ALPHA", str(db.execute("SELECT * FROM messages").fetchall()))
        await foundation.close()


class ApiPrivateRoom(unittest.IsolatedAsyncioTestCase):
    @patch.dict('os.environ', GUITING_INNER_TRACE='0')
    async def test_api_writer_has_one_isolated_receipt_and_no_history_leak(self):
        from backend import api_web_generation as api
        import httpx
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        path = Path(td.name)/'api.db'
        with room.transaction(path) as db:
            db.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY,ts,direction,kind,text,meta)")
        enable(path)
        requests = []
        async def provider(req):
            requests.append(json.loads(req.content))
            answer = frame(str(requests[-1]["messages"]), draft()) if len(requests)==1 else "public reply"
            return httpx.Response(200,json={"choices":[{"finish_reason":"stop","message":{"content":answer}}]})
        writer = AsyncMock(return_value=dict(outcome="success",text="SAVED"))
        legacy = SimpleNamespace(RELAY_DB=path, STREAM_OUTPUT=False, PERSONA='fixture', LOOP_ASSISTANT_MAX_CHARS=16384,
            LOOP_MODEL_TOTAL_TIMEOUT_SECONDS=4, _uses_responses_api=lambda r:False,
            main_chain=lambda:[dict(model="demo",url="https://local.invalid",key="synthetic")],
            _chat_completion_body=lambda r,m,**kw:dict(messages=m,**kw), _check_provider_response=AsyncMock(),
            _provider_client=lambda **kw:httpx.AsyncClient(transport=httpx.MockTransport(provider)),
            build_ingest_messages=lambda t,**kw:[{"role":"user","content":t}], run_model=writer,relay_out=AsyncMock())
        runtime = api.ApiWebRuntime(legacy)
        runtime.start()
        for text in ["first","next"]:
            snap = context.snapshot(path, "session", "Asia/Singapore")
            m = runtime.store.accept("session",text,dict(api_session="session", channel="web",
                                                       source="relay", web_context_v1=snap))
            await runtime.ingest({"api_session":"session","id":m["id"],"text":text})
            await runtime.tasks[m["id"]]
            self.assertEqual(runtime.store.get("session", m["id"])["status"],"completed")
            writer.assert_awaited_once()
        self.assertEqual(writer.await_args.kwargs["selected_route"]["model"], "demo")
        self.assertEqual(writer.await_args.args[0][-1]["content"], "本轮私室写入回执：已保存。")
        self.assertNotIn("ONLY-ALPHA", str(writer.await_args))
        self.assertIn("私室写入回执：已保存", str(requests[1]))
        self.assertEqual(len(room.web(path)["entries"]), 1)
        self.assertEqual(len(requests),2)
        self.assertNotIn("ONLY-ALPHA", str(requests) + str(legacy.relay_out.await_args_list))
        with closing(sqlite3.connect(path)) as db:
            self.assertNotIn("ONLY-ALPHA", str(db.execute("SELECT * FROM messages").fetchall()))
        await runtime.close()
