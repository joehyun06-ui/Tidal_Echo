"""Relationship state and permission boundaries. Local SQLite and synthetic transports only."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend import api_mcp_model as model, api_web_generation as api
from backend import web_session_context as ctx, web_session_context_routes as routes
from backend import web_mcp_chat as mcp, web_relationship as rel, web_remark_tool as tool
from backend.codex_generation_images import load_image_web_message
from backend.codex_generation_protocol import input_digest
from backend.tests import test_codex_mcp_chat as codex
from backend.tests import test_usage_ledger_creation as creation
from backend.tests import _support
from backend.web_codex_context import BOUNDARY, resumed_input
from backend.web_continuation import preview


def token(v):
    return {k: v[k] for k in ("relationship_id", "revision")}


def proposal(v, allow=True):
    return dict(token(v), request_id=v["pending"]["request_id"], allow=allow)


class Fixture:
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.path = Path(td.name) / "relay.db"
        with sqlite3.connect(self.path) as conn:
            conn.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY,ts,direction,kind,text,meta)")
            conn.execute("CREATE TABLE memory_documents(id INTEGER PRIMARY KEY,body TEXT)")
            conn.execute("INSERT INTO memory_documents(body) VALUES('untouched')")
        self.api = api.Store(self.path)
        self.api.initialize()
        self.v = rel.get(self.path)
        self.scope = self.v["relationship_id"]
        self.addCleanup(rel._PENDING.pop, self.scope, None)

    def edit(self, **fields):
        return rel.patch(self.path, {**token(rel.get(self.path)), **fields})

    def start(self, sid="a"):
        snap = ctx.snapshot(self.path, sid, "Asia/Singapore")
        row = self.api.accept(sid, "合成输入", dict(api_session=sid, channel="web", source="relay",
                                                   web_context_v1=snap))
        self.api.claim(sid, row["id"], "合成输入")
        return row["id"]

    def action(self, sid="a"):
        mid = self.start(sid)
        return mcp.prepare(self.path, sid, mid).remarks

    def args(self, value="云雀"):
        return {"relationship_id": self.scope, "remark": value}


class StateTests(Fixture, unittest.TestCase):
    def test_user_edit_does_not_touch_the_other_direction_identity_memory_or_chats(self):
        self.assertFalse(self.v[rel.ALLOW])
        cfg = dict(ctx.defaults(), user_name="日常称呼", identity="明确身份", relationship="设定")
        ctx.save(self.path, "a", {"revision": 0, "config": cfg})
        self.edit(user_remark_for_ai="北辰")
        self.edit(allow_ai_change_user_remark=True)
        self.edit(user_remark_for_ai="北辰")
        actual = rel.get(str(self.path))
        self.assertEqual((actual[rel.FOR_AI], actual[rel.FOR_USER], actual["revision"]), ("北辰", "", 2))
        self.assertEqual(ctx.get(self.path, "a")["config"], cfg)
        self.assertEqual(len(rel.history(self.path)["items"]), 1)
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(conn.execute("SELECT * FROM memory_documents").fetchall(), [(1, "untouched")])
            self.assertEqual(conn.execute("SELECT count(*) FROM messages").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM api_web_generations").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM web_session_context").fetchone()[0], 1)

    def test_preferences_cas_scope_preserves_identity_claims_and_pause(self):
        cfg = dict(ctx.defaults(), identity="不变", mode="安慰", state_enabled=False, relationship_enabled=False)
        ctx.save(self.path, "a", {"revision": 0, "config": cfg, "sleep_enabled": False})
        changes = {k: k for k in rel.FIELDS}
        data = dict(root_id="a", revision=1, changes=changes)
        result = rel.preferences(self.path, "a", data, write=True)
        self.assertEqual(result["fields"], changes)
        self.assertNotIn("identity", result["fields"])
        self.assertEqual(ctx.get(self.path, "a")["config"], {**cfg, **changes})
        self.assertFalse(ctx.get(self.path, "a")["sleep_enabled"])
        for bad in (data, dict(data, revision=2, root_id="b"), dict(data, revision=2, changes={"identity":"wrong"})):
            with self.assertRaises(ctx.ContextError):
                rel.preferences(self.path, "a", bad, write=True)
        self.assertEqual(rel.get(self.path), self.v)

    def test_authorized_action_commits_history_once_and_cannot_repeat(self):
        self.edit(user_remark_for_ai="北辰")
        self.edit(allow_ai_change_user_remark=True)
        act = self.action()
        result = act.invoke(self.args())
        self.assertEqual(result["status"], "success")
        self.assertTrue(result["executed"])
        self.assertFalse(act.invoke(self.args("其他"))["executed"])
        self.assertEqual(self.action("b").invoke(self.args())["status"], "unchanged")
        self.assertEqual(self.action("c").invoke(self.args("海棠"))["status"], "success")
        self.edit(user_remark_for_ai="星辰")
        self.assertEqual(rel.get(self.path)[rel.FOR_USER], "海棠")
        history = rel.history(self.path)["items"]
        self.assertEqual([(r["changed_by"], r["target"], r["previous_value"], r["new_value"]) for r in history],
                         [("user","ai","北辰","星辰"), ("ai","user","云雀","海棠"),
                          ("ai","user","","云雀"), ("user","ai","","北辰")])
        self.assertTrue(all(r["created_at"] and not r["approved_by_user"] for r in history))

    def test_permission_off_is_read_only_until_approval_and_denial_is_final(self):
        act = self.action()
        with closing(sqlite3.connect(self.path)) as conn:
            before = conn.execute("PRAGMA data_version").fetchone()
            receipt = act.invoke(self.args())
            self.assertEqual(before, conn.execute("PRAGMA data_version").fetchone())
        self.assertEqual(receipt, {"executed":False,"status":"approval_required"})
        state = rel.get(self.path)
        self.assertEqual(state[rel.FOR_USER], "")
        self.assertEqual(rel.history(self.path)["items"], [])
        deny = proposal(state, False)
        rel.decide(self.path, deny)
        self.assertEqual(rel.get(self.path), self.v)
        with self.assertRaises(ctx.ContextError):
            rel.decide(self.path, proposal(state))
        self.action("b").invoke(self.args())
        request = proposal(rel.get(self.path))
        for invalid in (dict(request, remark="恶意"), dict(request, allow=1),
                        dict(request, request_id="0"*32), dict(request, relationship_id="1"*32)):
            with self.assertRaises(ctx.ContextError):
                rel.decide(self.path, invalid)
        changed = rel.decide(self.path, request)
        self.assertFalse(changed[rel.ALLOW])
        self.assertEqual(changed[rel.FOR_USER], "云雀")
        self.assertTrue(rel.history(self.path)["items"][0]["approved_by_user"])
        with self.assertRaises(ctx.ContextError):
            rel.decide(self.path, request)

    def test_expired_and_obsolete_requests_never_execute(self):
        self.action().invoke(self.args())
        req = proposal(rel.get(self.path))
        with patch.object(rel.time, "monotonic", return_value=10**15), self.assertRaises(ctx.ContextError):
            rel.decide(self.path, req)
        self.action("b").invoke(self.args())
        req = proposal(rel.get(self.path))
        self.edit(allow_ai_change_user_remark=True)
        with self.assertRaises(ctx.ContextError):
            rel.decide(self.path, req)
        old = self.action("c")
        self.edit(allow_ai_change_user_remark=False)
        self.assertFalse(old.invoke(self.args())["executed"])
        self.assertIsNone(rel.get(self.path)["pending"])
        self.assertEqual(rel.history(self.path)["items"], [])

    def test_invalid_or_wrong_target_cannot_modify(self):
        act = self.action()
        for value in ("", " ", "\n", "a\x00", "a\u200b", "\u202ex", "<script>", "\ud800", "x"*33, 42, None, {}, True):
            self.assertFalse(act.invoke(self.args(value))["executed"])
            with self.assertRaises(ctx.ContextError):
                self.edit(user_remark_for_ai=value if value is not None else " ")
        other = rel.get(self.path.parent / "another.db")
        for args in (dict(self.args(), relationship_id=other["relationship_id"]), dict(self.args(), allow=True),
                     dict(self.args(), target="ai"), {"remark":"越权"}):
            self.assertFalse(act.invoke(args)["executed"])
        self.assertEqual(rel.get(self.path), self.v)

    def test_decision_and_direct_write_one_winner_under_contention(self):
        self.action().invoke(self.args())
        request = proposal(rel.get(self.path))
        def choose(_):
            try:
                rel.decide(self.path, request)
                return True
            except ctx.ContextError:
                return False
        with ThreadPoolExecutor(6) as pool:
            self.assertEqual(sum(pool.map(choose, range(6))), 1)
        self.edit(allow_ai_change_user_remark=True)
        jobs = [self.action("b"), self.action("c")]
        with ThreadPoolExecutor(2) as pool:
            outcomes = list(pool.map(lambda a: a.invoke(self.args("小羽"))["status"], jobs))
        self.assertEqual(outcomes.count("success"), 1)
        self.assertEqual(len(rel.history(self.path)["items"]), 2)

    def test_history_failure_rolls_back_and_never_returns_success(self):
        self.edit(allow_ai_change_user_remark=True)
        act = self.action()
        with sqlite3.connect(self.path) as conn:
            conn.execute("CREATE TRIGGER broken BEFORE INSERT ON web_remark_history BEGIN SELECT RAISE(ABORT,'fixture'); END")
        result = act.invoke(self.args())
        self.assertNotEqual(result["status"], "success")
        self.assertEqual(rel.get(self.path)[rel.FOR_USER], "")
        self.assertEqual(rel.history(self.path)["items"], [])

    def test_silent_history_failure_cannot_be_reported_as_success(self):
        self.edit(allow_ai_change_user_remark=True)
        act = self.action()
        with sqlite3.connect(self.path) as conn:
            conn.execute("CREATE TRIGGER skipped BEFORE INSERT ON web_remark_history BEGIN SELECT RAISE(IGNORE); END")
        self.assertFalse(act.invoke(self.args())["executed"])
        self.assertEqual(rel.get(self.path)[rel.FOR_USER], "")

    def test_history_and_sse_omit_snapshot_without_changing_the_receipt(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ):
            self.addCleanup(_support.clear_backend_app_modules)
            app = _support.load_app(td, telegram=False)
            self.edit(user_remark_for_ai="不进入历史缓存")
            snapshot = ctx.snapshot(self.path, "a")
            msg = dict(id=1, ts="t", direction="in", kind="user", text="合成输入",
                       meta={ctx.META_KEY: snapshot, "api_session":"a"})
            for payload in (app.app_payload(msg), app.plugin_payload(msg)):
                self.assertNotIn("不进入历史缓存", str(payload))
                self.assertNotIn(self.scope, str(payload))
            self.assertIn("不进入历史缓存", ctx.prompt(msg["meta"]))

    def test_native_reference_compaction_and_continuation_keep_only_current_names(self):
        ctx.save(self.path, "a", dict(revision=0, config=dict(ctx.defaults(), tone="温和")))
        jobs = self.path.parent / "jobs.db"
        with closing(sqlite3.connect(jobs)) as db, db:
            db.execute("""CREATE TABLE codex_generation_jobs(
                id,api_session,thread_id,status,turn_id,client_message_id,canonical_message_id,created_at)""")
            db.execute("INSERT INTO codex_generation_jobs VALUES(1,'a','thread','completed','t1','c1',1,'2026-01-01')")
        def add(value):
            self.edit(user_remark_for_ai=value)
            meta = dict(api_session="a", source="relay", channel="web", web_context_v1=ctx.snapshot(self.path, "a"))
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("INSERT INTO messages VALUES(NULL,1,'in','user','你好',?)", (json.dumps(meta),))
            return ctx.prompt(meta) + BOUNDARY + "你好"
        first = add("北辰")
        pack = preview(self.path, "a", "来源")["text"]
        self.assertNotIn("北辰", pack)
        current = add("星辰")
        job = dict(id=2, thread_id="thread", api_session="a", canonical_message_id=2)
        item = dict(type="userMessage", clientId="c1", content=[dict(type="text", text=first)])
        page = dict(data=[dict(id="t1", status="completed", items=[item])])
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE web_context_observations(session_id,payload)")
            budget = dict(canonical_message_id=1, context_window=100000, context_tokens=900)
            db.execute("INSERT INTO web_context_observations VALUES('a',?)", (json.dumps(budget),))
        short = resumed_input(self.path, jobs, job, job, current, page)
        self.assertIn("沿用上方设置", short)
        self.assertNotIn("北辰", short)
        self.assertIn("星辰", short)
        page["data"][0]["items"].append(dict(type="contextCompaction"))
        self.assertEqual(resumed_input(self.path, jobs, job, job, current, page), current)
        self.assertIn("星辰", current)
        self.assertIn("星辰", ctx.prompt({ctx.META_KEY:ctx.snapshot(self.path, "next")}) + BOUNDARY + pack)

    def test_paged_history(self):
        for i in range(34):
            self.edit(user_remark_for_ai="星星"+str(i))
        first = rel.history(self.path)
        rest = rel.history(self.path, first["next"])
        self.assertIsNone(rest["next"])
        self.assertEqual([i["id"] for i in first["items"]+rest["items"]], list(range(34, 0, -1)))
        self.assertEqual(self.edit(user_remark_for_ai=None)[rel.FOR_AI], "")

    def test_stopped_generation_fails_closed(self):
        self.edit(allow_ai_change_user_remark=True)
        act = self.action()
        self.api.finish("a", act.mid, status="interrupted")
        self.assertFalse(act.invoke(self.args())["executed"])
        self.assertEqual(rel.history(self.path)["items"], [])

    def test_current_turn_new_session_continuation_compaction_and_immutable_replay(self):
        self.edit(user_remark_for_ai="北辰")
        self.edit(allow_ai_change_user_remark=True)
        self.action().invoke(self.args())
        legacy = SimpleNamespace(RELAY_DB=self.path, build_ingest_messages=lambda t,**kw:[
            {"role":"system","content":"unchanged"}, {"role":"user","content":t}])
        def codex_input(sid, mid, digest=None):
            return load_image_web_message(self.path, canonical_message_id=mid, api_session=sid,
                upload_dir=self.path.parent, include_context=True, expected_digest=digest)
        ctx.save(self.path, "new", dict(revision=0, config=dict(ctx.defaults(), capsule_enabled=False)))
        for sid in ("new", "continuation"):
            mid=self.start(sid)
            messages = api.input_messages(legacy, sid, mid, "合成输入")
            self.assertEqual(messages[0]["content"], "unchanged")
            self.assertEqual(messages[-1]["content"], "合成输入")
            text=codex_input(sid,mid)
            self.assertIn(messages[-2]["content"],text)
            self.assertIn("北辰",text)
            self.assertIn("云雀",text)
            self.assertIn('"allow_ai_change_user_remark":true',text)
            self.assertIn("可自然称呼",text)
        self.edit(user_remark_for_ai="星辰")
        self.assertEqual(text,codex_input(sid,mid,input_digest(text)))
        self.assertNotIn("星辰",text)
        self.assertIn("星辰",ctx.prompt({ctx.META_KEY:ctx.snapshot(self.path,"new")}))
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(conn.execute("SELECT * FROM memory_documents").fetchall(),[(1,"untouched")])
            self.assertEqual({r[0] for r in conn.execute("SELECT text FROM messages")},{"合成输入"})


class ModelTests(Fixture, unittest.IsolatedAsyncioTestCase):
    async def run_api(self, sid, responses, *, prose=False, streaming=False, malformed=None):
        mid = self.start(sid)
        calls = []
        async def provider(req):
            data = json.loads(req.content)
            calls.append(data)
            # The cache-stable catalog is sorted by name, not by feature.
            definitions = [entry if responses else entry["function"] for entry in data["tools"]]
            self.assertEqual([fn["name"] for fn in definitions].count(tool.NAME), 1)
            fn = next(fn for fn in definitions if fn["name"] == tool.NAME)
            self.assertEqual(fn["parameters"]["properties"]["relationship_id"]["enum"], [self.scope])
            self.assertTrue(fn["strict"])
            self.assertNotIn("allow_ai_change_user_remark", fn["parameters"]["properties"])
            args = json.dumps(self.args(sid + "昵称"))
            if malformed == "duplicate":
                args = args[:-1] + ',"remark":"重复"}'
            call = len(calls)==1 and not prose
            text = "我把你备注改成云雀了" if prose else "本轮结束"
            if responses:
                output = [{"type":"function_call","call_id":"r-1","name":tool.NAME,"arguments":args}] if call else []
                value = {"status":"completed","output":output,"output_text":"" if call else text}
                events = [{"type":"response.completed","response":value}]
            else:
                msg = {"content":None if call else text}
                if call:
                    msg["tool_calls"] = [{"type":"function","id":"c-1","function":{"name":tool.NAME,"arguments":args}}]
                finish = "tool_calls" if call else "stop"
                if malformed == "stopped":
                    finish = "stop"
                value = {"choices":[{"finish_reason":finish,"message":msg}]}
                if call and streaming:
                    msg["tool_calls"][0]["index"]=0
                events = [{"choices":[{"finish_reason":finish,"delta":msg}]}]
            if not streaming:
                return httpx.Response(200,json=value)
            return httpx.Response(200,text="".join("data: "+json.dumps(e)+"\n\n" for e in events)+"data: [DONE]\n\n")
        legacy = SimpleNamespace(RELAY_DB=self.path, STREAM_OUTPUT=streaming, LOOP_ASSISTANT_MAX_CHARS=16384,
            LOOP_MODEL_TOTAL_TIMEOUT_SECONDS=4, _uses_responses_api=lambda r: responses,
            main_chain=lambda:[{"model":sid,"url":"https://local.invalid","key":"synthetic"}],
            _chat_completion_body=lambda r,m,**kw:dict(messages=m,**kw),
            _responses_body=lambda r,m,**kw:dict(input=m,**kw),
            _responses_text=lambda d:d["output_text"], _check_provider_response=AsyncMock(),
            _provider_client=lambda **kw:httpx.AsyncClient(transport=httpx.MockTransport(provider)),
            build_ingest_messages=lambda t,**kw:[{"role":"user","content":t}])
        result = await model.generate(legacy,sid,mid,api.input_messages(legacy,sid,mid,"合成输入"),AsyncMock(),lambda r:None)
        if malformed:
            self.assertEqual(result["outcome"], "dispatch_uncertain")
            self.assertEqual(len(calls), 1)
            return
        self.assertEqual(result["outcome"],"success")
        if prose:
            self.assertEqual(len(calls),1)
            return
        self.assertEqual(len(calls),2)
        return json.loads(calls[-1]["input"][-1]["output"] if responses else calls[-1]["messages"][-1]["content"])

    async def test_no_action_on_ambiguous_arguments_or_wrong_finish_reason(self):
        self.edit(allow_ai_change_user_remark=True)
        for streaming in (False, True):
            for mode in ("duplicate", "stopped"):
                await self.run_api(mode + str(streaming), False, streaming=streaming, malformed=mode)
                self.assertEqual(rel.get(self.path)[rel.FOR_USER], "")
                self.assertEqual(rel.history(self.path)["items"], [])

    async def test_no_text_based_write_even_with_permission(self):
        self.edit(allow_ai_change_user_remark=True)
        await self.run_api("m1",False,prose=True)
        await self.run_api("m2",True,prose=True)
        self.assertEqual(rel.get(self.path)[rel.FOR_USER],"")
        self.assertEqual(rel.history(self.path)["items"],[])

    async def test_both_function_formats_and_streams_without_external_plugins(self):
        self.edit(allow_ai_change_user_remark=True)
        for i in range(4):
            sid="model"+str(i)
            value=await self.run_api(sid,bool(i&1),streaming=bool(i&2))
            self.assertEqual(value["status"],"success")
            self.assertEqual(rel.get(self.path)[rel.FOR_USER],sid+"昵称")
        self.assertEqual(len(rel.history(self.path)["items"]),4)

    async def test_model_receives_pending_not_a_success(self):
        result=await self.run_api("m0",True)
        self.assertEqual(result,{"status":"approval_required","executed":False})
        self.assertEqual(rel.history(self.path)["items"],[])
        self.assertNotIn("request_id",result)
        self.assertEqual(rel.decide(self.path,proposal(rel.get(self.path)))[rel.FOR_USER],"m0昵称")


class CodexTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = codex.NativeTests.asyncSetUp
    params = codex.NativeTests.params

    async def prepare(self, allow):
        await self.manager.finish()
        state=rel.get(self.path)
        self.addCleanup(rel._PENDING.pop,state["relationship_id"],None)
        if allow:
            rel.patch(self.path, dict(token(state),allow_ai_change_user_remark=True))
        with sqlite3.connect(self.path) as conn:
            conn.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY,ts,direction,kind,text,meta)")
        snap=ctx.snapshot(self.path,"chat")
        meta={"api_session":"chat","source":"relay","channel":"web",ctx.META_KEY:snap}
        with sqlite3.connect(self.path) as conn:
            conn.execute("INSERT INTO messages(id,direction,kind,text,meta) VALUES(42,'in','user','fixture',?)",(json.dumps(meta),))
        self.store.save("chat",dict(revision=1,config_revision=1,plugin_ids=[]))
        await self.manager.begin(self.job)
        return self.params(arguments={"name":tool.NAME,"arguments":{"relationship_id":state["relationship_id"],"remark":"海棠"}})

    async def test_native_binding_and_success(self):
        args=await self.prepare(True)
        listing=await self.manager.handle(self.params(tool="guiting_plugin_list",arguments={},callId="list"))
        self.assertIn(tool.NAME,listing["contentItems"][0]["text"])
        for key in ("threadId","turnId"):
            self.assertFalse((await self.manager.handle(dict(args,**{key:"unrelated"})))["success"])
        self.assertEqual(rel.history(self.path)["items"],[])
        result=await self.manager.handle(args)
        self.assertTrue(result["success"],result)
        self.assertFalse((await self.manager.handle(args))["success"])
        self.assertEqual(rel.get(self.path)[rel.FOR_USER],"海棠")
        self.assertEqual(self.calls,[])

    async def test_direct_and_bridge_share_the_same_scope_and_one_write_limit(self):
        bridge = await self.prepare(True)
        args = bridge["arguments"]["arguments"]
        direct = self.params(tool=tool.NAME, arguments=args, callId="direct")
        for i, patch_fields in enumerate(({"threadId": "other"}, {"turnId": "other"},
                {"arguments": {**args, "relationship_id": "0"*32}}, {"arguments": {**args, "remark": "x"*33}},
                {"arguments": {**args, "allow_ai_change_user_remark": True}})):
            self.assertFalse((await self.manager.handle({**direct, **patch_fields, "callId": str(i)}))["success"])
        self.assertEqual(rel.history(self.path)["items"], [])
        self.assertTrue((await self.manager.handle(direct))["success"])
        self.assertFalse((await self.manager.handle(direct))["success"])
        bridge["arguments"]["arguments"] = {**args, "remark": "再次修改"}
        self.assertFalse((await self.manager.handle(bridge))["success"])
        self.assertEqual(rel.get(self.path)[rel.FOR_USER], "海棠")
        self.assertEqual(len(rel.history(self.path)["items"]), 1)
        self.assertEqual(self.calls, [])

    async def test_direct_call_cannot_overwrite_a_permission_change(self):
        args = (await self.prepare(True))["arguments"]["arguments"]
        rel.patch(self.path, {**token(rel.get(self.path)), rel.ALLOW: False})
        self.assertFalse((await self.manager.handle(self.params(tool=tool.NAME, arguments=args)))["success"])
        self.assertIsNone(rel.get(self.path)["pending"])
        self.assertEqual(rel.history(self.path)["items"], [])

    async def test_native_approval_required(self):
        args=await self.prepare(False)
        result=await self.manager.handle(args)
        self.assertFalse(result["success"])
        self.assertIn("approval_required",result["contentItems"][0]["text"])
        self.assertEqual(rel.get(self.path)[rel.FOR_USER],"")
        self.assertEqual(rel.decide(self.path,proposal(rel.get(self.path)))[rel.FOR_USER],"海棠")


class NativeRemarkWireTests(unittest.IsolatedAsyncioTestCase):
    # Real pinned App Server, temporary home, local fake Responses endpoint.
    from backend.tests.test_codex_image_deletion_native import NativeImageDeletionTests as _Native
    setUp = _Native.setUp
    native_fixture = _Native.native_fixture
    start_web_chat = _Native.start_web_chat

    @patch.dict(os.environ, GUITING_INNER_TRACE="0")
    async def test_direct_tool_on_wire_approval_then_autonomous_and_plain_text(self):
        await self.check_wire(False)

    @patch.dict(os.environ, GUITING_INNER_TRACE="0")
    async def test_existing_two_tool_thread_after_restart_uses_bridge_without_plugins(self):
        await self.check_wire(True)

    @patch.dict(os.environ, GUITING_INNER_TRACE="0")
    async def test_pre_bridge_opt_in_preserves_visible_chat_without_inference(self):
        await self.check_wire(False, legacy=True)

    async def enable_legacy(self, sid, manager, requests, tid):
        import asyncio
        import threading
        from backend import codex_generation_store as jobs, web_mcp_chat_routes as api_routes
        def auth(request):
            if request.headers.get("authorization") != "synthetic":
                raise HTTPException(401)
        def contents():
            with sqlite3.connect(self.relay) as db, sqlite3.connect(self.db) as native:
                return (db.execute("SELECT * FROM messages ORDER BY id").fetchall(),
                        native.execute("SELECT api_session FROM codex_sessions ORDER BY api_session").fetchall(),
                        native.execute("SELECT * FROM codex_generation_jobs ORDER BY id").fetchall())
        original = contents()
        authz = {"authorization": "synthetic"}
        app = FastAPI()
        sessions = SimpleNamespace(row_for_session=lambda s: {"provider": "codex"} if s == sid else None)
        integration = SimpleNamespace(_session_lock=threading.RLock(), session_authority=sessions)
        api_routes.install_loop(app, SimpleNamespace(RELAY_DB=self.relay, check_internal_auth=auth), integration, self.runtime)
        loop = asyncio.get_running_loop()
        relay = FastAPI()
        def proxy(path, method, body):
            pending = inner.request(method, path, json=body, headers=authz)
            response = asyncio.run_coroutine_threadsafe(pending, loop).result(timeout=15)
            if not response.is_success:
                raise HTTPException(response.status_code)
            return response.json()
        api_routes.install_relay(SimpleNamespace(app=relay, check_auth=auth, loop_json=proxy))
        async with (httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loop") as inner,
                    httpx.AsyncClient(transport=httpx.ASGITransport(app=relay), base_url="http://relay") as client):
            path = "/app/sessions/" + sid + "/mcp"
            enable = path + "/enable-tools"
            self.assertFalse(manager.supported(sid))
            self.assertEqual((await client.post(enable,json={})).status_code, 401)
            self.assertEqual((await inner.post(enable.replace("/app/", "/loop/"), json={})).status_code, 401)
            body = {"enable_tools": (await client.get(path,headers=authz)).json()["tool_upgrade_revision"]}
            self.assertEqual((await client.post(enable.replace(sid,"other"), headers=authz, json=body)).status_code,409)
            async def post(data):
                return await client.post(enable,headers=authz,json=data)
            self.assertEqual((await post({})).status_code,409)
            self.assertEqual((await post(dict(body,allow_ai_change_user_remark=True))).status_code,409)
            manager.active = {"id": 42}
            self.assertEqual((await post(body)).status_code,409)
            manager.active = None
            with patch.object(self.runtime.foundation.generation, "append_text_history", side_effect=OSError()):
                self.assertFalse((await post(body)).is_success)
            self.assertEqual(jobs.get_session(self.db,sid)["thread_id"], tid)
            self.assertEqual(original, contents())
            append = self.runtime.foundation.generation.append_text_history
            async def raced(*args):
                await append(*args)
                with sqlite3.connect(self.relay) as db:
                    db.execute("UPDATE messages SET text='revised' WHERE id=?", (original[0][-1][0],))
            with patch.object(self.runtime.foundation.generation, "append_text_history", side_effect=raced):
                self.assertEqual((await post(body)).status_code, 409)
            self.assertEqual(jobs.get_session(self.db,sid)["thread_id"], tid)
            with sqlite3.connect(self.relay) as db:
                db.execute("UPDATE messages SET text=? WHERE id=?", (original[0][-1][4], original[0][-1][0]))
            response = await post(body)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertTrue(response.json()["supported"])
            self.assertTrue(manager.supported(sid))
            self.assertEqual((await post(body)).status_code, 409)
            self.assertEqual(original, contents())
            self.assertEqual(len(requests), 1)
            self.assertFalse(rel.get(self.relay)[rel.ALLOW])
            self.assertNotEqual(jobs.get_session(self.db,sid)["thread_id"], tid)
            jobs.initialize(self.db)

    async def check_wire(self, bridge, *, legacy=False):
        from backend import codex_generation_store as jobs
        sid = "remark-wire"
        v = rel.get(self.relay)
        rid = v["relationship_id"]
        self.addCleanup(rel._PENDING.pop, rid, None)
        requests = []
        calls = []

        def respond(request, n, reply):
            requests.append(request)
            if not calls:
                reply["content"][0]["text"] = "我已经把备注改成别的了。"
                return reply
            name, args = calls.pop(0)
            return dict(type="function_call", id=f"fc_{n}", call_id=f"call_{n}", name=name,
                        arguments=json.dumps(args), status="completed")

        foundation, _, _, send = await self.start_web_chat(sid, respond)
        manager = self.runtime.chat_mcp
        if legacy:
            foundation.generation.install_chat_mcp(None)
            await send("原窗的第一条消息")
            foundation.generation.install_chat_mcp(manager)
            self.assertEqual(requests[-1]["tools"], [])
            await self.enable_legacy(sid, manager, requests, jobs.get_session(self.db, sid)["thread_id"])
        elif bridge:
            old = [x for x in manager.definitions() if x["name"] != tool.NAME]
            with patch.object(manager, "definitions", return_value=old), patch.object(manager, "turn_guide", return_value=None):
                await send("升级前的消息")
        else:
            await send("普通聊天")
        self.assertEqual(rel.history(self.relay)["items"], [])
        tid = jobs.get_session(self.db, sid)["thread_id"]
        self.assertTrue(tid)
        await foundation.runtime._fail_process("codex_app_server_unavailable", owner=foundation.runtime._process)

        async def change(remark, status):
            start = len(requests)
            args = dict(relationship_id=rid, remark=remark)
            if bridge:
                calls.extend([("guiting_plugin_list", {}),
                              ("guiting_plugin_call", {"name": tool.NAME, "arguments": args})])
            else:
                calls.append((tool.NAME, args))
            await send("修改我的备注")
            self.assertFalse(calls)
            sent = requests[start]
            if legacy:
                self.assertIn("原窗的第一条消息", str(sent["input"]))
            search = [x for x in sent["tools"] if x["type"] == "web_search"]
            self.assertEqual(len(search), 1)
            self.assertIs(search[0]["external_web_access"], True)
            self.assertEqual(len(sent["tools"]), 3 if bridge else 4)
            names = {x.get("name") for x in sent["tools"] if x["type"] == "function"}
            self.assertEqual(names, {"guiting_plugin_list", "guiting_plugin_call"} | (set() if bridge else {tool.NAME}))
            self.assertNotIn(rid, str(sent["tools"]))
            guide = [m for m in sent["input"] if m.get("role") == "developer" and "guiting_remarks" in str(m)]
            self.assertTrue(guide)
            self.assertIn("guiting_plugin_call", str(guide))
            self.assertNotIn(rid, str(guide))
            self.assertIn(rid, str(sent["input"]))
            self.assertEqual(len(requests)-start, 3 if bridge else 2)
            if bridge:
                self.assertIn(tool.NAME, requests[start+1]["input"][-1]["output"])
            result = json.loads(requests[-1]["input"][-1]["output"])
            self.assertEqual(result["status"], status)
            self.assertEqual(result["executed"], status == "success")
            self.assertEqual(jobs.get_session(self.db, sid)["thread_id"], tid)

        await change("星光", "approval_required")
        self.assertEqual(rel.get(self.relay)[rel.FOR_USER], "")
        self.assertEqual(rel.history(self.relay)["items"], [])
        rel.decide(self.relay, proposal(rel.get(self.relay)))
        rel.patch(self.relay, {**token(rel.get(self.relay)), rel.ALLOW: True})
        await change("晚风", "success")
        self.assertEqual(rel.get(self.relay)[rel.FOR_USER], "晚风")
        self.assertEqual([(x["new_value"], x["approved_by_user"]) for x in rel.history(self.relay)["items"]],
                         [("晚风", False), ("星光", True)])
        self.assertEqual(manager.store.actions(sid)["actions"], [])


class RouteTests(unittest.IsolatedAsyncioTestCase):
    setUp = creation.CreationTests.setUp
    make = creation.CreationTests.make

    async def test_both_auth_hops_and_no_model_endpoint_or_identity_write(self):
        def auth(r):
            if r.headers.get("authorization")!="synthetic":
                raise HTTPException(401)
        headers={"authorization":"synthetic"}
        self.legacy.check_internal_auth=auth
        self.legacy.read_internal_json=lambda r:r.json()
        loop=FastAPI()
        routes.install_loop(loop,self.legacy,self.integration)
        with TestClient(loop) as inner:
            def via(path,method,body):
                r=inner.request(method,path,json=body,headers=headers)
                if not r.is_success:
                    raise HTTPException(r.status_code)
                return r.json()
            relay=SimpleNamespace(app=FastAPI(),check_auth=auth,DB_PATH=self.relay,loop_json=via,dispatch_human_message=None)
            routes.install_relay(relay)
            with TestClient(relay.app) as outer:
                name="/app/relationship"
                prefs="/app/sessions/a/context/relationship"
                for method,path in [("GET",name),("PATCH",name),("GET",name+"/history"),
                                    ("POST",name+"/decision"),("GET",prefs),("PATCH",prefs)]:
                    self.assertEqual(inner.request(method,path.replace("/app/","/loop/")).status_code,401)
                    self.assertEqual(outer.request(method,path).status_code,401)
                v=outer.get(name,headers=headers)
                self.assertIn("no-store",v.headers["cache-control"])
                bad=json.dumps(token(v.json()))[:-1] + ',"allow_ai_change_user_remark":false,"allow_ai_change_user_remark":true}'
                self.assertEqual(outer.patch(name,headers=headers,content=bad).status_code,400)
                self.assertEqual(outer.patch(name,headers=headers,content="x"*16385).status_code,413)
                for fields in [dict(ai_remark_for_user="越权"),dict(identity="变更"),dict(allow_ai_change_user_remark=1)]:
                    self.assertEqual(outer.patch(name,headers=headers,json={**token(v.json()),**fields}).status_code,400)
                self.assertEqual(outer.post(name+"/set_user_remark",headers=headers,json={}).status_code,404)
                change=dict(token(v.json()),user_remark_for_ai="北辰")
                self.assertEqual(outer.patch(name,headers=headers,json=change).json()[rel.FOR_AI],"北辰")
                self.assertEqual(outer.patch(name,headers=headers,json=change).status_code,409)
                self.assertEqual(len(outer.get(name+"/history",headers=headers).json()["items"]),1)
                self.assertEqual(outer.get(prefs.replace("/a/","/missing/"),headers=headers).status_code,404)
                for sid in ("a","b"):
                    p=prefs.replace("/a/","/"+sid+"/")
                    data=dict(root_id=sid,revision=0,changes={"tone":"合成语气"})
                    self.assertEqual(outer.patch(p,headers=headers,json=data).json()["fields"]["tone"],"合成语气")
                    self.assertEqual(outer.patch(p,headers=headers,json=data).status_code,409)
