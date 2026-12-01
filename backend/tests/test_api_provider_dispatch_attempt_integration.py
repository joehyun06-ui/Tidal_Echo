"""Real loopback HTTP and process faults through the five provider POST helpers."""

import asyncio
from collections import deque
from contextlib import contextmanager, redirect_stderr
from dataclasses import dataclass, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from backend import api_mcp_model
from backend.api_provider_capabilities import provider_inference_capability
from backend.api_provider_dispatch_attempts import ProviderAttemptStore, TABLE
from backend.api_web_generation import ApiWebRuntime
from backend.tests import test_api_provider_dispatch_attempts as fixture
from backend.tests import test_api_web_generation_admission as aa
from backend.usage_ledger_capture import ApiCollector, RouteProfile

MODULE = "backend.tests.test_api_provider_dispatch_attempt_integration"


@dataclass(frozen=True)
class Response:
    status: int
    body: bytes
    content_type: str = "application/json"
    hold: bool = False
    truncated: bool = False
    headers: tuple[tuple[str, str], ...] = ()


def reply(value, status=200):
    return Response(status, json.dumps(value).encode())


def chat(text="synthetic-response-sentinel"):
    return reply({"model": "fixture-reported-model", "choices": [{"finish_reason": "stop", "message": {"content": text}}]})


def sse(*events, truncated=False):
    wire = "".join("data: " + (item if isinstance(item, str) else json.dumps(item)) + "\n\n" for item in events)
    return Response(200, wire.encode(), "text/event-stream", truncated=truncated)


def tool_call(index, *, responses=False):
    if responses:
        return reply({"status": "completed", "output": [{
            "type": "function_call", "call_id": f"call-{index}",
            "name": "fixture_tool", "arguments": '{"kind":"synthetic-tool-argument"}',
        }]})
    return reply({"choices": [{"finish_reason": "tool_calls", "message": {"content": "", "tool_calls": [{
        "id": f"call-{index}", "type": "function",
        "function": {"name": "fixture_tool", "arguments": '{"kind":"synthetic-tool-argument"}'},
    }]}}]})


