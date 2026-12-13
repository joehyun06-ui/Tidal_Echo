"""Synthetic moment reports. No real accounts or remote services."""
import json
import os
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from backend import web_moment as m, web_moment_tool as tool, web_moment_routes as routes
from backend import web_moment_xinchao as xc, web_mcp_chat as mcp, web_relationship as rel
from backend.tests import test_web_relationship as fixture


def field(name="desire", value=0, visibility="shared"):
    return dict(field=name, value=value, visibility=visibility)


def body(scope, *items, rev=0):
    return dict(relationship_id=scope, revision=rev, changes=list(items))


class Reports(fixture.Fixture, unittest.TestCase):
    def test_all_fields_zero_is_not_missing_and_edit_is_partial(self):
        data = [field(k, n) for n, k in enumerate(m.SCALES)]
        data += [field("thought", "有风。天晴了。"), field("masturbation", "none")]
        result = m.web(self.path, body(self.scope, *data))
        self.assertEqual(result["cards"]["user"]["updated_by"], "user")
        for i, state in enumerate(m.STATES):
            v = m.web(self.path, body(self.scope, field("masturbation",state), rev=i+1))
            card = v["cards"]["user"]
            self.assertEqual(card["fields"]["masturbation"]["value"], state)
            self.assertEqual(card["fields"]["desire"]["value"], 0)
            self.assertEqual(card["fields"]["thought"], result["cards"]["user"]["fields"]["thought"])
        self.assertEqual(rel.get(self.path), self.v)
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM messages").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM memory_documents").fetchone()[0], 1)

    def test_bad_input_rolls_back_whole_edit(self):
        for bad in [field("desire", True),field(value=5.1),field(value=11),field(value=-1),
                    field("thought","x"*161),field("thought","a。b！c"),field("thought", "\x01"),
                    field("masturbation", "yes"),field("xinchao"),field("actor"),field(visibility="open"),
                    dict(field(), owner="ai"),field("arousal")]:
            with self.assertRaises(m.ContextError):
                m.web(self.path, body(self.scope, field("arousal", 7),bad))
        self.assertEqual(m.web(self.path)["series"]["user"], {})

    def test_version_and_scope(self):
        change = body(self.scope, field())
        for data in [dict(change, relationship_id="x"),dict(change, revision=False),
                     dict(change, actor="ai"),dict(change, updated_by="ai"),dict(change, changes=[])]:
            with self.assertRaises(m.ContextError):
                m.web(self.path, data)
        def attempt(n):
            try:
                m.web(self.path, change)
                return 200
            except m.ContextError as exc:
                return exc.status
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(attempt, range(2))), [200, 409])

    def test_private_user_data_is_filtered_even_after_tool_binding(self):
        mid = self.start()
        action = mcp.prepare(self.path,"a",mid).moment
        m.web(self.path,body(self.scope, field("thought","私密内容","private"), field("arousal",8)))
        def peer():
            return action.invoke(tool.READ, {"relationship_id":self.scope})["cards"]["user"]
        self.assertEqual(set(peer()["fields"]),{"arousal"})
        m.web(self.path,body(self.scope,field("arousal",8,"private"),rev=1))
        self.assertEqual(peer(),{"fields":{},"updated_by":None,"updated_at":None})
        self.assertEqual(m.web(self.path)["series"]["user"]["arousal"][0][1],8)

    def test_history_only_contains_week_and_explicit_changes(self):
        t = m.now_ms()
        with patch.object(m,"now_ms",return_value=t-m.WEEK-2):
            m.web(self.path,body(self.scope,field()))
        with patch.object(m,"now_ms",return_value=t-1000):
            m.web(self.path,body(self.scope,field(value=4),rev=1))
        v = m.web(self.path,body(self.scope,field("thought","有风"),rev=2))
        self.assertEqual(v["series"]["user"],{"desire":[[t-1000,4]]})

    def test_both_authenticated_hops(self):
        def auth(r):
            if r.headers.get("authorization") != "synthetic":
                raise HTTPException(401)
        headers = {"authorization":"synthetic"}
        app = FastAPI()
        routes.install_loop(app,SimpleNamespace(RELAY_DB=self.path,check_internal_auth=auth))
        with TestClient(app) as inner:
            def via(path,method,body):
                r = inner.request(method,path,json=body,headers=headers)
                if not r.is_success:
                    raise HTTPException(r.status_code)
                return r.json()
            relay = SimpleNamespace(app=FastAPI(),check_auth=auth,loop_json=via)
            routes.install_relay(relay)
            with TestClient(relay.app) as outer:
                for method, suffix in [("GET",""),("PATCH",""),("POST","/xinchao")]:
                    for client, path in [(inner,"/loop/moment"),(outer,"/app/moment")]:
                        self.assertEqual(client.request(method,path+suffix).status_code,401)
                name = "/app/moment"
                self.assertIn("no-store",outer.get(name,headers=headers).headers["cache-control"])
                for raw in ('null','{"a":1,"a":2}', '{"actor":"ai"}'):
                    self.assertEqual(outer.patch(name,headers=headers,content=raw).status_code,400)
                self.assertEqual(outer.patch(name,headers=headers,content="x"*16385).status_code,413)
                change = body(self.scope,field())
                self.assertEqual(outer.patch(name+"/ai",headers=headers,json=change).status_code,404)
                self.assertEqual(outer.patch(name,headers=headers,json=change).status_code,200)
                self.assertEqual(outer.patch(name,headers=headers,json=change).status_code,409)
                with patch.object(xc,"snapshot") as sample:
                    self.assertEqual(outer.post(name+"/xinchao",headers=headers,
                        json=dict(relationship_id=self.scope,url="https://invalid")).status_code,400)
                    sample.assert_not_called()

    def test_estimates_cannot_change_either_report(self):
        v = m.web(self.path,body(self.scope,field(value=8)))
        with patch.object(xc,"snapshot",return_value=(m.now_ms()-10, 2.8)):
            r = m.web(self.path,{"relationship_id": self.scope},sample=True)
        self.assertEqual(r["cards"],v["cards"])
        self.assertEqual(r["series"]["xinchao"]["desire"][0][1],2.8)
        with patch.object(xc,"snapshot",return_value=None):
            self.assertEqual(m.web(self.path,{"relationship_id":self.scope},sample=True)["xinchao"],"unavailable")

    def test_lust_snapshot_is_opt_in_and_never_replaces_reports(self):
        now = datetime.now(timezone.utc)
        data = dict(schemaVersion=1, system="xinchao-dynamic-mind", generatedAt=now.isoformat(),
                    drives=[dict(key="crave", value=.9), dict(key="lust", value=.327)],
                    topDrives=[], dreams=["sensitive"], lust_satiated_until="private")
        with patch.dict(os.environ, GUITING_XINCHAO_ORIGIN="https://test.invalid",
                        GUITING_XINCHAO_TOKEN="synthetic-snapshot"), patch.object(httpx, "stream") as stream:
            before = m.web(self.path, body(self.scope, field(value=8)))
            self.assertEqual(before["xinchao"], "ready")
            stream.assert_not_called()
            stream.return_value.__enter__.return_value = httpx.Response(200, json=data)
            req = dict(relationship_id=self.scope)
            result = m.web(self.path, req, sample=True)
            self.assertEqual(result["xinchao"], "received")
            self.assertEqual(result["cards"], before["cards"])
            self.assertEqual(result["series"]["xinchao"], {"desire": [[int(now.timestamp()*1000), 3.27]]})
            for text in ("sensitive", "lust_satiated_until", "synthetic-snapshot", "crave"):
                self.assertNotIn(text, json.dumps(result))
            self.assertEqual(m.web(self.path)["series"], result["series"])
            stream.assert_called_once()
            self.assertEqual(stream.call_args.args, ("GET", "https://test.invalid/v1/dashboard/snapshot"))
            self.assertEqual(stream.call_args.kwargs["headers"]["Authorization"], "Bearer synthetic-snapshot")
            stream.return_value.__enter__.return_value = httpx.Response(401)
            failed = m.web(self.path, req, sample=True)
            self.assertEqual(failed["xinchao"], "unavailable")
            self.assertEqual(failed["series"], result["series"])

    def test_lust_wins_during_migration_and_bad_values_fail_closed(self):
        legacy = dict(key="libido", value=.8)
        data = dict(schemaVersion=1, system="xinchao-dynamic-mind",
                    generatedAt=datetime.now(timezone.utc).isoformat())
        with patch.dict(os.environ, GUITING_XINCHAO_ORIGIN="https://test.invalid",
                        GUITING_XINCHAO_TOKEN="fixture"), patch.object(httpx, "stream") as stream:
            def fetch(*drives):
                stream.return_value.__enter__.return_value = httpx.Response(200, json=dict(data, drives=drives))
                return xc.snapshot()
            self.assertEqual(fetch(legacy, dict(key="lust", value=0))[1], 0)
            self.assertEqual(fetch(dict(key="lust", value=1), legacy)[1], 10)
            for invalid in (True, None, "0.2", -0.1, 1.1):
                self.assertIsNone(fetch(legacy, dict(key="lust", value=invalid)))
            self.assertIsNone(fetch(legacy, dict(key="lust")))
            self.assertIsNone(fetch(legacy, dict(key="lust", value=.2), dict(key="lust", value=.3)))
            self.assertIsNone(fetch(dict(key="crave", value=.5)))

    def test_snapshot_allowlist_and_no_redirect(self):
        data = dict(schemaVersion=1,system="xinchao-dynamic-mind",generatedAt=datetime.now(timezone.utc).isoformat(),
                    drives=[dict(key="libido",value=.327),dict(key="other",value=.22)],dreams="secret")
        with patch.dict(os.environ, GUITING_XINCHAO_ORIGIN="http://invalid.test", GUITING_XINCHAO_TOKEN="fixture"), \
                patch.object(httpx,"stream") as stream:
            self.assertIsNone(xc.snapshot())
            stream.assert_not_called()
            os.environ["GUITING_XINCHAO_ORIGIN"]="https://test.invalid"
            def fetch(d):
                stream.return_value.__enter__.return_value = httpx.Response(200,json=d)
                return xc.snapshot()
            self.assertEqual(fetch(data)[1],3.27)
            self.assertEqual(stream.call_args.args,("GET","https://test.invalid/v1/dashboard/snapshot"))
            self.assertFalse(stream.call_args.kwargs["follow_redirects"])
            for bad in [dict(data,drives=[]),dict(data,drives=data["drives"]*2),
                        dict(data,generatedAt="2020-01-01T00:00:00Z"),dict(data,system="bad"),
                        dict(data,drives=[dict(key="libido",value=1.1)]),dict(data,dreams="x"*150000)]:
                self.assertIsNone(fetch(bad))


