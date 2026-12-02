"""Regression tests for the Native automatic completion boundary."""

from contextlib import closing
import sqlite3
import unittest
from unittest.mock import patch

from backend import codex_completion_ceiling as ceiling
from backend import codex_generation_store as store
from backend.codex_generation_progress import ReplyProgress
from backend.codex_generation_streaming import GenerationControls
from backend.session_lifecycle_runtime_store_observation import RuntimeStoreReader
from backend.tests import test_gm_02akr_bound_turn_snapshot as akr
from backend.tests.test_codex_turn_dispatch_ambiguity import TURN


LATEST = dict(akr.ANSWER, id="latest-answer", text="true final")
OLDER = dict(akr.ANSWER, id="early-answer", text="superseded answer")


def full_history(*items, status="completed", cursor=None):
    bound = akr.turn(status, items=(akr.USER_ITEM, *items))
    return akr.history(dict(bound, itemsView="full"), cursor=cursor)


class NativeCompletionCeilingTests(unittest.IsolatedAsyncioTestCase):
    setUp = akr.SnapshotFences.setUp
    emit = akr.SnapshotFences.emit
    read = akr.SnapshotFences.read
    wait = akr.SnapshotFences.wait
    child = akr.SnapshotFences.child
    check_observation = akr.SnapshotFences.check

    def check(self, realtime, reads, status):
        self.check_observation(realtime, reads, status)
        with closing(store.connect_read_only(self.fixture.path)) as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM codex_generation_jobs WHERE status IN ('callback_pending','completed') "
                "OR assistant_message_id IS NOT NULL"
            ).fetchone()[0], 0)

        decision = RuntimeStoreReader(enabled=True, native=self.fixture.path).observe_codex(
            self.session["api_session"], self.fixture.job()["canonical_message_id"],
        )
        self.assertEqual(decision.switch_decision, "denied_consumption_unavailable")
        self.assertIsNone(decision.handoff_success)

    def reject_pending(self):
        with self.assertRaisesRegex(store.CodexGenerationStoreError, store.BOUND_SNAPSHOT_UNVERIFIED):
            store.mark_callback_pending(self.fixture.path, job_id=self.fixture.id, turn_id=TURN)

    async def observe(self, page, expected=akr.HELD):
        self.upstream.response = page
        await self.read()
        self.reject_pending()
        self.check(0, 1, expected)

    async def test_c1_missing_latest_answer_with_full_terminal_and_null_cursor(self):
        complete = full_history(OLDER, LATEST)["initialTurnsPage"]
        truncated = full_history(OLDER)
        page = truncated["initialTurnsPage"]
        bound = page["data"][0]
        self.assertEqual((bound["status"], bound["itemsView"], page["nextCursor"]), ("completed", "full", None))
        self.assertEqual(complete["data"][0]["items"], [akr.USER_ITEM, OLDER, LATEST])
        self.assertEqual(bound["items"], [akr.USER_ITEM, OLDER])
        await self.observe(truncated)

    async def test_completed_alone(self):
        await self.observe(akr.history(akr.turn(items=(akr.USER_ITEM,))))

    async def test_full_terminal_and_null_cursor_without_final_item(self):
        await self.observe(full_history())

    async def test_multiple_final_answers(self):
        await self.observe(full_history(OLDER, LATEST))

    async def test_final_item_in_current_page(self):
        await self.observe(full_history(LATEST, status="inProgress", cursor="more"), akr.INITIAL)

    async def test_terminal_notification_alone(self):
        self.upstream.response = akr.history()
        await self.emit("turn/completed")
        await self.wait()
        self.check(1, 1, akr.INITIAL)

    async def test_complete_looking_realtime_is_advisory(self):
        self.upstream.response = akr.history()
        await self.emit("turn/started", "item/agentMessage/delta", "item/completed", "turn/completed")
        await self.wait()
        self.check(4, 1, akr.INITIAL)

    async def test_gap_and_reconnect(self):
        self.upstream.response = akr.history()
        await self.emit("turn/started")
        self.epoch += 1
        await self.emit("turn/completed")
        await self.wait()
        self.check(2, 1, akr.INITIAL)

    async def test_ready_realtime_without_usable_records(self):
        await self.observe({"coverage": "ready", "data": []}, akr.INITIAL)

    async def test_timeline_terminal_without_bound_resume(self):
        await self.observe(full_history(OLDER)["initialTurnsPage"], akr.INITIAL)

    async def test_repeated_missing_final_snapshot_and_worker_restart(self):
        self.upstream.response = full_history(OLDER)
        with patch.object(store, "record_reconciled_turn", side_effect=sqlite3.OperationalError("fixture")):
            await self.read()
        await self.read()
        await self.child("restart")
        self.check(0, 2, akr.HELD)

    async def test_recovery_and_direct_completion_on_legacy_callback_pending(self):
        self.fixture.sql("UPDATE codex_generation_jobs SET status='callback_pending'")
        before = self.fixture.job()
        for claim in (None, self.claim):
            with self.assertRaisesRegex(store.CodexGenerationStoreError, ceiling.ERROR_CATEGORY):
                store.mark_completed(self.fixture.path, job_id=self.fixture.id, assistant_message_id=90, claim=claim)
            self.assertEqual(self.fixture.job(), before)
        controls = GenerationControls(self.fixture.path, self.upstream, ReplyProgress())
        observed = controls.status(self.session["api_session"])["generation"]
        self.assertEqual(observed["status"], "dispatch_uncertain")
        self.assertFalse(observed["terminal"])
        self.assertIsNone(observed["assistant_message_id"])
        self.assertEqual(observed["completion"], {
            "status": ceiling.BLOCKED_BY_UPSTREAM_CAPABILITY,
            "evidence": "unavailable",
            "manual_reconciliation_required": True,
        })
        self.fixture.expire()
        self.assertTrue(await akr.worker(self.fixture, self.upstream).run_once())
        self.assertFalse(await akr.worker(self.fixture, self.upstream).run_once())
        self.check(0, 0, akr.HELD)

    async def test_expiry_and_takeover_fence_legacy_recovery_writer(self):
        self.fixture.sql("UPDATE codex_generation_jobs SET status='callback_pending'")
        self.fixture.expire()
        for takeover in (False, True):
            if takeover:
                self.assertIsNotNone(store.claim_recovery_job(self.fixture.path))
            before = self.fixture.job()
            with self.assertRaises(store.JobLeaseLost):
                store.park_legacy_callback_pending(
                    self.fixture.path, job_id=self.fixture.id, turn_id=TURN,
                    expected_session=self.session, claim=self.claim,
                )
            with self.assertRaises(store.JobLeaseLost):
                store.mark_completed(self.fixture.path, job_id=self.fixture.id, assistant_message_id=90, claim=self.claim)
            self.assertEqual(self.fixture.job(), before)
        self.assertEqual(self.fixture.counts(), (0, 0, 0, 0, 0, 0, 0))
        self.assertEqual(self.fixture.session(), self.session)


class VersionQualificationTests(unittest.TestCase):
    def test_akv_negative_versions_and_unknown_builds(self):
        for version in ("0.160.0", "0.161.0", "0.171.0", "0.173.0", "999.0.0", None):
            with self.subTest(version=version):
                self.assertIs(ceiling.version_qualification(version), ceiling.VersionQualification.NOT_QUALIFIED)
                with self.assertRaises(ceiling.NativeAutomaticCompletionBlocked) as blocked:
                    ceiling.require_native_automatic_completion(version)
                self.assertIs(blocked.exception.qualification, ceiling.VersionQualification.NOT_QUALIFIED)

    def test_revalidation_qualification_cannot_unlock_writers(self):
        with patch.object(ceiling, "version_qualification", return_value=ceiling.VersionQualification.QUALIFIED_FOR_REVALIDATION):
            with self.assertRaises(ceiling.NativeAutomaticCompletionBlocked) as blocked:
                ceiling.require_native_automatic_completion("999.0.0")
            self.assertIs(blocked.exception.qualification, ceiling.VersionQualification.QUALIFIED_FOR_REVALIDATION)
