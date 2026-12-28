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
from backend.trace_inline import Inline, split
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
        scorer = AsyncMock(return_value={"outcome":"success", "text":'{"extra":[],"why":{}}'})
        hint = await inner_trace.prepare(self.path, sid, mid, provider, "角色", writer, scorer=scorer)
        if isinstance(hint, Inline):
            writer.assert_not_awaited()
            scorer.assert_not_awaited()
            data = (output or voice()).get("text")
            raw = ("<gt-heart>" + data + "</gt-heart>\n" if data else "") + "正文"
            self.assertEqual(hint.finish(raw), "正文")
            hint = hint.instruction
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
                r.writer.assert_not_awaited()
                r.scorer.assert_not_awaited()
                self.assertEqual(r.row["writing"],"valid")
                self.assertIn("第一人称",r.hint)
                self.assertNotIn(r.thought[0], r.hint)
                if msg in ("嗯","在吗"):
                    self.assertIn("约80～150字", r.hint)
                    self.assertIn("至多200字", r.hint)
                if msg=="要是你也在就好了。":
                    self.assertTrue(r.hint)
        self.select("natural",1)
        restored=await self.run_turn("在吗", "new")
        restored.writer.assert_not_awaited()
        self.assertEqual(restored.row["writing"],"skip")

    async def test_quiet_paragraph_and_limit_preserve_reply(self):
        self.select()
        for provider in ("api", "codex"):
            for length in (150, 200, 201):
                with self.subTest(provider=provider, length=length):
                    text = "好像还有一点舍不得。".ljust(length, "啊")
                    turn = await self.run_turn("嗯", f"{provider}{length}", provider, voice(text))
                    self.assertEqual(turn.row["level"], "quiet")
                    if length <= 200:
                        self.assertEqual(turn.thought[0], text)
                    else:
                        self.assertIsNone(turn.thought)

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
            # The annotation arrives with the answer. It cannot retroactively change this turn's cue.
            self.assertEqual(facts["trace_info"],dict(mode="companion",prepared=False,sensing="combined"))
            self.assertNotIn("trace_writing",facts)
            self.assertNotIn("灯",json.dumps(facts,ensure_ascii=False))
            meta["version_copy"]=True
            trace_outcomes(db,"a",[row])
            self.assertNotIn("trace_info",facts)

    async def test_search_can_share_one_reply_without_scoring_the_query(self):
        query = "帮我搜索我很难过这首诗"
        natural = await self.run_turn(query)
        self.assertFalse(natural.hint)
        natural.writer.assert_not_awaited()
        self.select()
        for i, msg in enumerate((query, "查一下新闻", "查询车次", "请查一下天气怎么样")):
            result = await self.run_turn(msg, sid="lookup" + str(i))
            self.assertIn("<gt-heart>", result.hint)
            self.assertIsNotNone(result.thought)
            self.assertEqual(result.row["level"], "quiet")
            self.assertEqual(json.loads(result.row["extra"]), [])
            result.writer.assert_not_awaited()
            result.scorer.assert_not_awaited()
        for msg in ("查一下新闻，别写心迹", "搜索新书。先不聊了", "查询车次，晚安", "搜索新闻，别再提了"):
            result = await self.run_turn(msg)
            self.assertNotIn("<gt-heart>", result.hint)
            self.assertIsNone(result.thought)
        self.assertIsNone((await self.run_turn("查一下新闻", private=True)).row)

    async def test_stops_and_no_crossing_privacy_or_sessions(self):
        self.select()
        for msg in ("这次别写心迹","别写心声了","先不聊了","帮我翻译这句话","今天几号","晚安","我不想说了","换个话题","这件事翻篇了","别再提了"):
            r=await self.run_turn(msg)
            r.writer.assert_not_awaited()
            r.scorer.assert_not_awaited()
            self.assertNotIn("<gt-heart>", r.hint)
        for marker in ("private","whisper","sensitive","ephemeral"):
            r=await self.run_turn("不应出现的秘密",**{marker:True})
            self.assertIsNone(r.row)
            r.writer.assert_not_awaited()
        self.add("另一段会话",sid="b")
        self.add("停止前的事")
        self.add("别再提了")
        r=await self.run_turn("吃了点东西")
        for word in ("不应出现的秘密","另一段会话","停止前的事"):
            self.assertNotIn(word,r.hint)

    async def test_annotations_can_be_disabled_and_invalid_notes_do_not_cost_a_retry(self):
        self.select()
        with patch.dict(os.environ,GUITING_TRACE_SCORER="0"):
            result=await self.run_turn("看见那盏灯了吗",output=voice(extra=["miss"],why={"miss":"那盏灯"}))
        self.assertEqual(json.loads(result.row["extra"]),[])
        self.assertEqual(json.loads(result.row["snapshot"])["sensing"],"rules")
        self.assertIsNotNone(result.thought)
        result.writer.assert_not_awaited()
        result.scorer.assert_not_awaited()
        malformed=await self.run_turn("嗯","other",output=voice(extra="miss",why=[]))
        self.assertIsNotNone(malformed.thought)
        self.assertEqual(json.loads(malformed.row["snapshot"])["sensing"],"error")
        malformed.writer.assert_not_awaited()
        malformed.scorer.assert_not_awaited()

    async def test_empty_missing_invalid_keep_reply_and_do_not_retry(self):
        self.select()
        for idx,(outcome,kind) in enumerate((({"text":""},"empty"),(voice(""),"empty"),
                (voice("<analysis>私密内容</analysis>"),"invalid"),(voice(secret="x"),"invalid"),
                (voice("片"*1001),"invalid"))):
            r=await self.run_turn("我好想你啊",str(idx),output=outcome)
            r.writer.assert_not_awaited()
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
        plan=await inner_trace.prepare(self.path,"a",mid,"api","",writer)
        writer.assert_not_awaited()
        self.assertIsInstance(plan, Inline)
        with thought_store.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM trace_observations").fetchone()[0],0)
            db.execute("DELETE FROM messages WHERE id=?",(mid,))
        self.assertEqual(plan.finish('<gt-heart>{"voice":"我来了"}</gt-heart>正文'), "正文")
        with thought_store.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM trace_observations").fetchone()[0],0)

    def test_partial_and_invalid_framing(self):
        raw = '<gt-heart>{"voice":"我来了"}</gt-heart>\n正文'
        for i in range(len(raw)+1):
            self.assertTrue("正文".startswith(split(raw[:i], live=True)[0]))
        self.assertEqual(split(raw + raw), ("正文\n正文", None))
        self.assertEqual(split("正文<gt-heart>不能发布"), ("正文", None))
        self.assertEqual(split("x < y"), ("x < y", None))
        self.assertEqual(split("<gt-heart>中断",live=True), ("",None))

    def test_unsolicited_tags_are_hidden_without_treating_json_as_a_card(self):
        from backend.trace_inline import public_reply
        for raw, expected in (
            ('<gt-heart>{"voice":"隐藏"}</gt-heart>\n正文', "正文"),
            ('开头<GT-HEART >隐藏</GT-HEART\n>结尾', "开头结尾"),
            ('开头<gt-heart>隐藏', "开头"),
            ('<gt-heart>{"voice":"隐藏"}\n正文', "正文"),
            ('<gt-heart>隐藏</gt-heart><gt-heart>隐藏</gt-heart>正文', "正文"),
            ('{"voice":"sample","gain":1}', '{"voice":"sample","gain":1}'),
            ('x < y，<article>正文</article>', 'x < y，<article>正文</article>'),
        ):
            with self.subTest(raw=raw):
                for end in range(len(raw)+1):
                    self.assertTrue(expected.startswith(public_reply(raw[:end], live=True)))
                self.assertEqual(public_reply(raw), expected)

    async def test_invalid_framing_drops_card_never_reissues(self):
        self.select()
        data = '{"voice":"我的心迹"}'
        for idx, raw in enumerate((
            '<gt-heart>{broken}</gt-heart>正文',
            '<gt-heart>' + data + '\n正文',
            data + '\n正文',
            '<gt-heart>{"voice":"甲","voice":"乙"}</gt-heart>正文',
            '<gt-heart>' + data + '</gt-heart><gt-heart>' + data + '</gt-heart>正文',
        )):
            sid = "case" + str(idx)
            writer = AsyncMock()
            mid = self.add("在呀", sid)
            plan = await inner_trace.prepare(self.path, sid, mid, "api", "仅用一次的人设", writer)
            self.assertNotIn("仅用一次的人设", plan.instruction)
            for i in range(len(raw) + 1):
                self.assertTrue("正文".startswith(split(raw[:i], live=True)[0]))
            self.assertEqual(plan.finish(raw), "正文")
            writer.assert_not_awaited()
            with thought_store.connect(self.path) as db:
                row = db.execute("SELECT writing FROM trace_observations WHERE mid=?", (mid,)).fetchone()
                self.assertNotEqual(row["writing"], "valid")

    async def test_stop_after_header_never_binds_partial_card(self):
        from backend.api_web_generation import ApiWebRuntime
        self.select()
        ready = asyncio.Event()
        async def model(messages, **options):
            options["on_route"]({"model":"fixture"})
            await options["progress_sink"]('<gt-heart>{"voice":"不应展示"}</gt-heart>\n半句')
            ready.set()
            await asyncio.Event().wait()
        run = AsyncMock(side_effect=model)
        api = ApiWebRuntime(SimpleNamespace(RELAY_DB=self.path, PERSONA="角色", run_model=run,
            relay_out=AsyncMock(), build_ingest_messages=lambda text, **kw: [{"role":"user", "content":text}]))
        api.start()
        self.addAsyncCleanup(api.close)
        r = api.store.accept("a", "我来啦", dict(api_session="a", channel="web", source="relay"))
        ack = await api.ingest(dict(id=r["id"], text=r["text"], session_id="a"))
        await asyncio.wait_for(ready.wait(), 3)
        self.assertEqual(api.status("a")["snapshot"]["text"], "半句")
        await api.stop("a", ack["generation_id"])
        await asyncio.gather(*list(api.tasks.values()))
        msg = api.store.notification("a", r["id"])["message"]
        self.assertEqual(msg["text"], "半句")
        self.assertNotIn("thought_id", msg["meta"])
        self.assertNotIn("不应展示", str(api.legacy.relay_out.await_args_list))
        run.assert_awaited_once()

    async def test_tool_round_history_does_not_resend_card(self):
        from backend.api_mcp_model import run
        for responses, inline in ((True, True), (False, True), (True, False), (False, False)):
            calls = []
            async def trip(legacy, route, history, defs, emit, *, responses):
                calls.append(str(history))
                if len(calls) > 1:
                    await emit("正文")
                    return "正文", {}, [], []
                raw = '<gt-heart>{"voice":"不回传"}</gt-heart>'
                await emit(raw)
                output = ([{"role":"assistant", "type":"message",
                    "content":[{"type":"output_text", "text":raw}]}] if responses
                    else {"role":"assistant", "content":raw})
                return raw, {}, output, [("id", "lookup", {})]
            with patch("backend.api_mcp_model.round_trip", new=trip):
                result = await run(SimpleNamespace(_uses_responses_api=lambda _: responses, LOOP_ASSISTANT_MAX_CHARS=4096),
                    {"model":"fixture"}, [], SimpleNamespace(definitions=lambda: [], invoke=AsyncMock(return_value="ok")),
                    AsyncMock(), inline=inline)
            self.assertEqual(result["outcome"], "success")
            self.assertEqual(len(calls), 2)
            self.assertNotIn("不回传", calls[-1])
            self.assertIn("ok", calls[-1])
            self.assertEqual(split(result["text"])[0], "正文")

    async def test_api_runtime_one_call_and_same_turn_card(self):
        from backend.api_web_generation import ApiWebRuntime
        self.select()
        seen=[]
        async def model(messages,**options):
            seen.append(messages)
            self.assertTrue(options.get("emit_stream"))
            options["on_route"]({"model":"fixture"})
            raw = "<gt-heart>" + voice("我刚才也在想这一刻。",extra=["miss"],why={"miss":"在就好了"})["text"] + "</gt-heart>\n正文"
            for token in raw:
                await options["progress_sink"](token)
            return dict(outcome="success",text=raw,model="fixture")
        api=ApiWebRuntime(SimpleNamespace(RELAY_DB=self.path,PERSONA="角色",run_model=model,
            relay_out=AsyncMock(),build_ingest_messages=lambda text,**kw:[{"role":"user","content":text}]))
        api.start()
        self.addAsyncCleanup(api.close)
        r=api.store.accept("a","要是你也在就好了。",dict(api_session="a",channel="web",source="relay"))
        await api.ingest(dict(id=r["id"],text=r["text"],session_id="a"))
        await asyncio.gather(*list(api.tasks.values()))
        self.assertEqual(len(seen),1)
        self.assertIn("<gt-heart>",str(seen[0]))
        self.assertEqual(str(seen[0]).count("要是你也在就好了。"), 1)
        emitted = [c.args[0] for c in api.legacy.relay_out.await_args_list if c.args[0].get("type") == "reply_delta"]
        self.assertEqual([c["text"] for c in emitted], ["正","正文"])
        self.assertNotIn("我刚才也在想",str(emitted))
        self.assertNotIn("我刚才也在想这一刻",str(seen[-1]))
        msg=api.store.notification("a",r["id"])["message"]
        self.assertEqual(msg["text"],"正文")
        self.assertEqual(msg["meta"]["public_process"]["trace_info"]["mode"],"companion")
        with thought_store.connect(self.path) as db:
            self.assertEqual(thought_store.read(db,"a",msg["meta"]["thought_id"])["message_id"],msg["id"])

        # Build the *next* request via the real Web history reader.
        import importlib
        from backend.api_web_generation import input_messages
        mid = self.add("第二句")
        with patch.dict(os.environ, API_LOOP_INTERNAL_TOKEN="test-internal-loop-token-1234567890",
                        RENDER_TELEGRAM_MVP="false"):
            loop = importlib.import_module("examples.api_loop")
            with patch.multiple(loop, RELAY_DB=self.path, PERSONA="唯一的角色",
                                TRANSIENT_CONTINUITY_ENABLED=False, history_n=lambda: 20):
                history = input_messages(loop, "a", mid, "第二句")
        self.assertEqual([entry["content"] for entry in history],
                         ["唯一的角色", "要是你也在就好了。", "正文", "第二句"])

    async def test_codex_no_isolation_uses_plain_once_never_private_writer(self):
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
            writer.assert_not_awaited()
            main.assert_awaited_once()
            self.assertNotIn("路灯亮了",main.await_args.args[2])
            self.assertEqual(text,main.await_args.args[2])

    async def test_summary_only_projection_and_legacy_fallback(self):
        self.select()
        synopsis = "我想把这一刻留久一点。"
        original = ("路灯亮了，我想把这一刻留久一点。刚才还有点惦记着要赶在天黑以前回去，"
                    "现在反倒盼着这条路再长一些。\n路边的店也许还开着，光是想到能绕过去"
                    "看看橱窗里有什么，心里就生出一点无缘无故的快活。")
        for i, supplied in enumerate((synopsis, "<think>不要展示</think>", None)):
            turn = await self.run_turn("嗯", sid=f"s{i}", output=voice(original, summary=supplied))
            turn.writer.assert_not_awaited()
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
                self.assertEqual(r.json()["summary"],synopsis if i==0 else original[:32]+"…")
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
