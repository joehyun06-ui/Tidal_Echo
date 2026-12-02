"""Native claim ownership across competing SQLite workers and process exit."""

import ast
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from threading import Barrier
from types import SimpleNamespace
import unittest
from unittest import mock

from backend import codex_generation_provider_binding as binding
from backend import codex_generation_store as store
from backend.codex_generation_protocol import CodexProcessActivityGate, deterministic_workspace
from backend.codex_generation_worker import CodexGenerationWorker


SID = "claim-session"
EXPIRED = "2000-01-01T00:00:00+00:00"
LEASE_LOGGER = "backend.codex_generation_worker"


def pin(path, sid=SID):
    return store.pin_session(path, api_session=sid, model="model", model_provider="openai",
                             reasoning_effort="high", persona_hash="a" * 64)


def enqueue(path, mid=1, sid=SID):
    return store.enqueue_job(path, api_session=sid, canonical_message_id=mid,
                             input_digest="b" * 64, generation_id=f"gen-{mid}",
                             client_message_id=f"client-{mid}", callback_identity=f"callback-{mid}")


def sql(path, statement, args=()):
    with closing(store.connect(path)) as conn:
        conn.execute(statement, args)


def expire(path, job_id, stamp=EXPIRED):
    sql(path, "UPDATE codex_generation_jobs SET lease_until=? WHERE id=?", (stamp, job_id))


def competing(left, right):
    start = Barrier(2)

    def run(action):
        start.wait(timeout=5)
        return action()

    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.submit(run, left), pool.submit(run, right)
        return a.result(timeout=10), b.result(timeout=10)


class ClaimStoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "native.db"
        store.initialize(self.path)
        pin(self.path)

    def test_two_normal_workers_one_generation_and_sibling_remains_queued(self):
        first, second = enqueue(self.path), enqueue(self.path, 2)
        claim = lambda: store.claim_next_job(self.path)
        results = competing(claim, claim)
        winner, = [r for r in results if r is not None]
        self.assertEqual(winner.claim, store.JobClaim(first["id"], 1, 0))
        self.assertEqual(winner["status"], "processing")
        self.assertIsNotNone(winner["lease_until"])
        self.assertNotIn("claim", winner)
        self.assertEqual(store.get_job(self.path, second["id"]), second)

    def test_stale_processing_reclaim_and_mixed_claim_lanes(self):
        enqueue(self.path)
        first = store.claim_next_job(self.path)
        self.assertIsNone(store.claim_next_job(self.path))
        expire(self.path, first["id"])
        second, recovery = competing(lambda: store.claim_next_job(self.path),
                                     lambda: store.claim_recovery_job(self.path))
        self.assertIsNone(recovery)
        self.assertEqual(second.claim, store.JobClaim(first["id"], 2, 0))
        with self.assertRaisesRegex(store.JobLeaseLost, "codex_generation_lease_lost"):
            store.renew_job_lease(self.path, first.claim)

    def test_only_expired_processing_or_queued_reaches_terminal_attempt_budget(self):
        enqueue(self.path)
        a = store.claim_next_job(self.path, max_attempts=1)
        b = enqueue(self.path, 2)
        sql(self.path, "UPDATE codex_generation_jobs SET error_category='fixture' WHERE id=?", (a["id"],))
        before = store.get_job(self.path, a["id"])
        results = competing(lambda: store.claim_next_job(self.path, max_attempts=1),
                            lambda: store.claim_next_job(self.path, max_attempts=1))
        self.assertEqual(results, (None, None))
        self.assertEqual(store.get_job(self.path, a["id"]), before)
        expire(self.path, a["id"])
        sql(self.path, "UPDATE codex_generation_jobs SET attempt_count=1 WHERE id=?", (b["id"],))
        self.assertIsNone(store.claim_next_job(self.path, max_attempts=1))
        for mid in (a["id"], b["id"]):
            row = store.get_job(self.path, mid)
            self.assertEqual((row["status"], row["error_category"], row["lease_until"]),
                             ("failed", "max_attempts", None))

    def test_recovery_lease_excludes_two_claimers_and_preserves_attempt_count(self):
        enqueue(self.path)
        old = store.claim_next_job(self.path)
        store.begin_thread_dispatch(self.path, job_id=old["id"], claim=old.claim,
                                    thread_attempt_id="attempt-1", cwd="/workspace")
        self.assertIsNone(store.claim_recovery_job(self.path))
        expire(self.path, old["id"])
        normal, recovery = competing(lambda: store.claim_next_job(self.path),
                                     lambda: store.claim_recovery_job(self.path))
        self.assertIsNone(normal)
        self.assertEqual(recovery.claim, store.JobClaim(old["id"], 1, 1))
        self.assertIsNone(store.claim_recovery_job(self.path))
        expire(self.path, old["id"])
        claim = lambda: store.claim_recovery_job(self.path)
        renewed, = [row for row in competing(claim, claim) if row is not None]
        self.assertEqual(renewed.claim, store.JobClaim(old["id"], 1, 2))
        with self.assertRaises(store.JobLeaseLost):
            store.renew_job_lease(self.path, recovery.claim)

    def test_renew_updates_only_deadline_and_uses_inclusive_utc_cutoff(self):
        enqueue(self.path)
        job = store.claim_next_job(self.path)
        exact = datetime(2044, 1, 1, tzinfo=timezone.utc)

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return exact

        expire(self.path, job["id"], exact.isoformat())
        before = store.get_job(self.path, job["id"])
        with mock.patch.object(store, "datetime", Clock):
            self.assertIsNone(store.claim_next_job(self.path, max_attempts=1))
            store.renew_job_lease(self.path, job.claim, lease_seconds=12)
        after = store.get_job(self.path, job["id"])
        self.assertEqual(after, dict(before, lease_until=(exact + timedelta(seconds=12)).isoformat()))
        self.assertEqual(job.claim, store.JobClaim(job["id"], 1, 0))

    def test_expired_owner_cannot_renew_or_write_even_before_reclaim(self):
        enqueue(self.path)
        job = store.claim_next_job(self.path)
        expire(self.path, job["id"])
        before = store.get_job(self.path, job["id"])
        with self.assertRaises(store.JobLeaseLost):
            store.renew_job_lease(self.path, job.claim)
        with self.assertRaises(store.JobLeaseLost):
            store.mark_failed(self.path, job_id=job["id"], category="late", claim=job.claim)
        self.assertEqual(store.get_job(self.path, job["id"]), before)

    def test_malformed_lease_is_not_treated_as_expired_in_either_lane(self):
        enqueue(self.path)
        job = store.claim_next_job(self.path)
        for status in ("processing", "thread_dispatching", "callback_pending"):
            for stamp in ("garbage", "1900", "2000-01-01T00:00:00Z", "2000-02-31T00:00:00+00:00"):
                with self.subTest(status=status, stamp=stamp):
                    sql(self.path, "UPDATE codex_generation_jobs SET status=?,lease_until=? WHERE id=?",
                        (status, stamp, job["id"]))
                    before = store.get_job(self.path, job["id"])
                    self.assertIsNone(store.claim_next_job(self.path, max_attempts=1))
                    self.assertIsNone(store.claim_recovery_job(self.path))
                    with self.assertRaises(store.JobLeaseLost):
                        store.renew_job_lease(self.path, job.claim)
                    self.assertEqual(store.get_job(self.path, job["id"]), before)

    def test_missing_and_bad_schema_renewal_fail_closed(self):
        enqueue(self.path)
        job = store.claim_next_job(self.path)
        absent = self.path.parent / "missing.db"
        with self.assertRaises(store.JobLeaseLost):
            store.renew_job_lease(absent, job.claim)
        self.assertFalse(absent.exists())
        sql(self.path, "ALTER TABLE codex_generation_jobs ADD COLUMN other TEXT")
        before = self.path.read_bytes()
        with self.assertRaises(store.JobLeaseLost):
            store.renew_job_lease(self.path, job.claim)
        self.assertEqual(self.path.read_bytes(), before)

    def test_all_stale_native_writers_are_fenced_without_touching_job_or_session(self):
        cases = (
            ("processing", store.begin_thread_dispatch, {"thread_attempt_id": "attempt-1", "cwd": "/workspace"}),
            ("thread_dispatching", store.bind_session_thread,
             {"thread_attempt_id": "attempt-1", "thread_id": "late-thread", "cwd": "/workspace"}),
            ("thread_dispatching", binding.bind_first_thread_and_provider,
             {"thread_attempt_id": "attempt-1", "thread_id": "late-thread", "cwd": "/workspace",
              "model_provider": "openai"}),
            ("thread_dispatching", store.abandon_thread_attempt_and_requeue, {}),
            ("processing", store.begin_turn_dispatch, {}),
            ("turn_dispatching", store.record_turn_started, {"turn_id": "late-turn"}),
            ("in_progress", store.record_reconciled_turn, {"turn_id": "turn", "status": "completed"}),
            ("in_progress", store.mark_dispatch_uncertain, {}),
            ("in_progress", store.mark_callback_pending, {"turn_id": "turn"}),
            ("turn_dispatching", store.requeue_after_verified_turn_absent, {}),
            ("processing", store.mark_failed, {"category": "late"}),
            ("callback_pending", store.mark_completed, {"assistant_message_id": 2}),
        )
        for mid, (status, mutation, kwargs) in enumerate(cases, 1):
            with self.subTest(mutation=mutation.__name__):
                sid = f"stale-{mid}"
                pin(self.path, sid)
                unbound = status == "thread_dispatching" or mutation is store.begin_thread_dispatch
                if not unbound:
                    sql(self.path, "UPDATE codex_sessions SET thread_attempt_id='attempt-1',thread_id='thread',"
                        "cwd='/workspace' WHERE api_session=?", (sid,))
                enqueue(self.path, mid, sid)
                old = store.claim_next_job(self.path)
                sql(self.path, "UPDATE codex_generation_jobs SET status=?,lease_until=?,thread_id=?,"
                    "thread_attempt_id='attempt-1',cwd='/workspace' WHERE id=?",
                    (status, EXPIRED, None if unbound else "thread", old["id"]))
                fresh = (store.claim_next_job if status == "processing" else store.claim_recovery_job)(self.path)
                self.assertEqual(fresh["id"], old["id"])
                self.assertNotEqual(fresh.claim, old.claim)
                before = store.get_job(self.path, old["id"])
                session = store.get_session_readonly(self.path, sid)
                with self.assertRaisesRegex(store.JobLeaseLost, "codex_generation_lease_lost"):
                    mutation(self.path, job_id=old["id"], claim=old.claim, **kwargs)
                if status == "callback_pending":
                    with self.assertRaises(store.JobLeaseLost):
                        store.release_callback_lease(self.path, old.claim)
                self.assertEqual(store.get_job(self.path, old["id"]), before)
                self.assertEqual(store.get_session_readonly(self.path, sid), session)

    def test_reconciliation_keeps_live_lease_and_rejects_status_only_terminal(self):
        enqueue(self.path)
        job = store.claim_next_job(self.path)
        sql(self.path, "UPDATE codex_generation_jobs SET status='in_progress',turn_id='t1',"
            "thread_attempt_id='a',thread_id='t',cwd='/workspace' WHERE id=?", (job["id"],))
        updated = store.record_reconciled_turn(
            self.path, job_id=job["id"], turn_id="t1", status="inProgress", claim=job.claim,
        )
        self.assertEqual(updated["status"], "in_progress")
        self.assertEqual(updated["lease_until"], job["lease_until"])
        for status in ("completed", "failed"):
            with self.assertRaisesRegex(store.CodexGenerationStoreError, store.BOUND_SNAPSHOT_UNVERIFIED):
                store.record_reconciled_turn(
                    self.path, job_id=job["id"], turn_id="t1", status=status, claim=job.claim,
                )
        self.assertEqual(store.get_job(self.path, job["id"]), updated)
        self.assertIsNone(store.claim_recovery_job(self.path))

    def test_uncertain_handoff_revokes_original_writer_and_can_recover_immediately(self):
        enqueue(self.path)
        job = store.claim_next_job(self.path)
        store.begin_thread_dispatch(self.path, job_id=job["id"], thread_attempt_id="a",
                                    cwd="/workspace", claim=job.claim)
        uncertain = store.mark_dispatch_uncertain(self.path, job_id=job["id"], claim=job.claim)
        self.assertIsNone(uncertain["lease_until"])
        with self.assertRaises(store.JobLeaseLost):
            store.mark_failed(self.path, job_id=job["id"], category="late", claim=job.claim)
        recovered = store.claim_recovery_job(self.path)
        self.assertEqual(recovered.claim, store.JobClaim(job["id"], 1, 1))


