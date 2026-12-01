"""GM-02AA exercises the real relay send and generation HTTP routes."""
import asyncio
from contextlib import ExitStack
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from fastapi import FastAPI

from backend import api_web_generation_relay, codex_generation_routes
from backend import session_lifecycle_http_api_runtime as aa, web_session_context_routes
from backend.api_web_generation import ApiGenerationError, ApiWebRuntime, Store
from backend.codex_canary_loop_integration import CodexCanaryLoopIntegration, CodexCanaryLoopIntegrationError
from backend.tests import _support
from backend.tests import test_api_web_generation_admission as sql

MODULE = "backend.tests.test_session_lifecycle_http_api_runtime"
AUTH = {"Authorization": "Bearer test-relay-secret"}
CANDIDATE = {**AUTH, "X-GM02-Protocol": aa.PROTOCOL, "Idempotency-Key": "request-a"}


def make_relay(root):
    relay = _support.load_app(root, telegram=False)
    relay.loop_json = Mock(return_value={"api_runtime_admission": 1, "sessions": [
        {"id": "api-a", "provider": "api"}, {"id": "api-b", "provider": "api"},
        {"id": "codex-a", "provider": "codex"},
    ]})
    relay.forward_to_loop = AsyncMock()
    api_web_generation_relay.install(relay)
    web_session_context_routes.install_relay(relay)
    return relay


