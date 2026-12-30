"""Everything here uses synthetic prompts and HTTPX MockTransport. No upstream network."""
import asyncio
from contextlib import closing
import json
import sqlite3
import unittest
from unittest.mock import patch

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend import cache_monitor as monitor, cache_probe as probe, cache_probe_jobs as jobs
from backend import cache_window as window, api_stations as stations, provider_settings as provider
from backend.tests import test_api_stations as fixtures, test_web_model_routing as web


def receipt(idx, amount="0.025", currency="USD"):
    return dict(billing=dict(charge_id=f"txn-private-{idx}", amount=amount, currency=currency))


class ProbeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        web.RouteTests.setUp(self)
        self.form = fixtures.form()
        self.form["prices"][0]["rates"] = {"per_call": "0.02"}
        self.station = stations.manage(self.legacy, self.form)["saved"]
        self.query = dict(action="probe_quote", id=self.station, revision=1, model="shared", binding="")

    async def start(self):
        return dict(self.query, action="probe_run", confirm=True,
                    ticket=(await jobs.operation(self.legacy, self.query))["ticket"])

    async def status(self):
        return await jobs.operation(self.legacy, dict(self.query, action="probe_status"))

    async def test_preflight_auth_no_spend_and_strict_binding(self):
        app = FastAPI()
        provider.install_loop(app, self.legacy)
        path = "/loop/provider/api/stations"
        with TestClient(app) as client, patch.object(probe, "run") as run:
            self.assertEqual(client.post(path, json=self.query).status_code, 401)
            def post(body):
                return client.post(path, headers={"x-test":"yes"}, json=body)
            for addition in (dict(url="https://else.invalid"), dict(key="replaced"), dict(messages=[]),
                             dict(id=""), dict(model=[]), dict(revision=True)):
                self.assertEqual(post(dict(self.query, **addition)).status_code, 400)
            response = post(self.query)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["quote"]["estimate"], "0.1")
            self.assertNotIn(self.form["key"], response.text)
            self.assertEqual(post(dict(self.query,model="other")).json()["detail"], "probe_price_required")
            req = await self.start()
            for change in (dict(ticket="x"), dict(confirm=1), dict(confirm=False), dict(revision=0)):
                self.assertEqual(post(dict(req, **change)).status_code, 409)
            with sqlite3.connect(self.db) as db:
                db.execute("UPDATE web_cache_probes SET ts=ts-310")
            self.assertEqual(post(req).json()["detail"], "probe_expired")
            run.assert_not_called()

    async def test_default_station_replacement_and_old_ticket_blocked(self):
        row = stations.manage(self.legacy)["stations"][0]
        body = dict(action="save", id="default", revision=0, prices=self.form["prices"], binding=row["binding"])
        stations.manage(self.legacy, body)
        self.query.update(id="default", binding=row["binding"])
        req = await self.start()
        self.chain[0]["key"] = "new-private-test-key"
        with self.assertRaises(HTTPException) as exc:
            await jobs.operation(self.legacy, req)
        self.assertEqual(exc.exception.detail, "probe_expired")
        self.chain[0]["url"] = "https://moved.invalid"
        with self.assertRaises(HTTPException) as exc:
            await jobs.operation(self.legacy, req)
        self.assertEqual(exc.exception.detail, "station_changed")

    async def exercise(self, responses):
        calls = []
        self.legacy._uses_responses_api = lambda _: responses
        def handler(req):
            self.assertEqual(req.headers["Authorization"], "Bearer " + self.form["key"])
            self.assertTrue(str(req.url).endswith("/responses" if responses else "/chat/completions"))
            body = json.loads(req.content)
            calls.append(body)
            n = len(calls)
            self.assertEqual(body.get("max_output_tokens" if responses else "max_tokens"), 64)
            self.assertNotIn("private", req.content.decode())
            hit = 4200 if n in (2,4) else 0
            usage = dict(prompt_tokens=5000 if "tools" in body else 4500, completion_tokens=1,
                         prompt_tokens_details=dict(cached_tokens=hit))
            answer = dict(model="shared", usage=usage, **receipt(n))
            if responses:
                answer.update(status="completed", output=[])
            else:
                answer["choices"] = [dict(finish_reason="stop",message=dict(content="private test content"))]
            if body["stream"]:
                event = dict(type="response.completed", response=answer) if responses else answer
                return httpx.Response(200, text="data: "+json.dumps(event)+"\n\ndata: [DONE]\n")
            return httpx.Response(200, json=answer)

        req = await self.start()
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with patch.object(probe.httpx, "AsyncClient", return_value=client), patch.object(probe, "GAP", 0):
            a,b = await asyncio.gather(jobs.operation(self.legacy,req),jobs.operation(self.legacy,req))
            self.assertIn(a["state"],("running","done"))
            await asyncio.gather(*jobs.TASKS)
            saved = await self.status()
            self.assertEqual(saved["state"],"done")
            self.assertEqual(saved, await jobs.operation(self.legacy, req))
            self.assertEqual(saved, await jobs.operation(self.legacy,self.query))
        self.assertEqual(len(calls),5)
        self.assertEqual({k:v for k,v in calls[2].items() if k not in ("tools","parallel_tool_calls")}, calls[4])
        key = "input" if responses else "messages"
        self.assertEqual(calls[0][key][0],calls[1][key][0])
        self.assertNotEqual(calls[0][key][1],calls[1][key][1])
        self.assertNotEqual(calls[0][key][0],calls[2][key][0])
        result = saved["result"]
        self.assertEqual((result["plain"],result["stream"],result["tool_tokens"]),("hit","hit",500))
        self.assertEqual((result["sent"],result["estimate"],result["tool_cost"]),(5,"0.1","0"))
        self.assertEqual(result["payment"]["actual"],"0.125")
        self.assertEqual(result["payment"]["difference"],"0.025")
        self.assertNotIn("private",str(saved))
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM messages").fetchone()[0],0)
            self.assertNotIn("txn-private",str(db.execute("SELECT * FROM web_cache_probes").fetchall()))
            self.assertFalse(stations._exists(db, "web_cache_groups"))

    async def test_concurrent_one_shot_chat(self):
        await self.exercise(False)

    async def test_concurrent_one_shot_responses(self):
        await self.exercise(True)

    async def test_no_redirect_retry_and_status_recovers(self):
        for code in (301, 429, 500, 200):
            with sqlite3.connect(self.db) as db:
                if stations._exists(db,"web_cache_probes"):
                    db.execute("DELETE FROM web_cache_probes")
            calls = []
            def handler(req):
                calls.append(1)
                return httpx.Response(code, text="private",headers={"Location":"https://refused.invalid/"})
            client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            req = await self.start()
            with patch.object(probe.httpx,"AsyncClient",return_value=client):
                await jobs.operation(self.legacy,req)
                await asyncio.gather(*jobs.TASKS)
                result = (await self.status())["result"]
                self.assertEqual(len(calls),1)
                self.assertEqual(result["sent"],1)
                self.assertEqual(result["stream"],"incomplete")
                self.assertNotIn("private", str(result))
                self.assertNotIn("estimate",result)

    async def test_unknown_after_restart_does_not_retry(self):
        req = await self.start()
        result, _ = jobs.claim(self.legacy,req)
        self.assertEqual(result["state"],"running")
        with sqlite3.connect(self.db) as db:
            db.execute("UPDATE web_cache_probes SET ts=ts-200,sent=2")
        self.assertEqual((await self.status())["state"],"interrupted")
        self.assertEqual((await jobs.operation(self.legacy,req))["state"],"interrupted")
        with sqlite3.connect(self.db) as db:
            db.execute("UPDATE web_cache_probes SET ts=ts-650")
        with self.assertRaises(HTTPException):
            await jobs.operation(self.legacy,req)
        self.assertNotEqual((await self.start())["ticket"], req["ticket"])

    def test_upper_unit_estimate_and_missing_write_or_changed_version(self):
        price = dict(currency="USD",price_id="station",write_in_input_rate=True,
                     per_million=dict(input="2",output="10",cache_read="0.2"))
        q = probe.quote({"station_price":price,"model":"model"},False)
        self.assertEqual(q["estimate"],"0.0588")
        samples = dict(plain_1=dict(state="miss",inputs=200,written=170),plain_2=dict(state="miss",inputs=200),
                       control=dict(state="missing",inputs=100), stream_1=dict(state="hit"), stream_2=dict(state="miss"))
        variants = dict.fromkeys(samples)
        def report():
            return probe.summarize(samples,[None]*5,variants,price)
        result = report()
        self.assertEqual(result["tool_cost"],"0.0002")
        self.assertEqual(result["plain"],"write_only")
        self.assertEqual(result["stream"],"warm")
        samples["plain_2"]["state"]="missing"
        self.assertEqual(report()["plain"],"missing")
        variants["plain_1"]="different"
        self.assertEqual(report()["plain"],"changed")
        self.assertNotIn("tool_tokens",report())

    def test_rolling_30_receipts_dedup_and_only_matched_pairs(self):
        route = stations.route_for(self.legacy,self.station,1)
        with closing(sqlite3.connect(self.db)) as db, db:
            def save(n,raw,amount=None,cc="USD",version="v1"):
                turn = monitor.Turn({})
                req = monitor.Request(turn,route,"chat")
                req.report("shared",version)
                req.counters(raw,receipt(n,amount,cc) if amount else None)
                turn.requests.append(req)
                api = dict(model="shared",usage=raw,usage_complete=True)
                turn.annotate(api,route,[])
                monitor.record(db,api,turn,"a")
                return api["meter_v2"]["payment"]
            save(0,dict(prompt_tokens=8000,prompt_cache_hit_tokens=7500),"50")
            for i in range(1,27):
                save(i,dict(prompt_tokens=100,prompt_cache_hit_tokens=80),"0.04")
            save(27,dict(prompt_tokens=400,prompt_cache_hit_tokens=0),"0.00")
            save(28,dict(prompt_tokens=300),"1","EUR")
            self.assertEqual(save(28,dict(prompt_tokens=0),"1")["covered"],0)
            save(30,dict(prompt_tokens=50))
            save(31,web.RAW,"0.01",version="v2")
            row = next(g for g in monitor.groups(db,self.station,monitor.endpoint(route)) if g["version"]=="v1")
            self.assertNotIn("_recent",row)
            self.assertEqual(row["input"],11000)
            r=row["recent"]
            self.assertEqual([r[k] for k in ("count","hit","miss","missing","review","input","cached")],
                              [30,26,1,2,1,3000,2080])
            self.assertEqual(r["fees"]["USD"]["pairs"],27)
            self.assertEqual(r["fees"]["USD"]["difference"],"0.5")
            self.assertEqual(r["fees"]["EUR"]["pairs"],0)
            self.assertNotIn("txn-private"," ".join(db.iterdump()))
            self.assertNotIn("actual",window.compare([None,dict(key="x",currency="USD",amount="0.03")],None))

    async def test_plain_comparison_runs_when_streaming_is_unsupported(self):
        calls = []
        route = stations.route_for(self.legacy, self.station, 1)
        def respond(req):
            body = json.loads(req.content)
            calls.append(body["stream"])
            if body["stream"]:
                return httpx.Response(400, text="not supported")
            return httpx.Response(200, json={"choices":[{"finish_reason":"stop"}],
                "usage":dict(prompt_tokens=500 if "tools" in body else 350,completion_tokens=1,
                             prompt_tokens_details={"cached_tokens":300 if len(calls)==3 else 0})})
        mock = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        async def progress(count):
            self.assertEqual(count, len(calls)+1)
            return True
        with patch.object(probe.httpx,"AsyncClient",return_value=mock), patch.object(probe,"GAP",0):
            data = await probe.run(route,False,"synthetic",progress)
        self.assertEqual(calls,[True,False,False,False])
        self.assertEqual((data["stream"],data["plain"],data["tool_tokens"]),("incomplete","hit",150))
        self.assertEqual(data["sent"],4)
        self.assertEqual(data["payment"]["covered"],0)

    async def test_provider_receipt_snapshot_on_saved_real_chat_without_observer_ledger(self):
        from backend.tests.test_usage_ledger_capture import provider_functions, sse
        def respond(req):
            return sse([{"model":"shared","choices":[{"delta":{"content":"ok"}}]},
                        {"choices":[],"usage":web.RAW,**receipt(9)}])
        self.legacy.run_model = provider_functions(respond)["run_model"]
        await fixtures.StationTests.select(self,"a",self.station)
        rt = web.api.ApiWebRuntime(self.legacy)
        rt.start()
        self.addAsyncCleanup(rt.close)
        for n in range(2):
            mid = rt.store.accept("a","synthetic",web.META)["id"]
            await rt.ingest(dict(id=mid, session_id="a", text="synthetic"))
            await asyncio.gather(*list(rt.tasks.values()))
            with closing(sqlite3.connect(self.db)) as db:
                meta = db.execute("SELECT meta FROM messages WHERE direction='out' ORDER BY id DESC").fetchone()[0]
            self.assertNotIn("txn-private",meta)
            payment = json.loads(meta)["api"]["meter_v2"]["payment"]
            if not n:
                self.assertEqual(payment["actual"],"0.025")
                self.assertEqual(payment["difference"],"0.005")
            else:
                self.assertTrue(payment["conflict"])
                self.assertNotIn("actual",payment)
        row = stations.manage(self.legacy)["stations"][1]["cache_groups"][0]
        self.assertEqual(row["recent"]["fees"]["USD"]["pairs"],1)
        self.assertEqual(row["recent"]["count"],2)

    async def test_changed_station_during_run_stops_future_requests(self):
        req = await self.start()
        _,work = jobs.claim(self.legacy,req)
        request,key,ticket,tag,*_ = work
        self.assertTrue(jobs.update(self.legacy,request,key,ticket,tag,sent=1))
        stations.manage(self.legacy,dict(self.form,id=self.station,revision=1,key="new-test-key"))
        with self.assertRaises(HTTPException):
            jobs.update(self.legacy,request,key,ticket,tag,sent=2)
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT sent FROM web_cache_probes").fetchone()[0],1)
