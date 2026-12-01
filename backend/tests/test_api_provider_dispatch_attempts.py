"""SQL and scope checks for the GM-02AB evidence store."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import hmac
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from backend.api_provider_dispatch_attempts import (
    AttemptEvidenceError, ProviderAttemptStore, SCHEMA, TABLE, provider_attempt, provider_attempt_scope,
)
from backend.api_web_generation import ApiWebRuntime, Store
from backend.tests import test_api_web_generation_admission as aa


KEY = b"synthetic-fixture-identity-bytes-for-ab-123"
ROUTE = {"url": "https://synthetic.invalid/fixture", "key": "synthetic-credential-sentinel", "model": "fixture-model"}
SID = "api-fixture"
EPOCH = "epoch-fixture"


def accept(store):
    return store.accept(SID, "synthetic-prompt-sentinel", {"user": "human", "api_session": SID, "attachments": [],
                                                           "channel": "web", "source": "relay"})


class ProviderAttemptStoreTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "relay.db"
        aa.create_db(self.path)
        self.jobs = Store(self.path)
        self.jobs.initialize()
        self.evidence = ProviderAttemptStore(self.path, identity_key=KEY)

    def running(self):
        row = accept(self.jobs)
        self.assertTrue(self.jobs.claim(SID, row["id"], row["text"]))
        return row["id"]

    def prepare(self, mid, *, route=ROUTE, surface="ordinary", protocol="chat", epoch=EPOCH):
        return self.evidence.prepare(SID, mid, epoch, surface=surface, protocol=protocol, route=route)

    def test_read_only_absence_and_immutable_ordered_rows(self):
        mid = self.running()
        initial = self.path.read_bytes()
        statements = []
        actual_connect = sqlite3.connect

        def trace(database, **kwargs):
            self.assertTrue(database.endswith("?mode=ro"))
            self.assertTrue(kwargs["uri"])
            conn = actual_connect(database, **kwargs)
            conn.set_trace_callback(statements.append)
            return conn

        with patch("sqlite3.connect", side_effect=trace):
            self.assertEqual(self.evidence.attempts_for(mid), ())
        self.assertEqual(self.path.read_bytes(), initial)
        self.assertIn("PRAGMA query_only=ON", statements)
        self.assertNotIn("BEGIN IMMEDIATE", statements)
        self.assertFalse(any(s.upper().startswith(("CREATE", "UPDATE", "INSERT")) for s in statements))
        self.evidence.initialize()
        self.prepare(mid)
        before = self.path.read_bytes()
        with patch("sqlite3.connect", side_effect=trace):
            row, = self.evidence.attempts_for(mid)
        self.assertEqual(row["state"], "prepared")
        with self.assertRaises(TypeError):
            row["state"] = "completed"
        self.assertEqual(self.path.read_bytes(), before)

    def test_hmac_binds_route_and_protocol_without_secret_fields(self):
        self.evidence.initialize()
        mid = self.running()
        first = self.prepare(mid, surface="mcp")
        first.move("dispatching")
        first.move("response_received", status=200)
        first.move("completed")
        self.prepare(mid, protocol="responses", surface="mcp")
        a, b = self.evidence.attempts_for(mid)
        self.assertEqual([a["attempt_index"], b["attempt_index"]], [1, 2])
        for row, protocol in ((a, "chat"), (b, "responses")):
            payload = json.dumps(["gm02ab-provider-route-v1", ROUTE["url"], ROUTE["key"], ROUTE["model"], protocol],
                                 separators=(",", ":")).encode()
            self.assertEqual(row["route_digest"], hmac.digest(KEY, payload, sha256).hex())
            self.assertEqual(row["generation_id"], f"api-gen-{mid}")
            self.assertEqual(row["runtime_epoch"], EPOCH)
        self.assertNotEqual(a["route_digest"], b["route_digest"])
        for private in (ROUTE["key"], ROUTE["url"], "Authorization", "synthetic-prompt-sentinel"):
            self.assertNotIn(private, repr((SCHEMA, a, b)))

    def test_model_alias_supported_and_credential_name_refused(self):
        self.evidence.initialize()
        mid = self.running()
        for candidate in (ROUTE["key"], ROUTE["url"], "bad\nmodel"):
            with self.assertRaises(AttemptEvidenceError):
                self.prepare(mid, route={**ROUTE, "model": candidate})
        self.assertEqual(self.evidence.attempts_for(mid), ())
        self.prepare(mid, route={**ROUTE, "model": "[Pro按量]fixture"})
        row, = self.evidence.attempts_for(mid)
        self.assertEqual(row["requested_model"], "[Pro按量]fixture")

    def test_real_canonical_binding_and_exact_schema(self):
        redirected = self.path.with_name("other.db")
        aa.create_db(redirected)
        with self.assertRaisesRegex(ValueError, "canonical relay database"):
            ApiWebRuntime(Mock(RELAY_DB=redirected), provider_attempts=self.evidence)
        original = sqlite3.connect
        with patch("sqlite3.connect", side_effect=lambda *_, **kwargs: original(redirected, **kwargs)):
            with self.assertRaises(AttemptEvidenceError):
                self.evidence.initialize()
        with self.jobs.db() as conn:
            conn.execute(f"CREATE TABLE {TABLE} (id TEXT)")
        with self.assertRaises(AttemptEvidenceError):
            self.evidence.initialize()
        with self.assertRaises(AttemptEvidenceError):
            self.evidence.attempts_for(1)

    def test_known_running_job_required_and_cancel_before_barrier(self):
        self.evidence.initialize()
        row = accept(self.jobs)
        mid = row["id"]
        with self.assertRaises(AttemptEvidenceError):
            self.prepare(mid)
        self.assertTrue(self.jobs.claim(SID, mid, row["text"]))

        async def cancel():
            prepared = asyncio.Event()

            async def helper():
                with provider_attempt_scope(self.evidence, SID, mid, EPOCH), provider_attempt("ordinary", "chat", ROUTE):
                    prepared.set()
                    await asyncio.Event().wait()

            task = asyncio.create_task(helper())
            await prepared.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        asyncio.run(cancel())
        evidence, = self.evidence.attempts_for(mid)
        self.assertEqual(evidence["state"], "not_sent")
        self.assertIsNone(evidence["dispatching_at"])
        with self.assertRaises(AttemptEvidenceError):
            self.prepare(mid)

    def test_cas_terminalization_race_preserves_winner_timestamp(self):
        from dataclasses import replace
        self.evidence.initialize()
        mid = self.running()
        original = self.prepare(mid)
        with self.assertRaises(AttemptEvidenceError):
            self.prepare(mid)
        original.move("dispatching")
        with self.assertRaises(AttemptEvidenceError):
            original.move("dispatching")
        original.move("response_received", status=200)
        before = self.evidence.attempts_for(mid)[0]

        def finish(state):
            try:
                replace(original).move(state)
                return state
            except AttemptEvidenceError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(finish, ["completed", "uncertain"]))
        self.assertEqual(sum(outcome is not None for outcome in outcomes), 1)
        evidence, = self.evidence.attempts_for(mid)
        self.assertEqual(evidence["state"], next(outcome for outcome in outcomes if outcome))
        self.assertEqual(evidence["response_at"], before["response_at"])
        self.assertGreaterEqual(evidence["ended_at"], before["response_at"])
        self.evidence.terminalize_prior("next-epoch")
        self.assertEqual(self.evidence.attempts_for(mid), (evidence,))

    def test_owned_epoch_is_not_terminalized_during_startup_sweep(self):
        self.evidence.initialize()
        mid = self.running()
        self.prepare(mid)
        self.evidence.terminalize_prior(EPOCH)
        row, = self.evidence.attempts_for(mid)
        self.assertEqual(row["state"], "prepared")
        self.evidence.terminalize_prior("different-epoch")
        terminal, = self.evidence.attempts_for(mid)
        self.assertEqual(terminal["state"], "not_sent")
        self.evidence.terminalize_prior("third-epoch")
        self.assertEqual(self.evidence.attempts_for(mid), (terminal,))