class AdmissionHttpTest(_support.NoNetworkMixin, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.relay = make_relay(self.root)

    async def send(self, body=sql.BODY, headers=CANDIDATE, *, path="/app/send"):
        return await _support.request(self.relay, "POST", path, headers=headers, json=body)

    async def test_default_off_and_legacy_correlation_remains_compatible(self):
        response = await self.send()
        self.assertEqual((response.status_code, response.json()), (503, {"ok": False, "error": "unavailable"}))
        self.relay.loop_json.assert_not_called()
        with sqlite3.connect(self.relay.DB_PATH) as conn:
            self.assertFalse(conn.execute("SELECT 1 FROM sqlite_schema WHERE name=?", (sql.TABLE,)).fetchone())
        sent = await self.send(headers=AUTH)
        self.assertEqual(sent.status_code, 200)
        store = Store(self.relay.DB_PATH)
        store.stop("api-a", sent.json()["id"])
        again = await self.send(headers={}, path="/app/send?token=test-relay-secret")
        self.assertEqual(again.status_code, 200)
        self.assertNotEqual(sent.json()["id"], again.json()["id"])
        self.assertEqual(sql.counts(self.relay.DB_PATH), (2, 2, 0))

    async def test_api_only_and_strict_credentials(self):
        aa.install(self.relay)
        for headers, path, status in (
            ({**CANDIDATE, "Authorization": "Bearer wrong"}, "/app/send", 401),
            ({k: v for k, v in CANDIDATE.items() if k != "Authorization"}, "/app/send?token=test-relay-secret", 401),
            (CANDIDATE, "/app/send?token=test-relay-secret", 401),
            ([*CANDIDATE.items(), ("Authorization", AUTH["Authorization"])], "/app/send", 401),
            ([*CANDIDATE.items(), ("Idempotency-Key", "other")], "/app/send", 400),
            ([*CANDIDATE.items(), ("X-GM02-Protocol", aa.PROTOCOL)], "/app/send", 400),
            ({**CANDIDATE, "Idempotency-Key": "bad id"}, "/app/send", 400),
            ({**CANDIDATE, "Idempotency-Key": "x" * 129}, "/app/send", 400),
            ({**CANDIDATE, "Idempotency-Key": "test-relay-secret"}, "/app/send", 400),
            ({"Authorization": AUTH["Authorization"], "X-GM02-Protocol": aa.PROTOCOL}, "/app/send", 400),
            ({**CANDIDATE, "X-GM02-Protocol": "private-session-context-v1"}, "/app/send", 400),
        ):
            with self.subTest(status=status, path=path):
                result = await self.send(headers=headers, path=path)
                self.assertEqual(result.status_code, status, result.text)
        for sid in ("codex-a", "missing"):
            result = await self.send({**sql.BODY, "api_session": sid})
            self.assertEqual(result.status_code, 503)
        result = await self.send({"text": "hello", "session_id": "api-a"})
        self.assertEqual(result.status_code, 400)
        self.relay.forward_to_loop.assert_not_called()

    async def test_unpaired_loop_fails_closed_before_admission(self):
        aa.install(self.relay)
        self.relay.loop_json.return_value.pop("api_runtime_admission")
        result = await self.send()
        self.assertEqual(result.status_code, 503)
        self.relay.forward_to_loop.assert_not_called()
        with sqlite3.connect(self.relay.DB_PATH) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM messages").fetchone()[0], 0)

    async def test_bounded_parser_and_exact_fields(self):
        aa.install(self.relay)
        for body, headers in (
            (b'{"text":"first","text":"duplicate","api_session":"api-a"}', {}),
            (b'{"text":"\xff","api_session":"api-a"}', {}),
            (b'{"text":"\\ud800","api_session":"api-a"}', {}),
            (b'{"text":"a","api_session":"api-a","attachments":[{"size":1e999}]}', {}),
            (b'x' * (aa.MAX_BODY_BYTES + 1), {}),
            (b'{}', {"Content-Length": "500"}),
            (b'{}', {"Transfer-Encoding": "chunked"}),
            (b'{}', {"Content-Encoding": "gzip"}),
        ):
            result = await _support.request(self.relay, "POST", "/app/send",
                                            headers={**CANDIDATE, **headers}, content=body)
            self.assertEqual(result.status_code, 400, result.text)
        for field in ("message_id", "id", "generation_id", "status", "model", "started_at", "reply_id"):
            self.assertEqual((await self.send({**sql.BODY, field: "server-owned"})).status_code, 400)
        self.relay.loop_json.assert_not_called()

    async def test_replay_runs_real_fanout_and_claim_only_once(self):
        aa.install(self.relay)
        relay = self.relay
        runtime = ApiWebRuntime(SimpleNamespace(RELAY_DB=relay.DB_PATH))
        runtime._run = AsyncMock()
        queue = asyncio.Queue()
        relay.app_subs.add(queue)
        forwarded = []

        async def forward(message):
            forwarded.append(message)
            await runtime.ingest({"id": message["id"], "session_id": "api-a", "text": message["text"]})

        relay.forward_to_loop.side_effect = forward
        first = await self.send()
        second = await self.send()
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json(), second.json())
        self.assertEqual(set(first.json()), {"id"})
        for _ in range(2):
            echo = await asyncio.wait_for(queue.get(), 1)
            typing = await asyncio.wait_for(queue.get(), 1)
            self.assertEqual(echo["id"], first.json()["id"])
            self.assertEqual(typing, {"type": "typing", "active": True})
        await asyncio.sleep(0)
        self.assertEqual(len(forwarded), 2)
        self.assertEqual(forwarded[0], forwarded[1])
        self.assertEqual(forwarded[0]["meta"]["web_context_v1"]["time"]["timezone"], "Asia/Singapore")
        runtime._run.assert_awaited_once()
        relay.loop_json.assert_called_with("/loop/sessions", read_only=True)
        self.assertEqual(sql.counts(relay.DB_PATH), (1, 1, 1))
        conflicted = await self.send({**sql.BODY, "api_session": "api-b"})
        self.assertEqual((conflicted.status_code, conflicted.json()["error"]), (409, "conflict"))
        self.assertEqual(sql.counts(relay.DB_PATH), (1, 1, 1))

    async def test_commit_response_loss_and_fresh_relay_process_retry(self):
        for mode, code in (("lost", 79), ("retry", 0)):
            result = await asyncio.to_thread(
                subprocess.run, [sys.executable, "-m", MODULE, mode, self.root],
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(result.returncode, code, result.stderr + result.stdout)
            self.assertEqual(sql.counts(self.relay.DB_PATH), (1, 1, 1))
            with sqlite3.connect(self.relay.DB_PATH) as conn:
                message_id, gid = conn.execute(f"SELECT message_id, generation_id FROM {sql.TABLE}").fetchone()
            if mode == "lost":
                expected = message_id, gid
                continue
            self.assertEqual((message_id, gid), expected)
            self.assertEqual(json.loads(result.stdout.splitlines()[-1]), {"id": message_id})
            self.assertEqual(gid, f"api-gen-{message_id}")

    async def test_missing_job_and_provider_drift_cannot_fall_into_legacy_ingest(self):
        aa.install(self.relay)
        sent = await self.send()
        self.assertEqual(sent.status_code, 200, sent.text)
        runtime = ApiWebRuntime(SimpleNamespace(RELAY_DB=self.relay.DB_PATH))
        integration = object.__new__(CodexCanaryLoopIntegration)
        integration.legacy = SimpleNamespace(handle_ingest=AsyncMock(side_effect=AssertionError("legacy dispatch")))
        integration.api_generations = runtime
        integration.runtime = SimpleNamespace(generation_enabled=False)
        integration.provider_for_session = Mock(return_value="api")
        mid = sent.json()["id"]
        with runtime.store.db() as conn:
            conn.execute("DELETE FROM api_web_generations WHERE message_id=?", (mid,))
        body = {"id": mid, "session_id": "api-a", "text": "message"}
        with self.assertRaisesRegex(ApiGenerationError, "generation_not_found"):
            await integration.handle_ingest(body)
        integration.provider_for_session.return_value = "codex"
        with self.assertRaisesRegex(CodexCanaryLoopIntegrationError, "generation_unavailable"):
            await integration.handle_ingest(body)
        integration.legacy.handle_ingest.assert_not_called()
        self.assertEqual(runtime.tasks, {})

    async def test_status_through_both_http_routes_has_no_writes(self):
        runtime = ApiWebRuntime(SimpleNamespace(RELAY_DB=self.relay.DB_PATH))
        loop = SimpleNamespace(app=FastAPI(), check_internal_auth=Mock())
        codex = Mock()
        codex.status.return_value = {"ok": True, "contract_version": 1, "api_session": "codex-a",
                                     "provider": "codex", "generation": None, "snapshot": None}
        authority = SimpleNamespace(session_authority=SimpleNamespace(
            row_for_session=lambda sid: {"provider": "codex" if sid.startswith("codex-") else "api"},
        ))
        codex_generation_routes.install_loop(loop.app, loop, authority,
            SimpleNamespace(generation_enabled=True, controls=codex), api_runtime=runtime)
        codex_generation_routes.install_relay(self.relay)
        event_loop = asyncio.get_running_loop()

        def proxy(path, **kwargs):
            response = asyncio.run_coroutine_threadsafe(_support.request(loop, "GET", path), event_loop).result(5)
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        self.relay.loop_json.side_effect = proxy

        async def status(sid):
            response = await _support.request(self.relay, "GET", f"/app/sessions/{sid}/generation", headers=AUTH)
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        original = sqlite3.connect
        connections, statements = [], []

        def trace(*args, **kwargs):
            conn = original(*args, **kwargs)
            conn.set_trace_callback(statements.append)
            connections.append((args[0], kwargs.get("uri")))
            return conn

        path = Path(self.relay.DB_PATH)
        before = path.read_bytes()
        with patch("sqlite3.connect", side_effect=trace):
            self.assertIsNone((await status("api-a"))["generation"])
        self.assertEqual(path.read_bytes(), before)
        with sqlite3.connect(path) as conn:
            self.assertFalse(conn.execute("SELECT 1 FROM sqlite_schema WHERE name='api_web_generations'").fetchone())
        runtime.store.initialize()
        one = runtime.store.accept_idempotent(sql.input_for(), context_metadata=dict)
        two = runtime.store.accept_idempotent(sql.input_for("request-b", api_session="api-b"), context_metadata=dict)
        with runtime.store.db() as conn:
            conn.execute("UPDATE api_web_generations SET created_at=1")
        before = path.read_bytes()
        with patch("sqlite3.connect", side_effect=trace):
            first = await status("api-a")
            self.assertEqual(first, await status("api-a"))
            self.assertEqual((await status("codex-a"))["provider"], "codex")
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(first["generation"]["status"], "failed")
        self.assertTrue(first["generation"]["terminal"])
        self.assertEqual(first["generation"]["error"], "api_dispatch_not_started")
        self.assertEqual(runtime.store.read("api-a")["status"], "queued")
        self.assertEqual(len(connections), 3)
        self.assertTrue(all(uri and name.endswith("?mode=ro") for name, uri in connections))
        self.assertEqual(statements.count("PRAGMA query_only=ON"), 3)
        self.assertFalse(any(statement.lstrip().upper().startswith(("BEGIN IMMEDIATE", "UPDATE", "INSERT", "CREATE"))
                             for statement in statements))
        codex.status.assert_called_once_with("codex-a")
        runtime._run = AsyncMock()
        await runtime.ingest({"id": one["id"], "session_id": "api-a", "text": one["text"]})
        stopped = await runtime.stop("api-b", f'api-gen-{two["id"]}')
        self.assertEqual(runtime.store.read("api-a")["error"], "api_dispatch_not_started")
        self.assertEqual(stopped["generation"]["error"], "api_dispatch_not_started")
        runtime._run.assert_not_called()


def worker(mode, root):
    def blocked(*args, **kwargs):
        raise AssertionError("unexpected network")

    async def run(relay):
        response = await _support.request(relay, "POST", "/app/send", headers=CANDIDATE, json=sql.BODY)
        assert response.status_code == 200, response.text
        print(json.dumps(response.json()))

    relay = make_relay(root)
    aa.install(relay)
    if mode == "lost":
        async def exit_before_dispatch(*args, **kwargs):
            os._exit(79)
        relay.dispatch_human_message = exit_before_dispatch
    with ExitStack() as stack:
        for name in ("socket.socket.connect", "socket.socket.connect_ex", "socket.getaddrinfo"):
            stack.enter_context(patch(name, new=blocked))
        asyncio.run(run(relay))


if __name__ == "__main__":
    worker(*sys.argv[1:])
