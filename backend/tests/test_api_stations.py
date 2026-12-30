"""Synthetic window/credential boundary tests. All upstream requests use MockTransport."""
import asyncio
import json
import sqlite3
import unittest
from unittest.mock import patch

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend import api_stations as stations, provider_settings as provider
from backend import web_model_routing as routing, web_model_routes as routes
from backend.tests import test_web_model_routing as setup


def form(name="alpha", price="1"):
    return dict(action="save", id="", revision=0, name=name, key="synthetic-secret-for-" + name,
                model="shared", url=f"https://{name}.invalid/v1",
                prices=[dict(model="shared", currency="USD", rates=dict(input=price, output=price))])


class StationTests(unittest.IsolatedAsyncioTestCase):
    setUp = setup.RouteTests.setUp

    def save(self, *args, **kwargs):
        return stations.manage(self.legacy, form(*args, **kwargs))["saved"]

    async def select(self, sid, station, policy=routing.DEFAULT):
        view = await routes.operation(self.legacy, self.integration, sid)
        body = dict(setup.patch(view, policy), station_id=station)
        return await routes.operation(self.legacy, self.integration, sid, body, write=True)

    async def test_two_windows_same_model_dispatch_and_charges_are_independent(self):
        a, b = self.save(), self.save("beta", "2")
        calls = []

        async def model(messages, **opts):
            route = opts["selected_route"]
            opts["on_route"](route)
            calls.append((opts["session_id"], route["url"], route["key"], route["model"], opts["allow_fallback"]))
            return dict(outcome="success", model=route["model"], text="回复", usage=setup.RAW)

        self.legacy.run_model = model
        rt = setup.api.ApiWebRuntime(self.legacy)
        rt.start()
        self.addAsyncCleanup(rt.close)
        await self.select("a", a)
        await self.select("b", b)
        ids = {sid: rt.store.accept(sid, "晚安", dict(setup.META, api_session=sid))["id"] for sid in "ab"}
        await self.select("a", b, setup.LOCK)
        self.assertEqual(stations.window_route(self.legacy, "a")["model"], setup.LOCK["locked"])
        self.assertEqual(stations.window_route(self.legacy, "b")["model"], "shared")
        for sid, mid in ids.items():
            await rt.ingest(dict(id=mid, session_id=sid, text="晚安"))
        await asyncio.gather(*list(rt.tasks.values()))
        self.assertCountEqual(calls, [(sid, form(name)["url"], form(name)["key"], "shared", False)
                                      for sid, name in zip("ab", ["alpha", "beta"])])
        result = stations.manage(self.legacy)
        for row, cost in zip(result["stations"][1:], ("0.00012", "0.00024")):
            self.assertEqual(row["usage"], [dict(model="shared", replies=1, counted=1, tokens=120,
                                                 priced=1, costs={"USD": cost})])
        self.assertNotIn("synthetic-secret", json.dumps(result))
        self.assertNotIn(b"synthetic-secret", self.db.read_bytes())
        with sqlite3.connect(self.db) as db:
            data = [r[0] for r in db.execute("SELECT meta FROM messages")]
            self.assertFalse(any(".invalid" in m for m in data))
            self.assertCountEqual([json.loads(m)["api"]["station_name"] for m in data if '"station_name"' in m],
                                  ["alpha", "beta"])
        self.assertEqual(self.chain, [setup.ROUTE])

    async def test_bound_delete_retarget_and_stale_dispatch_are_blocked(self):
        a = self.save()
        view = await self.select("a", a, setup.AUTO)
        self.assertNotIn(".invalid", str(view))
        store = setup.api.Store(self.db)
        store.initialize()
        self.assertEqual(stations.window_route(self.legacy, "a", "code")["model"], "code-1")
        mid = store.accept("a", "翻译", setup.META)["id"]
        self.assertEqual(routing.api_route(self.legacy, "a", mid)["model"], "only-this")
        edit = dict(form(), id=a, revision=1, key="")
        delete = dict(action="delete", id=a, revision=1)
        for body in (delete, dict(edit, url="https://other.invalid/v1")):
            with self.assertRaises(HTTPException) as exc:
                stations.manage(self.legacy, body)
            self.assertEqual(exc.exception.detail, "station_bound")
        stations.manage(self.legacy, dict(edit, name="changed"))
        with self.assertRaises(HTTPException):
            stations.manage(self.legacy, edit)
        with self.assertRaises(routing.RoutingError):
            routing.api_route(self.legacy, "a", mid)
        self.assertEqual(stations.window_route(self.legacy, "a")["key"], form()["key"])
        await self.select("a", "default")
        self.assertIsNone(stations.window_route(self.legacy, "a"))
        with self.assertRaises(HTTPException):
            stations.manage(self.legacy, dict(edit, revision=2, url="https://other.invalid/v1"))
        self.assertEqual(len(stations.manage(self.legacy, dict(delete, revision=2))["stations"]), 1)

    async def test_codex_exclusion_and_legacy_compatibility(self):
        a = self.save()
        view = await self.select("a", a)
        result = await routes.operation(self.legacy, self.integration, "a", setup.patch(view, setup.LOCK), write=True)
        self.assertEqual(result["station_id"], a)
        self.assertNotIn("stations", routing.settings(self.db, "c", "codex", "native", "test"))
        with self.assertRaises(routing.RoutingError):
            routing.settings(self.db, "c", "codex", "native", "test", write=({"station_id": a}, {}))
        self.chain.clear()
        self.assertEqual((await self.select("b", a))["default_model"], "shared")
        with self.assertRaises(HTTPException):
            await self.select("a", "default")

    async def test_ledger_distinguishes_accounts_even_at_same_endpoint(self):
        capture = setup.capture
        a = self.save()
        b = stations.manage(self.legacy, dict(form("beta", "3"), url=form()["url"]))["saved"]
        collector = capture.ApiCollector(setup.Ledger(self.root/"ledger.sqlite"), [],
                                         fingerprint_key=b"synthetic-key-for-tests-only-12345")

        @capture.observe_api(protocol="chat")
        async def complete(route):
            capture.reported_model("shared")
            capture.usage(dict(prompt_tokens=100, completion_tokens=20, total_tokens=120))

        for station, expected in ((a, "0.00012"), (b, "0.00036")):
            receipts = []
            with capture.capture_scope(collector, "a", station, receipts=receipts):
                await complete(stations.route_for(self.legacy, station, 1))
            charged = capture.reply_accounting(collector, "a", station, receipts)
            self.assertEqual(charged["reply_cost"]["amounts"], [dict(currency="USD", amount=expected)])

    def test_untrusted_fields_and_misbound_credentials(self):
        for invalid in (dict(key=""), dict(url="http://bad.invalid"), dict(url="https://127.0.0.1"),
                        dict(prices=form()["prices"]*2), dict(name="默认站"), dict(url="https://x.invalid?bad")):
            with self.assertRaises(HTTPException):
                stations.manage(self.legacy, dict(form(), **invalid))
        a, b = self.save(), self.save("beta")
        with sqlite3.connect(self.db) as db:
            db.execute("UPDATE web_api_stations SET credential=(SELECT credential FROM web_api_stations WHERE id=?) WHERE id=?", (b, a))
        with self.assertRaises(routing.RoutingError):
            stations.route_for(self.legacy, a, 1)

    def test_http_models_and_auth(self):
        app = FastAPI()
        provider.install_loop(app, self.legacy)
        headers = {"x-test": "yes"}
        path = "/app/provider/api/stations"
        calls = []

        def handle(request):
            calls.append((str(request.url), request.headers["authorization"]))
            return httpx.Response(200, json={"data": [{"id": name} for name in ("available", form()["key"])]})

        with TestClient(app) as client:
            def proxy(path, method="GET", body=None):
                return client.request(method, path, headers=headers, json=body).json()
            relay = setup.Obj(check_auth=setup.auth, loop_json=proxy)
            website = FastAPI()
            provider.install_relay(website, relay)
            with TestClient(website) as web:
                for c, url in [(client, path.replace("app", "loop")), (web, path)]:
                    self.assertEqual(c.get(url).status_code, 401)
                    self.assertEqual(c.post(url, json=form()).status_code, 401)
                result = web.post(path, json=form(), headers=headers)
                self.assertNotIn(form()["key"], result.text)
                self.assertIn("no-store", result.headers["cache-control"])
                mock = httpx.AsyncClient(transport=httpx.MockTransport(handle))
                with patch.object(provider.httpx, "AsyncClient", return_value=mock):
                    body = dict(action="models", id=result.json()["saved"], revision=1)
                    self.assertEqual(web.post(path, json=body, headers=headers).json(), {"models": ["available"]})
                mock = httpx.AsyncClient(transport=httpx.MockTransport(handle))
                with patch.object(provider.httpx, "AsyncClient", return_value=mock):
                    body = dict(action="preview_models", url=form()["url"], key=form()["key"])
                    self.assertEqual(web.post(path, json=body, headers=headers).json(), {"models": ["available"]})
                self.assertEqual(calls, [(form()["url"] + "/models", "Bearer " + form()["key"])] * 2)


    async def test_stream_request_has_only_selected_endpoint_model_and_bearer(self):
        from backend.tests.test_usage_ledger_capture import provider_functions, sse
        calls = []

        def handle(req):
            body = json.loads(req.content)
            calls.append((str(req.url), req.headers["authorization"], body["model"]))
            self.assertNotIn("station", str(body))
            if body["model"] == "unavailable":
                return httpx.Response(404, json={"error": {"code": "model_not_found"}})
            return sse([{"choices": [{"delta": {"content": "echo"}}]}, {"choices": [], "usage": setup.RAW}])

        invoke = provider_functions(handle)["run_model"]
        a = self.save()
        b = self.save("beta")
        await self.select("a", a, dict(setup.LOCK, locked="alternate"))
        await self.select("b", b, dict(setup.LOCK, locked="unavailable"))
        store = setup.api.Store(self.db)
        store.initialize()
        for sid in "ab":
            mid = store.accept(sid, "hello", dict(setup.META, api_session=sid))["id"]
            frozen = routing.api_route(self.legacy, sid, mid)
            result = await invoke([dict(role="user", content="hello")], selected_route=frozen,
                                  emit_stream=True, progress_sink=setup.AsyncMock(), allow_fallback=False)
            self.assertEqual(result["outcome"], "success" if sid == "a" else "explicit_failed")
        self.assertEqual(calls, [(form(s)["url"]+"/chat/completions", "Bearer "+form(s)["key"], model)
                                 for s, model in [("alpha", "alternate"), ("beta", "unavailable")]])

    def test_explicit_default_prices_and_missing_cache_breakdown(self):
        main = stations.manage(self.legacy)["stations"][0]
        model = main["model"]
        rates = dict(input="2", output="4", cache_read="0.5", cache_write="3")
        body = dict(action="save", id="default", binding=main["binding"], revision=0,
                    prices=[dict(currency="CNY", model=model, rates=rates)])
        stations.manage(self.legacy, body)
        route = stations.default_pricing(self.legacy, None)
        api = dict(model=model, usage=setup.RAW, usage_complete=True)
        stations.annotate(api, route, [])
        self.assertNotIn("reply_cost", api)
        api["usage"] = dict(setup.RAW, prompt_tokens_details=dict(cached_tokens=80, cache_write_tokens=5))
        stations.annotate(api, route, [])
        self.assertEqual(api["reply_cost"]["amounts"], [dict(currency="CNY", amount="0.000165")])
        self.chain[0]["url"] = "https://different.invalid"
        self.assertIsNone(stations.default_pricing(self.legacy, None))
        self.assertFalse(stations.manage(self.legacy)["stations"][0]["prices"])
