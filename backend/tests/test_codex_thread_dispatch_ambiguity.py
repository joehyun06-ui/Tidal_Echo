"""GM-02AI exercises the real protocol and worker against a durable fake upstream."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from backend import codex_generation_provider_binding as binding
from backend import codex_generation_store as store
from backend.codex_generation_protocol import (
    CodexGenerationConfig,
    CodexGenerationError,
    CodexGenerationProtocol,
    CodexProcessActivityGate,
    CodexThreadStartNotSent,
    input_digest,
)
from backend.codex_generation_worker import CodexGenerationWorker


SID = "api-thread-fixture"
HARD_EXIT = 73


class FakeUpstream:
    """Separate SQLite commits record calls and allocations across hard exits."""

    def __init__(self, root: Path, scenario: str):
        self.path = root / "fake-upstream.sqlite"
        self.scenario = scenario
        self.arrived = asyncio.Event()
        self.respond = asyncio.Event()

    async def request(self, method, params):
        if method == "account/read":
            if self.scenario == "before_send":
                os._exit(HARD_EXIT)
            if self.scenario == "preflight_error":
                raise CodexGenerationError("codex_generation_unavailable")
            if self.scenario == "blocked_preflight":
                self.arrived.set()
                await self.respond.wait()
            return {"account": {"type": "chatgpt", "planType": "plus"}}
        if method == "model/list":
            return {"data": [{"model": "gpt-5.6-sol", "isDefault": True}]}
        if method != "thread/start":
            raise AssertionError("unexpected fixture RPC")
        with closing(sqlite3.connect(self.path, isolation_level=None)) as conn:
            attempt = conn.execute("INSERT INTO calls DEFAULT VALUES").lastrowid
            if self.scenario == "request_in_flight":
                os._exit(HARD_EXIT)
            if self.scenario == "transport_error":
                raise ConnectionError("fixture disconnect before response")
            conn.execute("INSERT INTO threads VALUES (?)", (attempt,))
        if self.scenario == "response_lost_exit":
            os._exit(HARD_EXIT)
        if self.scenario == "response_lost":
            raise TimeoutError("fixture response lost")
        if self.scenario == "remote_rejection":
            raise CodexGenerationError("codex_generation_model_unavailable")
        if self.scenario == "misclassified_transport":
            raise CodexThreadStartNotSent("codex_generation_unavailable")
        if self.scenario in ("delayed", "delayed_error"):
            self.arrived.set()
            await self.respond.wait()
        if self.scenario == "delayed_error":
            raise TimeoutError("fixture late failure")
        if self.scenario == "invalid_response":
            return {"thread": {"id": f"thr-{attempt}"}}
        return {
            "thread": {"id": f"thr-{attempt}", "ephemeral": False, "historyMode": "paginated"},
            "model": params["model"],
            "modelProvider": "openai",
            "cwd": params["cwd"],
        }


class ThreadOnlyWorker(CodexGenerationWorker):
    def __init__(self, root, upstream):
        self.turn_boundary = []
        super().__init__(
            store_path=root / "native.sqlite",
            protocol=CodexGenerationProtocol(CodexGenerationConfig(True, root / "workspace"), upstream),
            activity_gate=CodexProcessActivityGate(),
            persona_loader=lambda: "fixture persona",
            canonical_message_loader=lambda _job: "fixture input",
            completion_callback=self._forbid_completion,
        )

    def _forbid_completion(self, *_args):
        raise AssertionError("fixture must not invoke relay completion")

    async def _dispatch_turn(self, job_id, session, text, persona, *, claim):
        self.turn_boundary.append((job_id, session["thread_id"]))


class Fixture:
    def __init__(self, root):
        self.root = root
        self.path = root / "native.sqlite"
        with closing(sqlite3.connect(root / "fake-upstream.sqlite", isolation_level=None)) as conn:
            conn.execute("CREATE TABLE calls (id INTEGER PRIMARY KEY)")
            conn.execute("CREATE TABLE threads (id INTEGER PRIMARY KEY)")
        store.initialize(self.path)
        store.pin_session(
            self.path, api_session=SID, model="gpt-5.6-sol", model_provider="unresolved",
            reasoning_effort=None, persona_hash=input_digest("fixture persona"),
        )
        self.source = store.get_session_readonly(self.path, SID)
        self.id = store.enqueue_job(
            self.path, api_session=SID, canonical_message_id=1,
            input_digest=input_digest("fixture input"), generation_id="codex-gen-1",
            client_message_id="codex-client-1", callback_identity="codex-callback-1",
        )["id"]

    def worker(self, scenario="unexpected_call"):
        return ThreadOnlyWorker(self.root, FakeUpstream(self.root, scenario))

    def counts(self):
        with closing(sqlite3.connect(self.root / "fake-upstream.sqlite")) as conn:
            return conn.execute(
                "SELECT (SELECT count(*) FROM calls), (SELECT count(*) FROM threads)"
            ).fetchone()

    def job(self):
        return store.get_job(self.path, self.id)

    def session(self):
        return store.get_session_readonly(self.path, SID)

    def expire(self, *, at_max=False):
        with closing(store.connect(self.path)) as conn:
            conn.execute(
                """UPDATE codex_generation_jobs SET lease_until=?,
                   attempt_count=CASE WHEN ? THEN 3 ELSE attempt_count END WHERE id=?""",
                ("2000-01-01T00:00:00+00:00", at_max, self.id),
            )


def child_run(root, scenario):
    worker = ThreadOnlyWorker(root, FakeUpstream(root, scenario))

    def hard_exit(*args, **kwargs):
        os._exit(HARD_EXIT)

    if scenario == "before_intent":
        with patch.object(store, "begin_thread_dispatch", hard_exit):
            asyncio.run(worker.run_once())
    elif scenario == "before_bind":
        with patch.object(binding, "bind_first_thread_and_provider", hard_exit):
            asyncio.run(worker.run_once())
    elif scenario == "after_bind":
        worker._dispatch_turn = hard_exit
        asyncio.run(worker.run_once())
    else:
        asyncio.run(worker.run_once())


class ThreadDispatchAmbiguityTest(unittest.IsolatedAsyncioTestCase):
    def fixture(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        return Fixture(Path(temp.name))

    async def subprocess(self, fixture, scenario, *, expected=HARD_EXIT):
        result = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-m", "backend.tests.test_codex_thread_dispatch_ambiguity",
             str(fixture.root), scenario],
            capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(result.returncode, expected, result.stderr)

    def assert_unbound(self, fixture, status, counts):
        self.assertEqual(fixture.counts(), counts)
        self.assertEqual(fixture.job()["status"], status)
        self.assertIsNone(fixture.job()["thread_id"])
        self.assertEqual(fixture.session(), fixture.source)
        if status == "dispatch_uncertain":
            self.assertEqual(fixture.job()["error_category"], store.THREAD_START_UNCERTAIN)
            self.assertIsNone(fixture.job()["lease_until"])

    def assert_bound(self, fixture):
        self.assertEqual(fixture.counts(), (1, 1))
        self.assertEqual(fixture.job()["status"], "processing")
        self.assertEqual(fixture.job()["thread_id"], "thr-1")
        session = fixture.session()
        self.assertEqual(session["thread_id"], "thr-1")
        self.assertEqual(session["model_provider"], "openai")
        for field in ("thread_attempt_id", "thread_id", "cwd"):
            self.assertEqual(fixture.job()[field], session[field])

    async def assert_quarantined_after_rescan(self, fixture, counts):
        parked = fixture.job()
        self.assertFalse(await fixture.worker().run_once())
        await self.subprocess(fixture, "scan_again", expected=0)
        self.assertEqual(fixture.job(), parked)
        self.assert_unbound(fixture, "dispatch_uncertain", counts)

    async def test_hard_exit_before_intent_allows_first_send(self):
        fixture = self.fixture()
        await self.subprocess(fixture, "before_intent")
        self.assert_unbound(fixture, "processing", (0, 0))
        self.assertIsNone(fixture.job()["thread_attempt_id"])
        self.assertFalse(await fixture.worker().run_once())
        fixture.expire()
        await self.subprocess(fixture, "success", expected=0)
        self.assert_bound(fixture)
        self.assertEqual(fixture.job()["attempt_count"], 2)

    async def test_hard_exit_after_intent_is_ambiguous_across_restarts(self):
        for scenario, counts in (
            ("before_send", (0, 0)),
            ("request_in_flight", (1, 0)),
            ("response_lost_exit", (1, 1)),
            ("before_bind", (1, 1)),
        ):
            with self.subTest(scenario=scenario):
                fixture = self.fixture()
                await self.subprocess(fixture, scenario)
                self.assert_unbound(fixture, "thread_dispatching", counts)
                marker = fixture.job()["thread_attempt_id"]
                self.assertIsNotNone(marker)
                self.assertFalse(await fixture.worker().run_once())
                fixture.expire()
                await self.subprocess(fixture, "restart", expected=0)
                self.assertEqual(fixture.job()["thread_attempt_id"], marker)
                self.assertEqual(fixture.job()["recovery_count"], 1)
                await self.assert_quarantined_after_rescan(fixture, counts)

    async def test_proven_preflight_failure_keeps_existing_safe_retry(self):
        fixture = self.fixture()
        self.assertTrue(await fixture.worker("preflight_error").run_once())
        self.assert_unbound(fixture, "queued", (0, 0))
        self.assertIsNone(fixture.job()["thread_attempt_id"])
        self.assertTrue(await fixture.worker("success").run_once())
        self.assert_bound(fixture)

    async def test_transport_failures_do_not_prove_no_side_effect(self):
        for scenario, counts in (
            ("transport_error", (1, 0)),
            ("response_lost", (1, 1)),
            ("remote_rejection", (1, 1)),
            ("misclassified_transport", (1, 1)),
            ("invalid_response", (1, 1)),
        ):
            with self.subTest(scenario=scenario):
                fixture = self.fixture()
                self.assertTrue(await fixture.worker(scenario).run_once())
                await self.assert_quarantined_after_rescan(fixture, counts)

    async def test_expired_owner_cannot_send_after_preflight(self):
        fixture = self.fixture()
        worker = fixture.worker("blocked_preflight")
        upstream = worker.protocol._transport
        task = asyncio.create_task(worker.run_once())
        await asyncio.wait_for(upstream.arrived.wait(), 3)
        fixture.expire()
        upstream.respond.set()
        self.assertTrue(await task)
        self.assert_unbound(fixture, "thread_dispatching", (0, 0))
        self.assertTrue(await fixture.worker().run_once())
        await self.assert_quarantined_after_rescan(fixture, (0, 0))

    async def test_delayed_success_is_fenced_with_and_without_new_owner(self):
        for takeover in (False, True):
            with self.subTest(takeover=takeover):
                fixture = self.fixture()
                worker = fixture.worker("delayed")
                upstream = worker.protocol._transport
                task = asyncio.create_task(worker.run_once())
                await asyncio.wait_for(upstream.arrived.wait(), 3)
                fixture.expire()
                newer = store.claim_recovery_job(fixture.path) if takeover else None
                if takeover:
                    self.assertEqual(newer["recovery_count"], 1)
                before = fixture.job()
                upstream.respond.set()
                self.assertTrue(await task)
                self.assert_unbound(fixture, "thread_dispatching", (1, 1))
                self.assertEqual(fixture.job(), before)
                if takeover:
                    await fixture.worker()._recover(newer, claim=newer.claim)
                else:
                    self.assertTrue(await fixture.worker().run_once())
                await self.assert_quarantined_after_rescan(fixture, (1, 1))

    async def test_renewal_failure_during_remote_request_leaves_ambiguity(self):
        fixture = self.fixture()
        worker = fixture.worker("delayed")
        worker.lease_renew_interval_seconds = 0.01
        upstream = worker.protocol._transport

        def fail_renewal(*_args, **_kwargs):
            raise sqlite3.OperationalError("fixture renewal failure")

        with patch.object(store, "renew_job_lease", fail_renewal):
            task = asyncio.create_task(worker.run_once())
            await asyncio.wait_for(upstream.arrived.wait(), 3)
            self.assertTrue(await asyncio.wait_for(task, 3))
        self.assert_unbound(fixture, "thread_dispatching", (1, 1))
        fixture.expire()
        self.assertTrue(await fixture.worker().run_once())
        await self.assert_quarantined_after_rescan(fixture, (1, 1))

    async def test_stale_owner_cannot_change_outcome_or_requeue(self):
        fixture = self.fixture()
        worker = fixture.worker("delayed_error")
        upstream = worker.protocol._transport
        task = asyncio.create_task(worker.run_once())
        await asyncio.wait_for(upstream.arrived.wait(), 3)
        job = fixture.job()
        old = store.JobClaim(job["id"], job["attempt_count"], job["recovery_count"])
        with self.assertRaisesRegex(store.CodexGenerationStoreError, "thread_send_unproven"):
            store.abandon_thread_attempt_and_requeue(fixture.path, job_id=fixture.id, claim=old)
        fixture.expire()
        newer = store.claim_recovery_job(fixture.path)
        before = fixture.job()
        with self.assertRaises(store.JobLeaseLost):
            store.abandon_thread_attempt_and_requeue(
                fixture.path, job_id=fixture.id, claim=old, confirmed_not_sent=True,
            )
        upstream.respond.set()
        self.assertTrue(await task)
        self.assertEqual(fixture.job(), before)
        self.assert_unbound(fixture, "thread_dispatching", (1, 1))
        await fixture.worker()._recover(newer, claim=newer.claim)
        await self.assert_quarantined_after_rescan(fixture, (1, 1))

    async def test_concurrent_recovery_and_max_attempts_preserve_quarantine(self):
        fixture = self.fixture()
        await self.subprocess(fixture, "before_bind")
        fixture.expire(at_max=True)
        self.assertIsNone(store.claim_next_job(fixture.path))
        with closing(store.connect_read_only(fixture.path)) as conn:
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM codex_generation_jobs"
            ).fetchone()[0], 1)
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = await asyncio.gather(*(
                asyncio.get_running_loop().run_in_executor(
                    pool, lambda: asyncio.run(fixture.worker().run_once())
                )
                for _ in range(4)
            ))
        self.assertEqual(results.count(True), 1)
        self.assertEqual(fixture.job()["recovery_count"], 1)
        self.assertEqual(fixture.job()["attempt_count"], 3)
        self.assertIsNone(store.claim_next_job(fixture.path))
        with self.assertRaisesRegex(store.CodexGenerationStoreError, "state_conflict"):
            store.abandon_thread_attempt_and_requeue(
                fixture.path, job_id=fixture.id, confirmed_not_sent=True,
            )
        await self.assert_quarantined_after_rescan(fixture, (1, 1))

    async def test_binding_commit_failure_rolls_back_both_rows(self):
        fixture = self.fixture()
        bind = binding.bind_first_thread_and_provider
        commit_attempted = []

        class FailingCommit(sqlite3.Connection):
            def execute(self, sql, parameters=()):
                if sql == "COMMIT":
                    commit_attempted.append(self.execute(
                        "SELECT status, thread_id FROM codex_generation_jobs WHERE id=?",
                        (fixture.id,),
                    ).fetchone()[:])
                    raise sqlite3.OperationalError("fixture binding commit failure")
                return super().execute(sql, parameters)

        def connect(path):
            conn = sqlite3.connect(path, isolation_level=None, factory=FailingCommit)
            conn.row_factory = sqlite3.Row
            return conn

        def fail_binding(*args, **kwargs):
            with patch.object(store, "connect", connect):
                return bind(*args, **kwargs)

        with patch.object(binding, "bind_first_thread_and_provider", fail_binding):
            self.assertTrue(await fixture.worker("success").run_once())
        self.assertEqual(commit_attempted, [("processing", "thr-1")])
        self.assert_unbound(fixture, "thread_dispatching", (1, 1))
        fixture.expire()
        await self.subprocess(fixture, "restart", expected=0)
        await self.assert_quarantined_after_rescan(fixture, (1, 1))

    async def test_bound_result_survives_exit_and_reclaim_without_new_thread(self):
        fixture = self.fixture()
        await self.subprocess(fixture, "after_bind")
        self.assert_bound(fixture)
        bound_session = fixture.session()
        fixture.expire()
        worker = fixture.worker()
        self.assertTrue(await worker.run_once())
        self.assertEqual(worker.turn_boundary, [(fixture.id, "thr-1")])
        self.assert_bound(fixture)
        self.assertEqual(fixture.session(), bound_session)


if __name__ == "__main__":
    child_run(Path(sys.argv[1]), sys.argv[2])