class LoopbackProvider:
    def __init__(self):
        self.responses = deque()
        self.calls = []
        self.request_header_names = []
        self.seen = threading.Event()
        self.release = threading.Event()
        fixture_server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                fixture_server.request_header_names.append(frozenset(name.lower() for name in self.headers))
                fixture_server.calls.append((self.path, json.loads(body), self.headers.get("Idempotency-Key")))
                response = fixture_server.responses.popleft() if fixture_server.responses else reply({}, 500)
                self.send_response(response.status)
                self.send_header("Content-Type", response.content_type)
                self.send_header("Content-Length", str(len(response.body) + (50 if response.truncated else 0)))
                for name, value in response.headers:
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.flush()
                fixture_server.seen.set()
                if response.hold:
                    fixture_server.release.wait(timeout=12)
                try:
                    self.wfile.write(response.body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/v1"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)


def assert_inference_wire_headers(test, server):
    library_headers = {"host", "accept", "accept-encoding", "connection", "user-agent", "content-length"}
    test.assertEqual(len(server.request_header_names), len(server.calls))
    test.assertTrue(server.request_header_names)
    for names in server.request_header_names:
        test.assertEqual(names - library_headers, {"authorization", "content-type"})


@contextmanager
def only_loopback(port):
    original = socket.socket.connect
    lookup = socket.getaddrinfo

    def connect(sock, address):
        if not isinstance(address, tuple) or address[:2] != ("127.0.0.1", port):
            raise AssertionError("provider fixture requires its loopback endpoint")
        return original(sock, address)

    def address_info(host, service, *args, **kwargs):
        if host not in ("127.0.0.1", b"127.0.0.1") or int(service) != port:
            raise AssertionError("provider fixture requires its loopback endpoint")
        return lookup(host, service, *args, **kwargs)

    with (patch("socket.socket.connect", new=connect),
          patch("socket.socket.connect_ex", side_effect=AssertionError("unexpected connection path")),
          patch("socket.getaddrinfo", new=address_info)):
        yield


def load_loop(path, url):
    env = {"LOOP_CONFIG": str(path.with_name("loop.json")), "RELAY_DB": str(path),
           "RELAY_SECRET": "synthetic-relay-secret", "RELAY_URL": "http://relay.invalid",
           "LLM_API_BASE": url, "LLM_API_KEY": fixture.ROUTE["key"], "LLM_MODEL": fixture.ROUTE["model"],
           "LOOP_STREAM": "0", "RENDER_TELEGRAM_MVP": "false",
           "API_LOOP_INTERNAL_TOKEN": "synthetic-loop-token-fixture-1234567890", "CODEX_CONTROL_ENABLED": "false"}
    package = importlib.import_module("examples")
    previous_attr = getattr(package, "api_loop", None)
    previous = sys.modules.pop("examples.api_loop", None)
    try:
        with patch.dict(os.environ, env, clear=True):
            loop = importlib.import_module("examples.api_loop")
    finally:
        sys.modules.pop("examples.api_loop", None)
        if previous is not None:
            sys.modules["examples.api_loop"] = previous
        if previous_attr is not None:
            package.api_loop = previous_attr
        elif hasattr(package, "api_loop"):
            del package.api_loop
    loop.relay_out = AsyncMock(return_value=(True, {}, False))
    loop.build_ingest_messages = lambda text, **_: [{"role": "user", "content": text}]
    loop.LOOP_MODEL_TOTAL_TIMEOUT_SECONDS = 4
    loop.main_chain = lambda: [{**fixture.ROUTE, "url": url}]
    return loop


async def submit(runtime):
    row = fixture.accept(runtime.store)
    await runtime.ingest({"id": row["id"], "session_id": fixture.SID, "text": row["text"]})
    return row["id"]


class ProviderAttemptIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "relay.db"
        aa.create_db(self.path)
        self.server = LoopbackProvider()
        self.addCleanup(self.server.close)
        self.loop = load_loop(self.path, self.server.url)
        self.evidence = ProviderAttemptStore(self.path, identity_key=fixture.KEY)
        self.enterContext(only_loopback(self.server.port))

    def runtime(self, *, enabled=True, collector=None):
        runtime = ApiWebRuntime(self.loop, usage_collector=collector,
                                provider_attempts=self.evidence if enabled else None)
        runtime.start()
        return runtime

    async def run_job(self, runtime, *, mcp=None):
        with patch.object(api_mcp_model, "prepare", return_value=mcp):
            mid = await submit(runtime)
            if mid in runtime.tasks:
                await asyncio.wait_for(runtime.tasks[mid], 8)
        return mid, runtime.status(fixture.SID, mid)["generation"], self.evidence.attempts_for(mid)

    async def test_default_off_runs_real_provider_without_creating_attempt_schema(self):
        self.server.responses.append(chat())
        mid, status, rows = await self.run_job(self.runtime(enabled=False))
        self.assertEqual((status["status"], rows), ("completed", ()))
        self.assertEqual(len(self.server.calls), 1)
        with self.runtime(enabled=False).store.db() as conn:
            self.assertFalse(conn.execute("SELECT 1 FROM sqlite_schema WHERE name=?", (TABLE,)).fetchone())
        self.assertEqual(status["canonical_message_id"], mid)

    async def test_four_ordinary_helper_seams_and_public_status_projection(self):
        runtime = self.runtime()
        cases = [
            ("chat", False, chat()),
            ("responses", False, reply({"status": "completed", "output_text": "synthetic reply"})),
            ("chat", True, sse({"choices": [{"delta": {"content": "synthetic stream"}}]}, "[DONE]")),
            ("responses", True, sse({"type": "response.output_text.delta", "delta": "synthetic stream"},
                                    {"type": "response.completed", "response": {"status": "completed"}})),
        ]
        for protocol, stream, response in cases:
            with self.subTest(protocol=protocol, stream=stream):
                self.loop.STREAM_OUTPUT = stream
                self.loop.RESPONSES_API_MODELS = {fixture.ROUTE["model"]} if protocol == "responses" else set()
                self.server.responses.append(response)
                mid, status, (row,) = await self.run_job(runtime)
                self.assertEqual(status["status"], "completed")
                self.assertEqual(status["model"], fixture.ROUTE["model"])
                self.assertEqual((row["state"], row["protocol"], row["surface"]), ("completed", protocol, "ordinary"))
                self.assertEqual(row["http_status"], 200)
                self.assertLessEqual(row["prepared_at"], row["dispatching_at"])
                self.assertLessEqual(row["dispatching_at"], row["response_at"])
                self.assertLessEqual(row["response_at"], row["ended_at"])
                self.assertNotIn("route_digest", status)
                self.assertNotIn("http_status", status)
                self.assertEqual(row["generation_id"], f"api-gen-{mid}")
                path, payload, idempotency = self.server.calls[-1]
                self.assertTrue(path.endswith("/responses" if protocol == "responses" else "/chat/completions"))
                self.assertEqual(payload["stream"], stream)
                self.assertIsNone(idempotency)
        assert_inference_wire_headers(self, self.server)

    async def test_only_existing_unsupported_route_fallback_creates_second_attempt(self):
        routes = [{**fixture.ROUTE, "url": self.server.url, "model": model} for model in ("model-first", "model-second")]
        self.loop.main_chain = lambda: routes
        self.server.responses.extend([reply({"error": {"code": "model_not_found"}}, 404), chat()])
        runtime = self.runtime()
        mid, status, rows = await self.run_job(runtime)
        self.assertEqual(status["status"], "completed")
        self.assertEqual(status["model"], "model-second")
        self.assertEqual([r["attempt_index"] for r in rows], [1, 2])
        self.assertEqual([r["requested_model"] for r in rows], ["model-first", "model-second"])
        self.assertEqual([r["state"] for r in rows], ["explicit_failed", "completed"])
        self.assertEqual((rows[0]["http_status"], rows[0]["error_category"], rows[0]["safe_fallback"]),
                         (404, "model_unsupported", 1))
        self.assertIsNotNone(rows[0]["response_at"])
        saved = runtime.store.notification(fixture.SID, mid)["message"]
        self.assertEqual(saved["meta"]["api"]["fallback_from"], ["model-first"])
        self.assertEqual(len(self.server.calls), 2)
        assert_inference_wire_headers(self, self.server)

    async def test_explicit_errors_and_ambiguous_statuses_keep_existing_policy(self):
        runtime = self.runtime()
        routes = [{**fixture.ROUTE, "url": self.server.url, "model": name} for name in ("first", "unused")]
        self.loop.main_chain = lambda: routes
        for code, expected in ((400, "explicit_failed"), (408, "uncertain"), (429, "uncertain"), (500, "uncertain")):
            with self.subTest(code=code):
                response = reply({"error": {"message": "synthetic-provider-body"}}, code)
                self.server.responses.append(replace(response, headers=(
                    ("x-request-id", "synthetic-trace"), ("request-id", "synthetic-request"),
                )))
                _, status, rows = await self.run_job(runtime)
                self.assertEqual(len(rows), 1)
                row, = rows
                self.assertEqual((row["http_status"], row["state"], row["safe_fallback"]), (code, expected, 0))
                self.assertEqual(status["status"], "failed")
                self.assertEqual(status["upstream_result_unknown"], expected == "uncertain")
        self.assertEqual(len(self.server.calls), 4)
        capability = provider_inference_capability(self.server.url, "chat", streaming=False)
        self.assertEqual((capability.idempotency, capability.safe_retry_uncertain), ("unverified", False))
        assert_inference_wire_headers(self, self.server)

    async def test_provider_echoed_identifiers_stay_out_of_ab_logs(self):
        self.server.responses.append(reply({"error": {"code": fixture.ROUTE["key"], "type": self.server.url}}, 400))
        runtime = self.runtime()
        captured = io.StringIO()
        with redirect_stderr(captured):
            _, status, (row,) = await self.run_job(runtime)
        self.assertEqual((status["status"], row["state"]), ("failed", "explicit_failed"))
        log = captured.getvalue()
        self.assertIn("provider_explicit_rejection provider_http_status=400", log)
        for secret in (fixture.ROUTE["key"], self.server.url, "synthetic-prompt-sentinel", "Authorization"):
            self.assertNotIn(secret, log + repr(row))

    async def test_incomplete_malformed_empty_and_oversized_responses_are_uncertain(self):
        runtime = self.runtime()
        cases = [(False, Response(200, b"{"), False),
                 (False, reply({"choices": []}), False),
                 (False, Response(200, b"x" * 160), True),
                 (True, sse("{"), False),
                 (True, sse({"choices": [{"delta": {"content": "partial"}}]}, truncated=True), False),
                 (True, sse({"choices": [{"delta": {"content": "   "}}]}, "[DONE]"), False)]
        for stream, response, small_limit in cases:
            with self.subTest(stream=stream, response=response):
                self.loop.STREAM_OUTPUT = stream
                self.loop.LOOP_PROVIDER_RESPONSE_MAX_BYTES = 120 if small_limit else 10000
                self.server.responses.append(response)
                _, status, (row,) = await self.run_job(runtime)
                self.assertEqual((row["http_status"], row["state"]), (200, "uncertain"))
                self.assertEqual((status["status"], status["upstream_result_unknown"]), ("failed", True))
        self.assertEqual(len(self.server.calls), len(cases))

    async def test_stop_cancels_locally_after_headers_without_upstream_claim(self):
        self.server.responses.append(Response(200, chat().body, hold=True))
        runtime = self.runtime()
        with patch.object(api_mcp_model, "prepare", return_value=None):
            mid = await submit(runtime)
            self.assertTrue(await asyncio.to_thread(self.server.seen.wait, 4))
            async with asyncio.timeout(4):
                while self.evidence.attempts_for(mid)[0]["state"] != "response_received":
                    await asyncio.sleep(.01)
            task = runtime.tasks[mid]
            await runtime.stop(fixture.SID, f"api-gen-{mid}")
            await task
        row, = self.evidence.attempts_for(mid)
        self.assertEqual((row["state"], row["http_status"]), ("uncertain", 200))
        status = runtime.status(fixture.SID, mid)["generation"]
        self.assertEqual((status["status"], status["upstream_result_unknown"]), ("interrupted", True))
        self.assertEqual(len(self.server.calls), 1)

    async def test_deadline_after_response_headers_is_uncertain_without_fallback(self):
        self.server.responses.append(Response(200, chat().body, hold=True))
        self.loop.LOOP_MODEL_TOTAL_TIMEOUT_SECONDS = .75
        _, status, (row,) = await self.run_job(self.runtime())
        self.assertEqual((row["state"], row["http_status"]), ("uncertain", 200))
        self.assertEqual((status["status"], status["upstream_result_unknown"]), ("failed", True))
        self.assertEqual(len(self.server.calls), 1)

    def context(self, *, fail=False):
        return SimpleNamespace(
            definitions=lambda: [{"name": "fixture_tool", "description": "synthetic", "parameters": {"type": "object"}}],
            invoke=AsyncMock(side_effect=RuntimeError("synthetic tool result") if fail else None,
                             return_value="synthetic-tool-result"),
        )

    async def test_two_and_three_mcp_posts_with_opaque_tool_and_prompt_data(self):
        runtime = self.runtime()
        for count in (2, 3):
            responses = count == 3
            self.loop.RESPONSES_API_MODELS = {fixture.ROUTE["model"]} if responses else set()
            self.server.responses.extend(tool_call(i, responses=responses) for i in range(1, count))
            self.server.responses.append(reply({"status": "completed", "output": [
                {"type": "message", "content": [{"type": "output_text", "text": "synthetic-response-sentinel"}]},
            ]}) if responses else chat())
            mcp = self.context()
            captured = io.StringIO()
            with redirect_stderr(captured):
                _, status, rows = await self.run_job(runtime, mcp=mcp)
            self.assertEqual(status["status"], "completed")
            self.assertEqual([r["attempt_index"] for r in rows], list(range(1, count + 1)))
            self.assertTrue(all(r["surface"] == "mcp" and r["state"] == "completed" for r in rows))
            self.assertEqual(mcp.invoke.await_count, count - 1)
            with runtime.store.db() as conn:
                ddl = conn.execute("SELECT sql FROM sqlite_schema WHERE name=?", (TABLE,)).fetchone()[0]
            evidence = repr((rows, ddl)) + captured.getvalue()
            for secret in (fixture.ROUTE["key"], self.server.url, "Authorization", "synthetic-prompt-sentinel",
                           "synthetic-tool-result", "synthetic-tool-argument", "synthetic-response-sentinel"):
                self.assertNotIn(secret, evidence)
        self.assertEqual(len(self.server.calls), 5)

    async def test_tool_failure_preserves_completed_provider_attempt(self):
        self.server.responses.append(tool_call(1))
        _, status, (row,) = await self.run_job(self.runtime(), mcp=self.context(fail=True))
        self.assertEqual(row["state"], "completed")
        self.assertEqual(status["error"], "api_mcp_incomplete")
        self.assertTrue(status["upstream_result_unknown"])
        self.assertEqual(len(self.server.calls), 1)

    async def test_mcp_rejection_is_recorded_even_when_generation_is_uncertain(self):
        self.server.responses.extend([tool_call(1), reply({"error": {"code": "invalid_request"}}, 400)])
        _, status, rows = await self.run_job(self.runtime(), mcp=self.context())
        self.assertEqual([r["state"] for r in rows], ["completed", "explicit_failed"])
        self.assertEqual(rows[1]["http_status"], 400)
        self.assertTrue(status["upstream_result_unknown"])
        self.assertEqual(len(self.server.calls), 2)

    def collector(self, ledger):
        return ApiCollector(ledger, [RouteProfile(self.server.url, fixture.ROUTE["model"], "chat",
                                                  "fixture-provider", "openai_chat", "fixture-revision")],
                            fingerprint_key=fixture.KEY)

    async def test_ledger_append_failure_does_not_drop_attempt_evidence(self):
        append = Mock(side_effect=OSError("synthetic-ledger-private-path"))
        runtime = self.runtime(collector=self.collector(SimpleNamespace(append=append)))
        self.server.responses.append(chat())
        _, status, (row,) = await self.run_job(runtime)
        self.assertEqual((status["status"], row["state"]), ("completed", "completed"))
        append.assert_called_once()
        self.assertEqual(runtime.usage_collector.dropped, 1)

    async def test_sql_evidence_write_failures_stop_send_or_fail_uncertain_without_retry(self):
        for cut, statement, expected, posts in (
            ("prepared", "BEFORE INSERT", (), 0),
            ("dispatching", "BEFORE UPDATE", ("prepared",), 0),
            ("response_received", "BEFORE UPDATE", ("dispatching",), 1),
            ("completed", "BEFORE UPDATE", ("response_received",), 1),
            ("explicit_failed", "BEFORE UPDATE", ("response_received",), 1),
        ):
            with self.subTest(cut=cut):
                self.server.calls.clear()
                self.server.responses.clear()
                self.server.responses.append(reply({"error": {"code": "model_not_found"}}, 404)
                                             if cut == "explicit_failed" else chat())
                append = Mock(return_value=True)
                runtime = self.runtime(collector=self.collector(SimpleNamespace(append=append)))
                condition = "" if cut == "prepared" else f" WHEN NEW.state='{cut}'"
                with runtime.store.db() as conn:
                    conn.execute(f"""CREATE TRIGGER fail_attempt {statement} ON {TABLE}{condition}
                        BEGIN SELECT RAISE(ABORT, 'synthetic SQL private details'); END""")
                try:
                    _, status, rows = await self.run_job(runtime)
                finally:
                    with runtime.store.db() as conn:
                        conn.execute("DROP TRIGGER fail_attempt")
                self.assertEqual(tuple(row["state"] for row in rows), expected)
                self.assertEqual((status["status"], status["upstream_result_unknown"]), ("failed", bool(posts)))
                self.assertEqual(status["error"], "api_generation_unavailable")
                self.assertEqual(len(self.server.calls), posts)
                append.assert_called_once()
                self.assertEqual(runtime.usage_collector.captured, 1)

    async def test_transport_errors_after_dispatch_barrier_are_always_uncertain(self):
        import httpx
        from contextlib import asynccontextmanager

        runtime = self.runtime()
        for cls in (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.WriteError,
                    httpx.WriteTimeout, httpx.ReadError, httpx.ReadTimeout, httpx.TransportError):
            @asynccontextmanager
            async def broken_post(*args, **kwargs):
                raise cls("synthetic transport detail")
                yield

            fake_client = SimpleNamespace(stream=broken_post)

            @asynccontextmanager
            async def client(**kwargs):
                yield fake_client

            with self.subTest(error=cls.__name__), patch.object(self.loop, "_provider_client", new=client):
                _, status, (row,) = await self.run_job(runtime)
                self.assertEqual((row["state"], row["http_status"]), ("uncertain", None))
                self.assertTrue(status["upstream_result_unknown"])
                self.assertNotIn("synthetic transport detail", repr(row))
        self.assertEqual(self.server.calls, [])

    async def test_process_deaths_at_each_durable_send_boundary(self):
        for cut, prior, terminal, posts in (
            ("prepared", "prepared", "not_sent", 0),
            ("dispatching", "dispatching", "uncertain", 0),
            ("response_received", "response_received", "uncertain", 1),
            ("completed", "completed", "completed", 1),
        ):
            with self.subTest(cut=cut):
                self.server.release.clear()
                self.server.seen.clear()
                self.server.calls.clear()
                self.server.responses.clear()
                self.server.responses.append(Response(200, chat().body, hold=cut == "response_received"))
                path = self.path.with_name(cut + ".db")
                aa.create_db(path)
                dead = await self.child(cut, path)
                self.assertEqual(dead.returncode, 79, dead.stderr + dead.stdout)
                attempts = ProviderAttemptStore(path, identity_key=fixture.KEY)
                before, = attempts.attempts_for(1)
                self.assertEqual(before["state"], prior)
                self.assertEqual(len(self.server.calls), posts)
                reopened = await self.child("reopen", path)
                self.server.release.set()
                self.assertEqual(reopened.returncode, 0, reopened.stderr + reopened.stdout)
                generation = json.loads(reopened.stdout.splitlines()[-1])
                self.assertEqual((generation["status"], generation["upstream_result_unknown"]), ("failed", True))
                self.assertIsNone(generation["assistant_message_id"])
                after, = attempts.attempts_for(1)
                self.assertEqual(after["state"], terminal)
                if cut == "completed":
                    self.assertEqual(after, before)
                else:
                    self.assertEqual(after["error_category"], "api_dispatch_not_started" if posts == 0 and cut == "prepared"
                                     else "api_process_restarted")
                self.assertEqual(len(self.server.calls), posts)
                reopened_again = await self.child("reopen", path)
                self.assertEqual(reopened_again.returncode, 0, reopened_again.stderr)
                self.assertEqual(attempts.attempts_for(1), (after,))

    async def child(self, cut, path):
        return await asyncio.to_thread(
            subprocess.run, [sys.executable, "-m", MODULE, cut, str(path), self.server.url, str(self.server.port)],
            capture_output=True, text=True, timeout=15,
        )


def worker(cut, path, url, port):
    loop = load_loop(Path(path), url)
    evidence = ProviderAttemptStore(path, identity_key=fixture.KEY)
    runtime = ApiWebRuntime(loop, provider_attempts=evidence)
    start_job_sweep = runtime.store.recover

    def verify_startup_order():
        if cut == "reopen":
            assert evidence.attempts_for(1)[0]["state"] in {"not_sent", "uncertain", "completed"}
        start_job_sweep()

    runtime.store.recover = verify_startup_order
    if cut == "prepared":
        prepare = evidence.prepare

        def exit_after_prepare(*args, **kwargs):
            prepare(*args, **kwargs)
            os._exit(79)

        evidence.prepare = exit_after_prepare
    else:
        transition = evidence._transition

        def exit_after_transition(attempt, state, **kwargs):
            transition(attempt, state, **kwargs)
            if state == cut:
                os._exit(79)

        evidence._transition = exit_after_transition
    runtime.start()
    if cut == "reopen":
        assert runtime.tasks == {}
        print(json.dumps(runtime.status(fixture.SID, 1)["generation"]))
        return

    async def run():
        mid = await submit(runtime)
        await runtime.tasks[mid]

    with only_loopback(int(port)), patch.object(api_mcp_model, "prepare", return_value=None):
        asyncio.run(run())
    raise AssertionError("process fault point not reached")


if __name__ == "__main__":
    worker(*sys.argv[1:])
