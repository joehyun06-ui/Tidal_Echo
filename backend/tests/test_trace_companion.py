"""No upstream calls. Exercise the same single-user setting and bound card pipeline."""
import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, HTTPException
import httpx

from backend import inner_trace, thought_routes, thought_store, trace_engine, trace_journal, trace_preferences
from backend.web_public_process import trace_outcomes


def voice(text="路灯亮了，我想把这一刻多留一会。", **kwargs):
    return dict(outcome="success", text=json.dumps(dict(voice=text, **kwargs), ensure_ascii=False))


class CompanionTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, GUITING_TRACE_ENGINE="full",
                                     GUITING_INNER_TRACE="1", GUITING_TRACE_SCORER="1"))
        self.path = Path(self.enterContext(TemporaryDirectory())) / "test.db"
        with thought_store.connect(self.path) as db:
            db.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY,ts TEXT,direction TEXT,kind TEXT,text TEXT,meta TEXT)")

    def select(self, mode="companion", revision=0):
        return trace_preferences.preference(self.path, dict(mode=mode, revision=revision))

    def add(self, text, sid="a", **meta):
        with thought_store.connect(self.path) as db:
            return db.execute("INSERT INTO messages(ts,direction,kind,text,meta) VALUES(?,'in','user',?,?)",
                              (str(time.time()), text, json.dumps(dict(channel="web", api_session=sid, source="relay", **meta)))).lastrowid

    async def run_turn(self, text, sid="a", provider="api", output=None, **meta):
        mid = self.add(text, sid, **meta)
        writer = AsyncMock(return_value=output or voice())
        if isinstance(output, Exception):
            writer.side_effect = output
        scorer = AsyncMock(return_value={"outcome":"success", "text":'{"extra":[],"why":{}}'})
        hint = await inner_trace.prepare(self.path, sid, mid, provider, "角色", writer, scorer=scorer)
        with thought_store.connect(self.path) as db:
            row = db.execute("SELECT writing,level,extra,snapshot FROM trace_observations WHERE mid=?", (mid,)).fetchone()
            thought = db.execute("SELECT content FROM thoughts WHERE prompt_id=?", (mid,)).fetchone() if db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='thoughts'").fetchone() else None
        return SimpleNamespace(mid=mid, writer=writer, scorer=scorer, hint=hint, row=row, thought=thought)

    async def test_authenticated_revision_and_durable_default(self):
        def auth(req):
            if req.headers.get("authorization") != "Bearer fixture":
                raise HTTPException(401)
        app = FastAPI()
        trace_journal.install(SimpleNamespace(app=app, check_auth=auth, DB_PATH=self.path))
        endpoint = "/api/thoughts/settings/mode"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as c:
            payload = dict(mode="companion", revision=0)
            self.assertEqual((await c.get(endpoint)).status_code, 401)
            self.assertEqual((await c.post(endpoint,json=payload)).status_code, 401)
            c.headers["authorization"] = "Bearer fixture"
            r = await c.get(endpoint)
            self.assertEqual(r.json(), dict(mode="natural",revision=0))
            self.assertIn("no-store",r.headers["cache-control"])
            for invalid in [None,{},[],dict(payload,revision=True),dict(payload,revision=-1),dict(payload,mode="bad"),dict(payload,extra=1)]:
                self.assertEqual((await c.post(endpoint,json=invalid)).status_code,400)
            self.assertEqual((await c.post(endpoint,content=b" "*257)).status_code,413)
            results=await asyncio.gather(c.post(endpoint,json=payload),c.post(endpoint,json=payload))
            self.assertEqual(sorted(r.status_code for r in results),[200,409])
            self.assertEqual((await c.get(endpoint)).json(),dict(mode="companion",revision=1))
            self.assertEqual((await c.post(endpoint,json=dict(payload,revision=1))).json()["revision"],1)
            self.assertEqual((await c.post(endpoint,json=dict(mode="natural",revision=1))).json(),dict(mode="natural",revision=2))

    async def test_default_switch_both_routes_and_restore(self):
        a=await self.run_turn("在吗")
        a.writer.assert_not_awaited()
        self.select()
        for provider in ("api","codex"):
            for msg in ("在吗","在吗","嗯","我要去楼下散步","要是你也在就好了。","我今天不开心","我好想你啊"):
                r=await self.run_turn(msg, provider, provider)
                r.writer.assert_awaited_once()
                r.scorer.assert_not_awaited()
                self.assertEqual(r.row["writing"],"valid")
                self.assertIn("第一人称",r.writer.await_args.args[0])
                self.assertNotIn(r.thought[0], r.hint + r.writer.await_args.args[1])
                if msg in ("嗯","在吗"):
                    self.assertEqual(r.writer.await_args.args[-1],80)
                if msg=="要是你也在就好了。":
                    self.assertTrue(r.hint)
        self.select("natural",1)
        restored=await self.run_turn("在吗", "new")
        restored.writer.assert_not_awaited()
        self.assertEqual(restored.row["writing"],"skip")

    async def test_soft_signals_and_no_synthetic_positive(self):
        self.select()
        for i, pair in enumerate([("我一直在等你来找我。","miss"),("我想和你待一会儿","attachment"),
                                  ("感觉你好像离我远了一点","tenderness"),("你刚刚好冷淡","tenderness")]):
            msg, key = pair
            r=await self.run_turn(msg,str(i))
            self.assertIn(key,json.loads(r.row["extra"]))
            self.assertTrue(r.hint)
        self.assertFalse(trace_engine.quiet_signals("我没有在等你来找我"))
        r=await self.run_turn("你在做什么",output=voice(extra=["miss","anger"],why={"miss":"没有这句话","anger":"你在做什么"}))
        self.assertEqual(json.loads(r.row["extra"]),[])

    async def test_grounded_combined_result_and_projection(self):
        self.select()
        r=await self.run_turn("要是你也能看见那盏灯。",output=voice(extra=["miss"],why={"miss":"看见那盏灯。"}))
        self.assertEqual(json.loads(r.row["extra"]),["miss"])
        self.assertTrue(r.hint)
        self.assertNotIn("看见那盏灯",r.hint)
        facts=dict(version=1,provider="api",question_id=r.mid)
        meta=dict(channel="web",api_session="a",source="api_generation",provider="api",generation_id=f"api-gen-{r.mid}",
                  reply_to=str(r.mid),finish_reason="completed",public_process=facts)
        row=dict(direction="out",kind="reply",meta=meta)
        with thought_store.connect(self.path) as db:
            rid=db.execute("INSERT INTO messages(direction,kind,text,meta) VALUES('out','reply','示例',?)",(json.dumps(meta),)).lastrowid
            thought_store.seal(db,rid,meta)
            meta["thought_id"]=db.execute("SELECT id FROM thoughts WHERE message_id=?",(rid,)).fetchone()[0]
            trace_outcomes(db,"a",[row])
            self.assertEqual(facts["trace_info"],dict(mode="companion",prepared=True,sensing="combined"))
            self.assertNotIn("trace_writing",facts)
            self.assertNotIn("灯",json.dumps(facts,ensure_ascii=False))
            meta["version_copy"]=True
            trace_outcomes(db,"a",[row])
            self.assertNotIn("trace_info",facts)

    async def test_stops_and_no_crossing_privacy_or_sessions(self):
        self.select()
        for msg in ("这次别写心迹","别写心声了","先不聊了","帮我翻译这句话","今天几号","晚安","我不想说了","换个话题","这件事翻篇了","别再提了"):
            r=await self.run_turn(msg)
            r.writer.assert_not_awaited()
            r.scorer.assert_not_awaited()
        for marker in ("private","whisper","sensitive","ephemeral"):
            r=await self.run_turn("不应出现的秘密",**{marker:True})
            self.assertIsNone(r.row)
            r.writer.assert_not_awaited()
        self.add("另一段会话",sid="b")
        self.add("停止前的事")
        self.add("别再提了")
        r=await self.run_turn("吃了点东西")
        for word in ("不应出现的秘密","另一段会话","停止前的事"):
            self.assertNotIn(word,r.writer.await_args.args[1])

    async def test_annotations_can_be_disabled_and_invalid_notes_do_not_cost_a_retry(self):
        self.select()
        with patch.dict(os.environ,GUITING_TRACE_SCORER="0"):
            result=await self.run_turn("看见那盏灯了吗",output=voice(extra=["miss"],why={"miss":"那盏灯"}))
        self.assertEqual(json.loads(result.row["extra"]),[])
        self.assertEqual(json.loads(result.row["snapshot"])["sensing"],"rules")
        self.assertIsNotNone(result.thought)
        result.writer.assert_awaited_once()
        result.scorer.assert_not_awaited()
        malformed=await self.run_turn("嗯","other",output=voice(extra="miss",why=[]))
        self.assertIsNotNone(malformed.thought)
        self.assertEqual(json.loads(malformed.row["snapshot"])["sensing"],"error")
        malformed.writer.assert_awaited_once()
        malformed.scorer.assert_not_awaited()

    async def test_empty_timeout_invalid_keep_reply_and_do_not_retry(self):
        self.select()
        for idx,(outcome,kind) in enumerate(((TimeoutError(),"timeout"),(voice(""),"empty"),
                (voice("<analysis>私密内容</analysis>"),"invalid"),(voice(secret="x"),"invalid"),
                (voice("片"*1001),"invalid"))):
            r=await self.run_turn("我好想你啊",str(idx),output=outcome)
            r.writer.assert_awaited_once()
            self.assertEqual(r.row["writing"],kind)
            self.assertIsNone(r.thought)
            self.assertTrue(r.hint)
        with patch.dict(os.environ,GUITING_INNER_TRACE="0"):
            turned_off=await self.run_turn("我好想你啊")
            turned_off.writer.assert_not_awaited()
            self.assertIsNone(turned_off.row)

    async def test_cancel_and_deletion_never_bind(self):
        self.select()
        mid=self.add("回来啦")
        writer=AsyncMock(side_effect=asyncio.CancelledError())
        with self.assertRaises(asyncio.CancelledError):
            await inner_trace.prepare(self.path,"a",mid,"api","",writer)
        async def deleted(*args):
            with thought_store.connect(self.path) as db:
                db.execute("DELETE FROM messages WHERE id=?",(mid,))
            return voice()
        await inner_trace.prepare(self.path,"a",mid,"api","",deleted)
        with thought_store.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM trace_observations").fetchone()[0],0)

    async def test_api_runtime_one_writer_no_classifier_and_same_turn_card(self):
        from backend.api_web_generation import ApiWebRuntime
        self.select()
        seen=[]
        async def model(messages,**options):
            seen.append(messages)
            if not options.get("emit_stream"):
                return voice("我刚才也在想这一刻。",extra=["miss"],why={"miss":"在就好了"})
            options["on_route"]({"model":"fixture"})
            await options["progress_sink"]("正文")
            return dict(outcome="success",text="正文",model="fixture")
        api=ApiWebRuntime(SimpleNamespace(RELAY_DB=self.path,PERSONA="角色",run_model=model,
            relay_out=AsyncMock(),build_ingest_messages=lambda text,**kw:[{"role":"user","content":text}]))
        api.start()
        self.addAsyncCleanup(api.close)
        r=api.store.accept("a","要是你也在就好了。",dict(api_session="a",channel="web",source="relay"))
        await api.ingest(dict(id=r["id"],text=r["text"],session_id="a"))
        await asyncio.gather(*list(api.tasks.values()))
        self.assertEqual(len(seen),2)
        self.assertIn("心迹写作规则",str(seen[0]))
        self.assertNotIn("我刚才也在想这一刻",str(seen[-1]))
        msg=api.store.notification("a",r["id"])["message"]
        self.assertEqual(msg["text"],"正文")
        self.assertEqual(msg["meta"]["public_process"]["trace_info"]["mode"],"companion")
        with thought_store.connect(self.path) as db:
            self.assertEqual(thought_store.read(db,"a",msg["meta"]["thought_id"])["message_id"],msg["id"])

    async def test_codex_runtime_one_disposable_writer_no_mcp_dispatch(self):
        from backend.codex_mcp_chat import McpCodexWorker, ResubscribingCodexGenerationWorker
        self.select()
        text="要是你也在就好了。"
        mid=self.add(text)
        worker=object.__new__(McpCodexWorker)
        worker.runtime=SimpleNamespace(relay_db=self.path)
        worker.chat_mcp=SimpleNamespace(active=dict(api_session="a",canonical_message_id=mid))
        with patch("backend.web_codex_rewrite.generate",new=AsyncMock(return_value=voice())) as writer, \
             patch.object(ResubscribingCodexGenerationWorker,"_dispatch_turn",new=AsyncMock()) as main:
            await worker._dispatch_turn(1,{"api_session":"a"},text,"角色")
            writer.assert_awaited_once()
            self.assertEqual(writer.await_args.args[2],f"trace-{mid}")
            main.assert_awaited_once()
            self.assertNotIn("路灯亮了",main.await_args.args[2])
            self.assertIn("当前用户消息",main.await_args.args[2])

    async def test_summary_only_projection_and_legacy_fallback(self):
        self.select()
        synopsis = "我想把这一刻留久一点。"
        original = "路灯亮了，我想把这一刻多留一会。"
        for i, supplied in enumerate((synopsis, "<think>不要展示</think>", None)):
            turn = await self.run_turn("嗯", sid=f"s{i}", output=voice(original, summary=supplied))
            turn.writer.assert_awaited_once()
            turn.scorer.assert_not_awaited()
            self.assertNotIn(synopsis, turn.hint)
            meta = dict(channel="web",api_session=f"s{i}",source="api_generation",provider="api",
                        reply_to=str(turn.mid),finish_reason="completed")
            with thought_store.connect(self.path) as db:
                rid=db.execute("INSERT INTO messages(direction,kind,text,meta) VALUES('out','reply','正文',?)",
                               (json.dumps(meta),)).lastrowid
                thought_store.seal(db,rid,meta)
                saved=json.loads(db.execute("SELECT meta FROM messages WHERE id=?",(rid,)).fetchone()[0])
                tid=saved["thought_id"]
                self.assertNotIn("summary",saved)
                row=thought_store.read(db,f"s{i}",tid)
                self.assertEqual(row["summary"],synopsis if i==0 else None)
            def auth(req):
                if req.headers.get("authorization")!="Bearer fixture":
                    raise HTTPException(401)
            app=FastAPI()
            translator=SimpleNamespace(translate_text=AsyncMock())
            thought_routes.install(SimpleNamespace(app=app,DB_PATH=self.path,check_auth=auth),translator)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://local") as c:
                url=f"/api/thoughts/{tid}?session_id=s{i}"
                self.assertEqual((await c.get(url+"&preview=1")).status_code,401)
                c.headers["authorization"]="Bearer fixture"
                self.assertEqual((await c.get(f"/api/thoughts/{tid}?session_id=wrong&preview=1")).status_code,404)
                r=await c.get(url+"&preview=1")
                self.assertEqual(r.status_code,200)
                self.assertIn("no-store",r.headers["cache-control"])
                self.assertNotIn("content",r.json())
                self.assertEqual(r.json()["summary"],synopsis if i==0 else original)
                self.assertEqual((await c.get(url)).json()["content"],original)
                with thought_store.connect(self.path) as db:
                    db.execute("DELETE FROM messages WHERE id=?",(rid,))
                self.assertEqual((await c.get(url+"&preview=1")).status_code,404)
            translator.translate_text.assert_not_awaited()

    def test_read_legacy_table_then_migrate_on_write(self):
        with thought_store.connect(self.path) as db:
            db.execute("""CREATE TABLE thoughts(id TEXT PRIMARY KEY,session_id TEXT NOT NULL,
                provider TEXT NOT NULL,prompt_id INTEGER UNIQUE NOT NULL,message_id INTEGER UNIQUE,
                content TEXT NOT NULL,source_language TEXT,created_at INTEGER DEFAULT (unixepoch()))""")
            thought_store.initialize(db)
            self.assertIn("summary",{r[1] for r in db.execute("PRAGMA table_info(thoughts)")})
            thought_store.initialize(db)
        self.assertEqual(thought_store.preview({"content":"甲"*50}),"甲"*32+"…")
