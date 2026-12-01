import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from threading import Barrier, RLock
from types import SimpleNamespace
import unittest
from unittest import mock
import uuid
import httpx
from fastapi import FastAPI

from backend import codex_generation_store as store, web_message_versions as versions
from backend.codex_canary_controller import CodexCanaryController
from backend.codex_canary_loop_integration import CodexCanaryLoopIntegration
from backend.session_lifecycle_http_codex_retire import install_coordinator
from backend.session_lifecycle_native_codex_model import ModelCandidateError, ModelRequest
from backend.session_lifecycle_native_codex_retire import CodexRetireCoordinator, Origin, RetireError
from backend.tests.test_codex_canary_loop_integration import FakeLegacy
from backend.tests.test_session_lifecycle_native_codex_model import SESSION, STAMP, UPDATED, native_fixture
from backend.tests.test_web_message_versions import codex_fixture
from backend.web_codex_compaction import Compactions, CompactionError
from backend.web_session_delete import assert_codex_deletable, DELETE_REQUIRES_RETIREMENT
from backend.web_session_fork_routes import install as install_version_routes
from backend.web_session_provider_authority import WebSessionProviderAuthorityError

TABLE = store.RETIRE_RECEIPT_TABLE


def pin(path, session=SESSION):
    return store.pin_session(path, api_session=session, model="model-one", reasoning_effort="low",
                             model_provider="openai", persona_hash="a" * 64)


def controller(path, protocol=None):
    return CodexCanaryController(store_path=path, relay_db=path.parent / "relay.db", protocol=protocol,
                                 persona_loader=lambda: "test persona")


def fixture(path, *, install=False, provider=None):
    ctl = controller(path)
    runtime = SimpleNamespace(controller=ctl, generation_enabled=True, config=SimpleNamespace(store_path=path))
    integration = SimpleNamespace(runtime=runtime, _session_lock=RLock(),
                                  provider_for_session=provider or (lambda sid: "api" if sid == "api-test" else "codex"))
    coordinator = CodexRetireCoordinator(path, bytes(range(32)), integration)
    if install:
        install_coordinator(integration, coordinator)
    return coordinator


def prepare(coordinator, request_id="retire-1", source=None, *, session=SESSION, origin=Origin.PUBLIC, stamp=STAMP):
    source = coordinator.basis(session)["state_sha"] if source is None else source
    return coordinator.prepare(session, request_id, origin, source, stamp)


def sql(path, query, parameters=()):
    with closing(store.connect(path)) as conn:
        return [dict(row) for row in conn.execute(query, parameters)]


def compaction(path):
    compact = Compactions.__new__(Compactions)
    compact.path = path
    compact.initialized = False
    compact.usage_collector = None
    compact.initialize()
    sql(path, "UPDATE codex_sessions SET thread_id='thread-1',thread_attempt_id='attempt-1',cwd='/test'")
    return compact


def enqueue(path):
    return store.enqueue_job(path, api_session=SESSION, canonical_message_id=1, input_digest="a" * 64,
                             generation_id="generation-1", client_message_id="client-1",
                             callback_identity="callback-1")


def race(left, right, *, failures=(RetireError, store.CodexGenerationStoreError, CompactionError)):
    ready = Barrier(2)

    def run(action):
        ready.wait(timeout=5)
        try:
            return action()
        except failures as error:
            return error.category

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.submit(run, left), pool.submit(run, right)
        return first.result(timeout=10), second.result(timeout=10)


class NativeRetireTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "native.db"
        store.initialize(self.path)
        self.original = pin(self.path)
        self.af = fixture(self.path)

    def receipts(self):
        return sql(self.path, f"SELECT * FROM {TABLE} ORDER BY request_id")

    def assert_no_table(self):
        self.assertFalse(sql(self.path, "SELECT name FROM sqlite_master WHERE name=?", (TABLE,)))

    async def test_legacy_retire_is_monotone_and_hard_delete_requires_retirement(self):
        with self.assertRaisesRegex(WebSessionProviderAuthorityError, DELETE_REQUIRES_RETIREMENT):
            assert_codex_deletable(self.path, SESSION)
        retired = store.retire_session(self.path, api_session=SESSION)
        self.assertEqual(retired["status"], "retired")
        with mock.patch.object(store, "now_iso", return_value="2042-01-02T00:00:00+00:00"):
            self.assertEqual(store.retire_session(self.path, api_session=SESSION), retired)
        assert_codex_deletable(self.path, SESSION)
        self.assert_no_table()

    async def test_basis_read_only_and_exact_prepare_side_effects(self):
        before = self.path.read_bytes()
        basis = self.af.basis(SESSION)
        self.assertEqual(set(basis), {"ok", "schema", "session_id", "status", "state_sha"})
        self.assertEqual(self.path.read_bytes(), before)
        self.assert_no_table()
        with self.assertRaisesRegex(RetireError, "conflict"):
            prepare(self.af, source="0" * 64)
        self.assertEqual(self.path.read_bytes(), before)
        self.assert_no_table()
        evidence = prepare(self.af, source=basis["state_sha"])
        self.assertEqual(evidence["source_state_sha"], basis["state_sha"])
        self.assertEqual(store.get_session_readonly(self.path, SESSION), self.original)
        self.assertEqual(evidence["retired_at"], UPDATED)
        self.assertEqual(len(self.receipts()), 1)
        self.assertIsNone(self.af.execute(SESSION, "retire-1", Origin.PUBLIC, recover=True))
        self.assertEqual(self.receipts()[0]["state"], "prepared")

    async def test_busy_prepare_does_not_create_receipts_for_jobs_or_compaction(self):
        enqueue(self.path)
        jobs_basis = self.af.basis(SESSION)["state_sha"]
        with self.assertRaisesRegex(RetireError, "codex_generation_session_busy"):
            prepare(self.af, source=jobs_basis)
        self.assert_no_table()
        sql(self.path, "UPDATE codex_generation_jobs SET status='completed'")
        self.assertNotEqual(self.af.basis(SESSION)["state_sha"], jobs_basis)
        compact = compaction(self.path)
        compact.reserve(SESSION, {"request_id": str(uuid.uuid4())})
        with self.assertRaisesRegex(RetireError, "codex_generation_session_busy"):
            prepare(self.af)
        self.assert_no_table()

    async def test_basis_keeps_the_production_provider_lookup_read_only(self):
        ctl = controller(self.path)
        runtime = SimpleNamespace(controller=ctl, generation_enabled=True, config=SimpleNamespace(store_path=self.path))
        legacy = FakeLegacy()
        legacy.add_session(SESSION, "codex")
        integration = CodexCanaryLoopIntegration(legacy, runtime)
        af = CodexRetireCoordinator(self.path, bytes(range(32)), integration)
        before = self.path.read_bytes()
        with mock.patch.object(store, "connect", side_effect=AssertionError("writable native connection")):
            self.assertEqual(af.basis(SESSION)["status"], "active")
        self.assertEqual(self.path.read_bytes(), before)
        self.assert_no_table()

    async def test_distinct_request_inputs_and_origin_conflict(self):
        first = prepare(self.af)
        source = first["source_state_sha"]
        self.assertEqual(prepare(self.af, source=source), first)
        for change in (
            {"source": "1" * 64}, {"origin": Origin.ADMIN}, {"session": "codex-other"},
            {"stamp": "2026-11-29T01:02:04Z"},
        ):
            with self.subTest(change=change), self.assertRaisesRegex(RetireError, "conflict"):
                prepare(self.af, **dict({"source": source}, **change))
        with self.assertRaisesRegex(RetireError, "conflict"):
            self.af.execute(SESSION, "retire-1", Origin.ADMIN, recover=True)
        sql(self.path, "UPDATE codex_sessions SET model='other-model'")
        self.assertEqual(prepare(self.af, source=source), first)
        with self.assertRaisesRegex(RetireError, "conflict"):
            self.af.execute(SESSION, "retire-1", Origin.PUBLIC)

    async def test_commit_recovery_after_web_row_disappears_preserves_history(self):
        history = enqueue(self.path)
        sql(self.path, "UPDATE codex_generation_jobs SET status='completed'")
        first = prepare(self.af)
        source = first["source_state_sha"]
        committed = self.af.execute(SESSION, "retire-1", Origin.PUBLIC)
        self.assertEqual(committed["state"], "committed")
        before = self.path.read_bytes()
        row = store.get_session_readonly(self.path, SESSION)
        self.assertEqual(row, dict(self.original, status="retired", retired_at=UPDATED, updated_at=UPDATED))
        self.assertEqual(sql(self.path, "SELECT id,status FROM codex_generation_jobs"),
                         [{"id": history["id"], "status": "completed"}])
        restarted = fixture(self.path, provider=lambda sid: "api")
        self.assertEqual(restarted.execute(SESSION, "retire-1", Origin.PUBLIC, recover=True), committed)
        self.assertEqual(prepare(restarted, source=source), committed)
        self.assertEqual(self.path.read_bytes(), before)

    async def test_stale_thread_and_already_retired_reject_fresh_attempt(self):
        receipt = prepare(self.af)
        compaction(self.path)  # Bind a thread without creating a blocking compaction.
        with self.assertRaisesRegex(RetireError, "conflict"):
            self.af.execute(SESSION, receipt["request_id"], Origin.PUBLIC)
        store.retire_session(self.path, api_session=SESSION)
        before = self.path.read_bytes()
        with self.assertRaisesRegex(RetireError, "conflict"):
            prepare(self.af, "second-request", source=receipt["source_state_sha"])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(len(self.receipts()), 1)

    async def test_concurrent_distinct_requests_one_winner(self):
        prepare(self.af, "left")
        prepare(self.af, "right")
        other = fixture(self.path)
        outcomes = race(lambda: self.af.execute(SESSION, "left", Origin.PUBLIC),
                        lambda: other.execute(SESSION, "right", Origin.PUBLIC))
        self.assertEqual(sum(value == "conflict" for value in outcomes), 1)
        self.assertEqual(sorted(r["state"] for r in self.receipts()), ["committed", "prepared"])
        self.assertEqual(store.get_session_readonly(self.path, SESSION)["retired_at"], UPDATED)

    async def test_concurrent_same_request_returns_one_committed_receipt(self):
        prepare(self.af)
        other = fixture(self.path)
        left, right = race(lambda: self.af.execute(SESSION, "retire-1", Origin.PUBLIC),
                           lambda: other.execute(SESSION, "retire-1", Origin.PUBLIC))
        self.assertEqual(left["state"], "committed")
        self.assertEqual(left, right)
        self.assertEqual(len(self.receipts()), 1)

    async def test_generation_admission_races_retirement_on_real_sqlite(self):
        prepare(self.af)
        retirement, admission = race(lambda: self.af.execute(SESSION, "retire-1", Origin.PUBLIC),
                                     lambda: enqueue(self.path))
        if isinstance(admission, dict):
            self.assertEqual(retirement, "codex_generation_session_busy")
            self.assertEqual(self.receipts()[0]["state"], "prepared")
            self.assertEqual(store.get_session_readonly(self.path, SESSION)["status"], "active")
        else:
            self.assertEqual(admission, "codex_generation_session_not_pinned")
            self.assertEqual(retirement["state"], "committed")
            self.assertEqual(sql(self.path, "SELECT id FROM codex_generation_jobs"), [])

    async def test_compaction_reservation_races_retirement_on_real_sqlite(self):
        compact = compaction(self.path)
        prepare(self.af)
        retirement, reservation = race(
            lambda: self.af.execute(SESSION, "retire-1", Origin.PUBLIC),
            lambda: compact.reserve(SESSION, {"request_id": str(uuid.uuid4())}),
        )
        if isinstance(reservation, dict):
            self.assertEqual(retirement, "codex_generation_session_busy")
            self.assertEqual(self.receipts()[0]["state"], "prepared")
            self.assertEqual(store.get_session_readonly(self.path, SESSION)["status"], "active")
        else:
            self.assertEqual(reservation, "compaction_no_thread")
            self.assertEqual(retirement["state"], "committed")
            self.assertEqual(sql(self.path, "SELECT request_id FROM web_codex_compactions"), [])

    async def test_claim_cannot_remove_existing_blocker_during_retirement(self):
        prepare(self.af)
        enqueue(self.path)
        retirement, claimed = race(lambda: self.af.execute(SESSION, "retire-1", Origin.PUBLIC),
                                   lambda: store.claim_next_job(self.path))
        self.assertEqual(retirement, "codex_generation_session_busy")
        self.assertEqual(claimed["status"], "processing")
        self.assertEqual(self.receipts()[0]["state"], "prepared")
        self.assertEqual(store.get_session_readonly(self.path, SESSION)["status"], "active")

    async def test_ae_model_and_retire_cannot_both_mutate_original_state(self):
        for model_first in (True, False):
            with self.subTest(model_first=model_first):
                path = self.path.parent / f"race-{model_first}.db"
                store.initialize(path)
                pin(path)
                af = fixture(path)
                entered = asyncio.Event()
                resume = asyncio.Event()

                async def qualify_pause():
                    entered.set()
                    await asyncio.wait_for(resume.wait(), 5)

                calls = []
                model = native_fixture(path, calls, before_catalog=qualify_pause)
                model_req = ModelRequest.prepare(SESSION, "model-1", model.basis(SESSION)["state_sha"],
                                                 STAMP, {"model": "model-two"})
                model.prepare(model_req)
                prepare(af)
                pending = asyncio.create_task(model.execute(SESSION, "model-1"))
                await asyncio.wait_for(entered.wait(), 5)
                if model_first:
                    resume.set()
                    self.assertEqual((await pending)["state"], "committed")
                    with self.assertRaisesRegex(RetireError, "conflict"):
                        af.execute(SESSION, "retire-1", Origin.PUBLIC)
                else:
                    self.assertEqual(af.execute(SESSION, "retire-1", Origin.PUBLIC)["state"], "committed")
                    resume.set()
                    with self.assertRaisesRegex(ModelCandidateError, "conflict"):
                        await pending
                    self.assertEqual(store.get_session_readonly(path, SESSION)["model"], "model-one")
                self.assertEqual([call[0] for call in calls], ["account/read", "model/list"])
                store.initialize(path)  # AE and AF optional schemas coexist.

    async def test_receipt_tampering_fails_closed(self):
        original = prepare(self.af)
        self.af.execute(SESSION, "retire-1", Origin.PUBLIC)
        sealed = self.receipts()[0]
        for field, value in (
            ("origin", Origin.ADMIN), ("source_state_sha", "0" * 64), ("target_state_sha", "1" * 64),
            ("retired_at", "2040-01-02T00:00:00+00:00"), ("request_sha", "2" * 64), ("receipt_seal", "3" * 64),
        ):
            with self.subTest(field=field):
                sql(self.path, f"UPDATE {TABLE} SET {field}=?", (value,))
                for action in (
                    lambda: prepare(self.af, source=original["source_state_sha"]),
                    lambda: self.af.execute(SESSION, "retire-1", Origin.PUBLIC),
                    lambda: self.af.execute(SESSION, "retire-1", Origin.PUBLIC, recover=True),
                ):
                    with self.assertRaisesRegex(RetireError, "unavailable"):
                        action()
                sql(self.path, f"UPDATE {TABLE} SET {field}=?", (sealed[field],))
        sql(self.path, f"UPDATE {TABLE} SET state='prepared',committed_at=NULL,target_state_sha=NULL")
        with self.assertRaisesRegex(RetireError, "unavailable"):
            self.af.execute(SESSION, "retire-1", Origin.PUBLIC, recover=True)

    async def test_exact_auxiliary_schema_and_ae_core_schema(self):
        with closing(store.connect(self.path)) as conn:
            conn.execute(store.MODEL_RECEIPT_SQL)
        prepare(self.af)
        store.initialize(self.path)
        actual = sql(self.path, "SELECT sql FROM sqlite_master WHERE name=?", (store.MODEL_RECEIPT_TABLE,))
        self.assertEqual(actual[0]["sql"], store.MODEL_RECEIPT_SQL)
        for substitute in (
            lambda s: s.replace("request_sha TEXT", "request_sha BLOB"),
            lambda s: s.replace("PRIMARY KEY", "UNIQUE"),
            lambda s: s.replace("CHECK(version=1)", "CHECK(version>0)"),
            lambda s: s.replace("committed_at TEXT,", "").replace(" AND committed_at IS NULL", "").replace(
                " AND committed_at IS NOT NULL", ""
            ),
            lambda s: s.replace("committed_at TEXT,", "extra TEXT, committed_at TEXT,"),
        ):
            with closing(store.connect(self.path)) as conn:
                conn.execute(f"DROP TABLE {TABLE}")
                altered = substitute(store.RETIRE_RECEIPT_SQL)
                conn.execute(altered)
            with self.assertRaisesRegex(store.CodexGenerationStoreError, "schema_invalid"):
                store.initialize(self.path)
            with self.assertRaisesRegex(store.CodexGenerationStoreError, "schema_invalid"):
                self.af.basis(SESSION)
            self.assertEqual(sql(self.path, "SELECT sql FROM sqlite_master WHERE name=?", (TABLE,))[0]["sql"], altered)

    async def test_process_exit_rolls_back_or_recovers_exact_committed_receipt(self):
        prepare(self.af)
        for phase in ("row-update", "commit"):
            with self.subTest(phase=phase):
                result = await asyncio.to_thread(subprocess.run, [sys.executable, "-c", _CRASH, str(self.path), phase],
                                                 capture_output=True, text=True, timeout=20)
                self.assertEqual(result.returncode, 79, result.stderr)
                reopened = fixture(self.path)
                receipt = reopened.execute(SESSION, "retire-1", Origin.PUBLIC, recover=True)
                if phase == "row-update":
                    self.assertIsNone(receipt)
                    self.assertEqual(store.get_session_readonly(self.path, SESSION), self.original)
                    self.assertEqual(self.receipts()[0]["state"], "prepared")
                else:
                    self.assertEqual(receipt["retired_at"], UPDATED)
                    self.assertEqual(receipt["target_state_sha"], self.receipts()[0]["target_state_sha"])
                    before = self.path.read_bytes()
                    self.assertEqual(reopened.execute(SESSION, "retire-1", Origin.PUBLIC), receipt)
                    self.assertEqual(store.get_session_readonly(self.path, SESSION)["updated_at"], UPDATED)
                    self.assertEqual(self.path.read_bytes(), before)

    async def test_controller_and_publication_compensation_do_not_use_legacy_primitive(self):
        ctl = controller(self.path)
        runtime = SimpleNamespace(controller=ctl, generation_enabled=True, config=SimpleNamespace(store_path=self.path))
        legacy = FakeLegacy()
        integration = CodexCanaryLoopIntegration(legacy, runtime)
        af = CodexRetireCoordinator(self.path, bytes(range(32)), integration)
        install_coordinator(integration, af)

        async def fresh_pin(sid):
            return pin(self.path, sid)

        with mock.patch.object(ctl, "pin_session", side_effect=fresh_pin), \
             mock.patch.object(legacy, "save_config", side_effect=RuntimeError("original publish failure")), \
             mock.patch.object(store, "retire_session", side_effect=AssertionError("legacy bypass")) as legacy_writer:
            with self.assertRaisesRegex(RuntimeError, "original publish failure"):
                await integration.create_web_session(provider="codex", title="failed", session_id="failed-publish")
            retired = integration.retire_canary_session(SESSION)
            self.assertEqual(retired["status"], "retired")
            legacy_writer.assert_not_called()
        self.assertEqual({(row["api_session"], row["origin"], row["state"]) for row in self.receipts()},
                         {(SESSION, Origin.ADMIN, "committed"), ("failed-publish", Origin.COMPENSATION, "committed")})


