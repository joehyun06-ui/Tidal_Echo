"""Fault-injection through the real turn protocol, worker and native store."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from backend import codex_generation_store as store
from backend.codex_generation_live_reliability import ReliableCodexGenerationWorker
from backend.codex_generation_protocol import (
    CodexGenerationConfig,
    CodexGenerationError,
    CodexGenerationProtocol,
    CodexProcessActivityGate,
    CodexTurnStartNotSent,
    GenerationNotification,
    input_digest,
)
from backend.codex_generation_runtime import CodexGenerationRuntime
from backend.codex_generation_runtime_config import CodexGenerationRuntimeConfig
from backend.deployment_config import CodexControlConfig


SID, THREAD, TURN = "api-turn-fixture", "thr-fixture", "turn-1"
INPUT, PERSONA = "fixture prompt", "fixture persona"
HARD_EXIT = 74


def stop_process(*_args, **_kwargs):
    os._exit(HARD_EXIT)


class DurableUpstream:
    def __init__(self, root, scenario):
        self.path = root / "fake-app-server.sqlite"
        self.scenario = scenario
        self.inbox = None
        self.arrived = asyncio.Event()
        self.release = asyncio.Event()
        self.before_return = None

    async def emit(self, *, terminal=False, thread=THREAD, turn=TURN):
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.execute("INSERT INTO events VALUES (?,?,?)", (thread, turn, terminal))
            if terminal:
                db.execute("UPDATE turns SET completed=1 WHERE turn_id=? AND thread_id=?", (turn, thread))
        if self.inbox is not None:
            await self.inbox.on_event(GenerationNotification(
                "turn/completed" if terminal else "turn/started", thread, turn, terminal,
            ))

    async def request(self, method, params):
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.execute("INSERT INTO calls VALUES (?)", (method,))
            if method == "thread/start":
                db.execute("INSERT INTO threads VALUES ('unexpected-new-thread')")
                raise AssertionError("AJ must use the pre-bound fixture thread")
            if method == "thread/resume":
                return {
                    "thread": {"id": THREAD, "historyMode": "paginated"},
                    "initialTurnsPage": {"data": [{
                        "id": TURN, "status": "completed",
                        "items": [{"type": "userMessage", "clientId": "client-1"},
                                  {"type": "agentMessage", "phase": "finalAnswer", "text": "fixture answer"}],
                    }]},
                }
            if method == "thread/unsubscribe":
                return {}
            if method == "account/read":
                return {"account": {"type": "chatgpt", "planType": "plus"}}
            if method == "model/list":
                return {"data": [{"model": "fixture-model", "isDefault": True}]}
            if method != "turn/start":
                raise AssertionError(f"unexpected RPC {method}")
            if self.scenario == "before_remote_create":
                stop_process()
            if self.scenario == "reset":
                raise ConnectionResetError("fixture reset")
            self.assert_request(params)
            serial = db.execute("SELECT count(*) FROM turns").fetchone()[0] + 1
            turn = f"turn-{serial}"
            db.execute("INSERT INTO turns VALUES (?,?,?,?,0)",
                       (turn, params["threadId"], params["clientUserMessageId"], input_digest(INPUT)))

        if self.scenario in {"event_before_ack", "event_ack_lost", "completed_ack_lost"}:
            await self.emit(terminal=self.scenario == "completed_ack_lost", turn=turn)
        if self.scenario == "ack_lost_exit":
            stop_process()
        if self.scenario in {"timeout", "event_ack_lost", "completed_ack_lost"}:
            raise TimeoutError("fixture lost acknowledgement")
        if self.scenario == "rejection":
            raise CodexGenerationError("codex_generation_model_unavailable")
        if self.scenario == "false_no_send":
            raise CodexTurnStartNotSent("fixture false proof after transport")
        if self.scenario == "malformed":
            return {"turn": {"status": "inProgress"}}
        if self.scenario in {"delayed_ack", "renewal_failed"}:
            self.arrived.set()
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                if self.scenario != "renewal_failed":
                    raise
                # Model a transport returning an ACK while cancellation is unwinding.
        if self.before_return is not None:
            self.before_return()
        return {"turn": {
            "id": turn, "status": "inProgress",
            "threadId": "other-thread" if self.scenario == "wrong_thread" else THREAD,
            "clientUserMessageId": "other-client" if self.scenario == "wrong_request" else "client-1",
        }}

    @staticmethod
    def assert_request(params):
        assert params == {
            "threadId": THREAD, "input": [{"type": "text", "text": INPUT}],
            "clientUserMessageId": "client-1", "model": "fixture-model",
            "environments": [], "effort": "high",
        }


class TurnWorker(ReliableCodexGenerationWorker):
    """Stop at the completion boundary, after the production ACK write."""

    def __init__(self, root, upstream, *, enabled=True, text=INPUT):
        self.callbacks = []
        self.bound_waits = []
        super().__init__(
            store_path=root / "native.sqlite",
            protocol=CodexGenerationProtocol(CodexGenerationConfig(enabled, root / "workspace"), upstream),
            activity_gate=CodexProcessActivityGate(),
            persona_loader=lambda: PERSONA,
            canonical_message_loader=lambda _job: text,
            completion_callback=self.complete,
        )
        upstream.inbox = self.event_inbox
        self.upstream = upstream

    def complete(self, job, answer, usage):
        self.callbacks.append((job["turn_id"], answer))
        return 42

    async def _await_or_recover_terminal(self, job_id, turn_id, session, persona, *, claim):
        row = store.get_job(self.store_path, job_id)
        if row["turn_id"] != turn_id or row["status"] != "in_progress":
            raise AssertionError("events reached a waiter before native ACK binding")
        self.bound_waits.append(turn_id)
        if self.upstream.scenario == "after_bind":
            stop_process()


class Fixture:
    def __init__(self, root):
        self.root = root
        self.path = root / "native.sqlite"
        with closing(sqlite3.connect(root / "fake-app-server.sqlite", isolation_level=None)) as db:
            db.executescript("""
                CREATE TABLE calls (method TEXT NOT NULL);
                CREATE TABLE threads (thread_id TEXT PRIMARY KEY);
                CREATE TABLE turns (turn_id TEXT PRIMARY KEY, thread_id TEXT, client_id TEXT,
                                    input_digest TEXT, completed INTEGER);
                CREATE TABLE events (thread_id TEXT, turn_id TEXT, terminal INTEGER);
            """)
        store.initialize(self.path)
        store.pin_session(
            self.path, api_session=SID, model="fixture-model", model_provider="openai",
            reasoning_effort="high", persona_hash=input_digest(PERSONA),
        )
        self.sql("UPDATE codex_sessions SET thread_id=?,thread_attempt_id='thread-attempt',cwd=?",
                 (THREAD, str(root / "workspace")))
        self.source = self.session()
        self.id = store.enqueue_job(
            self.path, api_session=SID, canonical_message_id=1, input_digest=input_digest(INPUT),
            generation_id="generation-1", client_message_id="client-1", callback_identity="callback-1",
        )["id"]

    def worker(self, scenario="send", **kwargs):
        return TurnWorker(self.root, DurableUpstream(self.root, scenario), **kwargs)

    def sql(self, sql, args=()):
        with closing(store.connect(self.path)) as db:
            db.execute(sql, args)

    def expire(self):
        self.sql("UPDATE codex_generation_jobs SET lease_until='2000-01-01T00:00:00+00:00'")

    def job(self):
        return store.get_job(self.path, self.id)

    def session(self):
        return store.get_session_readonly(self.path, SID)

    def counts(self):
        with closing(sqlite3.connect(self.root / "fake-app-server.sqlite")) as db:
            return db.execute("""
                SELECT (SELECT count(*) FROM calls WHERE method='thread/start'),
                       (SELECT count(*) FROM threads),
                       (SELECT count(*) FROM calls WHERE method='turn/start'),
                       (SELECT count(*) FROM turns),
                       (SELECT count(*) FROM events),
                       (SELECT count(*) FROM turns WHERE completed=1),
                       (SELECT count(*) FROM calls WHERE method='thread/resume')
            """).fetchone()

    def turns(self):
        with closing(sqlite3.connect(self.root / "fake-app-server.sqlite")) as db:
            return db.execute("SELECT * FROM turns ORDER BY turn_id").fetchall()


def child(root, scenario):
    worker = TurnWorker(root, DurableUpstream(root, scenario))
    fail_point = {
        "before_intent": "begin_turn_dispatch",
        "before_transport": "assert_turn_dispatch",
        "before_bind": "record_turn_started",
    }.get(scenario)
    if fail_point is None:
        asyncio.run(worker.run_once())
    else:
        with patch.object(store, fail_point, stop_process):
            asyncio.run(worker.run_once())


class TurnDispatchAmbiguityTest(unittest.IsolatedAsyncioTestCase):
    def fixture(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        return Fixture(Path(temp.name))

    async def subprocess(self, fixture, scenario, expected=HARD_EXIT):
        result = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-m", "backend.tests.test_codex_turn_dispatch_ambiguity",
             str(fixture.root), scenario],
            capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(result.returncode, expected, result.stderr)

    def assert_evidence(self, f, status, calls, creates, *, events=0, completed=0,
                        turn=None, resumes=0, session=None):
        self.assertEqual(f.counts(), (0, 0, calls, creates, events, completed, resumes))
        self.assertEqual(f.turns(), [(TURN, THREAD, "client-1", input_digest(INPUT), completed)] if creates else [])
        job = f.job()
        self.assertEqual((job["status"], job["thread_id"], job["turn_id"]), (status, THREAD, turn))
        self.assertEqual(f.session(), f.source if session is None else session)

    async def assert_quarantined(self, f, calls, creates, *, events=0, completed=0, recover=True, session=None):
        if recover:
            f.expire()
            self.assertTrue(await f.worker().run_once())
        self.assert_evidence(f, "dispatch_uncertain", calls, creates, events=events, completed=completed,
                             session=session)
        parked = f.job()
        self.assertEqual(parked["error_category"], store.TURN_START_UNCERTAIN)
        self.assertIsNone(parked["assistant_message_id"])
        self.assertIsNone(parked["lease_until"])
        for _ in range(2):
            self.assertFalse(await f.worker().run_once())
            self.assertIsNone(store.claim_next_job(f.path, max_attempts=1))
        await self.subprocess(f, "rescan", expected=0)
        self.assertEqual(f.job(), parked)
        self.assert_evidence(f, "dispatch_uncertain", calls, creates, events=events, completed=completed,
                             session=session)

    async def test_hard_exit_before_intent_allows_first_send(self):
        f = self.fixture()
        await self.subprocess(f, "before_intent")
        self.assert_evidence(f, "processing", 0, 0)
        self.assertFalse(await f.worker().run_once())
        f.expire()
        await self.subprocess(f, "first_send", expected=0)
        self.assert_evidence(f, "in_progress", 1, 1, turn=TURN)

    async def test_hard_exit_windows_leave_durable_ambiguity(self):
        for scenario, calls, creates in (
            ("before_transport", 0, 0),
            ("before_remote_create", 1, 0),
            ("ack_lost_exit", 1, 1),
            ("before_bind", 1, 1),
        ):
            with self.subTest(scenario=scenario):
                f = self.fixture()
                await self.subprocess(f, scenario)
                self.assert_evidence(f, "turn_dispatching", calls, creates)
                self.assertFalse(await f.worker().run_once())
                await self.assert_quarantined(f, calls, creates)

    async def test_hard_exit_after_bind_holds_the_same_turn_only(self):
        f = self.fixture()
        await self.subprocess(f, "after_bind")
        self.assert_evidence(f, "in_progress", 1, 1, turn=TURN)
        upstream = DurableUpstream(f.root, "bound_recovery")
        await upstream.emit(terminal=True)
        f.expire()
        worker = f.worker()
        self.assertTrue(await worker.run_once())
        self.assertEqual(worker.callbacks, [])
        self.assertEqual(f.job()["error_category"], store.BOUND_SNAPSHOT_UNVERIFIED)
        self.assert_evidence(f, "dispatch_uncertain", 1, 1, events=1, completed=1, turn=TURN, resumes=1)
        self.assertFalse(await f.worker().run_once())

    async def test_proven_preflight_failure_has_no_send(self):
        f = self.fixture()
        self.assertTrue(await f.worker(enabled=False).run_once())
        self.assert_evidence(f, "failed", 0, 0)
        self.assertEqual(f.job()["error_category"], "codex_generation_disabled")

    async def test_post_transport_errors_never_grant_safe_requeue(self):
        for scenario in ("timeout", "reset", "rejection", "malformed", "false_no_send",
                         "wrong_thread", "wrong_request"):
            with self.subTest(scenario=scenario):
                f = self.fixture()
                self.assertTrue(await f.worker(scenario).run_once())
                await self.assert_quarantined(f, 1, int(scenario != "reset"), recover=False)

    async def test_event_before_ack_is_observation_only(self):
        f = self.fixture()
        worker = f.worker("event_before_ack")

        def before_ack():
            self.assert_evidence(f, "turn_dispatching", 1, 1, events=1)
            self.assertEqual(worker.callbacks, [])
            self.assertEqual(worker.bound_waits, [])

        worker.upstream.before_return = before_ack
        self.assertTrue(await worker.run_once())
        self.assert_evidence(f, "in_progress", 1, 1, events=1, turn=TURN)
        self.assertEqual(worker.bound_waits, [TURN])
        self.assertEqual(worker.callbacks, [])

    async def test_event_and_remote_completion_cannot_supply_missing_ack(self):
        for terminal in (False, True):
            with self.subTest(terminal=terminal):
                f = self.fixture()
                worker = f.worker("completed_ack_lost" if terminal else "event_ack_lost")
                self.assertTrue(await worker.run_once())
                await self.assert_quarantined(f, 1, 1, events=1, completed=int(terminal), recover=False)
                self.assertEqual(worker.bound_waits + worker.callbacks, [])

    async def test_late_ack_and_event_cannot_bind_with_or_without_takeover(self):
        for takeover in (False, True):
            with self.subTest(takeover=takeover):
                f = self.fixture()
                worker = f.worker("delayed_ack")
                work = asyncio.create_task(worker.run_once())
                await asyncio.wait_for(worker.upstream.arrived.wait(), 3)
                f.expire()
                if takeover:
                    self.assertTrue(await f.worker().run_once())
                old_result = f.job()
                await worker.upstream.emit(terminal=True)
                worker.upstream.release.set()
                self.assertTrue(await asyncio.wait_for(work, 3))
                self.assertEqual(f.job(), old_result)
                self.assertEqual(worker.callbacks + worker.bound_waits, [])
                await self.assert_quarantined(f, 1, 1, events=1, completed=1, recover=not takeover)

    async def test_renewal_failure_discards_ack_even_with_unexpired_sql_lease(self):
        f = self.fixture()
        worker = f.worker("renewal_failed")
        worker.lease_renew_interval_seconds = 0.02

        def renew_failed(*_args, **_kwargs):
            raise store.JobLeaseLost()

        with patch.object(store, "renew_job_lease", renew_failed):
            self.assertTrue(await asyncio.wait_for(worker.run_once(), 3))
        self.assertGreater(f.job()["lease_until"], store.now_iso())
        self.assert_evidence(f, "turn_dispatching", 1, 1)
        self.assertEqual(worker.bound_waits, [])
        await self.assert_quarantined(f, 1, 1)

    async def test_binding_commit_failure_rolls_back_and_quarantines(self):
        f = self.fixture()
        record = store.record_turn_started
        original_connect = store.connect
        commits = []

        class Fault(sqlite3.Connection):
            def execute(self, sql, parameters=()):
                if sql == "COMMIT":
                    commits.append(self.execute("SELECT turn_id FROM codex_generation_jobs").fetchone()[0])
                    raise sqlite3.OperationalError("fixture binding commit failed")
                return super().execute(sql, parameters)

        def connect(path):
            db = sqlite3.connect(path, isolation_level=None, factory=Fault)
            db.row_factory = sqlite3.Row
            return db

        def fault_binding(*args, **kwargs):
            with patch.object(store, "connect", connect):
                return record(*args, **kwargs)

        with patch.object(store, "record_turn_started", fault_binding):
            self.assertTrue(await f.worker().run_once())
        self.assertIs(store.connect, original_connect)
        self.assertEqual(commits, [TURN])
        self.assert_evidence(f, "turn_dispatching", 1, 1)
        await self.assert_quarantined(f, 1, 1)

    async def test_snapshot_drift_at_input_and_at_ack(self):
        f = self.fixture()
        self.assertTrue(await f.worker(text="different input").run_once())
        self.assert_evidence(f, "failed", 0, 0)
        self.assertEqual(f.job()["error_category"], "codex_generation_input_contract_changed")

        for change in ("input", "model", "thread"):
            with self.subTest(change=change):
                f = self.fixture()
                worker = f.worker()
                sql, args = {
                    "input": ("UPDATE codex_generation_jobs SET input_digest=?", ("a" * 64,)),
                    "model": ("UPDATE codex_sessions SET model='stale-model'", ()),
                    "thread": ("UPDATE codex_sessions SET thread_id='stale-thread'", ()),
                }[change]
                worker.upstream.before_return = lambda: f.sql(sql, args)
                self.assertTrue(await worker.run_once())
                expected = dict(f.source)
                if change == "model":
                    expected["model"] = "stale-model"
                if change == "thread":
                    expected["thread_id"] = "stale-thread"
                await self.assert_quarantined(f, 1, 1, recover=False, session=expected)

    async def test_preexisting_job_thread_mismatch_stops_before_intent(self):
        f = self.fixture()
        f.sql("UPDATE codex_generation_jobs SET thread_id='stale-job-thread'")
        self.assertTrue(await f.worker().run_once())
        self.assertEqual(f.job()["status"], "failed")
        self.assertEqual(f.job()["error_category"], "codex_generation_turn_basis_changed")
        self.assertEqual((f.job()["thread_id"], f.job()["turn_id"]), ("stale-job-thread", None))
        self.assertEqual(f.counts(), (0, 0, 0, 0, 0, 0, 0))
        self.assertEqual(f.session(), f.source)

    async def test_multiple_recovery_workers_max_attempts_and_legacy_writers(self):
        f = self.fixture()
        await self.subprocess(f, "before_bind")
        f.sql("UPDATE codex_generation_jobs SET attempt_count=3")
        f.expire()
        self.assertIsNone(store.claim_next_job(f.path))
        results = await asyncio.gather(*(
            asyncio.to_thread(lambda: asyncio.run(f.worker().run_once())) for _ in range(4)
        ))
        self.assertEqual(results.count(True), 1)
        self.assertEqual(f.job()["recovery_count"], 1)
        for mutation, kwargs in (
            (store.requeue_after_verified_turn_absent, {}),
            (store.record_reconciled_turn, {"turn_id": TURN, "status": "completed"}),
            (store.mark_callback_pending, {"turn_id": TURN}),
        ):
            with self.subTest(mutation=mutation.__name__):
                with self.assertRaises(store.CodexGenerationStoreError):
                    mutation(f.path, job_id=f.id, **kwargs)
        await self.assert_quarantined(f, 1, 1, recover=False)

    async def test_service_restart_legacy_unbound_markers_stay_quarantined(self):
        f = self.fixture()
        await self.subprocess(f, "before_bind")
        f.sql("UPDATE codex_generation_jobs SET status='dispatch_uncertain',error_category='codex_dispatch_uncertain'")

        async def service():
            worker = f.worker()
            config = worker.protocol.config
            async def close_upstream():
                pass
            runtime = CodexGenerationRuntime(
                control_config=CodexControlConfig(False, f.root / "home", f.root / "workspace", 10),
                generation_config=CodexGenerationRuntimeConfig(config, f.path, 0.05, f.root),
                relay_db=f.root / "relay.sqlite", persona_loader=lambda: PERSONA,
                completion_callback=worker.complete,
                _foundation=SimpleNamespace(
                    generation=worker.protocol, activity_gate=worker.activity_gate, close=close_upstream,
                ),
            )
            await runtime.start()
            try:
                await asyncio.sleep(0.12)
                self.assertTrue(runtime.worker_healthy(), runtime.worker_exception())
            finally:
                await runtime.close()

        before = f.job()
        await service()
        self.assertEqual(f.job(), before)
        f.expire()
        await service()
        parked = f.job()
        await service()
        self.assertEqual(f.job(), parked)
        await self.assert_quarantined(f, 1, 1, recover=False)

    async def test_ai_thread_ambiguity_does_not_enter_turn_dispatch(self):
        for status in ("thread_dispatching", "dispatch_uncertain"):
            with self.subTest(status=status):
                f = self.fixture()
                f.sql("UPDATE codex_sessions SET thread_id=NULL,thread_attempt_id=NULL,cwd=NULL")
                f.sql("UPDATE codex_generation_jobs SET status=?,thread_id=NULL,error_category=?",
                      (status, store.THREAD_START_UNCERTAIN if status == "dispatch_uncertain" else None))
                before = f.session()
                self.assertEqual(await f.worker().run_once(), status == "thread_dispatching")
                self.assertEqual(f.job()["error_category"], store.THREAD_START_UNCERTAIN)
                self.assertEqual((f.job()["thread_id"], f.job()["turn_id"]), (None, None))
                self.assertFalse(await f.worker().run_once())
                self.assertEqual(f.counts(), (0, 0, 0, 0, 0, 0, 0))
                self.assertEqual(f.session(), before)


if __name__ == "__main__":
    child(Path(sys.argv[1]), sys.argv[2])
