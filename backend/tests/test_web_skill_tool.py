"""Synthetic Web turns. No model accounts, external MCPs or real chats."""
import json
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx

from backend import api_mcp_model, api_web_generation as api
from backend import web_core_settings as core, web_session_context as ctx, web_skill_tool as tool
from backend import web_mcp_chat as mcp
from backend.tests import test_web_relationship as fixture


def save(path, title="共读", body="只在调用后出现的说明", **overrides):
    return core.change(path, dict(dict(op="save", kind="skill", title=title, body=body, enabled=True,
                                      id=uuid4().hex, rev=0, skill_mode="model", skill_summary="一起讨论文学"),
                                  **overrides))["file"]


def key(file):
    return "s" + str(file["rev"])


class ModelSkills(fixture.Fixture, unittest.IsolatedAsyncioTestCase):
    def admit(self, sid, text="结尾那一页，你怎么想？", **extra):
        snapshot = ctx.snapshot(self.path, sid, text=text)
        meta = dict(api_session=sid, channel="web", source="relay", web_context_v1=snapshot, **extra)
        mid = self.api.accept(sid, text, meta)["id"]
        self.assertTrue(self.api.claim(sid, mid, text))
        return mid, meta

    async def test_catalog_only_and_manual_override(self):
        s = save(self.path, skill_summary="")
        save(self.path, "停用的合成文档", enabled=False)
        save(self.path, "仅手选的合成文档", skill_mode="manual")
        save(self.path, "触发", skill_mode="on_demand", triggers=["结尾"], turns=3, body="命中")
        mid, meta = self.admit("one")
        sent = ctx.prompt(meta, self.path)
        self.assertIn("共读", sent)
        self.assertIn("命中", sent)
        self.assertNotIn("只在调用后", sent)
        self.assertNotIn("停用的合成文档", sent)
        self.assertNotIn("仅手选的合成文档", sent)
        preview = core.preview(self.path, {"op":"preview", "text":"共读"})["preview"]
        self.assertFalse(next(x for x in preview if x["title"]=="共读")["included"])
        self.assertIsNone(core.read(self.path, s["id"])["file"]["skill_last_read"])
        self.assertEqual(tool.bind(mcp.Store(self.path), "one", mid).keys, {key(s):s["rev"]})
        mid, meta = self.admit("two", "/[共读] 别急")
        self.assertEqual(ctx.prompt(meta, self.path).count("只在调用后"), 1)
        self.assertIsNone(tool.bind(mcp.Store(self.path), "two", mid))
        self.assertNotIn("共读", ctx.prompt({ctx.META_KEY:ctx.snapshot(self.path,"two",text=None)},self.path))

    async def test_wrong_session_private_inactive_duplicate_budget_and_no_side_effects(self):
        a = save(self.path, body="a"*32000)
        b = save(self.path, "第二份", "b"*34000)
        mid, meta = self.admit("active")
        store = mcp.Store(self.path)
        self.assertIsNone(tool.bind(store, "other", mid))
        for field in ("private", "whisper", "web_deleted", "branch_origin"):
            with sqlite3.connect(self.path) as db:
                db.execute("UPDATE messages SET meta=? WHERE id=?", (json.dumps({**meta,field:True}),mid))
            self.assertIsNone(tool.bind(store, "active", mid))
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE messages SET meta=? WHERE id=?", (json.dumps(meta),mid))
        context = mcp.prepare(self.path,"active",mid)
        frozen = ctx.prompt(meta,self.path)
        c = save(self.path,"稍后启用")
        async def call(args):
            return json.loads(await context.invoke(tool.NAME,args))
        for args in ({}, {"key":[]}, {"key":key(c)}, {"key":key(a),"path":"x"}):
            self.assertNotIn("markdown", await call(args))
        self.assertEqual((await call({"key":key(a)}))["markdown"],"a"*32000)
        self.assertTrue(core.read(self.path,a["id"])["file"]["skill_last_read"])
        self.assertEqual((await call({"key":key(a)}))["status"],"already_read")
        self.assertEqual((await call({"key":key(b)}))["status"],"skill_budget")
        self.assertEqual(frozen,ctx.prompt(meta,self.path))
        self.assertEqual(store.actions("active")["actions"],[])
        self.api.finish("active",mid,status="interrupted")
        self.assertNotIn("markdown", await call({"key":key(b)}))

    async def test_edits_revoke_old_reads_and_keep_frozen_catalog(self):
        for op in ("toggle", "delete", "save"):
            s = save(self.path, title=op)
            mid, meta = self.admit(op)
            reader = tool.bind(mcp.Store(self.path), op, mid)
            before = ctx.prompt(meta,self.path)
            if op == "save":
                save(self.path, "新用途", id=s["id"],rev=s["rev"])
            else:
                core.change(self.path, dict(op=op, id=s["id"],rev=s["rev"],
                                            **({"enabled":False} if op == "toggle" else {})))
            self.assertEqual(before,ctx.prompt(meta,self.path))
            self.assertNotIn("markdown", reader.invoke({"key": key(s)}))
        for bad in ({"triggers":["t"]},{"turns":3},{"skill_summary":"x"*181},{"skill_summary":"x\ny"}):
            with self.assertRaises(core.Error):
                save(self.path, **bad)

    async def test_chat_completions_and_responses_with_or_without_tool_call(self):
        s = save(self.path)
        for i in range(4):
            sid, responses, use = "test"+str(i), bool(i&1), bool(i&2)
            mid, _ = self.admit(sid)
            requests = []

            async def provider(req):
                data = json.loads(req.content)
                requests.append(data)
                args = json.dumps({"key":key(s)})
                call = use and len(requests)==1
                if responses:
                    output = [dict(type="function_call",call_id="call1",name=tool.NAME,arguments=args)] if call else []
                    result = dict(status="completed",output=output,output_text="" if call else "完成")
                else:
                    msg = {"content":None if call else "完成"}
                    if call:
                        msg["tool_calls"] = [dict(type="function",id="call1",function=dict(name=tool.NAME,arguments=args))]
                    result = {"choices":[{"message":msg,"finish_reason":"tool_calls" if call else "stop"}]}
                return httpx.Response(200,json=result)

            legacy = SimpleNamespace(RELAY_DB=self.path, STREAM_OUTPUT=False, LOOP_ASSISTANT_MAX_CHARS=16384,
                LOOP_MODEL_TOTAL_TIMEOUT_SECONDS=5, _uses_responses_api=lambda r:responses,
                main_chain=lambda:[dict(model=sid,url="https://fixture.invalid",key="test")],
                _chat_completion_body=lambda r,m,**kw:dict(messages=m,**kw),
                _responses_body=lambda r,m,**kw:dict(input=m,**kw),
                _responses_text=lambda d:d["output_text"], _check_provider_response=AsyncMock(),
                _provider_client=lambda **kw:httpx.AsyncClient(transport=httpx.MockTransport(provider)),
                build_ingest_messages=lambda t,**kw:[dict(role="user",content=t)])
            messages = api.input_messages(legacy,sid,mid,"结尾那一页，你怎么想？")
            result = await api_mcp_model.generate(legacy,sid,mid,messages,AsyncMock(),lambda r:None)
            self.assertEqual(result["outcome"], "success")
            self.assertEqual(result["text"], "完成")
            self.assertEqual(len(requests), 1+int(use))
            first = requests[0]
            self.assertIn("一起讨论文学",str(first))
            self.assertIn(tool.NAME,str(first["tools"]))
            self.assertNotIn("只在调用后",str(first))
            self.assertNotIn("一起讨论文学",str(first["tools"]))
            if use:
                r = requests[-1]
                data = r["input"][-1]["output"] if responses else r["messages"][-1]["content"]
                self.assertEqual(json.loads(data)["markdown"], "只在调用后出现的说明")
            else:
                self.assertIsNone(core.read(self.path,s["id"])["file"]["skill_last_read"])