class Api(fixture.Fixture, unittest.IsolatedAsyncioTestCase):
    def bound(self, sid):
        return mcp.prepare(self.path,sid,self.start(sid))

    async def test_private_withdrawal_and_reshare(self):
        for i, (value, visibility) in enumerate([(3,"shared"),(6,"private"),(9,"shared")]):
            ctx = self.bound("chat"+str(i))
            self.assertIn(tool.WRITE,[t["name"] for t in ctx.definitions()])
            args = body(self.scope,field("desire",value,visibility),field("thought","secret","private"),rev=i)
            self.assertFalse(json.loads(await ctx.invoke(tool.WRITE,args))["executed"])
            await ctx.invoke(tool.READ,dict(relationship_id=self.scope))
            self.assertTrue(json.loads(await ctx.invoke(tool.WRITE,args))["executed"])
            data = m.web(self.path)
            self.assertNotIn("secret",str(data))
            self.assertNotIn("revision",data["cards"]["ai"])
            self.assertEqual([p[1] for p in data["series"]["ai"].get("desire",[])],
                             [value] if visibility=="shared" else [])
            if i==1:
                self.assertIsNone(data["cards"]["ai"]["updated_at"])
            await ctx.invoke(tool.READ,dict(relationship_id=self.scope))
            self.assertFalse(json.loads(await ctx.invoke(tool.WRITE,dict(args,revision=i+1)))["executed"])

    async def test_no_spoof_or_stale_turn_or_unbound_write(self):
        ctx = self.bound("chat")
        read = dict(relationship_id=self.scope)
        self.assertFalse(json.loads(await ctx.invoke(tool.READ,dict(read,owner="user")))["executed"])
        await ctx.invoke(tool.READ,read)
        self.assertFalse(json.loads(await ctx.invoke(tool.WRITE,dict(body(self.scope,field()),owner="user")))["executed"])
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE messages SET meta='{}'")
        for name, args in [(tool.READ,read),(tool.WRITE,body(self.scope,field()))]:
            self.assertFalse(json.loads(await ctx.invoke(name,args))["executed"])
        self.assertEqual(m.web(self.path)["cards"]["ai"]["fields"],{})


class Native(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.CodexTests.asyncSetUp
    prepare = fixture.CodexTests.prepare
    params = fixture.CodexTests.params

    async def test_plugin_bridge_live_turn_only(self):
        await self.prepare(False)
        scope = rel.get(self.path)["relationship_id"]
        query = self.params(callId="read", arguments=dict(name=tool.READ,arguments={"relationship_id":scope}))
        self.assertTrue((await self.manager.handle(query))["success"])
        args = body(scope,field("give_touch",7))
        call = self.params(callId="write",arguments=dict(name=tool.WRITE,arguments=args))
        self.assertFalse((await self.manager.handle(dict(call,turnId="stale")))["success"])
        self.assertTrue((await self.manager.handle(call))["success"])
        self.assertEqual(m.web(self.path)["cards"]["ai"]["fields"]["give_touch"]["value"],7)
        self.assertEqual(self.calls,[])
