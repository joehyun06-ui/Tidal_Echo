"""Loopback provider tests for completed response identity and atomic process recovery."""

import asyncio
from contextlib import contextmanager, nullcontext, redirect_stderr
from dataclasses import replace
import io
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

from backend import api_mcp_model
from backend.api_provider_capabilities import provider_inference_capability
from backend.api_provider_dispatch_attempts import ProviderAttemptStore
from backend.api_provider_response_evidence import SCHEMA, TABLE
from backend.api_web_generation import ApiWebRuntime
from backend.session_lifecycle_runtime_store_observation import RuntimeStoreReader
from backend.tests import test_api_provider_dispatch_attempt_integration as loopback
from backend.tests import test_api_provider_dispatch_attempts as ab
from backend.tests import test_api_web_generation_admission as aa
from backend.usage_ledger_capture import ApiCollector, RouteProfile

MODULE = "backend.tests.test_api_provider_response_evidence_integration"
CLAIM = {"model": "fixture-reported-model", "id": "generic-response-1"}
ANSWER = "synthetic-response-sentinel"


def chat(**identity):
    return loopback.reply({**identity, "choices": [{"finish_reason": "stop", "message": {"content": ANSWER}}]})


def tool(index, *, responses=False):
    body = json.loads(loopback.tool_call(index, responses=responses).body)
    return loopback.reply({**body, "model": "fixture-reported-model", "id": f"provider-round-{index}"})


def responses_body(**identity):
    return {**identity, "status": "completed", "output": [
        {"type": "message", "content": [{"type": "output_text", "text": ANSWER}]},
    ]}


class ProviderResponseEvidenceIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "relay.db"
        aa.create_db(self.path)
        self.server = loopback.LoopbackProvider()
        self.addCleanup(self.server.close)
        self.loop = loopback.load_loop(self.path, self.server.url)
        self.evidence = ProviderAttemptStore(self.path, identity_key=ab.KEY, response_evidence=True)
        self.enterContext(loopback.only_loopback(self.server.port))

    def runtime(self, *, collector=None, evidence=None):
        runtime = ApiWebRuntime(self.loop, usage_collector=collector, provider_attempts=evidence or self.evidence)
        runtime.start()
        return runtime

    async def run_job(self, runtime, *, mcp=None):
        with patch.object(api_mcp_model, "prepare", return_value=mcp):
            mid = await loopback.submit(runtime)
            if mid in runtime.tasks:
                await asyncio.wait_for(runtime.tasks[mid], 8)
        return (mid, runtime.status(ab.SID, mid)["generation"],
                runtime.provider_attempts.attempts_for(mid), runtime.provider_attempts.response_evidence_for(mid))

    def assert_identity(self, row, status, model=None, response_id=None):
        self.assertEqual((row["evidence_status"], row["reported_model"], row["provider_response_id"]),
                         (status, model, response_id))

    async def test_chat_nonstream_observed_match_mismatch_and_missing_fields(self):
        runtime = self.runtime()
        self.assertIsNone(runtime.usage_collector)
        for identity, status in (
            ({"model": ab.ROUTE["model"], "id": "resp_abc"}, "observed"),
            (CLAIM, "observed"),
            ({"id": "chat-2"}, "partial"),
            ({"model": "returned"}, "partial"),
            ({}, "absent"),
        ):
            with self.subTest(fields=identity):
                response = replace(chat(**identity), headers=(("x-request-id", "header-tracing"),
                                   ("request-id", "generic-tracing"), ("cf-ray", "cdn-tracing")))
                self.server.responses.append(response)
                mid, generation, (attempt,), (row,) = await self.run_job(runtime)
                self.assertEqual((attempt["state"], generation["status"]), ("completed", "completed"))
                self.assertEqual((attempt["requested_model"], generation["model"]), (ab.ROUTE["model"],) * 2)
                self.assertEqual((row["message_id"], row["attempt_index"]), (mid, 1))
                self.assert_identity(row, status, identity.get("model"), identity.get("id"))
                capability = provider_inference_capability(self.server.url, "chat", streaming=False)
                self.assertEqual((capability.idempotency, capability.safe_retry_uncertain), ("unverified", False))
                if identity.get("id") == "resp_abc":
                    reader = RuntimeStoreReader(enabled=True, relay=self.path)
                    self.assertFalse(reader.runtime_consumption_verified)
                    self.assertIsNone(reader.observe_api(ab.SID, mid).target_actually_consumed_packet)
                self.assertNotIn("provider_response_id", generation)
                saved = runtime.store.notification(ab.SID, mid)["message"]
                self.assertNotIn("provider_response_id", saved["meta"])
                self.assertNotIn("reported_model", saved["meta"])
                with runtime.store.db() as conn:
                    original = conn.execute("SELECT meta FROM messages WHERE id=?", (mid,)).fetchone()[0]
                self.assertNotIn("provider_response_id", original)
                self.assertNotIn("reported_model", original)
        self.assertEqual(len(self.server.calls), 5)
        loopback.assert_inference_wire_headers(self, self.server)

    async def test_invalid_identity_and_secret_reflection_do_not_change_success(self):
        append = Mock(return_value=True)
        runtime = self.runtime(collector=self.collector(append))
        private = (ab.ROUTE["key"], f"Bearer {ab.ROUTE['key']}", self.server.url + "/chat/completions")
        for identity in (
            {"model": 7, "id": "id-1"}, {"model": "returned", "id": "with whitespace"},
            {"model": private[0], "id": private[1]}, {"model": private[1], "id": private[2]},
            {"model": private[2], "id": private[0]},
        ):
            captured = io.StringIO()
            self.server.responses.append(chat(**identity))
            with redirect_stderr(captured):
                _, generation, (attempt,), (row,) = await self.run_job(runtime)
            self.assertEqual((attempt["state"], generation["status"]), ("completed", "completed"))
            self.assert_identity(row, "invalid")
            projection = repr((dict(row), append.call_args.args)) + captured.getvalue()
            for value in (*private, "Authorization", ANSWER, "synthetic-prompt-sentinel"):
                self.assertNotIn(value, projection)

    async def test_chat_stream_repeats_conflicts_and_incomplete_attempts(self):
        self.loop.STREAM_OUTPUT = True
        runtime = self.runtime()
        first = {**CLAIM, "choices": [{"delta": {"content": "synthetic "}}]}
        for second, done, truncated, expected in (
            (CLAIM, True, False, "observed"),
            ({**CLAIM, "model": "changed"}, True, False, "conflict"),
            ({**CLAIM, "id": "changed"}, True, False, "conflict"),
            (CLAIM, False, False, None),
            (CLAIM, False, True, None),
        ):
            with self.subTest(second=second, done=done, truncated=truncated):
                events = [first, {**second, "choices": [{"delta": {"content": ANSWER}}]}]
                if done:
                    events.append("[DONE]")
                self.server.responses.append(loopback.sse(*events, truncated=truncated))
                _, generation, (attempt,), rows = await self.run_job(runtime)
                if expected is None:
                    self.assertEqual(attempt["state"], "uncertain")
                    self.assertEqual(rows, ())
                else:
                    self.assertEqual((attempt["state"], generation["status"]), ("completed", "completed"))
                    expected_fields = tuple(CLAIM.values()) if expected == "observed" else (None, None)
                    self.assert_identity(rows[0], expected, *expected_fields)

    async def test_responses_nonstream_completion_qualifies_identity(self):
        self.loop.RESPONSES_API_MODELS = {ab.ROUTE["model"]}
        runtime = self.runtime()
        compatibility = responses_body(**CLAIM)
        del compatibility["status"]
        for payload, expected in (
            (responses_body(**CLAIM), "observed"),
            (responses_body(id=CLAIM["id"]), "partial"),
            (responses_body(id="secret-synthetic"), "invalid"),
            (compatibility, "absent"),
            ({**responses_body(**CLAIM), "status": "incomplete"}, None),
        ):
            self.server.responses.append(loopback.reply(payload))
            _, generation, (attempt,), rows = await self.run_job(runtime)
            if expected is None:
                self.assertEqual(attempt["state"], "uncertain")
                self.assertEqual(rows, ())
            else:
                self.assertEqual(generation["status"], "completed")
                self.assertEqual(len(rows), 1)
                self.assert_identity(rows[0], expected,
                                     CLAIM["model"] if expected == "observed" else None,
                                     CLAIM["id"] if expected in ("observed", "partial") else None)

    async def test_responses_stream_only_uses_nested_response_identity(self):
        self.loop.RESPONSES_API_MODELS = {ab.ROUTE["model"]}
        self.loop.STREAM_OUTPUT = True
        runtime = self.runtime()
        delta = {"type": "response.output_text.delta", "delta": ANSWER, "id": "arbitrary-event-id"}
        for earlier, terminal, expected in (
            (CLAIM, CLAIM, "observed"),
            ({"id": CLAIM["id"]}, {}, "partial"),
            ({"id": "different"}, CLAIM, "conflict"),
            ({}, {"model": f"Bearer {ab.ROUTE['key']}"}, "invalid"),
            (CLAIM, None, None),
        ):
            events = [{"type": "response.created", "response": earlier}, delta]
            if terminal is not None:
                events.append({"type": "response.completed", "response": {"status": "completed", **terminal}})
            self.server.responses.append(loopback.sse(*events))
            _, generation, (attempt,), rows = await self.run_job(runtime)
            if expected is None:
                self.assertEqual(attempt["state"], "uncertain")
                self.assertEqual(rows, ())
            else:
                self.assertEqual(generation["status"], "completed")
                self.assert_identity(rows[0], expected,
                                     CLAIM["model"] if expected == "observed" else None,
                                     CLAIM["id"] if expected in ("observed", "partial") else None)

    async def test_fallback_keeps_companion_only_on_successful_route(self):
        routes = [{**ab.ROUTE, "url": self.server.url, "model": model} for model in ("model-first", "model-second")]
        self.loop.main_chain = lambda: routes
        self.server.responses.extend((loopback.reply({**CLAIM, "error": {"code": "model_not_found"}}, 404),
                                      chat(**CLAIM)))
        _, generation, attempts, (row,) = await self.run_job(self.runtime())
        self.assertEqual(generation["status"], "completed")
        self.assertEqual([(a["state"], a["safe_fallback"]) for a in attempts],
                         [("explicit_failed", 1), ("completed", 0)])
        self.assertEqual(row["attempt_index"], 2)
        self.assert_identity(row, "observed", *CLAIM.values())
        self.assertEqual(len(self.server.calls), 2)

    def mcp_context(self, *, fail=False):
        return SimpleNamespace(
            definitions=lambda: [{"name": "fixture_tool", "description": "offline", "parameters": {"type": "object"}}],
            invoke=AsyncMock(return_value="synthetic-tool-output",
                             side_effect=RuntimeError("synthetic tool fault") if fail else None),
        )

    async def test_mcp_nonstream_one_two_three_and_tool_failure(self):
        runtime = self.runtime()
        for count, responses in ((1, False), (2, False), (3, True)):
            self.loop.RESPONSES_API_MODELS = {ab.ROUTE["model"]} if responses else set()
            self.server.responses.extend(tool(i, responses=responses) for i in range(1, count))
            final = {"model": "fixture-reported-model", "id": f"provider-round-{count}"}
            self.server.responses.append(loopback.reply(responses_body(**final)) if responses else chat(**final))
            mcp = self.mcp_context()
            _, generation, attempts, rows = await self.run_job(runtime, mcp=mcp)
            self.assertEqual(generation["status"], "completed")
            self.assertEqual(mcp.invoke.await_count, count - 1)
            self.assertEqual([a["state"] for a in attempts], ["completed"] * count)
            self.assertEqual([(row["attempt_index"], row["provider_response_id"]) for row in rows],
                             [(i, f"provider-round-{i}") for i in range(1, count + 1)])

        self.loop.RESPONSES_API_MODELS = set()
        for fail_tool in (True, False):
            self.server.responses.append(tool(1))
            if not fail_tool:
                self.server.responses.append(loopback.reply(CLAIM, 500))
            mcp = self.mcp_context(fail=fail_tool)
            _, generation, attempts, (row,) = await self.run_job(runtime, mcp=mcp)
            mcp.invoke.assert_awaited_once()
            self.assertTrue(generation["upstream_result_unknown"])
            self.assertEqual([a["state"] for a in attempts], ["completed"] if fail_tool else ["completed", "uncertain"])
            self.assertEqual((row["attempt_index"], row["provider_response_id"]), (1, "provider-round-1"))
        self.assertEqual(len(self.server.calls), 9)
        loopback.assert_inference_wire_headers(self, self.server)

    async def test_mcp_streaming_both_protocols(self):
        self.loop.STREAM_OUTPUT = True
        runtime = self.runtime()
        for responses in (False, True):
            self.loop.RESPONSES_API_MODELS = {ab.ROUTE["model"]} if responses else set()
            if responses:
                wire = loopback.sse({"type": "response.created", "response": CLAIM},
                                    {"type": "response.completed", "response": responses_body(**CLAIM)})
            else:
                wire = loopback.sse({**CLAIM, "choices": [{"delta": {"content": ANSWER}, "finish_reason": "stop"}]},
                                    "[DONE]")
            self.server.responses.append(wire)
            _, generation, (attempt,), (row,) = await self.run_job(runtime, mcp=self.mcp_context())
            self.assertEqual((attempt["surface"], generation["status"]), ("mcp", "completed"))
            self.assert_identity(row, "observed", *CLAIM.values())
        self.assertEqual(len(self.server.calls), 2)
        loopback.assert_inference_wire_headers(self, self.server)

    def collector(self, append):
        return ApiCollector(SimpleNamespace(append=append), [
            RouteProfile(self.server.url, ab.ROUTE["model"], "chat", "fixture-provider",
                         "openai_chat", "fixture-revision"),
        ], fingerprint_key=ab.KEY)

    async def test_ledger_append_failure_does_not_affect_commit(self):
        append = Mock(side_effect=OSError("synthetic ledger fault"))
        runtime = self.runtime(collector=self.collector(append))
        self.server.responses.append(chat(**CLAIM))
        _, generation, (attempt,), (row,) = await self.run_job(runtime)
        self.assertEqual((generation["status"], attempt["state"]), ("completed", "completed"))
        self.assert_identity(row, "observed", *CLAIM.values())
        append.assert_called_once()
        self.assertEqual(runtime.usage_collector.dropped, 1)

    async def test_companion_write_failures_leave_response_received_and_no_retry(self):
        for fault in ("insert", "tampered"):
            with self.subTest(fault=fault):
                append = Mock(return_value=True)
                runtime = self.runtime(collector=self.collector(append))
                self.server.responses.append(chat(**CLAIM))
                count = len(self.server.calls)
                original = self.evidence._connection

                @contextmanager
                def deny_insert(**kwargs):
                    with original(**kwargs) as conn:
                        conn.set_authorizer(lambda action, table, *_: sqlite3.SQLITE_DENY
                                            if action == sqlite3.SQLITE_INSERT and table == TABLE
                                            else sqlite3.SQLITE_OK)
                        yield conn

                if fault == "tampered":
                    with runtime.store.db() as conn:
                        conn.execute(f"DROP TABLE {TABLE}")
                        conn.execute(f"CREATE TABLE {TABLE} (message_id INTEGER PRIMARY KEY)")
                fault_scope = patch.object(self.evidence, "_connection", new=deny_insert) if fault == "insert" else nullcontext()
                with fault_scope:
                    with patch.object(api_mcp_model, "prepare", return_value=None):
                        mid = await loopback.submit(runtime)
                        if mid in runtime.tasks:
                            await asyncio.wait_for(runtime.tasks[mid], 8)
                status = runtime.status(ab.SID, mid)["generation"]
                self.assertEqual((status["status"], status["upstream_result_unknown"]), ("failed", True))
                self.assertEqual(self.evidence.attempts_for(mid)[0]["state"], "response_received")
                self.assertEqual(len(self.server.calls), count + 1)
                append.assert_called_once()
                self.assertEqual(append.call_args.args[0]["model"], CLAIM["model"])
                with runtime.store.db() as conn:
                    self.assertEqual(conn.execute(f"SELECT count(*) FROM {TABLE}").fetchone()[0], 0)
                    if fault == "tampered":
                        conn.execute(f"DROP TABLE {TABLE}")
                        conn.execute(SCHEMA)
                self.runtime()
                self.assertEqual(self.evidence.attempts_for(mid)[0]["state"], "uncertain")
                self.assertEqual(self.evidence.response_evidence_for(mid), ())
                self.assertEqual(len(self.server.calls), count + 1)

    async def test_subprocess_before_and_after_atomic_completion(self):
        for cut in ("before", "after"):
            with self.subTest(cut=cut):
                path = self.path.with_name(cut + ".db")
                aa.create_db(path)
                self.server.responses.append(chat(**CLAIM))
                count = len(self.server.calls)
                result = await self.child(cut, path)
                self.assertEqual(result.returncode, 80, result.stderr + result.stdout)
                self.assertEqual(len(self.server.calls), count + 1)
                evidence = ProviderAttemptStore(path, identity_key=ab.KEY, response_evidence=True)
                rows = evidence.response_evidence_for(1)
                if cut == "after":
                    self.assertEqual(evidence.attempts_for(1)[0]["state"], "completed")
                    self.assert_identity(rows[0], "observed", *CLAIM.values())
                else:
                    self.assertEqual(evidence.attempts_for(1)[0]["state"], "response_received")
                    self.assertEqual(rows, ())
                reopened = await self.child("reopen", path)
                self.assertEqual(reopened.returncode, 0, reopened.stderr + reopened.stdout)
                state = json.loads(reopened.stdout.splitlines()[-1])
                self.assertEqual((state["status"], state["upstream_result_unknown"]), ("failed", True))
                self.assertIsNone(state["assistant_message_id"])
                self.assertEqual(evidence.attempts_for(1)[0]["state"], "completed" if cut == "after" else "uncertain")
                self.assertEqual(evidence.response_evidence_for(1), rows)
                self.assertEqual(len(self.server.calls), count + 1)

    async def child(self, cut, path):
        return await asyncio.to_thread(subprocess.run, [
            sys.executable, "-m", MODULE, cut, str(path), self.server.url, str(self.server.port),
        ], capture_output=True, text=True, timeout=15)


def worker(cut, path, url, port):
    loop = loopback.load_loop(Path(path), url)
    evidence = ProviderAttemptStore(path, identity_key=ab.KEY, response_evidence=True)
    runtime = ApiWebRuntime(loop, provider_attempts=evidence)
    runtime.start()
    if cut == "reopen":
        assert runtime.tasks == {}
        print(json.dumps(runtime.status(ab.SID, 1)["generation"]))
        return

    original = evidence._transition

    def exit_at_completion(attempt, state, **kwargs):
        if state == "completed":
            assert attempt.response_identity.result() == ("observed", *CLAIM.values())
            if cut == "before":
                os._exit(80)
        original(attempt, state, **kwargs)
        if state == "completed" and cut == "after":
            os._exit(80)

    evidence._transition = exit_at_completion

    async def run():
        mid = await loopback.submit(runtime)
        await runtime.tasks[mid]

    with loopback.only_loopback(int(port)), patch.object(api_mcp_model, "prepare", return_value=None):
        asyncio.run(run())
    raise AssertionError("completion fault point not reached")


if __name__ == "__main__":
    worker(*sys.argv[1:])