class VersionGroupRetireTests(unittest.IsolatedAsyncioTestCase):
    setUp = codex_fixture.WebCodexForkTests.setUp
    rows = codex_fixture.WebCodexForkTests.rows
    fork = codex_fixture.WebCodexForkTests.fork

    async def test_group_partial_failure_retries_members_before_relay_delete(self):
        edge = versions.prepare(self.authority, "source", {**self.body, "mode": "regenerate"}, relay_db=self.relay)
        await self.fork(mode="regenerate")
        versions.finish(self.authority, edge["version_id"], relay_db=self.relay)
        member = edge["version_id"]
        af = fixture(self.db, provider=self.authority.provider_for_session)

        def fail_second(root, sid):
            if sid == "source":
                raise RetireError("codex_generation_session_busy")
            af.retire_group(root, sid)

        with mock.patch.object(store, "retire_session", side_effect=AssertionError("legacy bypass")):
            with self.assertRaisesRegex(RetireError, "busy"):
                versions.delete_versions(self.authority, "source", relay_db=self.relay, codex_store=self.db,
                                         codex_retire=fail_second)
            first = store.get_session_readonly(self.db, member)
            self.assertEqual(first["status"], "retired")
            self.assertTrue(self.rows("source"))
            self.assertTrue(self.rows(member))
            result = versions.delete_versions(self.authority, "source", relay_db=self.relay, codex_store=self.db,
                                              codex_retire=af.retire_group)
            self.assertEqual(set(result["deleted_ids"]), {"source", member})
        self.assertEqual(store.get_session_readonly(self.db, member), first)
        receipts = sql(self.db, f"SELECT api_session,origin FROM {TABLE}")
        self.assertEqual({(r["api_session"], r["origin"]) for r in receipts},
                         {("source", Origin.GROUP), (member, Origin.GROUP)})

    async def test_group_skips_member_with_public_retirement_receipt(self):
        edge = versions.prepare(self.authority, "source", {**self.body, "mode": "regenerate"}, relay_db=self.relay)
        await self.fork(mode="regenerate")
        versions.finish(self.authority, edge["version_id"], relay_db=self.relay)
        af = fixture(self.db, provider=self.authority.provider_for_session)
        member = edge["version_id"]
        prepare(af, session=member)
        public = af.execute(member, "retire-1", Origin.PUBLIC)
        versions.delete_versions(self.authority, "source", relay_db=self.relay, codex_store=self.db,
                                 codex_retire=af.retire_group)
        self.assertEqual(af.execute(member, "retire-1", Origin.PUBLIC, recover=True), public)
        self.assertEqual(sql(self.db, f"SELECT origin FROM {TABLE} WHERE api_session=?", (member,)),
                         [{"origin": Origin.PUBLIC}])
        self.assertEqual(store.get_session_readonly(self.db, member)["retired_at"], UPDATED)

    async def test_group_route_injects_the_installed_coordinator(self):
        from backend.tests.test_session_lifecycle_http_codex_model import BASE, INTERNAL, internal_auth

        self.runtime.controller = controller(self.db)
        lock = RLock()
        integration = SimpleNamespace(runtime=self.runtime, _session_lock=lock,
                                      provider_for_session=self.authority.provider_for_session)
        af = CodexRetireCoordinator(self.db, bytes(range(32)), integration)
        install_coordinator(integration, af)
        app = FastAPI()
        legacy = SimpleNamespace(RELAY_DB=self.relay, API_LOOP_INTERNAL_TOKEN=BASE,
                                 check_internal_auth=internal_auth)
        install_version_routes(app, legacy, self.authority, lock, runtime=self.runtime)
        with mock.patch.object(store, "retire_session", side_effect=AssertionError("legacy bypass")) as direct:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loop") as client:
                result = await client.delete("/loop/conversations/source", headers={INTERNAL: BASE})
            self.assertEqual(result.status_code, 200, result.text)
            direct.assert_not_called()
        self.assertEqual(sql(self.db, f"SELECT origin FROM {TABLE}"), [{"origin": Origin.GROUP}])


