"""Synthetic model routes. No providers, secrets, live sessions or network access."""
import asyncio
import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend import api_web_generation as api, codex_generation_store as jobs
from backend import usage_ledger_capture as capture, web_model_routing as routing, web_model_routes as routes
from backend.codex_generation_protocol import (CodexGenerationConfig, CodexGenerationError,
                                               CodexGenerationProtocol, CodexProcessActivityGate)
from backend.codex_mcp_chat import McpCodexWorker
from backend.tests.test_codex_generation_protocol import FakeTransport
from backend.tests.test_usage_ledger_capture import PRICE, RAW, ROUTE
from backend.usage_ledger import Ledger

META = dict(api_session="a", source="relay", channel="web")
AUTO = dict(mode="auto", locked="", rules=dict(code="code-1", translate="lang-1"), once="only-this")
LOCK = dict(mode="locked", locked="[合成]model/v2", rules={}, once="")


def patch(view, policy):
    return dict(root_id=view["root_id"], revision=view["revision"], basis=view["basis"], policy=policy)


def auth(request):
    if request.headers.get("x-test") != "yes":
        raise HTTPException(401)


class RouteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / "relay.sqlite"
        with sqlite3.connect(self.db) as db:
            db.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY, ts TEXT, direction TEXT, kind TEXT, text TEXT, meta TEXT)")
        self.chain = [dict(ROUTE)]
        self.legacy = Obj(RELAY_DB=self.db, main_chain=lambda: self.chain, check_internal_auth=auth,
                          relay_out=AsyncMock(), build_ingest_messages=lambda text, **_: [dict(role="user", content=text)])
        self.integration = Obj(_session_lock=threading.Lock(),
            session_authority=Obj(row_for_session=lambda sid: dict(id=sid, provider="codex" if sid == "c" else "api")
                                  if sid in ("a", "b", "c", "v") else None))

    async def settings(self, policy=None, sid="a"):
        view = await routes.operation(self.legacy, self.integration, sid)
        if policy is None:
            return view
        return await routes.operation(self.legacy, self.integration, sid, patch(view, policy), write=True)

    def test_priority_and_validation(self):
        for text, files, task in [
            ("翻译代码", [dict(mime="image/png")], "image"), ("翻译代码", [], "translate"),
            ("写一段 Python 代码", [], "code"), ("润色一下", [], "write"),
            ("长"*2000, [], "long"), ("晚安", [], "other")]:
            self.assertEqual(routing.classify(text, files), task)
        self.assertEqual(routing.resolve(AUTO, "翻译", []), ("once", "only-this"))
        self.assertEqual(routing.resolve(LOCK, "翻译", []), ("locked", LOCK["locked"]))
        self.assertEqual(routing.resolve(dict(AUTO, once=""), "晚安", []), ("default", None))
        invalid = [dict(AUTO, rules={}), dict(LOCK, mode="default"), dict(AUTO, rules={"other": "x"}),
                   dict(LOCK, provider="codex"), dict(LOCK, url="elsewhere"), dict(LOCK, key="a")]
        for value in invalid + [dict(LOCK, locked=v) for v in ("", "sk-example", "https://invalid", "x\n", 1, [], None)]:
            with self.assertRaises(routing.RoutingError):
                routing.validate(value)

    async def test_version_claim_is_atomic_and_survives_rollback(self):
        self.assertEqual((await self.settings())["revision"], 0)
        with sqlite3.connect(self.db) as db:
            self.assertFalse(routing.exists(db))
            db.execute("CREATE TABLE web_message_versions(version_id TEXT,root_id TEXT)")
            db.execute("INSERT INTO web_message_versions VALUES('v','a')")
        view = await self.settings(AUTO)
        self.assertEqual((await self.settings(sid="v"))["policy"], AUTO)
        self.assertEqual((await self.settings(sid="b"))["policy"], routing.DEFAULT)
        def claim(sid, rollback=False):
            with sqlite3.connect(self.db) as db:
                db.execute("BEGIN IMMEDIATE")
                choice = routing.attach(db, sid, "调试", {}, "api")[routing.KEY]
                if rollback:
                    db.rollback()
                return choice["reason"]
        self.assertEqual(claim("v", True), "once")
        self.assertCountEqual(await asyncio.gather(*(asyncio.to_thread(claim, sid) for sid in ("v", "a"))), ["code", "once"])
        self.assertEqual((await self.settings())["revision"], 2)
        with self.assertRaises(HTTPException) as conflict:
            await routes.operation(self.legacy, self.integration, "a", patch(view, AUTO), write=True)
        self.assertEqual(conflict.exception.status_code, 409)
        with sqlite3.connect(self.db) as db:
            routing.delete(db, "a")
        self.assertEqual((await self.settings(sid="v"))["revision"], 0)

    def test_unpublished_recording_restored_only_while_revision_matches(self):
        def settings(write=None):
            return routing.settings(self.db, "c", "codex", "original", "binding", write=write)
        body = patch(settings(), dict(routing.DEFAULT, once="one"))
        settings((body, {"one": "low"}))
        with sqlite3.connect(self.db) as db:
            db.execute("BEGIN IMMEDIATE")
            source = routing.attach(db, "c", "合成语音", {}, "codex")
            routing.release_recording(db, "c", source)
            db.commit()
            self.assertEqual(settings()["policy"]["once"], "one")
            db.execute("BEGIN IMMEDIATE")
            source = routing.attach(db, "c", "合成语音", {}, "codex")
            db.commit()
            settings((patch(settings(), routing.DEFAULT), {}))
            db.execute("BEGIN IMMEDIATE")
            routing.release_recording(db, "c", source)
        self.assertEqual(settings()["policy"], routing.DEFAULT)

    async def test_api_busy_duplicates_and_later_edits_do_not_change_selection(self):
        calls = []
        async def model(messages, **params):
            route = params["selected_route"]
            calls.append((route["model"], params["allow_fallback"]))
            params["on_route"](route)
            return dict(outcome="success", model=route["model"], text="合成回复", usage=RAW)
        self.legacy.run_model = model
        rt = api.ApiWebRuntime(self.legacy)
        rt.start()
        self.addAsyncCleanup(rt.close)
        await self.settings(AUTO)
        mid = rt.store.accept("a", "翻译", META)["id"]
        self.assertEqual((await self.settings())["policy"]["once"], "")
        await self.settings(AUTO)
        with self.assertRaises(api.ApiGenerationError):
            rt.store.accept("a", "duplicate", META)
        self.assertEqual((await self.settings())["policy"]["once"], "only-this")
        await self.settings(LOCK)
        body = dict(id=mid, session_id="a", text="翻译")
        await rt.ingest(body)
        await rt.ingest(body)
        await asyncio.gather(*list(rt.tasks.values()))
        self.assertEqual(calls, [("only-this", False)])
        self.assertEqual(self.chain, [ROUTE])
        self.assertIsNone(routing.job_choice(self.db, "b", mid))
        with sqlite3.connect(self.db) as db:
            meta = json.loads(db.execute("SELECT meta FROM messages WHERE direction='out'").fetchone()[0])
        self.assertEqual(meta["model_route"], dict(model="only-this", reason="once"))
        self.assertNotIn(ROUTE["key"], json.dumps(meta))
        self.assertNotIn("reply_cost", meta["api"])

    async def test_change_of_connection_never_redirects_and_disallows_stale_save(self):
        view = await self.settings(LOCK)
        store = api.Store(self.db)
        store.initialize()
        mid = store.accept("a", "晚安", META)["id"]
        self.chain[0]["url"] = "https://other.invalid/v1"
        self.assertTrue((await self.settings())["stale"])
        with self.assertRaises(routing.RoutingError):
            routing.api_route(self.legacy, "a", mid)
        with self.assertRaises(HTTPException):
            await routes.operation(self.legacy, self.integration, "a", patch(view, LOCK), write=True)
        self.assertFalse((await self.settings(routing.DEFAULT))["stale"])
        self.chain.append(ROUTE)
        with self.assertRaises(HTTPException):
            await self.settings()

    async def test_codex_uses_real_catalog_for_new_models_and_keeps_pin(self):
        path = self.root / "jobs.sqlite"
        jobs.initialize(path)
        jobs.pin_session(path, api_session="c", model="historical", model_provider="openai",
                         reasoning_effort="high", persona_hash="a"*64)
        transport = FakeTransport({"account/read": {"account": {"type": "chatgpt", "planType": "plus"}},
                                   "model/list": {"data": [{"model": "alt", "defaultReasoningEffort": "medium"}]}})
        protocol = CodexGenerationProtocol(CodexGenerationConfig(True, self.root), transport)
        runtime = self.integration.runtime = Obj(config=Obj(store_path=path), generation_enabled=True, relay_db=self.db,
            foundation=Obj(generation=protocol, activity_gate=CodexProcessActivityGate()))
        with self.assertRaises(HTTPException):
            await self.settings(dict(LOCK, locked="missing"), "c")
        self.assertEqual((await self.settings(sid="c"))["revision"], 0)
        await self.settings(dict(LOCK, locked="historical", once="alt"), "c")
        with sqlite3.connect(self.db) as db:
            db.execute("BEGIN IMMEDIATE")
            meta = routing.attach(db, "c", "晚安", dict(META, api_session="c"), "codex")
            mid = db.execute("INSERT INTO messages(direction,kind,meta) VALUES('in','user',?)", (json.dumps(meta),)).lastrowid
        job = dict(api_session="c", canonical_message_id=mid)
        worker = Obj(runtime=runtime, protocol=protocol)
        session = jobs.get_session(path, "c")
        for pin in (session, dict(session, thread_id="existing")):
            self.assertEqual(await McpCodexWorker._turn_selection(worker, job, pin),
                             dict(model="alt", reasoning_effort="medium"))
        self.assertEqual(jobs.get_session(path, "c")["model"], "historical")
        transport.responses["model/list"] = {"data": [{"model": "different"}]}
        with self.assertRaises(CodexGenerationError):
            await McpCodexWorker._turn_selection(worker, job, session)
        self.assertEqual((await McpCodexWorker._turn_selection(worker, job, session, recovery=True))["model"], "alt")
        self.assertFalse(any(method == "turn/start" for method, _ in transport.calls))

    def test_http_scoped_credential_free_read_and_compare_and_swap(self):
        loop = FastAPI()
        routes.install_loop(loop, self.legacy, self.integration)
        ok = {"x-test": "yes"}
        with TestClient(loop) as internal:
            def proxy(path, method="GET", body=None):
                result = internal.request(method, path, json=body, headers=ok)
                if result.is_error:
                    raise HTTPException(result.status_code, result.text)
                return result.json()
            relay = Obj(app=FastAPI(), check_auth=auth, loop_json=proxy)
            routes.install_relay(relay)
            with TestClient(relay.app) as web:
                url = "/app/sessions/a/model-routing"
                for client, path in ((web, url), (internal, url.replace("/app", "/loop"))):
                    self.assertEqual(client.get(path).status_code, 401)
                    self.assertEqual(client.patch(path, json={}).status_code, 401)
                self.assertEqual(web.get(url.replace("/a/", "/x/"), headers=ok).status_code, 404)
                response = web.get(url, headers=ok)
                self.assertIn("no-store", response.headers["cache-control"])
                for secret in [ROUTE["url"], ROUTE["key"]]:
                    self.assertNotIn(secret, response.text)
                body = patch(response.json(), LOCK)
                self.assertEqual(web.patch(url, json=body, headers=ok).json()["revision"], 1)
                conflict = web.patch(url, json=body, headers=ok)
                self.assertEqual(conflict.status_code, 409)
                self.assertEqual(conflict.json()["detail"], "model_route_changed")

    async def test_accounting_only_prices_matching_attempts_by_currency(self):
        profiles = [capture.RouteProfile(ROUTE["url"], name, "chat", "fixture", "openai_chat",
                    "v1", capture.CachePolicy(), dict(PRICE, currency=unit))
                    for name, unit in [(ROUTE["model"], "USD"), ("second", "CNY")]]
        collector = capture.ApiCollector(Ledger(self.root/"ledger.sqlite"), profiles,
                                         fingerprint_key=b"synthetic-key-for-tests-only-12345")
        @capture.observe_api(protocol="chat")
        async def complete(route, reported=None):
            capture.reported_model(reported or route["model"])
            capture.usage(RAW)
        receipts = []
        with capture.capture_scope(collector, "a", "api-gen-1", receipts=receipts):
            await complete(ROUTE)
            await complete(dict(ROUTE, model="second"))
            await complete(dict(ROUTE, model="unknown"))
            with capture.capture_scope(collector, "a", "trace-1"):
                await complete(ROUTE)
            await complete(ROUTE, "rerouted")
        def project(sid="a", turn="api-gen-1"):
            return capture.reply_accounting(collector, sid, turn, receipts)
        self.assertEqual(project("b"), {})
        self.assertEqual(project(turn="trace-1"), {})
        self.assertEqual(project(), dict(reported_model="rerouted", reply_cost=dict(
            basis="estimated_price_snapshot", scope="reply_tokens", requests=4, priced=2,
            amounts=[dict(currency=unit, amount="0.000068") for unit in ("CNY", "USD")])))
        self.assertEqual(capture.reply_accounting(None, "a", "api-gen-1", receipts), {})
