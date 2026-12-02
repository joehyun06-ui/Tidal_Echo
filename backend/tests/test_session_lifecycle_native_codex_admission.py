"""AG admission and acknowledgment boundaries against real SQLite stores."""

import ast
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Barrier
from types import SimpleNamespace
import unittest
from unittest import mock
import uuid

from fastapi import HTTPException

from backend import codex_canary_relay_integration as relay
from backend import codex_generation_observability as observation
from backend import codex_generation_store as store
from backend.codex_canary_controller import CodexCanaryController, CodexCanaryControllerError
from backend.codex_canary_loop_integration import CodexCanaryLoopIntegration, CodexCanaryLoopIntegrationError
from backend.codex_generation_protocol import input_digest
from backend.session_lifecycle_native_codex_admission import CodexGenerationAdmissionCoordinator, install
from backend.session_lifecycle_native_codex_model import ModelRequest
from backend.session_lifecycle_native_codex_retire import CodexRetireCoordinator, Origin, RetireError
from backend.tests import test_codex_canary_controller as controller_fixture
from backend.tests import test_codex_generation_images as image_fixture
from backend.tests.test_codex_canary_loop_integration import FakeLegacy
from backend.tests.test_session_lifecycle_native_codex_model import STAMP, native_fixture
from backend.web_codex_compaction import CompactionError, Compactions

SID = "api-canary"


def integration_for(controller):
    legacy = FakeLegacy()
    legacy.RELAY_DB = str(controller.relay_db)
    legacy.add_session(SID, "codex")
    runtime = SimpleNamespace(controller=controller, generation_enabled=True,
                              config=SimpleNamespace(store_path=controller.store_path))
    return CodexCanaryLoopIntegration(legacy, runtime)


def pin(path, sid=SID):
    return store.pin_session(path, api_session=sid, model="model-one", model_provider="openai",
                             reasoning_effort="high", persona_hash="a" * 64)


