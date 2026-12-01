import ast
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock

import httpx
from fastapi import FastAPI, Request

from backend import codex_canary_admin_proxy, codex_generation_store as store
from backend import session_lifecycle_http_codex_model as ae
from backend import session_lifecycle_http_codex_retire as af
from backend import session_lifecycle_http_global_config as wire
from backend import session_lifecycle_http_structural_sessions as api_candidate
from backend import session_lifecycle_legacy_ingress_fence as api_fence
from backend import session_lifecycle_native_ingress_fence as ae_fence
from backend.tests._support import NoNetworkMixin
from backend.tests import test_p3_session_retire as p3_tests
from backend.tests.test_session_lifecycle_http_codex_model import BASE, INTERNAL, internal_auth
from backend.tests.test_session_lifecycle_native_codex_retire import SESSION, STAMP, UPDATED, fixture, pin, sql


PUBLIC = f"/app/sessions/{SESSION}/retire"
ADMIN = f"/provider/canary/{SESSION}/retire"
LOOP = af.LOOP_PATH.format(session_id=SESSION)


class RetireHTTPTests(NoNetworkMixin, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await p3_tests.P3SessionRetireRelayTests.asyncSetUp(self)
        self.relay = self.module.relay_app
        codex_canary_admin_proxy.install(self.relay)
        self.path = Path(self.temp.name) / "af-native.db"
        store.initialize(self.path)
        pin(self.path)
        self.af = fixture(self.path)
        self.integration = self.af.integration
        self.loop = FastAPI()
        legacy = SimpleNamespace(API_LOOP_INTERNAL_TOKEN=BASE, check_internal_auth=internal_auth)
        self.legacy_calls = []

        def legacy_retire(sid):
            self.legacy_calls.append(sid)
            row = self.integration.runtime.controller.retire_session(sid)
            return {"ok": True, "provider": "api", "retired": {"api_session": sid, "status": row["status"]}}

        af.install_loop(self.loop, legacy, self.integration, legacy_retire)
        self.auth = {"Authorization": f"Bearer {self.relay.SECRET}"}
        patch = mock.patch.object(self.relay, "API_LOOP_INTERNAL_TOKEN", BASE)
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(self.relay, "loop_base_url", return_value="http://127.0.0.1:4040")
        patch.start()
        self.addCleanup(patch.stop)
        self.forwarded = []
        loop, forwarded = self.loop, self.forwarded

        class LoopConnection:
            def __init__(self, host, port, timeout):
                self.origin = (host, port, timeout)

            def request(self, method, path, *, body, headers):
                self.call = (method, path, body, headers)
                forwarded.append((self.origin, self.call))

            def getresponse(self):
                method, path, body, headers = self.call

                async def dispatch():
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=loop),
                                                 base_url="http://loop") as client:
                        return await client.request(method, path, headers=headers, content=body)

                result = asyncio.run(dispatch())
                return SimpleNamespace(status=result.status_code, read=lambda limit: result.content[:limit])

            def close(self):
                pass

        self.connection = LoopConnection
        patch = mock.patch.object(af.http.client, "HTTPConnection", LoopConnection)
        patch.start()
        self.addCleanup(patch.stop)

    def install(self):
        af.install_coordinator(self.integration, self.af)

    def headers(self, phase, *, rid="af-request-1", source=None, admin_wire=False):
        auth = ({INTERNAL: af.candidate_internal_token(BASE)} if admin_wire else self.auth)
        headers = {**auth, af.PROTOCOL_HEADER: af.PROTOCOL, wire.PHASE_HEADER: phase}
        if phase != "basis":
            headers[wire.REQUEST_ID_HEADER] = rid
        if phase == "prepare":
            headers[af.STATE_SHA_HEADER] = source or self.af.basis(SESSION)["state_sha"]
            headers[wire.CREATED_AT_HEADER] = STAMP
        return headers

    async def call(self, method, path, *, headers=None, body=b"", inside=False):
        app = self.loop if inside else self.relay.app
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            return await client.request(method, path, headers=headers, content=body)

    async def test_public_and_admin_candidates_share_coordinator_with_distinct_origins(self):
        self.install()
        for app in (self.relay.app, self.loop):
            af.install_fence(app, af.NativeRetireIngressFence(enabled=True))
        pin(self.path, "codex-admin")
        with mock.patch.object(store, "retire_session", side_effect=AssertionError("legacy bypass")) as legacy:
            for route, sid, rid, origin in (
                (PUBLIC, SESSION, "public-req", af.Origin.PUBLIC),
                (ADMIN.replace(SESSION, "codex-admin"), "codex-admin", "admin-req", af.Origin.ADMIN),
            ):
                before = self.path.read_bytes()
                basis = await self.call("GET", route, headers=self.headers("basis"))
                self.assertEqual(basis.status_code, 200, basis.text)
                self.assertEqual(self.path.read_bytes(), before)
                self.assertEqual(basis.json()["schema"], af.BASIS_SCHEMA)
                prep = await self.call("POST", route, headers=self.headers("prepare", rid=rid, source=basis.json()["state_sha"]))
                self.assertEqual(prep.json()["state"], "prepared", prep.text)
                absent = await self.call("POST", route, headers=self.headers("recover", rid=rid))
                self.assertEqual(absent.json()["state"], "absent")
                done = await self.call("POST", route, headers=self.headers("execute", rid=rid))
                self.assertEqual(done.status_code, 200, done.text)
                self.assertEqual(done.json()["retired_at"], UPDATED)
                self.assertEqual(set(done.json()), {"ok", "schema", "phase", "session_id", "request_id", "state",
                                                   "status", "retired_at"})
                recovered = await self.call("POST", route, headers=self.headers("recover", rid=rid))
                self.assertEqual(recovered.json(), dict(done.json(), phase="recover"))
                self.assertEqual(store.get_session_readonly(self.path, sid)["status"], "retired")
                for endpoint, call in self.forwarded[-5:]:
                    self.assertEqual(endpoint, ("127.0.0.1", 4040, 35))
                    self.assertEqual(call[1], af.LOOP_PATH.format(session_id=sid))
                    self.assertEqual(call[2], b"")
                    self.assertEqual(call[3][af.ORIGIN_HEADER], origin)
                    self.assertNotIn("authorization", {key.lower() for key in call[3]})
                    self.assertEqual(call[3][INTERNAL], af.candidate_internal_token(BASE))
            legacy.assert_not_called()
        self.assertEqual(self.legacy_calls, [])
        self.assertEqual(sql(self.path, "SELECT origin FROM gm02af_codex_retire_receipts ORDER BY request_id"),
                         [{"origin": af.Origin.ADMIN}, {"origin": af.Origin.PUBLIC}])

    async def test_direct_loop_candidate_and_origin_isolation(self):
        self.install()
        basis = await self.call("GET", LOOP, headers=self.headers("basis", admin_wire=True), inside=True)
        self.assertEqual(basis.status_code, 200, basis.text)
        prepared = await self.call("POST", LOOP, inside=True, headers=self.headers("prepare", admin_wire=True))
        self.assertEqual(prepared.json()["state"], "prepared")
        denied = await self.call("POST", PUBLIC, headers=self.headers("execute"))
        self.assertEqual(denied.json()["error"], "conflict")
        done = await self.call("POST", LOOP, inside=True, headers=self.headers("execute", admin_wire=True))
        self.assertEqual(done.json()["state"], "committed")
        self.assertEqual(self.legacy_calls, [])

    async def test_strict_bearer_body_and_header_contract(self):
        self.install()
        headers = self.headers("basis")
        for sent, query in (({}, ""), (list(headers.items()) + list(self.auth.items()), ""),
                            (headers, "?token=ignored")):
            with self.subTest(sent=sent, query=query):
                candidate = {af.PROTOCOL_HEADER: af.PROTOCOL, wire.PHASE_HEADER: "basis"} if not sent else sent
                result = await self.call("GET", PUBLIC + query, headers=candidate)
                self.assertEqual(result.status_code, 401, result.text)
        self.assertEqual(self.forwarded, [])
        for phase in ("basis", "prepare", "execute", "recover"):
            result = await self.call("GET" if phase == "basis" else "POST", ADMIN,
                                     headers=self.headers(phase), body=b"{}")
            self.assertEqual(result.status_code, 400, result.text)
        for header in (wire.REQUEST_ID_HEADER, wire.CREATED_AT_HEADER, af.STATE_SHA_HEADER):
            sent = self.headers("prepare")
            sent.pop(header)
            result = await self.call("POST", PUBLIC, headers=sent)
            self.assertEqual(result.status_code, 400, result.text)
        result = await self.call("POST", PUBLIC, headers={**self.headers("execute"), af.ORIGIN_HEADER: af.Origin.ADMIN})
        self.assertEqual(result.status_code, 400, result.text)
        self.assertEqual(self.forwarded, [])

    async def test_missing_fixture_api_target_and_wrong_protocol_fail_closed(self):
        for app in (self.loop, self.relay.app):
            af.install_fence(app, af.NativeRetireIngressFence(enabled=True))
        result = await self.call("GET", PUBLIC, headers=self.headers("basis"))
        self.assertEqual(result.json()["error"], "unavailable")
        result = await self.call("POST", ADMIN, headers={**self.headers("execute"), af.PROTOCOL_HEADER: ae.PROTOCOL})
        self.assertEqual(result.json()["error"], "invalid_request")
        self.install()
        api_path = PUBLIC.replace(SESSION, "api-test")
        result = await self.call("GET", api_path, headers=self.headers("basis"))
        self.assertEqual(result.status_code, 503)
        result = await self.call("POST", api_path, headers=self.headers("prepare"))
        self.assertEqual(result.status_code, 503)
        self.assertEqual(self.legacy_calls, [])
        self.assertFalse(sql(self.path, "SELECT name FROM sqlite_master WHERE name=?", (store.RETIRE_RECEIPT_TABLE,)))

    async def test_token_domain_isolation_and_no_bearer_on_loop(self):
        self.install()
        headers = self.headers("basis", admin_wire=True)
        for token in (BASE, ae.candidate_internal_token(BASE), api_candidate.candidate_internal_token(BASE)):
            result = await self.call("GET", LOOP, inside=True, headers={**headers, INTERNAL: token})
            self.assertEqual(result.status_code, 401)
        duplicate = list(headers.items()) + [(INTERNAL, headers[INTERNAL])]
        self.assertEqual((await self.call("GET", LOOP, inside=True, headers=duplicate)).status_code, 401)
        self.assertEqual((await self.call("GET", LOOP, inside=True, headers={**headers, **self.auth})).status_code, 401)

        @self.loop.get("/model")
        async def ae_model(request: Request):
            legacy = SimpleNamespace(API_LOOP_INTERNAL_TOKEN=BASE, check_internal_auth=internal_auth)
            return await ae.inner(request, legacy, None, None, SESSION)

        self.assertEqual((await self.call("GET", "/model", inside=True, headers=headers)).status_code, 401)

    async def test_fences_block_all_three_legacy_routes_independently_of_model_fence(self):
        ae_fence.install(self.loop, ae_fence.NativeModelIngressFence(enabled=True))
        result = await self.call("POST", LOOP, inside=True, headers={INTERNAL: BASE})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()["retired"]["status"], "retired")
        self.assertEqual(self.legacy_calls, [SESSION])
        for app in (self.loop, self.relay.app):
            af.install_fence(app, af.NativeRetireIngressFence(enabled=True))
        for path, auth, inner in ((PUBLIC, self.auth, False), (ADMIN, self.auth, False), (LOOP, {INTERNAL: BASE}, True)):
            result = await self.call("POST", path, headers=auth, inside=inner)
            self.assertEqual(result.status_code, 409, result.text)
            self.assertEqual(result.json()["error"], "gm02_candidate_required")
        self.assertEqual(self.legacy_calls, [SESSION])

    async def test_loop_fence_returns_fixed_rejection_to_both_legacy_relays(self):
        af.install_fence(self.loop, af.NativeRetireIngressFence(enabled=True))
        def legacy_proxy(path, *, method="GET", body=None):
            if path == "/loop/sessions":
                return {"sessions": [{"id": SESSION, "provider": "codex"}]}
            return api_fence.proxy_rejection(409, json.dumps({"ok": False, "error": "gm02_candidate_required"}))
        with mock.patch.object(self.relay, "loop_json", side_effect=legacy_proxy):
            for path in PUBLIC, ADMIN:
                result = await self.call("POST", path, headers=self.auth)
                self.assertEqual(result.status_code, 409, result.text)
                self.assertEqual(result.json()["error"], "gm02_candidate_required")

    async def test_timeout_is_uncertain_and_execute_is_sent_only_once(self):
        self.install()
        prepared = await self.call("POST", PUBLIC, headers=self.headers("prepare"))
        self.assertEqual(prepared.status_code, 200)
        self.forwarded.clear()
        with mock.patch.object(self.connection, "getresponse", side_effect=TimeoutError) as lost:
            result = await self.call("POST", PUBLIC, headers=self.headers("execute"))
        self.assertEqual(result.json(), {"ok": False, "error": "uncertain_upstream"})
        self.assertEqual(result.status_code, 502)
        lost.assert_called_once()
        self.assertEqual(len(self.forwarded), 1)
        recovered = await self.call("POST", PUBLIC, headers=self.headers("recover"))
        self.assertEqual(recovered.json()["state"], "absent")


class RetireWriterAuditTests(unittest.TestCase):
    def test_direct_native_retirement_calls_are_limited_to_legacy_branches(self):
        root = Path(__file__).resolve().parents[2]
        found = set()
        for folder in ("backend", "examples"):
            for path in (root / folder).glob("*.py"):
                syntax = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
                aliases = {"codex_generation_store"}
                for node in ast.walk(syntax):
                    if isinstance(node, (ast.ImportFrom, ast.Import)):
                        for imported in node.names:
                            if imported.name.rsplit(".", 1)[-1] == "codex_generation_store":
                                aliases.add(imported.asname or "codex_generation_store")
                            if isinstance(node, ast.ImportFrom) and (node.module or "").endswith("codex_generation_store"):
                                self.assertNotEqual(imported.name, "retire_session", path.name)
                for node in ast.walk(syntax):
                    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                        if (node.func.attr == "retire_session" and isinstance(node.func.value, ast.Name)
                                and node.func.value.id in aliases):
                            found.add(path.name)
        self.assertEqual(found, {"codex_canary_controller.py", "web_message_versions.py"})
