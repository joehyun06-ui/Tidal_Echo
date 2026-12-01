import asyncio
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from threading import RLock
from types import SimpleNamespace
import unittest
from unittest import mock

from fastapi import HTTPException

from backend import codex_generation_store as store
from backend.codex_generation_protocol import (
    CodexGenerationConfig, CodexGenerationError, CodexGenerationProtocol, CodexProcessActivityGate,
    ModelSelection,
)
from backend.codex_session_model import save_selection
from backend.session_lifecycle_native_codex_model import (
    CodexSessionModelFixture, ModelCandidateError, ModelRequest, state_sha,
)

SESSION = "codex-native-test"
STAMP = "2026-11-29T01:02:03.004Z"
UPDATED = "2026-11-29T01:02:03.004000+00:00"
NEXT_STAMP = "2026-11-29T01:02:04Z"
TABLE = store.MODEL_RECEIPT_TABLE


def native_fixture(path, calls, *, principal="operator", before_catalog=None):
    async def rpc(method, params):
        calls.append((method, params))
        if method == "account/read":
            return {"account": {"type": "chatgpt"}}
        if method == "model/list":
            if before_catalog is not None:
                await before_catalog()
            return {"data": [
                {"model": model, "displayName": model, "defaultReasoningEffort": "low",
                 "supportedReasoningEfforts": [{"reasoningEffort": "low"}, {"reasoningEffort": "high"}]}
                for model in ("model-two", "model-three")
            ]}
        raise AssertionError(f"unexpected RPC {method}")

    generation = CodexGenerationProtocol(CodexGenerationConfig(True, path.parent), SimpleNamespace(request=rpc))
    runtime = SimpleNamespace(
        generation_enabled=True, config=SimpleNamespace(store_path=path),
        foundation=SimpleNamespace(activity_gate=CodexProcessActivityGate(), generation=generation),
    )
    integration = SimpleNamespace(
        _session_lock=RLock(), provider_for_session=lambda sid: "api" if sid == "api-test" else "codex",
    )
    return CodexSessionModelFixture(path, bytes(range(32)), principal, "fixture-auth", runtime, integration)


class NativeModelTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "native.db"
        store.initialize(self.path)
        self.initial = store.pin_session(
            self.path, api_session=SESSION, model="model-one", model_provider="openai",
            reasoning_effort="high", persona_hash="a" * 64,
        )
        self.calls = []
        self.fixture = native_fixture(self.path, self.calls)

    def command(self, *, key="request-1", source=None, created=STAMP, body=None, sid=SESSION):
        if source is None:
            source = self.fixture.basis(SESSION)["state_sha"]
        return ModelRequest.prepare(sid, key, source, created, {"model": "model-two"} if body is None else body)

    def sql(self, statement, args=()):
        with closing(store.connect(self.path)) as conn:
            return conn.execute(statement, args).fetchall()

    def table_exists(self):
        return bool(self.sql("SELECT 1 FROM sqlite_master WHERE name=?", (TABLE,)))

    async def test_basis_and_prepare_write_only_the_receipt(self):
        before = self.path.read_bytes()
        basis = self.fixture.basis(SESSION)
        self.assertEqual(basis["state_sha"], state_sha(self.initial))
        self.assertNotEqual(state_sha(None), state_sha(dict(self.initial, status="retired")))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.calls, [])
        command = self.command(source=basis["state_sha"])
        receipt = self.fixture.prepare(command)
        self.assertEqual(receipt, command.prepared_receipt())
        self.assertEqual(store.get_session(self.path, SESSION), self.initial)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM codex_generation_jobs")[0][0], 0)
        self.assertEqual(self.sql(f"SELECT COUNT(*) FROM {TABLE}")[0][0], 1)
        self.assertEqual(self.calls, [])
        store.initialize(self.path)
        self.assertEqual(store.SCHEMA_VERSION, 1)

    async def test_stale_or_busy_prepare_never_creates_aux_table(self):
        with self.assertRaisesRegex(ModelCandidateError, "conflict"):
            self.fixture.prepare(self.command(source="0" * 64))
        self.assertFalse(self.table_exists())
        command = self.command()
        async with self.fixture.runtime.foundation.activity_gate.generation():
            with self.assertRaisesRegex(ModelCandidateError, "codex_generation_busy"):
                self.fixture.prepare(command)
        self.assertFalse(self.table_exists())
        self.enqueue()
        with self.assertRaises(HTTPException) as error:
            self.fixture.prepare(command)
        self.assertEqual(error.exception.detail, "codex_generation_busy")
        self.assertFalse(self.table_exists())
        self.assertEqual(self.calls, [])

    async def test_exact_prepare_retry_after_drift_and_changed_request_conflicts(self):
        command = self.command()
        prepared = self.fixture.prepare(command)
        store.retire_session(self.path, api_session=SESSION)
        self.assertEqual(self.fixture.prepare(command), prepared)
        changes = [
            {"body": {"model": "model-three"}},
            {"body": {"model": "model-two", "reasoning_effort": None}},
            {"body": {"model": "model-two", "reasoning_effort": "low"}},
            {"created": NEXT_STAMP},
            {"sid": "another-session"},
            {"source": "f" * 64},
        ]
        for change in changes:
            with self.subTest(change=change), self.assertRaisesRegex(ModelCandidateError, "conflict"):
                self.fixture.prepare(self.command(**dict({"source": command.source_state_sha}, **change)))
        self.assertEqual(self.calls, [])

    def enqueue(self):
        store.enqueue_job(
            self.path, api_session=SESSION, canonical_message_id=1, input_digest="c" * 64,
            generation_id="generation-1", client_message_id="client-1", callback_identity="callback-1",
        )

    async def test_execute_qualifies_read_only_and_preserves_default_effort(self):
        command = self.command()
        self.fixture.prepare(command)
        receipt = await self.fixture.execute(SESSION, command.request_id)
        expected = dict(self.initial, model="model-two", reasoning_effort="low", updated_at=UPDATED)
        self.assertEqual(store.get_session(self.path, SESSION), expected)
        self.assertEqual(receipt["target_state_sha"], state_sha(expected))
        self.assertEqual(receipt["qualified_reasoning_effort"], "low")
        self.assertEqual(receipt["state"], "committed")
        self.assertEqual([method for method, _ in self.calls], ["account/read", "model/list"])
        self.assertEqual(self.calls[0][1], {"refreshToken": False})
        self.assertEqual(self.fixture.prepare(command), receipt)

    async def test_qualification_rejection_leaves_receipt_prepared(self):
        for n, body in enumerate(({"model": "not-in-catalog"},
                                  {"model": "model-two", "reasoning_effort": "not-in-catalog"})):
            command = self.command(key=f"request-{n}", body=body)
            self.fixture.prepare(command)
            with self.assertRaises(CodexGenerationError):
                await self.fixture.execute(SESSION, command.request_id)
            self.assertIsNone(await self.fixture.execute(SESSION, command.request_id, recover=True))
        self.assertEqual(store.get_session(self.path, SESSION), self.initial)

    async def test_prepared_and_missing_recover_leave_database_bytes_unchanged(self):
        before = self.path.read_bytes()
        self.assertIsNone(await self.fixture.execute(SESSION, "request-missing", recover=True))
        self.assertEqual(self.path.read_bytes(), before)
        command = self.command()
        self.fixture.prepare(command)
        before = self.path.read_bytes()
        self.assertIsNone(await self.fixture.execute(SESSION, command.request_id, recover=True))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.calls, [])

    async def test_stale_model_thread_persona_and_retirement_conflict(self):
        mutations = [
            ("model=?, updated_at=?", ("other", NEXT_STAMP)),
            ("thread_attempt_id=?,thread_id=?,cwd=?", ("attempt-native", "thread-native", "/tmp")),
            ("persona_hash=?", ("d" * 64,)),
            ("status='retired',retired_at=?", (NEXT_STAMP,)),
        ]
        for n, (sql, params) in enumerate(mutations):
            command = self.command(key=f"request-{n}")
            self.fixture.prepare(command)
            self.sql(f"UPDATE codex_sessions SET {sql}", params)
            with self.subTest(change=sql), self.assertRaisesRegex(ModelCandidateError, "conflict"):
                await self.fixture.execute(SESSION, command.request_id)
            self.assertIsNone(await self.fixture.execute(SESSION, command.request_id, recover=True))
        self.assertEqual(self.calls, [])

    async def test_busy_jobs_and_compaction_between_qualification_and_commit(self):
        for pending in (self.enqueue, self.add_compaction):
            with self.subTest(pending=pending.__name__):
                async def register_busy():
                    pending()
                fixture = native_fixture(self.path, self.calls, before_catalog=register_busy)
                command = self.command(key=pending.__name__)
                fixture.prepare(command)
                with self.assertRaises(HTTPException) as error:
                    await fixture.execute(SESSION, command.request_id)
                self.assertEqual(error.exception.detail, "codex_generation_busy")
                self.assertIsNone(await fixture.execute(SESSION, command.request_id, recover=True))
                self.assertEqual(store.get_session(self.path, SESSION), self.initial)
                self.sql("DELETE FROM codex_generation_jobs")

    def add_compaction(self):
        from backend.web_codex_compaction import Compactions
        Compactions.initialize(SimpleNamespace(path=self.path, initialized=False))
        columns = {row["name"] for row in self.sql("PRAGMA table_info(web_codex_compactions)")}
        self.assertIn("session_id", columns)
        self.assertIn("status", columns)
        self.sql(
            "INSERT INTO web_codex_compactions(request_id,session_id,thread_id,status,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?)",
            ("compaction-1", SESSION, "thread-compact", "dispatching", STAMP, STAMP),
        )

    async def test_historical_replay_preserves_later_native_selection(self):
        old = self.command()
        self.fixture.prepare(old)
        committed = await self.fixture.execute(SESSION, old.request_id)
        new = self.command(key="request-2", created=NEXT_STAMP, body={"model": "model-three"})
        self.fixture.prepare(new)
        await self.fixture.execute(SESSION, new.request_id)
        before = self.path.read_bytes()
        calls = list(self.calls)
        for recover in (False, True):
            self.assertEqual(await self.fixture.execute(SESSION, old.request_id, recover=recover), committed)
        self.assertEqual(store.get_session(self.path, SESSION)["model"], "model-three")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.calls, calls)

    async def test_concurrent_receipts_serialize_native_cas(self):
        for same in (False, True):
            arrived = 0
            ready = asyncio.Event()

            async def meet():
                nonlocal arrived
                arrived += 1
                if arrived == 2:
                    ready.set()
                await asyncio.wait_for(ready.wait(), 5)

            fixture = native_fixture(self.path, self.calls, before_catalog=meet)
            first = self.command(key=f"race-{same}", created=NEXT_STAMP if same else STAMP,
                                 body={"model": "model-three" if same else "model-two"})
            second = first if same else self.command(key="race-other", body={"model": "model-three"})
            fixture.prepare(first)
            fixture.prepare(second)
            result = await asyncio.gather(
                fixture.execute(SESSION, first.request_id), fixture.execute(SESSION, second.request_id),
                return_exceptions=True,
            )
            if same:
                self.assertEqual(result[0], result[1])
                self.assertEqual(result[0]["state"], "committed")
            else:
                self.assertEqual(sum(isinstance(item, dict) for item in result), 1)
                self.assertEqual([str(item) for item in result if isinstance(item, Exception)], ["conflict"])
            self.assertEqual(self.sql(f"SELECT COUNT(*) FROM {TABLE} WHERE state='committed'")[0][0], 1 + same)

    async def test_receipt_tamper_and_changed_fixture_fail_closed(self):
        command = self.command()
        self.fixture.prepare(command)
        await self.fixture.execute(SESSION, command.request_id)
        changed = native_fixture(self.path, self.calls, principal="different-server-authority")
        with self.assertRaisesRegex(ModelCandidateError, "unavailable"):
            await changed.execute(SESSION, command.request_id, recover=True)
        for column, value in (
            ("request_sha", "b" * 64), ("source_state_sha", "b" * 64),
            ("requested_model", "modified"), ("qualified_model", "modified"),
            ("target_state_sha", "b" * 64), ("receipt_seal", "b" * 64),
        ):
            with self.subTest(column=column):
                original = self.sql(f"SELECT {column} FROM {TABLE}")[0][0]
                self.sql(f"UPDATE {TABLE} SET {column}=?", (value,))
                for recover in (False, True):
                    with self.assertRaisesRegex(ModelCandidateError, "unavailable"):
                        await self.fixture.execute(SESSION, command.request_id, recover=recover)
                with self.assertRaisesRegex(ModelCandidateError, "unavailable"):
                    self.fixture.prepare(command)
                self.sql(f"UPDATE {TABLE} SET {column}=?", (original,))
        original = self.sql(f"SELECT * FROM {TABLE}")[0]
        self.sql(f"""UPDATE {TABLE} SET state='prepared', qualified_model=NULL,
                 qualified_reasoning_effort=NULL, target_state_sha=NULL, committed_at=NULL""")
        with self.assertRaisesRegex(ModelCandidateError, "unavailable"):
            await self.fixture.execute(SESSION, command.request_id, recover=True)
        self.assertEqual(original["state"], "committed")

    async def test_altered_auxiliary_schema_does_not_get_recreated(self):
        command = self.command()
        for change in (
            lambda sql: sql.replace("request_sha TEXT NOT NULL,", ""),
            lambda sql: sql.replace("request_sha TEXT", "request_sha BLOB"),
            lambda sql: sql.replace("PRIMARY KEY NOT NULL", "UNIQUE NOT NULL"),
            lambda sql: sql.replace("CHECK(version=1)", "CHECK(version>0)"),
            lambda sql: sql.replace("version INTEGER", "extra TEXT, version INTEGER"),
        ):
            with self.subTest(schema=change(store.MODEL_RECEIPT_SQL)):
                self.sql(change(store.MODEL_RECEIPT_SQL))
                before = self.path.read_bytes()
                with self.assertRaises(store.CodexGenerationStoreError):
                    store.initialize(self.path)
                with self.assertRaises(store.CodexGenerationStoreError):
                    self.fixture.prepare(command)
                self.assertEqual(self.path.read_bytes(), before)
                self.sql(f"DROP TABLE {TABLE}")

    async def test_legacy_save_and_readonly_connector(self):
        saved = save_selection(self.path, SESSION, ModelSelection("other", "low"))
        self.assertEqual(saved["model"], "other")
        self.assertFalse(self.table_exists())
        with closing(store.connect_read_only(self.path)) as conn:
            self.assertEqual(conn.execute("PRAGMA query_only").fetchone()[0], 1)
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("UPDATE codex_sessions SET model='rejected'")
        missing = self.path.parent / "no-parent" / "no-native.db"
        with self.assertRaises(sqlite3.OperationalError):
            store.get_session_readonly(missing, SESSION)
        self.assertFalse(missing.parent.exists())

    async def test_actual_process_loss_before_and_after_native_commit(self):
        for point in ("qualified", "session-updated", "committed"):
            command = self.command(key=point)
            self.fixture.prepare(command)
            child = await asyncio.to_thread(
                subprocess.run, [sys.executable, "-c", CRASH_CHILD, str(self.path), point],
                capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(child.returncode, 79, child.stderr)
            reopened = native_fixture(self.path, self.calls)
            receipt = await reopened.execute(SESSION, point, recover=True)
            if point == "committed":
                self.assertEqual(receipt["qualified_model"], "model-two")
                self.assertEqual(receipt["target_state_sha"], state_sha(store.get_session(self.path, SESSION)))
                self.assertEqual(store.get_session(self.path, SESSION)["updated_at"], UPDATED)
            else:
                self.assertIsNone(receipt)
                self.assertEqual(store.get_session(self.path, SESSION), self.initial)
                self.assertEqual(self.sql(f"SELECT state FROM {TABLE} WHERE request_id=?", (point,))[0][0],
                                 "prepared")
        self.assertEqual(self.calls, [])


CRASH_CHILD = """
import asyncio
import httpx
import os
from pathlib import Path
import sqlite3
import sys
from unittest import mock
from fastapi import FastAPI
from types import SimpleNamespace
from backend import codex_session_model
from backend import session_lifecycle_http_codex_model as ae
from backend.tests.test_session_lifecycle_http_codex_model import BASE, INTERNAL, TOKEN, LOOP_PATH, internal_auth
from backend.tests.test_session_lifecycle_native_codex_model import native_fixture, SESSION
from backend.session_lifecycle_native_codex_model import CodexSessionModelFixture

path, point = Path(sys.argv[1]), sys.argv[2]
fixture = native_fixture(path, [])
app = FastAPI()
legacy = SimpleNamespace(API_LOOP_INTERNAL_TOKEN=BASE, check_internal_auth=internal_auth)
codex_session_model.install(app, legacy, fixture.runtime, fixture.integration)
ae.install(app, fixture)
connect = sqlite3.connect

class CrashConnection(sqlite3.Connection):
    writing_receipt = False

    def execute(self, sql, params=()):
        result = super().execute(sql, params)
        if sql.startswith("UPDATE codex_sessions") and point == "session-updated":
            os._exit(79)
        if sql.startswith("UPDATE gm02ae_codex_model_receipts"):
            self.writing_receipt = True
        if sql == "COMMIT" and self.writing_receipt and point == "committed":
            os._exit(79)
        return result

def crash_connect(*args, **kwargs):
    return connect(*args, factory=CrashConnection, **kwargs)

def qualified(*args):
    os._exit(79)

async def execute():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loop") as client:
        response = await client.post(LOOP_PATH, headers={INTERNAL: TOKEN, "X-GM02-Protocol": ae.PROTOCOL,
                                                       "X-GM02-Phase": "execute", "Idempotency-Key": point})
        raise RuntimeError(f"response received unexpectedly: {response.status_code} {response.text}")

with mock.patch.object(sqlite3, "connect", crash_connect):
    if point == "qualified":
        with mock.patch.object(CodexSessionModelFixture, "_commit", qualified):
            asyncio.run(execute())
    else:
        asyncio.run(execute())
"""