class NativeAdmissionTests(unittest.IsolatedAsyncioTestCase):
    insert = controller_fixture.CodexCanaryControllerTest.insert

    async def asyncSetUp(self):
        await controller_fixture.CodexCanaryControllerTest.asyncSetUp(self)
        self.integration = integration_for(self.controller)
        self.ag = CodexGenerationAdmissionCoordinator(self.integration)
        pin(self.store_path)

    def enable(self):
        install(self.integration, self.ag)

    def admit(self, msg_id, *, text="hello", sid=SID, continuity="empty"):
        return self.controller.admit_if_pinned(canonical_message_id=msg_id, api_session=sid,
                                               ingress_text=text, continuity_status=continuity)

    def recover(self, msg_id, *, sid=SID):
        return self.ag.recover(api_session=sid, canonical_message_id=msg_id)

    def jobs(self):
        with closing(store.connect_read_only(self.store_path)) as conn:
            return [dict(row) for row in conn.execute("SELECT * FROM codex_generation_jobs")]

    def change_job(self, sql, args=()):
        with closing(store.connect(self.store_path)) as conn:
            conn.execute(sql, args)

    async def test_default_off_retains_controller_and_loop_ack(self):
        self.assertIsNone(self.controller.admission_coordinator)
        mid = self.insert()
        accepted = self.admit(mid)
        self.assertEqual(accepted["status"], "queued")
        self.assertTrue(accepted["accepted"])
        ack = await self.integration.handle_ingest({"id": mid, "text": "hello", "session_id": SID})
        self.assertEqual(ack, {"ok": True, "queued": True, "provider": "codex", "generation_provider": "codex",
                               "generation_id": "codex-gen-1", "api_session": SID, "canonical_message_id": mid,
                               "status": "queued"})
        self.assertEqual(len(self.jobs()), 1)

    async def test_admission_through_production_controller_and_loop(self):
        self.enable()
        mid = self.insert()
        self.change_job(
            "UPDATE codex_sessions SET thread_attempt_id='attempt-1',thread_id='thread-1',cwd='/workspace'"
        )
        before_relay = self.relay_db.read_bytes()
        with mock.patch.object(store, "enqueue_job", wraps=store.enqueue_job) as enqueue:
            ack = await self.integration.handle_ingest({"id": mid, "text": "hello", "session_id": SID})
            duplicate = self.admit(mid)
            enqueue.assert_called_once()
        self.assertEqual(ack, duplicate)
        self.assertEqual(ack, {"ok": True, "provider": "codex", "generation_provider": "codex",
                               "admission_state": "committed", "generation_id": f"codex-gen-{mid}",
                               "client_message_id": f"codex-client-{mid}", "callback_identity": f"codex-callback-{mid}",
                               "api_session": SID, "canonical_message_id": mid, "current_status": "queued"})
        job, = self.jobs()
        self.assertEqual(job["input_digest"], input_digest("hello"))
        self.assertIsNone(job["lease_until"])
        self.assertEqual((job["attempt_count"], job["recovery_count"]), (0, 0))
        self.assertEqual((job["thread_attempt_id"], job["thread_id"], job["cwd"]),
                         ("attempt-1", "thread-1", "/workspace"))
        self.assertEqual(self.relay_db.read_bytes(), before_relay)
        with closing(store.connect_read_only(self.store_path)) as conn:
            self.assertEqual([r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                                       "AND name NOT LIKE 'sqlite_%' ORDER BY name")],
                             ["codex_generation_jobs", "codex_generation_schema", "codex_sessions"])
        self.assertEqual(self.protocol.calls, 0)

    async def test_historical_status_is_projected_without_any_native_write(self):
        self.enable()
        mid = self.insert()
        admitted = self.admit(mid)
        processing = store.claim_next_job(self.store_path)
        self.assertEqual(processing["attempt_count"], 1)
        for status in sorted(store.JOB_STATUSES - {"queued"}):
            with self.subTest(status=status):
                self.change_job("UPDATE codex_generation_jobs SET status=?,error_category='fixture' WHERE id=?",
                                (status, processing["id"]))
                before = self.store_path.read_bytes()
                with mock.patch.object(store, "connect", side_effect=AssertionError("writable open")), \
                     mock.patch.object(store, "enqueue_job", side_effect=AssertionError("repeat enqueue")):
                    expected = dict(admitted, current_status=status)
                    self.assertEqual(self.admit(mid), expected)
                    self.assertEqual(self.recover(mid), expected)
                self.assertEqual(self.store_path.read_bytes(), before)
                self.assertEqual(self.jobs()[0]["attempt_count"], 1)
                self.assertEqual(self.jobs()[0]["created_at"], processing["created_at"])
        self.assertEqual(len(self.jobs()), 1)

    async def test_recovery_uses_only_native_history_after_relay_disappears(self):
        self.enable()
        mid = self.insert()
        ack = self.admit(mid)
        self.relay_db.unlink()
        self.integration.runtime.generation_enabled = False
        before = self.store_path.read_bytes()
        with mock.patch.object(store, "connect", side_effect=AssertionError("writable open")), \
             mock.patch.object(self.integration, "provider_for_session", side_effect=AssertionError("authority read")):
            self.assertEqual(self.recover(mid), ack)
        self.assertFalse(self.relay_db.exists())
        self.assertEqual(self.store_path.read_bytes(), before)
        self.assertEqual(self.protocol.calls, 0)

    async def test_session_and_canonical_digest_drift_conflict(self):
        self.enable()
        mid = self.insert()
        ack = self.admit(mid)
        pin(self.store_path, "other-codex")
        self.integration.legacy.add_session("other-codex", "codex")
        for action in (lambda: self.admit(mid, sid="other-codex"), lambda: self.recover(mid, sid="other-codex")):
            with self.assertRaisesRegex(CodexCanaryControllerError, "codex_generation_job_conflict"):
                action()
        with closing(sqlite3.connect(self.relay_db)) as conn:
            conn.execute("UPDATE messages SET text='drift' WHERE id=?", (mid,))
            conn.commit()
        with self.assertRaisesRegex(CodexCanaryControllerError, "input_contract_changed"):
            self.admit(mid)
        with self.assertRaisesRegex(CodexCanaryControllerError, "codex_generation_job_conflict"):
            self.admit(mid, text="drift")
        self.assertEqual(self.recover(mid), ack)
        self.assertEqual(len(self.jobs()), 1)

    async def test_recovery_checks_all_immutable_fields_and_ignores_absent_job(self):
        self.enable()
        mid = self.insert()
        self.assertEqual(self.recover(mid)["admission_state"], "absent")
        self.admit(mid)
        job, = self.jobs()
        for col, value in (("generation_id", "wrong"), ("client_message_id", "wrong"),
                           ("callback_identity", "wrong"), ("created_at", "wrong"),
                           ("input_digest", "invalid")):
            with self.subTest(col=col):
                with closing(store.connect(self.store_path)) as conn:
                    conn.execute("PRAGMA ignore_check_constraints=ON")
                    conn.execute(f"UPDATE codex_generation_jobs SET {col}=?", (value,))
                with self.assertRaises(CodexCanaryControllerError):
                    self.recover(mid)
                self.change_job(f"UPDATE codex_generation_jobs SET {col}=?", (job[col],))

    async def test_rejects_noncanonical_text_attachment_and_client_ids(self):
        self.enable()
        mid = self.insert(attachments=[{"kind": "image"}])
        with self.assertRaisesRegex(CodexCanaryControllerError, "attachments_unsupported"):
            self.admit(mid)
        plain = self.insert()
        with self.assertRaisesRegex(CodexCanaryControllerError, "input_contract_changed"):
            self.admit(plain, text="not the canonical input")
        for field in ("generation_id", "client_message_id", "callback_identity"):
            with self.subTest(field=field), self.assertRaisesRegex(CodexCanaryLoopIntegrationError, "message_invalid"):
                await self.integration.handle_ingest({"id": plain, "text": "hello", "session_id": SID, field: "injected"})
        self.assertEqual(self.jobs(), [])

    async def test_continuity_and_provider_gates_precede_enqueue(self):
        self.enable()
        mid = self.insert()
        for value, error in (("applied", "continuity_unsupported"), ("unavailable", "continuity_unavailable")):
            with self.assertRaisesRegex(CodexCanaryControllerError, error):
                self.admit(mid, continuity=value)
        self.integration.legacy.add_session("api-normal", "api")
        with self.assertRaisesRegex(CodexCanaryControllerError, "provider_authority_mismatch"):
            self.admit(mid, sid="api-normal")
        api = await self.integration.handle_ingest({"id": 50, "text": "hello", "session_id": "api-normal"})
        self.assertIs(api["callback_delivered"], True)
        self.integration.runtime.generation_enabled = False
        with self.assertRaisesRegex(CodexCanaryControllerError, "codex_generation_disabled"):
            self.admit(mid)
        self.integration.runtime.generation_enabled = True
        store.retire_session(self.store_path, api_session=SID)
        with self.assertRaisesRegex(CodexCanaryControllerError, "session_not_pinned"):
            self.admit(mid)
        self.assertEqual(self.jobs(), [])

    async def test_missing_store_and_malformed_schema_fail_closed(self):
        self.enable()
        mid = self.insert()
        self.store_path.unlink()
        self.assertFalse(self.controller.is_pinned(SID))
        for action in (self.admit, self.recover):
            with self.assertRaisesRegex(CodexCanaryControllerError, "store_unavailable"):
                action(mid)
        self.assertFalse(self.store_path.exists())
        store.initialize(self.store_path)
        pin(self.store_path)
        self.change_job("ALTER TABLE codex_generation_jobs ADD COLUMN unrecognized TEXT")
        before = self.store_path.read_bytes()
        for action in (self.admit, self.recover):
            with self.assertRaisesRegex(CodexCanaryControllerError, "schema_invalid"):
                action(mid)
        self.assertEqual(self.store_path.read_bytes(), before)
        self.assertEqual(self.jobs(), [])

    async def test_native_and_relay_observability_never_open_writable_store(self):
        self.enable()
        mid = self.insert()
        self.admit(mid)
        before = self.store_path.read_bytes()
        with mock.patch.object(store, "connect", side_effect=AssertionError("writable open")):
            self.assertTrue(self.controller.is_pinned(SID))
            self.assertEqual(self.recover(mid)["admission_state"], "committed")
            self.assertEqual(observation.latest_job_snapshot(self.store_path)["state"], "present")
            self.assertEqual(observation.recent_ingress_receipt(self.relay_db, self.store_path)["state"], "present")
            self.assertEqual(observation.recent_codex_continuity_receipt(self.store_path)["state"], "insufficient")
        self.assertEqual(self.store_path.read_bytes(), before)

    async def test_compaction_gate_uses_existing_transaction(self):
        self.enable()
        mid = self.insert()
        self.change_job("UPDATE codex_sessions SET thread_attempt_id='a', thread_id='t', cwd='/workspace'")
        compaction = Compactions.__new__(Compactions)
        compaction.path = self.store_path
        compaction.initialized = False
        compaction.usage_collector = None
        compaction.initialize()
        compaction.reserve(SID, {"request_id": str(uuid.uuid4())})
        with self.assertRaisesRegex(CodexCanaryControllerError, "codex_compaction_pending"):
            self.admit(mid)
        self.assertEqual(self.jobs(), [])

    async def test_compaction_and_admission_cannot_both_win(self):
        self.enable()
        mid = self.insert()
        self.change_job("UPDATE codex_sessions SET thread_attempt_id='a', thread_id='t', cwd='/workspace'")
        compaction = Compactions.__new__(Compactions)
        compaction.path, compaction.initialized, compaction.usage_collector = self.store_path, False, None
        compaction.initialize()
        start = Barrier(2)

        def attempt(action):
            start.wait(timeout=5)
            try:
                return action()
            except (CompactionError, CodexCanaryControllerError) as error:
                return error.category

        with ThreadPoolExecutor(max_workers=2) as pool:
            admitted = pool.submit(attempt, lambda: self.admit(mid))
            compacted = pool.submit(attempt, lambda: compaction.reserve(SID, {"request_id": str(uuid.uuid4())}))
            admission, reservation = admitted.result(timeout=10), compacted.result(timeout=10)
        if isinstance(admission, dict):
            self.assertEqual(admission["admission_state"], "committed")
            self.assertEqual(reservation, "compaction_busy")
            self.assertEqual(len(self.jobs()), 1)
        else:
            self.assertEqual(admission, "codex_compaction_pending")
            self.assertEqual(reservation["operation"]["status"], "queued")
            self.assertEqual(self.jobs(), [])

    async def test_concurrent_fresh_admissions_reuse_exact_native_job(self):
        self.enable()
        mid = self.insert()
        other_controller = CodexCanaryController(store_path=self.store_path, relay_db=self.relay_db, protocol=None,
                                                  persona_loader=lambda: "fixture")
        other = CodexGenerationAdmissionCoordinator(integration_for(other_controller))
        start = Barrier(2)
        enqueue = store.enqueue_job

        def enqueue_concurrently(*args, **kwargs):
            start.wait(timeout=5)
            return enqueue(*args, **kwargs)

        with mock.patch.object(store, "enqueue_job", enqueue_concurrently), ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(self.admit, mid)
            second = pool.submit(other.admit, api_session=SID, canonical_message_id=mid,
                                 ingress_text="hello", continuity_status="empty")
            self.assertEqual(first.result(timeout=10), second.result(timeout=10))
        self.assertEqual(len(self.jobs()), 1)

    async def test_af_retire_and_admission_serialize_with_independent_connections(self):
        self.enable()
        mid = self.insert()
        af_integration = integration_for(self.controller)  # Independent integration lock.
        af = CodexRetireCoordinator(self.store_path, bytes(range(32)), af_integration)
        af.prepare(SID, "retire-race", Origin.PUBLIC, af.basis(SID)["state_sha"], STAMP)
        start = Barrier(2)

        def race(action):
            start.wait(timeout=5)
            try:
                return action()
            except (CodexCanaryControllerError, RetireError) as exc:
                return exc.category

        with ThreadPoolExecutor(max_workers=2) as pool:
            admitted = pool.submit(race, lambda: self.admit(mid))
            retired = pool.submit(race, lambda: af.execute(SID, "retire-race", Origin.PUBLIC))
            admission, retirement = admitted.result(timeout=10), retired.result(timeout=10)
        row = store.get_session_readonly(self.store_path, SID)
        if isinstance(admission, dict):
            self.assertEqual(admission["admission_state"], "committed")
            self.assertEqual(retirement, "codex_generation_session_busy")
            self.assertEqual(row["status"], "active")
        else:
            self.assertEqual(admission, "codex_generation_session_not_pinned")
            self.assertEqual(retirement["state"], "committed")
            self.assertEqual(self.jobs(), [])
            self.assertEqual(row["status"], "retired")

    async def test_ae_model_selection_admission_race_preserves_atomic_state(self):
        self.enable()
        entered, resume = asyncio.Event(), asyncio.Event()

        async def pause_qualification():
            entered.set()
            await asyncio.wait_for(resume.wait(), 5)

        reads = []
        ae = native_fixture(self.store_path, reads, before_catalog=pause_qualification)
        request = ModelRequest.prepare(SID, "selection", ae.basis(SID)["state_sha"], STAMP, {"model": "model-two"})
        ae.prepare(request)
        change = asyncio.create_task(ae.execute(SID, "selection"))
        await asyncio.wait_for(entered.wait(), 5)
        mid = self.insert()
        admitted = await asyncio.to_thread(self.admit, mid)
        resume.set()
        with self.assertRaises(HTTPException) as blocked:
            await change
        self.assertEqual(blocked.exception.detail, "codex_generation_busy")
        self.assertEqual(store.get_session_readonly(self.store_path, SID)["model"], "model-one")
        self.assertEqual(self.recover(mid), admitted)
        self.assertEqual(self.protocol.calls, 0)
        self.assertEqual([name for name, _ in reads], ["account/read", "model/list"])

    async def test_process_exit_before_enqueue_after_commit_and_after_processing(self):
        for phase, expected in (("before", "absent"), ("commit", "queued"), ("processing", "processing")):
            with self.subTest(phase=phase):
                sid = SID
                # Each proof uses independent native storage, so a queued job cannot steal a later claim.
                path = self.root / f"crash-{phase}.db"
                store.initialize(path)
                pin(path, sid)
                mid = self.insert()
                child = await asyncio.to_thread(
                    subprocess.run, [sys.executable, "-c", _CRASH, str(path), str(self.relay_db), str(mid), phase],
                    capture_output=True, text=True, timeout=20,
                )
                self.assertEqual(child.returncode, 79, child.stderr)
                restarted = CodexCanaryController(store_path=path, relay_db=self.relay_db, protocol=None,
                                                   persona_loader=lambda: "fixture")
                reopen = CodexGenerationAdmissionCoordinator(integration_for(restarted))
                receipt = reopen.recover(api_session=sid, canonical_message_id=mid)
                if expected == "absent":
                    self.assertEqual(receipt["admission_state"], "absent")
                else:
                    self.assertEqual(receipt["current_status"], expected)
                    self.assertEqual(receipt["admission_state"], "committed")
                    self.assertEqual([receipt[name] for name in ("generation_id", "client_message_id", "callback_identity")],
                                     [f"codex-{name}-{mid}" for name in ("gen", "client", "callback")])
                    self.assertEqual(reopen.admit(api_session=sid, canonical_message_id=mid,
                                                  ingress_text="hello", continuity_status="empty"), receipt)
                    with closing(store.connect_read_only(path)) as conn:
                        self.assertEqual([tuple(row) for row in conn.execute(
                            "SELECT canonical_message_id,attempt_count,status FROM codex_generation_jobs"
                        )], [(mid, int(expected == "processing"), expected)])
                    self.assertEqual(relay._queued_ack(receipt, msg={"id": mid, "meta": {"api_session": sid}},
                                                       admission_candidate=True), receipt)


class ImageAdmissionTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = image_fixture.CodexImageInputTest.asyncSetUp
    save = image_fixture.CodexImageInputTest.save
    load = image_fixture.CodexImageInputTest.load

    async def test_existing_image_input_and_no_codex_rpc_in_candidate(self):
        ag = CodexGenerationAdmissionCoordinator(self.integration)
        install(self.integration, ag)
        self.save()
        before = self.relay.read_bytes()
        with mock.patch.object(self.runtime.controller, "protocol", None):
            result = await self.integration.handle_ingest({"id": 1, "text": "", "session_id": SID})
            self.assertEqual(result["current_status"], "queued")
            self.assertEqual(ag.recover(api_session=SID, canonical_message_id=1), result)
        self.assertEqual(store.get_job_by_canonical_message_readonly(self.config.store_path, 1)["input_digest"],
                         input_digest(self.load(include_context=True)))
        self.assertEqual(self.relay.read_bytes(), before)
        self.assertEqual(self.calls, [])
        self.callback.assert_not_awaited()


class AdmissionAckTests(unittest.TestCase):
    def setUp(self):
        self.msg = {"id": 41, "meta": {"api_session": SID}}
        self.projection = {
            "ok": True, "provider": "codex", "generation_provider": "codex", "admission_state": "committed",
            "api_session": SID, "canonical_message_id": 41, "generation_id": "codex-gen-41",
            "client_message_id": "codex-client-41", "callback_identity": "codex-callback-41", "current_status": "queued",
        }

    def test_candidate_ack_is_opt_in_and_accepts_every_known_status(self):
        with self.assertRaisesRegex(relay.CodexCanaryRelayIntegrationError, "ack_invalid"):
            relay._queued_ack(self.projection, msg=self.msg)
        for status in store.JOB_STATUSES:
            piece = dict(self.projection, current_status=status)
            self.assertEqual(relay._queued_ack(piece, msg=self.msg, admission_candidate=True), piece)

    def test_candidate_ack_rejects_mismatched_id_provider_and_status(self):
        for field, value in (("generation_id", "wrong"), ("api_session", "wrong"), ("canonical_message_id", 45),
                             ("canonical_message_id", 41.0), ("current_status", "unknown"),
                             ("client_message_id", "wrong"), ("callback_identity", "wrong"), ("provider", "api"),
                             ("generation_provider", "api"), ("queued", True), ("admission_state", "absent")):
            with self.subTest(field=field, value=value), self.assertRaises(relay.CodexCanaryRelayIntegrationError):
                relay._queued_ack(dict(self.projection, **{field: value}), msg=self.msg, admission_candidate=True)

    def test_legacy_codex_and_api_queued_contracts_stay_separate(self):
        for provider in ("codex", "api"):
            msg = {"id": 41, "meta": {"api_session": SID}}
            legacy = {"ok": True, "queued": True, "provider": provider, "generation_provider": provider,
                      "api_session": SID, "canonical_message_id": 41, "generation_id": f"{provider}-gen-41",
                      "status": "queued"}
            if provider == "api":
                msg["meta"]["api_generation_id"] = legacy["generation_id"]
                with self.assertRaises(relay.CodexCanaryRelayIntegrationError):
                    relay._queued_ack(self.projection, msg=msg, admission_candidate=True)
            for enabled in (True, False):
                self.assertEqual(relay._queued_ack(legacy, msg=msg, admission_candidate=enabled), legacy)
                with self.assertRaises(relay.CodexCanaryRelayIntegrationError):
                    relay._queued_ack(dict(legacy, status="processing"), msg=msg, admission_candidate=enabled)

    def test_relay_acceptance_opt_in_and_timeout_does_not_resend(self):
        class DispatchError(RuntimeError):
            def __init__(self, code, uncertain):
                super().__init__(code)
                self.uncertain = uncertain

        module = SimpleNamespace(
            LOOP_INGEST_URL="http://localhost/loop/ingest", API_LOOP_INTERNAL_TOKEN="fixture-loop",
            DEPLOYMENT=SimpleNamespace(kelivo=SimpleNamespace(internal_response_max_bytes=4096)),
            LOOP_DISPATCH_TIMEOUT_SECONDS=5, LoopDispatchError=DispatchError,
            telegram_completion_for=lambda msg: None, _forward_to_loop_sync=lambda msg, routing: None,
        )
        relay.install(module)
        relay.install_admission_ack(module)
        wire = mock.MagicMock()
        wire.__enter__.return_value.read.return_value = json.dumps(self.projection).encode()
        with mock.patch.object(relay.urllib.request, "urlopen", return_value=wire) as once:
            self.assertEqual(module._forward_to_loop_sync(self.msg), self.projection)
            once.assert_called_once()
        with mock.patch.object(relay.urllib.request, "urlopen", side_effect=TimeoutError) as timeout:
            with self.assertRaisesRegex(DispatchError, "loop_dispatch_timeout") as lost:
                module._forward_to_loop_sync(self.msg)
            self.assertTrue(lost.exception.uncertain)
            timeout.assert_called_once()


