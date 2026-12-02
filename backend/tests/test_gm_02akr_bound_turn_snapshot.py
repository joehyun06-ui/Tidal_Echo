"""Fail-closed cases for already-bound turns on the fixed upstream contract."""

import asyncio
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from backend import codex_generation_store as store
from backend.codex_generation_live_reliability import (
    ReliableCodexGenerationWorker,
    RichGenerationNotification,
)
from backend.codex_generation_protocol import (
    CodexGenerationConfig,
    CodexGenerationProtocol,
    CodexProcessActivityGate,
    GenerationNotification,
)
from backend.codex_generation_worker import CodexGenerationEventInbox, CodexGenerationWorker
from backend.tests.test_codex_turn_dispatch_ambiguity import Fixture, PERSONA, THREAD, TURN

INITIAL = "in_progress"
HELD = "dispatch_uncertain"
USER_ITEM = {"type": "userMessage", "clientId": "client-1", "id": "user-1"}
ANSWER = {"type": "agentMessage", "phase": "final_answer", "text": "fixture final", "id": "answer-1"}


def turn(status="completed", *, turn_id=TURN, items=(USER_ITEM, ANSWER)):
    return {"id": turn_id, "status": status, "items": list(items)}


def history(*turns, thread_id=THREAD, cursor=None):
    return {
        "thread": {"id": thread_id, "historyMode": "paginated"},
        "initialTurnsPage": {"data": list(turns), "nextCursor": cursor},
    }


class Observations:
    def __init__(self, root, response):
        self.path = root / "fake-app-server.sqlite"
        self.response = response
        self.before_return = None

    async def request(self, method, params):
        with closing(sqlite3.connect(self.path, isolation_level=None)) as conn:
            conn.execute("INSERT INTO calls VALUES (?)", (method,))
            if method == "thread/start":
                conn.execute("INSERT INTO threads VALUES ('unexpected-thread')")
            if method == "turn/start":
                conn.execute("INSERT INTO turns VALUES ('unexpected-turn',?,?,?,0)", (THREAD, "", ""))
        if method != "thread/resume":
            raise AssertionError(f"Unexpected bound-turn RPC: {method}")
        if params["threadId"] != THREAD:
            raise AssertionError("Expected the bound thread")
        if self.before_return is not None:
            await self.before_return()
        return self.response


def worker(fixture, upstream, *, inbox=None, kind=ReliableCodexGenerationWorker):
    def reject_call(method):
        def reject(*args, **kwargs):
            with closing(sqlite3.connect(upstream.path, isolation_level=None)) as conn:
                conn.execute("INSERT INTO calls VALUES (?)", (method,))
            raise AssertionError(f"Unexpected bound-turn operation: {method}")
        return reject
    return kind(
        store_path=fixture.path,
        protocol=CodexGenerationProtocol(CodexGenerationConfig(True, fixture.root / "workspace"), upstream),
        activity_gate=CodexProcessActivityGate(),
        persona_loader=lambda: PERSONA,
        canonical_message_loader=reject_call("canonical/input"),
        completion_callback=reject_call("relay/callback"),
        event_inbox=inbox,
        turn_timeout_seconds=0.02,
    )


def run_child(root, action):
    fixture = Fixture.__new__(Fixture)
    fixture.root, fixture.path = root, root / "native.sqlite"

    def exit_before_write(*args, **kwargs):
        os._exit(74)

    run = worker(fixture, Observations(root, history(turn())))
    if action == "restart":
        store.initialize(fixture.path)
        if asyncio.run(run.run_once()):
            raise AssertionError("The service reclaimed an already-held job")
        return
    with patch.object(store, "record_reconciled_turn", exit_before_write):
        asyncio.run(run.run_once())


