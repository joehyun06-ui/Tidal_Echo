"""Synthetic only. No credentials, model, native service or outbound network."""
import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, HTTPException
import httpx

from backend import inner_trace as trace, thought_routes, thought_store as store
from backend.api_web_generation import ApiWebRuntime
from backend.codex_web_completion import complete_codex_web_generation
from backend.thought_translation import DeepSeekTranslator, TranslationError

PROSE = "那一小段停顿。\n我到现在还听得见。"
LEGACY = "That little pause.\nI still hear it."
RESULT = {"outcome": "success", "text": json.dumps(dict(voice=PROSE, response_mode="listen"))}
TARGET = {"target_language": "zh-CN"}


class TraceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "web.db"
        with store.connect(self.path) as conn:
            conn.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY, ts TEXT, direction TEXT, kind TEXT, text TEXT, meta TEXT)")
        flags = patch.dict(os.environ, {"GUITING_INNER_TRACE": "1"})
        flags.start()
        self.addCleanup(flags.stop)

    def add(self, text, sid="a"):
        with store.connect(self.path) as conn:
            return conn.execute("INSERT INTO messages(direction,kind,text,meta) VALUES('in','user',?,?)",
                (text, json.dumps({"api_session": sid, "channel": "web", "source": "relay"}))).lastrowid

    def test_thresholds(self):
        for level, cases in {
            "quiet": ["我想吃草莓冰淇淋", "什么叫 API", "我不孤独", "翻译‘我快崩溃了’", "我没事了"],
            "active": ["再次意识到孤独", "我犹豫要不要去", "我突然想起那天", "我好开心"],
            "deep": ["我崩溃了", "我们又吵架", "我们分手吧", "我不知道该不该辞职"]}.items():
            for text in cases:
                event = trace.classify(text)
                prev = trace.Residual()
                self.assertEqual(trace.budget(event, prev, trace.advance(prev, event)), level, text)
        self.add("我很难过")
        self.assertEqual(trace.plan(self.path, "a", self.add("我好开心"))[0], "deep")

    async def test_ordinary_turn_silent_then_follow_up_only_on_invitation(self):
        write = AsyncMock(return_value=RESULT)
        async def turn(text, sid="a"):
            return await trace.prepare(self.path, sid, self.add(text, sid), "api", "persona", write)
        self.assertEqual(await turn("今天几号"), "")
        write.assert_not_called()
        self.assertIn("先倾听", await turn("再次意识到孤独"))
        hint = await turn("我想吃冰淇淋")
        self.assertIn("孤独", hint)
        self.assertNotIn("那一小段停顿", hint)
        self.assertEqual(await turn("我想吃冰淇淋", "b"), "")
        self.assertEqual(write.await_count, 1)
        await turn("接着说吧")
        self.assertEqual(json.loads(write.await_args.args[1])["signals"]["resumed"], "孤独")
        self.assertNotIn("那一小段停顿", str(write.await_args))
        self.assertEqual(await turn("今天几号"), "")
        await turn("我们刚吵架")
        self.assertIn("unresolved_conflict", await turn("换个话题"))
        self.assertEqual(await turn("我们和好了"), "")
        self.assertEqual(await turn("换个话题"), "")

    async def test_no_private_fields_no_padding_or_overflow(self):
        for value in ["<think>secret</think>中文", "句"*301, "  ", LEGACY]:
            self.assertEqual(trace.public_piece({"outcome":"success", "text":json.dumps(
                {"voice":value,"response_mode":"listen"})}, 300), ("",""))
        self.assertEqual(trace.public_piece({**RESULT, "reasoning_content":"private"}, 300), (PROSE, "listen"))
        mid = self.add("我很委屈")
        hint = await trace.prepare(self.path, "a", mid, "api", "", AsyncMock(side_effect=TimeoutError()))
        self.assertIn("委屈", hint)
        with store.connect(self.path) as db:
            self.assertIsNone(store.read(db, "a", "bad"))

    async def test_api_real_runtime_separates_writer_stream_and_reply(self):
        calls = []
        async def model(messages, **kwargs):
            calls.append((messages, kwargs))
            if kwargs.get("rewrite"):
                return RESULT
            kwargs["on_route"]({"model":"local"})
            await kwargs["progress_sink"]("正文")
            return dict(outcome="success", model="local", text="正文")
        legacy = SimpleNamespace(RELAY_DB=self.path, PERSONA="voice", run_model=model,
            build_ingest_messages=lambda text, **_: [dict(role="user", content=text)], relay_out=AsyncMock())
        runtime = ApiWebRuntime(legacy)
        runtime.start()
        self.addAsyncCleanup(runtime.close)
        for text in ("我想吃冰淇淋", "我很难过", "换个话题"):
            row = runtime.store.accept("a", text, dict(api_session="a",channel="web",source="relay"))
            await runtime.ingest(dict(id=row["id"],text=text,session_id="a"))
            await asyncio.gather(*list(runtime.tasks.values()))
        self.assertEqual(len(calls), 4)
        self.assertTrue(calls[1][1]["rewrite"])
        self.assertEqual(calls[1][0][0]["role"], "system")
        self.assertIn("直接用自然的简体中文", calls[1][0][0]["content"])
        self.assertNotIn("心迹写作规则", str(calls[2:]))
        self.assertNotIn("progress_sink", calls[1][1])
        self.assertIn("先倾听", str(calls[2]))
        self.assertNotIn("那一小段停顿", str(calls)+str(legacy.relay_out.await_args_list))
        with store.connect(self.path) as db:
            rows = db.execute("SELECT id,text,meta FROM messages WHERE kind='reply' ORDER BY id").fetchall()
            self.assertEqual([r["text"] for r in rows], ["正文"]*3)
            ids = [json.loads(r["meta"]).get("thought_id") for r in rows]
            self.assertFalse(ids[0] or ids[2])
            stored = store.read(db, "a", ids[1])
            self.assertEqual(stored["content"], PROSE)
            self.assertEqual(stored["source_language"], "zh-CN")

    async def test_native_writer_keeps_disposable_text_out_of_durable_turn(self):
        from backend.codex_mcp_chat import McpCodexWorker, ResubscribingCodexGenerationWorker
        mid = self.add("我很难过")
        worker = object.__new__(McpCodexWorker)
        worker.runtime = SimpleNamespace(relay_db=self.path)
        worker.chat_mcp = SimpleNamespace(active=dict(api_session="a", canonical_message_id=mid))
        session = {"api_session":"a", "model":"model-a"}
        with patch("backend.web_codex_rewrite.generate", new=AsyncMock(return_value=RESULT)) as write, \
             patch.object(ResubscribingCodexGenerationWorker, "_dispatch_turn", new=AsyncMock()) as main:
            await worker._dispatch_turn(5,session,"我很难过","persona")
            self.assertIs(write.await_args.kwargs["owned_session"], session)
            self.assertIn("直接用自然的简体中文", write.await_args.args[3])
            self.assertNotIn("心迹写作规则", main.await_args.args[2])
            self.assertIn("先倾听", main.await_args.args[2])
            self.assertNotIn("那一小段停顿", main.await_args.args[2])
        result = self.complete(mid)
        self.assertEqual(self.complete(mid)["message"], result["message"])
        self.assertNotIn("那一小段停顿", str(result))
        self.assertIn("thought_id", result["message"]["meta"])

    def complete(self, mid, status="completed"):
        return complete_codex_web_generation(self.path, callback_identity="cb1",
             generation_id=f"codex-gen-{mid}", client_message_id="request1", api_session="a", reply_to=mid,
             text="正文", ts="2026-12-12T00:00:00Z", finish_reason=status)

    def test_interrupted_never_exposes_card(self):
        mid = self.add("我很委屈")
        store.stage(self.path,"a",mid,"codex",PROSE)
        self.assertNotIn("thought_id", self.complete(mid,"interrupted")["message"]["meta"])

    async def test_foreign_only_output_skips_without_retry_or_state_change(self):
        mid = self.add("我很难过")
        write = AsyncMock(return_value={"outcome":"success", "text":json.dumps(
            {"voice":LEGACY, "response_mode":"weigh"})})
        hint = await trace.prepare(self.path, "a", mid, "codex", "Speak English.", write)
        write.assert_awaited_once()
        self.assertNotIn("权衡", hint)
        self.assertNotIn("little pause", hint)
        self.assertNotIn("thought_id", self.complete(mid)["message"]["meta"])
        with store.connect(self.path) as db:
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='thoughts'").fetchone())

    async def endpoints(self, *, chinese=False):
        mid = self.add("我很委屈")
        if chinese:
            await trace.prepare(self.path, "a", mid, "codex", "persona", AsyncMock(return_value=RESULT))
        else:
            store.stage(self.path,"a",mid,"codex",LEGACY)
        reply = self.complete(mid)["message"]
        tid = reply["meta"]["thought_id"]
        def check(request):
            if request.headers.get("authorization") != "Bearer fixture":
                raise HTTPException(401)
        relay = SimpleNamespace(app=FastAPI(), DB_PATH=self.path, check_auth=check)
        writer = SimpleNamespace(provider="isolated",model="v1",translate_text=AsyncMock(return_value="停顿。"))
        thought_routes.install(relay, writer)
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=relay.app),base_url="http://fixture")
        self.addAsyncCleanup(client.aclose)
        return client, writer, "/api/thoughts/"+tid, reply["id"]

    async def test_chinese_original_never_calls_translator_even_for_old_clients(self):
        client, writer, base, _ = await self.endpoints(chinese=True)
        client.headers["Authorization"] = "Bearer fixture"
        source = (await client.get(base+"?session_id=a")).json()
        self.assertEqual((source["content"], source["source_language"]), (PROSE, "zh-CN"))
        response = await client.post(base+"/translate?session_id=a", json=TARGET)
        self.assertEqual(response.json()["translation"], PROSE)
        writer.translate_text.assert_not_awaited()
        with store.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM thought_translations").fetchone()[0], 0)

    async def test_permission_id_only_cache_invalidation_and_erase(self):
        client, writer, base, rid = await self.endpoints()
        url = base+"/translate?session_id=a"
        self.assertEqual((await client.post(url,json=TARGET)).status_code,401)
        client.headers["Authorization"]="Bearer fixture"
        self.assertEqual((await client.post(url[:-1]+"b",json=TARGET)).status_code,404)
        self.assertEqual((await client.get(base+"?session_id=b")).status_code,404)
        self.assertEqual((await client.get(base+"?session_id=a")).json()["content"],LEGACY)
        for bad in [{**TARGET,"content":"arbitrary"}, {}, {"target_language":"en"}]:
            self.assertEqual((await client.post(url,json=bad)).status_code,400)
        writer.translate_text.assert_not_called()
        results = await asyncio.gather(*(client.post(url,json=TARGET) for _ in range(4)))
        self.assertEqual(sum(r.json()["cached"] for r in results),3)
        writer.translate_text.assert_awaited_once_with(LEGACY,None,"zh-CN")
        with store.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM messages").fetchone()[0],2)
            self.assertEqual(db.execute("SELECT content FROM thoughts").fetchone()[0],LEGACY)
            db.execute("UPDATE thoughts SET content='new source'")
        self.assertFalse((await client.post(url,json=TARGET)).json()["cached"])
        writer.model="v2"
        self.assertFalse((await client.post(url,json=TARGET)).json()["cached"])
        with store.connect(self.path) as db:
            db.execute("UPDATE messages SET meta=json_set(meta,'$.web_deleted',1) WHERE id=?",(rid,))
            self.assertEqual(db.execute("SELECT count(*) FROM thought_translations").fetchone()[0],0)
        self.assertEqual((await client.post(url,json=TARGET)).status_code,404)

    async def test_deleted_during_translation_is_not_cached(self):
        client, writer, base, rid = await self.endpoints()
        client.headers["Authorization"]="Bearer fixture"
        async def erase(*args):
            with store.connect(self.path) as db:
                db.execute("DELETE FROM messages WHERE id=?", (rid,))
            return "译文"
        writer.translate_text.side_effect=erase
        self.assertEqual((await client.post(base+"/translate?session_id=a",json=TARGET)).status_code,404)
        with store.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM thought_translations").fetchone()[0],0)

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY":"fixture"})
    async def test_deepseek_only_receives_prose_and_maps_errors(self):
        calls = []
        def handle(request):
            calls.append(json.loads(request.content))
            if len(calls)==1:
                return httpx.Response(503)
            return httpx.Response(200,json={"choices":[{"finish_reason":"stop",
                "message":{"content":"译文","reasoning_content":"private"}}]})
        translator = DeepSeekTranslator(transport=httpx.MockTransport(handle))
        self.assertEqual(await translator.translate_text(LEGACY),"译文")
        self.assertEqual(len(calls),2)
        self.assertEqual(calls[0]["messages"][1:], [dict(role="user",content=LEGACY)])
        self.assertEqual(calls[0]["thinking"],{"type":"disabled"})
        def fail(request):
            raise httpx.ReadTimeout("secret")
        with self.assertRaises(TranslationError) as error:
            await DeepSeekTranslator(transport=httpx.MockTransport(fail)).translate_text(LEGACY)
        self.assertEqual(error.exception.status,504)
