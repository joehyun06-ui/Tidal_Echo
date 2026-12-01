import asyncio
from contextlib import closing
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
from threading import Thread
from types import SimpleNamespace
import unittest
from unittest import mock

import httpx
from fastapi import FastAPI, HTTPException

from backend import codex_generation_store as store, codex_session_model, provider_settings
from backend import session_lifecycle_http_codex_model as ae
from backend import session_lifecycle_http_context as z
from backend import session_lifecycle_http_global_config as t
from backend import session_lifecycle_http_provider_config as y
from backend import session_lifecycle_http_sessions as u
from backend import session_lifecycle_http_structural_sessions as v
from backend import session_lifecycle_http_versions as w
from backend import session_lifecycle_legacy_ingress_fence as api_fence
from backend import session_lifecycle_native_ingress_fence as fence
from backend.session_lifecycle_native_codex_model import state_sha
from backend.tests.test_session_lifecycle_native_codex_model import SESSION, STAMP, native_fixture


APP_PATH = f"/app/sessions/{SESSION}/model"
LOOP_PATH = f"/loop/sessions/{SESSION}/model"
BASE = "fixture-legacy-internal-" * 2
BROWSER = "fixture-browser-auth-credential"
TOKEN = ae.candidate_internal_token(BASE)
INTERNAL = t.INTERNAL_TOKEN_HEADER
AUTH = {"authorization": f"Bearer {BROWSER}"}


def internal_auth(request, *, expected_token=BASE):
    if not hmac.compare_digest(request.headers.get(INTERNAL, ""), expected_token):
        raise HTTPException(401, "unauthorized")


class CodexModelHTTPTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.path = self.tmp / "codex.db"
        store.initialize(self.path)
        store.pin_session(self.path, api_session=SESSION, model="model-one", model_provider="openai",
                          reasoning_effort="high", persona_hash="a" * 64)
        self.relay_db = self.tmp / "relay.db"
        self.relay_db.write_bytes(b"relay fixture left unchanged")
        self.config = self.tmp / "loop.json"
        self.config.write_bytes(b'{"sessions":[]}')
        self.calls = []
        self.fixture = native_fixture(self.path, self.calls)
        self.legacy = SimpleNamespace(API_LOOP_INTERNAL_TOKEN=BASE, RELAY_SECRET=BROWSER,
                                      check_internal_auth=internal_auth, RELAY_DB=self.relay_db,
                                      LOOP_CONFIG=self.config)
        self.loop = FastAPI()
        codex_session_model.install(self.loop, self.legacy, self.fixture.runtime, self.fixture.integration)
        provider_settings.install_loop_config_write(self.loop, self.legacy)
        self.forwarded = []
        loop = self.loop
        forwarded = self.forwarded

        class Loopback(BaseHTTPRequestHandler):
            def forward(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                headers = dict(self.headers.items())
                forwarded.append((self.command, self.path, headers, raw))

                async def request():
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=loop),
                                                 base_url="http://loop") as client:
                        return await client.request(self.command, self.path, content=raw, headers=headers)

                response = asyncio.run(request())
                self.send_response(response.status_code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response.content)))
                self.end_headers()
                self.wfile.write(response.content)

            do_GET = do_POST = forward

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Loopback)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 10)
        self.addCleanup(server.shutdown)

        def check_auth(request):
            token = request.headers.get("authorization") or request.query_params.get("token")
            if token not in (f"Bearer {BROWSER}", BROWSER):
                raise HTTPException(401, "unauthorized")

        def loop_json(path, *, method, body):
            headers = {INTERNAL: BASE, "content-type": "application/json"}
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                connection.request(method, path, body=json.dumps(body).encode() if body else None, headers=headers)
                response = connection.getresponse()
                data = response.read()
                if response.status != 200:
                    detail = data.decode()
                    if (rejected := api_fence.proxy_rejection(response.status, detail)) is not None:
                        return rejected
                    raise HTTPException(response.status, detail)
                return json.loads(data)
            finally:
                connection.close()

        relay = SimpleNamespace(check_auth=check_auth, loop_json=loop_json, SECRET=BROWSER,
                                API_LOOP_INTERNAL_TOKEN=BASE,
                                loop_base_url=lambda: f"http://127.0.0.1:{server.server_port}")
        self.app = FastAPI()
        provider_settings.install_relay(self.app, relay)

    def headers(self, phase, *, source=None, direct=False):
        headers = {INTERNAL: TOKEN} if direct else AUTH.copy()
        headers.update({t.PROTOCOL_HEADER: ae.PROTOCOL, t.PHASE_HEADER: phase})
        if phase != "basis":
            headers[t.REQUEST_ID_HEADER] = "native-model-request"
        if phase == "prepare":
            headers.update({t.CREATED_AT_HEADER: STAMP, ae.STATE_SHA_HEADER: source or "1" * 64})
        return headers

    async def call(self, method, path=APP_PATH, *, direct=False, headers=None, **kwargs):
        app = self.loop if direct else self.app
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            return await client.request(method, path, headers=headers, **kwargs)

    async def basis(self):
        response = await self.call("GET", headers=self.headers("basis"))
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def prepare(self):
        basis = await self.basis()
        response = await self.call("POST", headers=self.headers("prepare", source=basis["state_sha"]),
                                   json={"model": "model-two"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["state"], "prepared")
        return response.json()

    async def test_readonly_legacy_get_default_off_and_legacy_post(self):
        before = self.path.read_bytes()
        response = await self.call("GET", headers=AUTH)
        self.assertEqual(response.json(), {
            "session_id": SESSION, "model": "model-one", "reasoning_effort": "high",
            "effective": "next_message",
        })
        self.assertEqual(self.path.read_bytes(), before)
        response = await self.call("POST", headers=AUTH, json={"model": "model-two"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["model"], "model-two")
        with closing(store.connect_read_only(self.path)) as conn:
            self.assertFalse(store.model_receipt_present(conn))
        response = await self.call("GET", headers=self.headers("basis"))
        self.assertEqual(response.json(), {"ok": False, "error": "unavailable"})

    async def test_missing_native_directory_get_does_not_create_anything(self):
        missing = self.tmp / "missing" / "native.db"
        self.fixture.runtime.config.store_path = missing
        response = await self.call("GET", LOOP_PATH, direct=True, headers={INTERNAL: BASE})
        self.assertEqual(response.json(), {"detail": "codex_session_unavailable"})
        self.assertFalse(missing.exists())
        self.assertFalse(missing.parent.exists())

    async def test_candidate_fence_and_durable_recover_over_real_loopback(self):
        ae.install(self.loop, self.fixture)
        for app in (self.app, self.loop):
            fence.install(app, fence.NativeModelIngressFence(enabled=True))
        before = self.path.read_bytes()
        before_relay = self.relay_db.read_bytes()
        before_config = self.config.read_bytes()
        basis = await self.basis()
        self.assertEqual(basis["schema"], ae.BASIS_SCHEMA)
        self.assertEqual(basis["model"], "model-one")
        self.assertEqual(len(basis["state_sha"]), 64)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual((await self.call("GET", headers=AUTH)).status_code, 200)

        before = len(self.forwarded)
        blocked = await self.call("POST", headers=AUTH, json={"model": "model-two"})
        self.assertEqual(blocked.status_code, 409)
        self.assertEqual(blocked.json(), {"ok": False, "error": "gm02_candidate_required"})
        self.assertEqual(len(self.forwarded), before)

        blocked = await self.call("POST", LOOP_PATH, direct=True, headers={INTERNAL: BASE},
                                  json={"model": "model-two"})
        self.assertEqual(blocked.status_code, 409)
        self.assertEqual(blocked.json(), {"ok": False, "error": "gm02_candidate_required"})
        self.assertEqual(await self.prepare(), await self.prepare())
        absent = await self.call("POST", headers=self.headers("recover"))
        self.assertEqual(absent.json()["state"], "absent")
        self.assertEqual(self.calls, [])
        live = await self.call("POST", headers=self.headers("execute"))
        self.assertEqual(live.status_code, 200, live.text)
        self.assertEqual(live.json()["state"], "committed")
        self.assertEqual(live.json()["model"], "model-two")
        self.assertEqual(live.json()["reasoning_effort"], "low")
        historical = await self.call("POST", headers=self.headers("recover"))
        self.assertEqual(historical.json(), dict(live.json(), phase="recover"))
        self.assertEqual([method for method, _ in self.calls], ["account/read", "model/list"])
        self.assertEqual(self.relay_db.read_bytes(), before_relay)
        self.assertEqual(self.config.read_bytes(), before_config)
        for _, _, captured, raw in self.forwarded:
            headers = {key.lower(): val for key, val in captured.items()}
            self.assertNotIn("authorization", headers)
            self.assertNotIn(BROWSER.encode(), raw)
            if t.PROTOCOL_HEADER in headers:
                self.assertEqual(headers[INTERNAL], TOKEN)
                self.assertNotIn(BASE, repr(headers))

    async def test_fenced_without_fixture_and_unsupported_legacy_protocol(self):
        for app in (self.loop, self.app):
            fence.install(app, fence.NativeModelIngressFence(enabled=True))
        unavailable = await self.call("GET", headers=self.headers("basis"))
        self.assertEqual(unavailable.status_code, 503)
        headers = self.headers("prepare")
        headers[t.PROTOCOL_HEADER] = y.PROTOCOL
        denied = await self.call("POST", headers=headers, json={"model": "model-two"})
        self.assertEqual(denied.json(), {"ok": False, "error": "invalid_request"})
        self.assertEqual(self.calls, [])
        self.assertEqual((await self.call("POST", headers=AUTH, json={"model": "model-two"})).status_code, 409)
        candidate = await self.call("POST", headers=self.headers("execute"))
        self.assertEqual(candidate.json(), {"ok": False, "error": "unavailable"})

    async def test_loop_only_fence_blocks_forwarded_legacy_post(self):
        fence.install(self.loop, fence.NativeModelIngressFence(enabled=True))
        before = self.path.read_bytes()
        blocked = await self.call("POST", headers=AUTH, json={"model": "model-two"})
        self.assertEqual(blocked.json(), {"ok": False, "error": "gm02_candidate_required"})
        self.assertEqual(blocked.status_code, 409)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.path.read_bytes(), before)

    async def test_query_token_duplicate_bearer_and_wrong_internal_domains(self):
        ae.install(self.loop, self.fixture)
        headers = self.headers("basis")
        header_pairs = list(headers.items())
        for path, auth in (
            (APP_PATH, header_pairs + list(AUTH.items())),
            (APP_PATH, dict(headers, authorization=BROWSER)),
            (APP_PATH, {key: val for key, val in headers.items() if key != "authorization"}),
            (APP_PATH + f"?token={BROWSER}", headers),
        ):
            with self.subTest(path=path):
                response = await self.call("GET", path, headers=auth)
                self.assertEqual(response.status_code, 401)
        self.assertEqual(self.forwarded, [])
        headers = self.headers("basis", direct=True)
        for token in (BASE, *(module.candidate_internal_token(BASE) for module in (t, u, v, w, y, z))):
            self.assertNotEqual(token, TOKEN)
            response = await self.call("GET", LOOP_PATH, direct=True, headers=dict(headers, **{INTERNAL: token}))
            self.assertEqual(response.status_code, 401)
        response = await self.call("POST", "/loop/provider/api/config", direct=True,
                                   headers={INTERNAL: TOKEN, t.PROTOCOL_HEADER: y.PROTOCOL})
        self.assertEqual(response.status_code, 401)
        response = await self.call("GET", LOOP_PATH, direct=True, headers={INTERNAL: TOKEN})
        self.assertEqual(response.status_code, 401)

    async def test_strict_phases_headers_and_json(self):
        ae.install(self.loop, self.fixture)
        good = self.headers("prepare")
        for missing in (t.REQUEST_ID_HEADER, t.CREATED_AT_HEADER, ae.STATE_SHA_HEADER):
            headers = {key: val for key, val in good.items() if key != missing}
            result = await self.call("POST", headers=headers, json={"model": "model-two"})
            self.assertEqual(result.status_code, 400)
        for bad in (b'{"model":"model-two","model":"model-two"}', b'{"model":"model-two","x":true}',
                    b'{"model":"model-two","reasoning_effort":2}', b'{}', b"x" * 4097):
            result = await self.call("POST", headers=good, content=bad)
            self.assertEqual(result.status_code, 400, result.text)
        for header, value in ((t.PACKET_SHA_HEADER, "f" * 64), (t.CREATED_AT_HEADER, "2026-02-30T00:00:00Z"),
                              (ae.STATE_SHA_HEADER, "not-a-sha")):
            result = await self.call("POST", headers=dict(good, **{header: value}), json={"model": "model-two"})
            self.assertEqual(result.status_code, 400)
        for phase in ("execute", "recover"):
            result = await self.call("POST", headers=self.headers(phase), content=b"{}")
            self.assertEqual(result.status_code, 400)
            result = await self.call("POST", headers=dict(self.headers(phase), **{t.CREATED_AT_HEADER: STAMP}))
            self.assertEqual(result.status_code, 400)
        result = await self.call("GET", headers=self.headers("basis"), content=b"x")
        self.assertEqual(result.status_code, 400)
        self.assertEqual(self.forwarded, [])

    async def test_api_target_candidate_does_not_write(self):
        ae.install(self.loop, self.fixture)
        before = self.path.read_bytes()
        store.pin_session(self.path, api_session="api-test", model="model-one", model_provider="openai",
                          reasoning_effort="high", persona_hash="a" * 64)
        row = store.get_session_readonly(self.path, "api-test")
        result = await self.call("GET", "/app/sessions/api-test/model", headers=self.headers("basis"))
        self.assertEqual(result.status_code, 503)
        after_pin = self.path.read_bytes()
        self.assertNotEqual(after_pin, before)
        result = await self.call("POST", "/app/sessions/api-test/model",
                                 headers=self.headers("prepare", source=state_sha(row)), json={"model": "model-two"})
        self.assertEqual(result.status_code, 503)
        for phase in ("execute", "recover"):
            result = await self.call("POST", "/app/sessions/api-test/model", headers=self.headers(phase))
            self.assertEqual(result.status_code, 503)
        self.assertEqual(self.path.read_bytes(), after_pin)
        self.assertEqual(self.calls, [])

    async def test_timeout_returns_uncertain_without_another_http_attempt(self):
        ae.install(self.loop, self.fixture)
        await self.prepare()
        with mock.patch.object(ae.http.client.HTTPConnection, "request", side_effect=TimeoutError) as timeout:
            result = await self.call("POST", headers=self.headers("execute"))
        self.assertEqual(result.status_code, 502)
        self.assertEqual(result.json(), {"ok": False, "error": "uncertain_upstream"})
        self.assertEqual(timeout.call_count, 1)
        recovered = await self.call("POST", headers=self.headers("recover"))
        self.assertEqual(recovered.json()["state"], "absent")