class LeaseProbeWorker(CodexGenerationWorker):
    def __init__(self, path, **lease):
        super().__init__(store_path=path, protocol=None, activity_gate=None, persona_loader=None,
                         canonical_message_loader=None, completion_callback=None, **lease)
        self.started = asyncio.Event()
        self.finish = asyncio.Event()
        self.stopped = asyncio.Event()
        self.seen = []

    async def run_job(self, job, claim, lane):
        self.seen.append((lane, job, claim))
        self.started.set()
        try:
            await self.finish.wait()
        finally:
            self.stopped.set()

    async def _process(self, job, *, claim):
        await self.run_job(job, claim, "normal")

    async def _recover(self, job, *, claim):
        await self.run_job(job, claim, "recovery")


class HeartbeatTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "native.db"
        store.initialize(self.path)
        pin(self.path)

    def assert_clean_tasks(self):
        self.assertFalse({task.get_name() for task in asyncio.all_tasks()} &
                         {"codex-claimed-work", "codex-lease-heartbeat"})

    async def test_healthy_heartbeat_renews_both_lanes_then_shutdown_leaves_deadline(self):
        for index, lane in enumerate(("normal", "recovery"), 1):
            with self.subTest(lane=lane):
                path = self.root / f"{lane}.db"
                store.initialize(path)
                pin(path)
                job = enqueue(path, index)
                if lane == "recovery":
                    claimed = store.claim_next_job(path)
                    store.begin_thread_dispatch(path, job_id=job["id"], thread_attempt_id="a",
                                                cwd="/workspace", claim=claimed.claim)
                    expire(path, job["id"])
                    claim = store.claim_recovery_job
                else:
                    claim = store.claim_next_job
                worker = LeaseProbeWorker(path, lease_seconds=1, lease_renew_interval_seconds=0.05)
                task = asyncio.create_task(worker.run_once())
                try:
                    await asyncio.wait_for(worker.started.wait(), timeout=5)
                    _, original, generation = worker.seen[0]
                    deadline = datetime.fromisoformat(original["lease_until"])
                    delay = (deadline - datetime.now(timezone.utc)).total_seconds()
                    await asyncio.sleep(max(0, delay) + 0.04)
                    renewed = store.get_job(path, job["id"])
                    self.assertGreater(renewed["lease_until"], original["lease_until"])
                    self.assertEqual(dict(renewed, lease_until=original["lease_until"]), original)
                    self.assertIsNone(claim(path))
                finally:
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                self.assertTrue(worker.stopped.is_set())
                self.assert_clean_tasks()
                self.assertIsNone(claim(path))
                expire(path, job["id"])
                replacement = claim(path)
                self.assertNotEqual(replacement.claim, generation)
                with self.assertRaises(store.JobLeaseLost):
                    store.mark_failed(path, job_id=job["id"], category="late", claim=generation)

    async def test_heartbeat_db_failure_cancels_work_without_failed_or_requeued_state(self):
        enqueue(self.path)
        worker = LeaseProbeWorker(self.path, lease_seconds=1, lease_renew_interval_seconds=0.03)
        with (mock.patch.object(store, "renew_job_lease", side_effect=sqlite3.OperationalError("fixture secret")),
              self.assertLogs(LEASE_LOGGER, level="WARNING") as logs):
            self.assertTrue(await asyncio.wait_for(worker.run_once(), timeout=5))
        self.assertTrue(worker.stopped.is_set())
        self.assertEqual(logs.output, [f"WARNING:{LEASE_LOGGER}:codex_generation_lease_lost"])
        _, initial, _ = worker.seen[0]
        self.assertEqual(store.get_job(self.path, initial["id"]), initial)
        self.assert_clean_tasks()
        pin(self.path, "another-session")
        enqueue(self.path, 2, "another-session")
        worker.finish.set()
        self.assertTrue(await worker.run_once())
        self.assertEqual(len(worker.seen), 2)
        self.assert_clean_tasks()

    async def test_lost_native_owner_exits_without_crashing_worker(self):
        enqueue(self.path)
        worker = LeaseProbeWorker(self.path)
        original = worker._process

        async def delayed(job, *, claim):
            await original(job, claim=claim)
            store.mark_failed(self.path, job_id=job["id"], category="late", claim=claim)

        worker._process = delayed
        owner = asyncio.create_task(worker.run_once())
        await asyncio.wait_for(worker.started.wait(), timeout=5)
        _, job, _ = worker.seen[0]
        expire(self.path, job["id"])
        replacement = store.claim_next_job(self.path)
        with self.assertLogs(LEASE_LOGGER, level="WARNING"):
            worker.finish.set()
            self.assertTrue(await asyncio.wait_for(owner, timeout=5))
        self.assertEqual(store.get_job(self.path, job["id"]), replacement)
        self.assert_clean_tasks()

    async def test_recovery_is_claimed_first_with_live_heartbeat_scope(self):
        work = enqueue(self.path)
        first = store.claim_next_job(self.path)
        store.begin_thread_dispatch(self.path, job_id=first["id"], thread_attempt_id="a",
                                    cwd="/workspace", claim=first.claim)
        expire(self.path, work["id"])
        pin(self.path, "queued-session")
        queued = enqueue(self.path, 2, "queued-session")
        worker = LeaseProbeWorker(self.path)
        worker.finish.set()
        self.assertTrue(await worker.run_once())
        lane, claimed, generation = worker.seen[0]
        self.assertEqual((lane, claimed["id"], generation), ("recovery", work["id"], store.JobClaim(work["id"], 1, 1)))
        self.assertEqual(store.get_job(self.path, queued["id"]), queued)
        self.assert_clean_tasks()

    async def test_late_thread_and_turn_results_cannot_write_after_recovery_claim(self):
        for phase in ("thread", "turn"):
            with self.subTest(phase=phase):
                path = self.root / f"late-{phase}.db"
                store.initialize(path)
                pin(path)
                sql(path, "UPDATE codex_sessions SET persona_hash=?", (sha256(b"persona").hexdigest(),))
                job = enqueue(path)
                sql(path, "UPDATE codex_generation_jobs SET input_digest=?", (sha256(b"hello").hexdigest(),))
                if phase == "turn":
                    sql(path, "UPDATE codex_sessions SET thread_attempt_id='a',thread_id='thread',cwd='/workspace'")
                entered, respond = asyncio.Event(), asyncio.Event()

                async def start_thread(*, api_session, attempt_id, **kwargs):
                    entered.set()
                    await respond.wait()
                    return SimpleNamespace(model="model", model_provider="openai", reasoning_effort="high",
                                           thread_id="late-thread", cwd=deterministic_workspace(
                                               self.root, api_session, attempt_id,
                                           ))

                async def start_turn(**kwargs):
                    entered.set()
                    await respond.wait()
                    return SimpleNamespace(turn_id="late-turn")

                protocol = SimpleNamespace(start_thread=start_thread, start_turn=start_turn,
                                           config=SimpleNamespace(workspace_root=self.root))
                worker = CodexGenerationWorker(
                    store_path=path, protocol=protocol, activity_gate=CodexProcessActivityGate(),
                    persona_loader=lambda: "persona", canonical_message_loader=lambda job: "hello",
                    completion_callback=mock.AsyncMock(side_effect=AssertionError("unexpected callback")),
                )
                owner = asyncio.create_task(worker.run_once())
                try:
                    await asyncio.wait_for(entered.wait(), timeout=5)
                    self.assertEqual(store.get_job(path, job["id"])["status"], f"{phase}_dispatching")
                    expire(path, job["id"])
                    replacement = store.claim_recovery_job(path)
                    self.assertEqual(replacement.claim, store.JobClaim(job["id"], 1, 1))
                    session = store.get_session_readonly(path, SID)
                    with self.assertLogs(LEASE_LOGGER, level="WARNING"):
                        respond.set()
                        self.assertTrue(await asyncio.wait_for(owner, timeout=5))
                    self.assertEqual(store.get_job(path, job["id"]), replacement)
                    self.assertEqual(store.get_session_readonly(path, SID), session)
                finally:
                    if not owner.done():
                        owner.cancel()
                        await asyncio.gather(owner, return_exceptions=True)
                self.assert_clean_tasks()

    async def test_hard_exit_after_renewal_waits_for_actual_expiration(self):
        job = enqueue(self.path)
        child = await asyncio.to_thread(
            subprocess.run, [sys.executable, "-c", CRASH_PROGRAM, str(self.path)],
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(child.returncode, 79, child.stderr)
        held = store.get_job(self.path, job["id"])
        self.assertEqual((held["status"], held["attempt_count"]), ("processing", 1))
        self.assertIsNone(store.claim_next_job(self.path))
        remaining = (datetime.fromisoformat(held["lease_until"]) - datetime.now(timezone.utc)).total_seconds()
        await asyncio.sleep(max(remaining, 0) + 0.03)
        reclaimed = store.claim_next_job(self.path)
        self.assertEqual(reclaimed.claim, store.JobClaim(job["id"], 2, 0))


class ClaimWriterAuditTests(unittest.TestCase):
    def test_ag_native_schema_and_ae_af_receipt_schema_stay_byte_identical(self):
        self.assertEqual(store.SCHEMA_VERSION, 1)
        for schema, digest in (
            ("\n".join(store.SCHEMA_SQL), "bf123ed9217b69415ebf9f91769ee0a01cd3f159933f18aee50a420578fd8b27"),
            (store.MODEL_RECEIPT_SQL, "0fe1e2ccb84dab6829b5c6eb1e37eedf615fe54703c5751fc738c02a5a2ec6cf"),
            (store.RETIRE_RECEIPT_SQL, "5755a358b5358132e3ebccb8877258fc292c292891f4d69a527a4f28e4bb3360"),
        ):
            self.assertEqual(sha256(schema.encode()).hexdigest(), digest)

    def test_all_native_worker_mutations_explicitly_carry_current_claim(self):
        files = ("codex_generation_worker", "codex_generation_live_reliability",
                 "codex_generation_subscription_reliability", "codex_mcp_chat")
        writers = {"begin_thread_dispatch", "bind_session_thread", "bind_first_thread_and_provider",
                   "abandon_thread_attempt_and_requeue", "begin_turn_dispatch", "record_turn_started",
                   "record_reconciled_turn", "requeue_after_verified_turn_absent", "mark_dispatch_uncertain",
                   "mark_callback_pending", "mark_failed", "mark_completed", "release_callback_lease",
                   "park_legacy_callback_pending"}
        root = Path(__file__).resolve().parents[1]
        seen = set()
        for file in files:
            code = ast.parse((root / f"{file}.py").read_text(encoding="utf-8"))
            for node in ast.walk(code):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in writers:
                    seen.add(node.func.attr)
                    self.assertTrue(
                        any(keyword.arg == "claim" and isinstance(keyword.value, ast.Name)
                            and keyword.value.id == "claim" for keyword in node.keywords),
                        (file, node.lineno, node.func.attr),
                    )
        production = writers - {
            "bind_session_thread", "mark_callback_pending", "requeue_after_verified_turn_absent",
            "mark_completed", "release_callback_lease",
        }
        self.assertEqual(seen, production)


CRASH_PROGRAM = """
import asyncio
import os
from pathlib import Path
import sys
from unittest import mock
from backend import codex_generation_store as store
from backend.tests.test_codex_generation_claim_lease import LeaseProbeWorker

renew = store.renew_job_lease
def hard_exit(*args, **kwargs):
    renew(*args, **kwargs)
    os._exit(79)

async def main():
    worker = LeaseProbeWorker(Path(sys.argv[1]), lease_seconds=2, lease_renew_interval_seconds=0.05)
    with mock.patch.object(store, "renew_job_lease", hard_exit):
        await worker.run_once()

asyncio.run(main())
"""