class NativeSkills(unittest.IsolatedAsyncioTestCase):
    from backend.tests.test_codex_image_deletion_native import NativeImageDeletionTests as _Native
    setUp = _Native.setUp
    native_fixture = _Native.native_fixture
    start_web_chat = _Native.start_web_chat

    async def test_existing_codex_thread_lists_and_reads_only_on_demand(self):
        requests, calls = [], []
        def respond(request, n, reply):
            requests.append(request)
            if not calls:
                return reply
            name, args = calls.pop(0)
            return dict(type="function_call", id=f"fc_{n}", call_id=f"call_{n}", name=name,
                        arguments=json.dumps(args), status="completed")
        sid = "skill-wire"
        foundation, _, _, send = await self.start_web_chat(sid, respond)
        await send("晚上好")
        s = save(self.relay)
        await send("你好")
        self.assertEqual(len(requests),2)
        self.assertIn("一起讨论文学",str(requests[-1]["input"]))
        self.assertNotIn("只在调用后",str(requests[-1]))
        self.assertIsNone(core.read(self.relay,s["id"])["file"]["skill_last_read"])
        calls.extend([("guiting_plugin_list",{}),
                      ("guiting_plugin_call",{"name":tool.NAME,"arguments":{"key":key(s)}})])
        await send("结尾那一页，你怎么想？")
        self.assertEqual(len(requests),5)
        self.assertIn(tool.NAME, requests[-2]["input"][-1]["output"])
        self.assertNotIn("只在调用后",str(requests[-2]))
        self.assertNotIn("一起讨论文学",str(requests[-1]["tools"]))
        result = json.loads(requests[-1]["input"][-1]["output"])
        self.assertEqual(result["markdown"],"只在调用后出现的说明")
        self.assertTrue(core.read(self.relay,s["id"])["file"]["skill_last_read"])
        self.assertEqual(self.runtime.chat_mcp.store.actions(sid)["actions"], [])
        await foundation.close()