class SnapshotFences(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.fixture = Fixture(Path(root.name))
        self.session = self.fixture.session()
        self.claim = store.claim_next_job(self.fixture.path).claim
        job = self.fixture.job()
        basis = store.TurnDispatchBasis.freeze(job, self.session, input_digest=job["input_digest"])
        store.begin_turn_dispatch(self.fixture.path, claim=self.claim, job_id=job["id"], basis=basis)
        store.record_turn_started(self.fixture.path, claim=self.claim, job_id=job["id"], turn_id=TURN, basis=basis)
        self.upstream = Observations(self.fixture.root, history(turn()))
        self.epoch = 1
        self.inbox = CodexGenerationEventInbox(current_epoch=lambda: self.epoch)

    async def emit(self, *methods):
        for method in methods:
            with closing(sqlite3.connect(self.upstream.path, isolation_level=None)) as conn:
                conn.execute("INSERT INTO events VALUES (?,?,?)", (THREAD, TURN, method == "turn/completed"))
            if method == "turn/completed":
                event = RichGenerationNotification(
                    method, THREAD, TURN, True, turn_status="completed",
                    final_answer="advisory text", connection_epoch=self.epoch,
                )
            else:
                event = GenerationNotification(method, THREAD, TURN, False, connection_epoch=self.epoch)
            await self.inbox.on_event(event)

    async def wait(self, kind=ReliableCodexGenerationWorker):
        run = worker(self.fixture, self.upstream, inbox=self.inbox, kind=kind)
        await run._await_or_recover_terminal(
            self.fixture.id, TURN, self.session, PERSONA, claim=self.claim,
        )

    async def read(self, claim=None):
        run = worker(self.fixture, self.upstream)
        await run._observe_bound_turn_history(
            self.fixture.id, self.session, PERSONA, claim=claim or self.claim,
        )

    def check(self, realtime, reads, status):
        self.assertEqual(self.fixture.counts(), (0, 0, 0, 0, realtime, 0, reads))
        with closing(sqlite3.connect(self.upstream.path)) as conn:
            extra = conn.execute("SELECT method FROM calls WHERE method<>'thread/resume'").fetchall()
        self.assertEqual(extra, [])
        self.assertEqual(self.fixture.session(), self.session)
        self.assertEqual(self.session["status"], "active")
        job = self.fixture.job()
        self.assertEqual((job["status"], job["thread_id"], job["turn_id"]), (status, THREAD, TURN))
        self.assertIsNone(job["assistant_message_id"])
        if status == HELD:
            self.assertEqual(job["error_category"], store.BOUND_SNAPSHOT_UNVERIFIED)
            self.assertIsNone(job["lease_until"])

    async def test_01_complete_realtime(self):
        await self.emit("turn/started", "item/agentMessage/delta", "item/completed", "turn/completed")
        await self.wait(CodexGenerationWorker)
        self.check(4, 1, HELD)

    async def test_02_missing_delta(self):
        await self.emit("turn/started", "item/completed", "turn/completed")
        await self.wait()
        self.check(3, 1, HELD)

    async def test_03_stream_silent(self):
        await self.wait()
        self.check(0, 1, HELD)

    async def test_04_duplicates(self):
        await self.emit("item/agentMessage/delta", "item/agentMessage/delta", "turn/completed", "turn/completed")
        await self.wait()
        self.check(4, 1, HELD)

    async def test_05_out_of_order(self):
        await self.emit("item/completed", "turn/started", "turn/completed", "item/agentMessage/delta")
        await self.wait()
        self.check(4, 1, HELD)

    async def test_06_early_terminal(self):
        self.upstream.response = history(turn("inProgress"))
        await self.emit("turn/completed")
        await self.wait()
        self.check(1, 1, INITIAL)

    async def test_07_nonterminal_history(self):
        self.upstream.response = history(turn("inProgress"))
        await self.read()
        self.check(0, 1, INITIAL)

    async def test_08_terminal_without_final_item(self):
        self.upstream.response = history(turn(items=(USER_ITEM,)))
        await self.read()
        self.check(0, 1, HELD)

    async def test_09_terminal_with_final_item(self):
        await self.read()
        self.check(0, 1, HELD)
        with self.assertRaisesRegex(store.CodexGenerationStoreError, store.BOUND_SNAPSHOT_UNVERIFIED):
            store.mark_callback_pending(self.fixture.path, job_id=self.fixture.id, turn_id=TURN)

    async def test_10_same_snapshot_twice(self):
        # Two identical reads without committing a hold cannot establish authority.
        original = store.record_reconciled_turn
        with patch.object(store, "record_reconciled_turn", side_effect=sqlite3.OperationalError("fixture")):
            await self.read()
        self.assertIs(store.record_reconciled_turn, original)
        await self.read()
        self.check(0, 2, HELD)

    async def test_11_same_identity_conflicting_payload(self):
        with patch.object(store, "record_reconciled_turn", side_effect=sqlite3.OperationalError("fixture")):
            await self.read()
        self.upstream.response = history(turn(items=(USER_ITEM, {**ANSWER, "text": "other payload"})))
        await self.read()
        self.check(0, 2, HELD)

    async def test_12_bound_turn_missing_from_first_page(self):
        self.upstream.response = history(turn(turn_id="later-turn", items=(ANSWER,)), cursor="more")
        await self.read()
        self.check(0, 1, INITIAL)

    async def test_13_item_order_in_history_changes(self):
        with patch.object(store, "record_reconciled_turn", side_effect=sqlite3.OperationalError("fixture")):
            await self.read()
        self.upstream.response = history(turn(items=(ANSWER, USER_ITEM)))
        await self.read()
        self.check(0, 2, HELD)

    async def test_14_later_turn_items_cannot_complete_bound_turn(self):
        self.upstream.response = history(turn(items=(USER_ITEM,)), turn(turn_id="later-turn", items=(ANSWER,)))
        await self.read()
        self.check(0, 1, HELD)

    async def test_15_wrong_thread(self):
        self.upstream.response = history(turn(), thread_id="other-thread")
        await self.read()
        self.check(0, 1, INITIAL)

    async def test_16_wrong_turn(self):
        self.upstream.response = history(turn(turn_id="other-turn"))
        await self.read()
        self.check(0, 1, INITIAL)

    async def test_17_wrong_claim(self):
        stale = store.JobClaim(self.claim.job_id, self.claim.attempt_count, self.claim.recovery_count + 1)
        with self.assertRaises(store.JobLeaseLost):
            await self.read(stale)
        self.check(0, 0, INITIAL)

    async def test_18_lease_expires_before_write(self):
        async def expire():
            self.fixture.expire()
        self.upstream.before_return = expire
        with self.assertRaises(store.JobLeaseLost):
            await self.read()
        self.check(0, 1, INITIAL)

    async def test_19_takeover_during_read(self):
        async def takeover():
            self.fixture.expire()
            self.assertIsNotNone(store.claim_recovery_job(self.fixture.path))
        self.upstream.before_return = takeover
        with self.assertRaises(store.JobLeaseLost):
            await self.read()
        self.check(0, 1, INITIAL)

    async def child(self, action, expected=0):
        process = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-m", "backend.tests.test_gm_02akr_bound_turn_snapshot", str(self.fixture.root), action],
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(process.returncode, expected, process.stderr)

    async def test_20_process_exits_before_hold(self):
        self.fixture.expire()
        await self.child("crash", expected=74)
        self.check(0, 1, INITIAL)

    async def commit_fault(self, *, committed):
        persist = store.record_reconciled_turn
        commits = []

        class Connection(sqlite3.Connection):
            def execute(self, sql, parameters=()):
                if sql == "COMMIT":
                    commits.append(sql)
                    if committed:
                        super().execute(sql, parameters)
                    raise sqlite3.OperationalError("fixture hold commit outcome")
                return super().execute(sql, parameters)

        def connect(path):
            conn = sqlite3.connect(path, isolation_level=None, factory=Connection)
            conn.row_factory = sqlite3.Row
            return conn

        def persist_with_fault(*args, **kwargs):
            with patch.object(store, "connect", connect):
                return persist(*args, **kwargs)

        with patch.object(store, "record_reconciled_turn", persist_with_fault):
            await self.read()
        self.assertEqual(commits, ["COMMIT"])

    async def test_21_commit_fails(self):
        await self.commit_fault(committed=False)
        self.check(0, 1, INITIAL)

    async def test_22_commit_ack_lost(self):
        await self.commit_fault(committed=True)
        self.assertFalse(await worker(self.fixture, self.upstream).run_once())
        self.check(0, 1, HELD)

    async def test_23_worker_restart(self):
        await self.read()
        await self.child("restart")
        self.check(0, 1, HELD)

    async def test_24_four_workers_read_before_commit(self):
        ready = asyncio.Barrier(4)

        async def on_read():
            await ready.wait()

        self.upstream.before_return = on_read
        results = await asyncio.gather(*(self.read() for _ in range(4)), return_exceptions=True)
        self.assertEqual(results.count(None), 1)
        self.assertEqual(sum(isinstance(result, store.JobLeaseLost) for result in results), 3)
        self.check(0, 4, HELD)

    async def test_25_notification_and_unverified_history(self):
        self.upstream.response = history()
        await self.emit("turn/completed")
        await self.wait()
        self.check(1, 1, INITIAL)

    async def test_reconnect_discards_old_epoch_and_accepts_current_observation(self):
        await self.emit("turn/completed")
        self.epoch += 1
        await self.emit("turn/completed")
        await self.wait()
        self.check(2, 1, HELD)

    async def test_old_callback_pending_row_cannot_retry_callback(self):
        self.fixture.sql("UPDATE codex_generation_jobs SET status='callback_pending'")
        self.fixture.expire()
        self.assertTrue(await worker(self.fixture, self.upstream).run_once())
        self.check(0, 1, HELD)

    async def test_session_binding_rechecked_at_write(self):
        async def change_session():
            self.fixture.sql("UPDATE codex_sessions SET thread_id='replacement-thread'")
        self.upstream.before_return = change_session
        with self.assertRaises(store.JobLeaseLost):
            await self.read()
        self.assertEqual(self.fixture.session()["thread_id"], "replacement-thread")
        self.assertEqual(self.fixture.job()["status"], INITIAL)
        self.assertEqual(self.fixture.counts(), (0, 0, 0, 0, 0, 0, 1))

    async def test_after_hold_notifications_and_payload_changes_have_no_writer(self):
        await self.read()
        before = self.fixture.job()
        await self.emit("turn/completed", "turn/completed")
        await self.read()
        self.upstream.response = history(turn(items=(USER_ITEM, {**ANSWER, "text": "changed"})))
        await self.read()
        self.assertEqual(self.fixture.job(), before)
        self.check(2, 1, HELD)


if __name__ == "__main__":
    run_child(Path(sys.argv[1]), sys.argv[2])
