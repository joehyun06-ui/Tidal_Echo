"""AK's partial identity and ownership coverage on an already-bound turn."""

import asyncio
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from backend import codex_generation_store as store
from backend.codex_app_server_shared_transport import CodexSharedAppServerRuntime, CodexSharedTransportConfig
from backend.codex_generation_live_reliability import (
    ReliableCodexGenerationWorker,
    RichGenerationNotification,
)
from backend.codex_generation_protocol import CodexProcessActivityGate
from backend.codex_generation_worker import CodexGenerationEventInbox
from backend.tests.test_codex_turn_dispatch_ambiguity import Fixture, PERSONA, SID, THREAD, TURN


class BoundTurnFences(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.fixture = Fixture(Path(root.name))
        self.native = self.fixture.path
        self.upstream = self.fixture.root / "fake-app-server.sqlite"
        self.claimed = store.claim_next_job(self.native)
        self.session = self.fixture.session()
        basis = store.TurnDispatchBasis.freeze(
            self.claimed, self.session, input_digest=self.claimed["input_digest"],
        )
        store.begin_turn_dispatch(self.native, claim=self.claimed.claim, job_id=self.claimed["id"], basis=basis)
        store.record_turn_started(
            self.native, claim=self.claimed.claim, job_id=self.claimed["id"], turn_id=TURN, basis=basis,
        )
        with self.connect_upstream() as db:
            db.executescript("""
                CREATE TABLE observed (
                    id INTEGER PRIMARY KEY, thread_id TEXT, turn_id TEXT, epoch INTEGER,
                    answer TEXT, delivered INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE epochs (epoch INTEGER PRIMARY KEY);
                INSERT INTO epochs VALUES (1);
            """)
        self.inbox = CodexGenerationEventInbox(current_epoch=self.epoch)
        self.delivery = []

    def connect_upstream(self):
        return closing(sqlite3.connect(self.upstream, isolation_level=None))

    def epoch(self):
        with self.connect_upstream() as db:
            return db.execute("SELECT max(epoch) FROM epochs").fetchone()[0]

    def reconnect(self):
        with self.connect_upstream() as db:
            db.execute("INSERT INTO epochs VALUES (?)", (self.epoch() + 1,))

    async def emit(self, *, thread=THREAD, turn=TURN, answer="observed"):
        epoch = self.epoch()
        with self.connect_upstream() as db:
            row = db.execute("INSERT INTO observed(thread_id,turn_id,epoch,answer) VALUES (?,?,?,?)",
                             (thread, turn, epoch, answer)).lastrowid
        event = RichGenerationNotification(
            "turn/completed", thread, turn, True, turn_status="completed",
            final_answer=answer, connection_epoch=epoch,
        )
        await self.inbox.on_event(event)
        with self.connect_upstream() as db:
            db.execute("UPDATE observed SET delivered=delivered+1 WHERE id=?", (row,))
        return event

    def worker(self, protocol=None):
        async def deliver(job, answer, usage):
            self.delivery.append(answer)

        worker = ReliableCodexGenerationWorker(
            store_path=self.native, protocol=protocol, activity_gate=CodexProcessActivityGate(),
            canonical_message_loader=lambda job: self.fail("AK must not enter dispatch"),
            persona_loader=lambda: PERSONA, completion_callback=deliver, event_inbox=self.inbox,
            turn_timeout_seconds=0.5,
        )
        return worker

    async def asyncTearDown(self):
        # The fixture's start-request and allocation counters survive independently.
        self.assertEqual(self.fixture.counts()[:4], (0, 0, 0, 0))

    async def test_live_waiter_excludes_other_thread_turn_and_old_epoch(self):
        await self.emit(answer="previous epoch")
        self.reconnect()
        await self.emit(thread="wrong-thread", answer="different thread")
        await self.emit(turn="wrong-turn", answer="different turn")
        await self.emit(thread="", answer="missing thread")
        await self.emit(answer="matches bound turn")
        worker = self.worker()
        with patch.object(worker, "_observe_terminal", wraps=worker._observe_terminal) as observed:
            await worker._await_or_recover_terminal(
                self.fixture.id, TURN, self.session, PERSONA, claim=self.claimed.claim,
            )
        self.assertEqual(observed.call_count, 1)
        self.assertEqual(observed.call_args.args[1].final_answer, "matches bound turn")
        self.assertEqual(self.delivery, [])
        self.assertEqual(self.fixture.job()["status"], "in_progress")
        with self.connect_upstream() as db:
            self.assertEqual(db.execute("SELECT count(*),sum(delivered) FROM observed").fetchone(), (5, 5))

    async def test_epoch_change_during_waiter_cleanup_prevents_promotion(self):
        before = self.fixture.job()
        await self.emit()
        discard = self.inbox.discard

        async def disconnect(turn):
            await discard(turn)
            self.reconnect()

        with patch.object(self.inbox, "discard", disconnect):
            await self.worker()._await_or_recover_terminal(
                self.fixture.id, TURN, self.session, PERSONA, claim=self.claimed.claim,
            )
        self.assertEqual(self.fixture.job(), before)
        self.assertEqual(self.delivery, [])

    async def test_later_scope_cannot_relabel_old_process_notification(self):
        root = self.fixture.root
        runtime = CodexSharedAppServerRuntime(
            CodexSharedTransportConfig(True, root / "home", root / "workspace", 1),
        )
        received = []

        async def handler(method, params):
            received.append(runtime.connection_epoch)
            runtime._connection_epoch += 1

        for _ in range(2):
            runtime.scope(methods=frozenset(), notifications=frozenset({"turn/completed"}), handler=handler)
        await runtime._dispatch_notification("turn/completed", {})
        self.assertEqual(received, [0])

    async def test_stale_session_thread_or_turn_cannot_promote_a_terminal_observation(self):
        for change in ("session", "thread", "turn", "unbound"):
            with self.subTest(change=change):
                authoritative_session = dict(self.session)
                if change == "session":
                    authoritative_session["api_session"] = "wrong-session"
                if change == "thread":
                    self.fixture.sql("UPDATE codex_sessions SET thread_id='changed-thread' WHERE api_session=?", (SID,))
                if change == "unbound":
                    self.fixture.sql("UPDATE codex_generation_jobs SET turn_id=NULL")
                event = await self.emit(turn="wrong-turn" if change == "turn" else TURN)
                before = self.fixture.job()
                with self.assertRaises(store.JobLeaseLost):
                    self.worker()._observe_terminal(
                        self.fixture.id, event, authoritative_session, claim=self.claimed.claim,
                    )
                self.assertEqual(self.fixture.job(), before)
                self.fixture.sql("UPDATE codex_sessions SET thread_id=? WHERE api_session=?", (THREAD, SID))
        self.assertEqual(self.delivery, [])

    async def test_duplicate_native_binding_has_no_single_event_owner(self):
        mid = 2
        source = self.claimed
        second = store.enqueue_job(
            self.native, api_session=SID, generation_id="generation-2",
            client_message_id="client-2", callback_identity="callback-2", canonical_message_id=mid,
            input_digest=source["input_digest"],
        )
        self.fixture.sql(
            "UPDATE codex_generation_jobs SET turn_id=? WHERE id=?", (TURN, second["id"]),
        )
        event = await self.emit()
        with self.assertRaises(store.JobLeaseLost):
            self.worker()._observe_terminal(
                self.fixture.id, event, self.session, claim=source.claim,
            )
        self.assertEqual(self.fixture.job()["status"], "in_progress")
        self.assertEqual(store.get_job(self.native, second["id"])["status"], "queued")
        self.assertEqual(self.delivery, [])

    async def test_old_generation_after_expiry_and_takeover_cannot_promote(self):
        event = await self.emit()
        self.fixture.expire()
        for takeover in (False, True):
            with self.subTest(takeover=takeover):
                if takeover:
                    self.assertIsNotNone(store.claim_recovery_job(self.native))
                before = self.fixture.job()
                with self.assertRaises(store.JobLeaseLost):
                    self.worker()._observe_terminal(
                        self.fixture.id, event, self.session, claim=self.claimed.claim,
                    )
                self.assertEqual(self.fixture.job(), before)
        self.assertEqual(self.delivery, [])

    async def test_late_resume_page_after_renewal_failure_cannot_promote(self):
        observed = asyncio.Event()
        base = self

        class LateHistory:
            async def resume_thread(self, **_args):
                with base.connect_upstream() as db:
                    db.execute("INSERT INTO calls VALUES ('thread/resume')")
                observed.set()
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    return {"data": [{
                        "id": TURN, "status": "completed",
                        "items": [{"type": "userMessage", "clientId": "client-1"},
                                  {"type": "agentMessage", "phase": "finalAnswer", "text": "delayed"}],
                    }]}

        worker = self.worker(LateHistory())

        async def failed_renewal(_claim):
            await observed.wait()
            raise store.JobLeaseLost()

        async def recover(job, *, claim):
            await worker._observe_bound_turn_history(job["id"], self.session, PERSONA, claim=claim)

        before = self.fixture.job()
        with patch.object(worker, "_heartbeat", failed_renewal):
            await worker._run_with_lease(self.claimed, recover)
        self.assertEqual(self.fixture.job(), before)
        self.assertGreater(before["lease_until"], store.now_iso())
        self.assertEqual(self.delivery, [])
        self.assertEqual(self.fixture.counts()[-1], 1)