_CRASH = """
import asyncio
import os
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace
from unittest import mock
import httpx
from fastapi import FastAPI
from backend import session_lifecycle_http_codex_retire as af
from backend.tests.test_session_lifecycle_http_codex_model import BASE, INTERNAL, internal_auth
from backend.tests.test_session_lifecycle_native_codex_retire import SESSION, fixture

path, phase = Path(sys.argv[1]), sys.argv[2]
coordinator = fixture(path, install=True)
app = FastAPI()
legacy = SimpleNamespace(API_LOOP_INTERNAL_TOKEN=BASE, check_internal_auth=internal_auth)
af.install_loop(app, legacy, coordinator.integration, None)
connect = sqlite3.connect

class CrashConnection(sqlite3.Connection):
    def execute(self, sql, params=()):
        result = super().execute(sql, params)
        if (phase == "row-update" and sql.startswith("UPDATE codex_sessions")
                or phase == "commit" and sql == "COMMIT"):
            os._exit(79)
        return result

def crash_connect(*args, **kwargs):
    return connect(*args, factory=CrashConnection, **kwargs)

async def act():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loop") as client:
        result = await client.post(af.LOOP_PATH.format(session_id=SESSION),
            headers={INTERNAL: af.candidate_internal_token(BASE), af.PROTOCOL_HEADER: af.PROTOCOL,
                     "X-GM02-Phase": "execute", "Idempotency-Key": "retire-1", af.ORIGIN_HEADER: af.Origin.PUBLIC})
        raise RuntimeError(f"response received unexpectedly: {result.status_code} {result.text}")

with mock.patch.object(sqlite3, "connect", crash_connect):
    asyncio.run(act())
"""
