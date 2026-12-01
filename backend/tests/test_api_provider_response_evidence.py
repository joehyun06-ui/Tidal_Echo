"""Unit and SQLite boundaries for GM-02AC."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import hashlib
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from backend.api_provider_dispatch_attempts import AttemptEvidenceError, ProviderAttemptStore, SCHEMA
from backend.api_provider_response_evidence import ResponseIdentity, TABLE
from backend.api_web_generation import Store
from backend.tests import test_api_provider_dispatch_attempts as ab
from backend.tests import test_api_web_generation_admission as aa

AB_SCHEMA_SHA256 = "8f435e116683706dbd9845e9adf5d8b72d05f119fee1a5084845a31b295660f8"


class ResponseIdentityTests(unittest.TestCase):
    def identity(self):
        return ResponseIdentity(ab.ROUTE["key"], ab.ROUTE["url"])

    def test_bounded_optional_fields_and_identical_repeats(self):
        for payload, expected in (
            ({}, ("absent", None, None)),
            ({"model": "[按量]fixture"}, ("partial", "[按量]fixture", None)),
            ({"id": "response-gateway:123"}, ("partial", None, "response-gateway:123")),
            ({"model": "é" * 160, "id": "gateway_" + "9" * 192},
             ("observed", "é" * 160, "gateway_" + "9" * 192)),
        ):
            with self.subTest(status=expected[0]):
                identity = self.identity()
                identity.observe(payload)
                identity.observe(payload)
                self.assertEqual(identity.result(), expected)

    def test_invalid_values_are_not_retained(self):
        key = ab.ROUTE["key"]
        for field, bad in [
            ("model", None), ("model", "a" * 161), ("model", "alias\u0085tail"),
            ("model", "alias\u200ftail"), ("model", "\ud800"), ("model", "www.provider.invalid"),
            ("model", ab.ROUTE["url"] + "/chat/completions"), ("model", f"Bearer {key}"),
            ("model", "prefix-" + key.upper()), ("model", key),
            ("id", "a" * 80), ("id", "gateway_" + "1" * 193),
            ("id", " leading"), ("id", "a/b"), ("id", "sk-fixture-sentinel"),
            ("id", "eyJhbGciOiJub25lIn0.e30.synthetic"), ("id", ab.ROUTE["url"]), ("id", key),
        ]:
            with self.subTest(field=field, value=repr(bad)[:80]):
                identity = self.identity()
                identity.observe({"model": "stable", "id": "generic-1"})
                identity.observe({field: bad})
                self.assertEqual(identity.result(), ("invalid", None, None))

    def test_conflict_sticky_and_does_not_choose_a_winner(self):
        for field in ("model", "id"):
            identity = self.identity()
            identity.observe({"model": "alias", "id": "response-1"})
            identity.observe({field: "different"})
            identity.observe({"model": "alias", "id": "response-1"})
            self.assertEqual(identity.result(), ("conflict", None, None))

    def test_nested_response_progress_ignores_other_event_ids(self):
        identity = self.identity()
        identity.observe_progress({"type": "response.created", "id": "event-id",
                                   "response": {"id": "response-1", "model": "returned"}})
        identity.observe_progress({"type": "response.output_item.added", "id": "event-2",
                                   "item": {"id": "item-id"}})
        identity.observe({"id": "response-1", "model": "returned"})
        self.assertEqual(identity.result(), ("observed", "returned", "response-1"))


class ResponseEvidenceStoreTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name) / "relay.db"
        aa.create_db(self.path)
        self.jobs = Store(self.path)
        self.jobs.initialize()

    def running(self, *, enabled=True):
        evidence = ProviderAttemptStore(self.path, identity_key=ab.KEY, response_evidence=enabled)
        evidence.initialize()
        row = ab.accept(self.jobs)
        mid = row["id"]
        self.assertTrue(self.jobs.claim(ab.SID, mid, row["text"]))
        attempt = evidence.prepare(ab.SID, mid, ab.EPOCH, surface="ordinary", protocol="chat", route=ab.ROUTE)
        attempt.move("dispatching")
        attempt.move("response_received", status=200)
        return evidence, attempt

    def test_ab_schema_byte_exact_and_ac_default_off(self):
        self.assertEqual(hashlib.sha256(SCHEMA.encode()).hexdigest(), AB_SCHEMA_SHA256)
        evidence, attempt = self.running(enabled=False)
        attempt.observe_response_identity({"model": "returned", "id": "generic-1"})
        attempt.move("completed")
        self.assertEqual(evidence.response_evidence_for(attempt.mid), ())
        with self.jobs.db() as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM sqlite_schema WHERE name=?", (TABLE,)).fetchone())
            sql = conn.execute("SELECT sql FROM sqlite_schema WHERE name='gm02ab_api_provider_attempts'").fetchone()[0]
        self.assertEqual(hashlib.sha256(sql.encode()).hexdigest(), AB_SCHEMA_SHA256)

    def test_read_paths_mode_ro_and_no_mutation(self):
        evidence, attempt = self.running()
        attempt.observe_response_identity({"model": "returned", "id": "generic-1"})
        attempt.move("completed")
        before = self.path.read_bytes()
        connect = sqlite3.connect
        statements = []

        def tracing(database, **kwargs):
            self.assertTrue(database.endswith("?mode=ro"))
            self.assertTrue(kwargs["uri"])
            conn = connect(database, **kwargs)
            conn.set_trace_callback(statements.append)
            return conn

        with patch("sqlite3.connect", side_effect=tracing):
            row, = evidence.response_evidence_for(attempt.mid)
        self.assertEqual(row["provider_response_id"], "generic-1")
        with self.assertRaises(TypeError):
            row["reported_model"] = "rewrite"
        self.assertEqual(self.path.read_bytes(), before)
        self.assertIn("PRAGMA query_only=ON", statements)
        self.assertFalse(any(stmt.upper().startswith(("BEGIN IMMEDIATE", "CREATE", "UPDATE", "INSERT"))
                             for stmt in statements))
        evidence.terminalize_prior("next-epoch")
        self.assertEqual(evidence.response_evidence_for(attempt.mid), (row,))

    def test_ab_update_failure_rolls_back_insert(self):
        evidence, attempt = self.running()
        attempt.observe_response_identity({"model": "returned", "id": "generic-1"})
        with self.jobs.db() as conn:
            conn.execute(f"""CREATE TRIGGER abort_completion BEFORE UPDATE ON gm02ab_api_provider_attempts
                WHEN NEW.state='completed' AND EXISTS (
                    SELECT 1 FROM {TABLE} WHERE message_id=NEW.message_id AND attempt_index=NEW.attempt_index
                ) BEGIN SELECT RAISE(ABORT, 'synthetic completion fault'); END""")
        with self.assertRaises(AttemptEvidenceError) as caught:
            attempt.move("completed")
        self.assertEqual(caught.exception.outcome, "dispatch_uncertain")
        self.assertEqual(evidence.attempts_for(attempt.mid)[0]["state"], "response_received")
        with self.jobs.db() as conn:
            self.assertEqual(conn.execute(f"SELECT count(*) FROM {TABLE}").fetchone()[0], 0)
        evidence.terminalize_prior("next-epoch")
        self.assertEqual(evidence.attempts_for(attempt.mid)[0]["state"], "uncertain")
        self.assertEqual(evidence.response_evidence_for(attempt.mid), ())

    def test_companion_changed_by_ab_update_trigger_rolls_back_both_rows(self):
        evidence, attempt = self.running()
        attempt.observe_response_identity({"model": "provider-model", "id": "generic-1"})
        with self.jobs.db() as conn:
            conn.execute(f"""CREATE TRIGGER drift_completion AFTER UPDATE ON gm02ab_api_provider_attempts
                WHEN NEW.state='completed' BEGIN
                UPDATE {TABLE} SET provider_response_id='rewritten' WHERE message_id=NEW.message_id;
                END""")
        with self.assertRaises(AttemptEvidenceError) as caught:
            attempt.move("completed")
        self.assertEqual(caught.exception.outcome, "dispatch_uncertain")
        self.assertEqual(evidence.attempts_for(attempt.mid)[0]["state"], "response_received")
        with self.jobs.db() as conn:
            self.assertEqual(conn.execute(f"SELECT count(*) FROM {TABLE}").fetchone()[0], 0)

    def test_concurrent_completion_cas_and_immutable_history(self):
        evidence, attempt = self.running()
        attempt.observe_response_identity({"model": "reported-a", "id": "generic-1"})
        rival = replace(attempt, response_identity=ResponseIdentity(ab.ROUTE["key"], ab.ROUTE["url"]))
        rival.observe_response_identity({"model": "reported-b", "id": "generic-2"})

        def complete(handle):
            try:
                handle.move("completed")
                return True
            except AttemptEvidenceError:
                return False

        with ThreadPoolExecutor(max_workers=2) as executor:
            winners = list(executor.map(complete, (attempt, rival)))
        self.assertEqual(sum(winners), 1)
        row, = evidence.response_evidence_for(attempt.mid)
        self.assertEqual(row["reported_model"], "reported-a" if winners[0] else "reported-b")
        self.assertEqual(evidence.attempts_for(attempt.mid)[0]["ended_at"], row["observed_at"])
        for handle in (attempt, rival):
            handle.observe_response_identity({"model": "late", "id": "late"})
            with self.assertRaises(AttemptEvidenceError):
                handle.move("completed")
        self.assertEqual(evidence.response_evidence_for(attempt.mid), (row,))

    def test_nonce_generation_and_missing_schema_fail_closed(self):
        for fault in ("generation_id", "missing"):
            with self.subTest(fault=fault):
                evidence, attempt = self.running()
                with self.jobs.db() as conn:
                    if fault == "generation_id":
                        conn.execute("UPDATE gm02ab_api_provider_attempts SET generation_id='wrong' WHERE message_id=?",
                                     (attempt.mid,))
                    else:
                        conn.execute(f"DROP TABLE {TABLE}")
                with self.assertRaises(AttemptEvidenceError):
                    attempt.move("completed")
                self.assertEqual(evidence.attempts_for(attempt.mid)[0]["state"], "response_received")
                self.assertEqual(evidence.response_evidence_for(attempt.mid), ())
                self.jobs.finish(ab.SID, attempt.mid, status="failed", unknown=True)
