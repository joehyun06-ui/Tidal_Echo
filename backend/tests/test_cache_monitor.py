"""Synthetic paid-request and cache-boundary tests. No live endpoint or user data."""
import asyncio
import json
import sqlite3
import unittest
from unittest.mock import AsyncMock

from fastapi import HTTPException

from backend import api_stations as stations, api_mcp_model, cache_monitor as cache
from backend import usage_ledger as ledger, usage_ledger_capture as capture, web_context_budget as budget
from backend.tests import test_api_stations as fixtures
from backend.tests import test_web_model_routing as web
from backend.tests.test_usage_ledger_capture import provider_functions, sse

MIX = dict(input_tokens=27991, output_tokens=434, cache_read_input_tokens=25339,
           cache_creation_input_tokens=2649)
RATE = dict(currency="CNY", per_call="0.015", price_id="station", input_mode="auto")
ROUTE = dict(web.ROUTE, station_price=RATE, station_id="test", station_revision=1, station_name="站")
MESSAGES = [{"role":"system","content":"private persona"}, {"role":"user","content":"private settings"},
            {"role":"user","content":"private history"}, {"role":"user","content":"private clock"},
            {"role":"user","content":"question"}]


class MeterTests(unittest.IsolatedAsyncioTestCase):
    setUp = web.RouteTests.setUp

    def test_shared_projection_for_total_separate_inclusive_and_ambiguous(self):
        for raw, mode in [(dict(MIX, total_tokens=28425), "auto"), (dict(MIX, input_tokens=3), "auto"),
                          (dict(MIX, input_tokens=25342, total_tokens=28425), "auto"),
                          (MIX, "inclusive"), (dict(MIX, input_tokens=25342), "read_included"),
                          (dict(MIX, input_tokens=3), "separate"),
                          (dict(prompt_tokens=27991, completion_tokens=434, prompt_tokens_details={
                              "cached_tokens":25339, "cache_write_tokens":2649}), "auto")]:
            price = dict(input_mode=mode)
            norm = cache.normalize(raw, price)
            self.assertFalse(norm["issues"])
            self.assertEqual(norm["metrics"]["input"], 27991)
            self.assertEqual(norm["metrics"]["ordinary_input"], 3)
            self.assertEqual(norm["metrics"]["total"], 28425)
            self.assertEqual(budget.usage_fields(raw, price=price)["cached_input_tokens"], 25339)
        item = cache.normalize(MIX)
        self.assertIn("input_ambiguous", item["issues"])
        self.assertIsNone(item["metrics"]["input"])
        self.assertNotIn("input_tokens", budget.usage_fields(MIX))
        self.assertNotIn("total_tokens", budget.usage_fields(MIX))
        self.assertEqual(item["raw"], MIX)

    def test_unknown_zero_conflict_and_unreliable_money(self):
        for usage, status in [
            (dict(prompt_tokens=500, completion_tokens=10), "missing"),
            (dict(prompt_tokens=500, prompt_tokens_details={"cached_tokens":0}), "miss"),
            (dict(prompt_tokens=500, prompt_cache_hit_tokens=1), "hit"),
            (dict(input_tokens=1, cache_read_input_tokens=0, cache_creation_input_tokens=20), "miss"),
            (dict(prompt_tokens=500, prompt_cache_hit_tokens=499, prompt_cache_miss_tokens=20), "review"),
            (dict(prompt_tokens=0, completion_tokens=0, total_tokens=0), "review"),
            (dict(prompt_tokens=100, input_tokens=200), "review"),
            (dict(input_tokens=100, input_tokens_details={"cached_tokens":-2}), "review"),
            (dict(MIX, total_tokens=111), "review"), (MIX,"review"),
            (dict(prompt_tokens=10, prompt_tokens_details={"cached_tokens":4, "cache_write_tokens":7}),"review")]:
            price = dict(price_id="station", currency="CNY", per_million={"input":"1","output":"3"},
                         write_in_input_rate=True)
            api = dict(usage=usage, usage_complete=True, model="shared")
            stations.annotate(api, dict(ROUTE, model="shared", station_price=price), [])
            self.assertEqual(api["meter_v2"]["state"], status, usage)
            if status == "review":
                self.assertNotIn("reply_cost", api)

    def test_price_modes_roundtrip_and_validation(self):
        body = fixtures.form()
        body["prices"] += [dict(model="flat", rates={"per_call":"0.2"}, currency="EUR", input_mode="inclusive"),
                           dict(model="only", rates={}, currency="USD", input_mode="read_included")]
        data = stations.manage(self.legacy, body)
        self.assertEqual(data["stations"][1]["prices"][1:], body["prices"][1:])
        route = stations.route_for(self.legacy, data["saved"], 1, "flat")
        self.assertEqual(route["station_price"]["per_call"], "0.2")
        for invalid in [dict(input_mode="guess"), dict(rates={"per_call":"-1"}), dict(rates={"per_call":1}),
                        dict(rates={"per_call":"1","input":"2","output":"3"}), dict(rates={})]:
            with self.assertRaises(HTTPException):
                stations._prices([dict(body["prices"][0], **invalid)])

    async def measure(self, raw, *, route=ROUTE, version="v1", messages=MESSAGES,
                      stream=True, tools=None, collector=None, repeat=1, returned=None, retry=False):
        receipts = []
        turn = cache.Turn(dict(fixed_block=True, history_messages=1))
        @capture.observe_api(protocol="chat")
        async def complete(route, fail=False):
            capture.prepare_body(dict(messages=messages, stream=stream, tools=tools or []))
            if fail:
                raise RuntimeError("simulated failure")
            capture.reported_model(returned or route["model"], version)
            capture.usage(raw)
        with cache.capture(turn), capture.capture_scope(collector,"a","turn-1",receipts=receipts):
            if retry or not collector:
                with self.assertRaises(RuntimeError):
                    await complete(route, fail=True)
            for _ in range(repeat):
                await complete(route)
        api = dict(usage=raw, model=route["model"], usage_complete=bool(raw))
        if receipts:
            api.update(capture.reply_accounting(collector,"a","turn-1",receipts))
        stations.annotate(api, route, receipts, turn)
        return api, turn

    async def test_per_request_even_with_missing_usage_and_multiple_calls(self):
        collector = capture.ApiCollector(ledger.Ledger(self.root/"charges.sqlite"), [],
                                          fingerprint_key=b"synthetic-fingerprint-key-for-tests")
        for active in [collector, None]:
            for raw in [web.RAW, {}, MIX]:
                api, turn = await self.measure(raw, collector=active, repeat=2)
                self.assertEqual(len(turn.requests), 2)
                self.assertEqual(api["reply_cost"]["scope"], "reply_calls")
                self.assertEqual(api["reply_cost"]["requests"], 2)
                self.assertEqual(api["reply_cost"]["amounts"], [{"currency":"CNY","amount":"0.030"}])
        self.assertEqual(collector.captured, 6)
        self.assertTrue(all(r["cost"]["scope"]=="per_call" for r in collector.ledger.records("api")))
        self.assertEqual(ledger.build_view(collector.ledger,"api","a")["summary"]["costs"][0]["amount"],"0.090")

    async def test_retry_prices_only_success_and_alias_keeps_counter_mode(self):
        collector = capture.ApiCollector(ledger.Ledger(self.root/"retry.sqlite"), [],
                                          fingerprint_key=b"synthetic-fingerprint-key-for-tests")
        api, turn = await self.measure(web.RAW, collector=collector, retry=True)
        self.assertEqual(collector.captured, 2)
        self.assertEqual(len(turn.requests), 1)
        self.assertEqual(api["reply_cost"]["requests"], 1)
        self.assertEqual(api["reply_cost"]["priced"], 1)
        self.assertEqual(api["reply_cost"]["amounts"][0]["amount"], "0.015")
        price = dict(price_id="station", currency="CNY", per_million={"input":"1","output":"3"},
                     input_mode="inclusive", write_in_input_rate=True)
        alias, _ = await self.measure(MIX, route=dict(ROUTE, station_price=price),
                                      returned="build-2026", collector=collector)
        self.assertNotIn("reply_cost", alias)
        self.assertEqual(alias["meter_v2"]["metrics"]["input"], 27991)
        recorded = next(r for r in collector.ledger.records("api") if r["model"] == "build-2026")
        self.assertEqual(recorded["normalized"]["metrics"]["input"], 27991)
        self.assertIsNone(recorded["cost"]["amount"])

    async def test_groups_are_weighted_private_and_window_local(self):
        db = sqlite3.connect(self.db)
        self.addCleanup(db.close)
        async def record(raw, session="a", **opts):
            api, turn = await self.measure(raw, **opts)
            cache.record(db, api, turn, session)
            self.assertNotIn("private", json.dumps(api))
            return api["meter_v2"]["prefix_changes"]
        self.assertIsNone(await record(web.RAW))
        changed = [dict(m) for m in MESSAGES]
        changed[3]["content"]="new clock"
        self.assertEqual(await record(dict(prompt_tokens=900,prompt_cache_hit_tokens=0),messages=changed),["tail"])
        self.assertIsNone(await record(web.RAW, session="b"))
        self.assertIsNone(await record(web.RAW, version="v2"))
        self.assertIsNone(await record(web.RAW, stream=False))
        self.assertIsNone(await record(web.RAW, route=dict(ROUTE,model="other")))
        self.assertIsNone(await record(web.RAW, route=dict(ROUTE,station_id="b")))
        self.assertIsNone(await record(web.RAW,route=dict(ROUTE,url="https://other.invalid")))
        self.assertEqual(await record(MIX,tools=[{"name":"lookup"}],messages=changed),["tools"])
        changed[0]["content"]="new persona"
        changed[1]["content"]="new preferences"
        changed[2]["content"]="changed history"
        self.assertEqual(await record({},tools=[{"name":"lookup"}],messages=changed),["persona","settings","history"])
        rows = cache.groups(db,"test",cache.endpoint(ROUTE))
        self.assertEqual(len(rows),4)
        row = next(v for v in rows if v["review"])
        self.assertEqual([row[k] for k in ["input","cached","hit","miss","missing","review"]],[1100,160,2,1,1,1])
        self.assertEqual(len(cache.groups(db,"b",cache.endpoint(ROUTE))),1)
        contents = " ".join(db.iterdump())
        for value in ("private", "new clock", "lookup", ROUTE["key"], ROUTE["url"]):
            self.assertNotIn(value, contents)
        self.assertNotIn("fingerprints", str(rows))

    async def test_real_generation_and_version_report_without_collector(self):
        def handler(req):
            return sse([{"model":"shared","model_version":"build-7","choices":[{"delta":{"content":"ok"}}]},
                        {"choices":[],"usage":web.RAW}])
        self.legacy.run_model = provider_functions(handler)["run_model"]
        form = fixtures.form()
        form["prices"][0]["rates"]={"per_call":"0.05"}
        station = stations.manage(self.legacy, form)["saved"]
        await fixtures.StationTests.select(self,"a",station)
        rt = web.api.ApiWebRuntime(self.legacy)
        rt.start()
        self.addAsyncCleanup(rt.close)
        for i in range(2):
            mid = rt.store.accept("a","synthetic",web.META)["id"]
            await rt.ingest(dict(id=mid, session_id="a", text="synthetic"))
            await asyncio.gather(*list(rt.tasks.values()))
            with sqlite3.connect(self.db) as db:
                api = json.loads(db.execute("SELECT meta FROM messages WHERE direction='out' ORDER BY id DESC").fetchone()[0])["api"]
            self.assertEqual(api["meter_v2"]["state"], "hit")
            self.assertEqual(api["meter_v2"]["version"], "build-7")
            self.assertEqual(api["reply_cost"]["amounts"][0]["amount"],"0.05")
        saved = stations.manage(self.legacy)["stations"][1]
        self.assertEqual(saved["cache_groups"][0]["cached"],160)
        self.assertEqual(saved["usage"][0]["costs"],{"USD":"0.10"})

    async def test_actual_mcp_transport_sorts_without_mutating_definitions(self):
        bodies=[]
        def handler(req):
            bodies.append(req.content)
            return sse([{"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}],"usage":web.RAW}])
        fake=provider_functions(handler)
        self.legacy.STREAM_OUTPUT=True
        self.legacy.LOOP_MODEL_TOTAL_TIMEOUT_SECONDS=3
        self.legacy.LOOP_ASSISTANT_MAX_CHARS=6000
        for name in ("_chat_completion_body","_provider_client","_check_provider_response"):
            setattr(self.legacy,name,fake[name])
        defs=[{"name":"z","parameters":{"b":0,"a":1}},{"name":"a","parameters":{}}]
        for tools in (defs,[defs[1],{"name":"z","parameters":{"a":1,"b":0}}]):
            await api_mcp_model.round_trip(self.legacy,ROUTE,MESSAGES,tools,AsyncMock(),responses=False)
        self.assertEqual(bodies[0],bodies[1])
        self.assertEqual(json.loads(bodies[0])["tools"][0]["function"]["name"],"a")
        self.assertEqual(defs[0]["name"],"z")