class AdmissionWriterAuditTests(unittest.TestCase):
    def test_production_enqueue_calls_are_limited_to_coordinator_and_legacy_controller(self):
        root = Path(__file__).resolve().parents[2]
        sites = set()
        for folder in ("backend", "examples"):
            for path in (root / folder).glob("*.py"):
                syntax = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
                for node in ast.walk(syntax):
                    if isinstance(node, (ast.ImportFrom, ast.Import)):
                        for imported in node.names:
                            self.assertNotEqual(imported.name, "enqueue_job", path.name)
                    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "enqueue_job":
                        sites.add(path.name)
        self.assertEqual(sites, {"codex_canary_controller.py", "session_lifecycle_native_codex_admission.py"})


_CRASH = """
import asyncio
import os
from pathlib import Path
import sqlite3
import sys
from unittest import mock
from backend import codex_generation_store as store
from backend.codex_canary_controller import CodexCanaryController
from backend.session_lifecycle_native_codex_admission import CodexGenerationAdmissionCoordinator, install
from backend.tests.test_session_lifecycle_native_codex_admission import SID, integration_for

native, relay, mid, phase = sys.argv[1:]
ctl = CodexCanaryController(store_path=Path(native), relay_db=Path(relay), protocol=None,
                            persona_loader=lambda: "fixture")
loop = integration_for(ctl)
install(loop, CodexGenerationAdmissionCoordinator(loop))
connect = sqlite3.connect
enqueue = store.enqueue_job

class CrashConnection(sqlite3.Connection):
    def execute(self, sql, args=()):
        result = super().execute(sql, args)
        if sql == "COMMIT":
            os._exit(79)
        return result

def with_crash_connection(*args, **kwargs):
    return connect(*args, factory=CrashConnection, **kwargs)

def crash_at_enqueue(*args, **kwargs):
    if phase == "before":
        os._exit(79)
    if phase == "commit":
        with mock.patch.object(sqlite3, "connect", with_crash_connection):
            enqueue(*args, **kwargs)
    else:
        enqueue(*args, **kwargs)
        assert store.claim_next_job(native)["status"] == "processing"
        os._exit(79)

with mock.patch.object(store, "enqueue_job", crash_at_enqueue):
    asyncio.run(loop.handle_ingest({"id": int(mid), "session_id": SID, "text": "hello"}))
raise RuntimeError("response escaped crash boundary")
"""
