"""GM-02AA SQL boundaries and real process loss."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from backend.api_web_generation import ApiGenerationError, ApiWebRuntime, Store
from backend.api_web_generation_admission import Admission, TABLE
from backend.tests import _support

MODULE = "backend.tests.test_api_web_generation_admission"
CORRELATION = "11111111-aaaa-4aaa-8aaa-111111111111"
BODY = {"api_session": "api-a", "text": "  message  ", "attachments": [
    {"kind": "image", "url": "/uploads/synthetic.png", "mime": "image/png"},
], "timezone": "Asia/Singapore", "client_request_id": CORRELATION}


def input_for(key="request-a", **changes):
    return Admission.from_body(key, {**BODY, **changes}, max_text=64000)


def create_db(path):
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY,ts TEXT,direction TEXT,kind TEXT,text TEXT,meta TEXT)")


def counts(path):
    with sqlite3.connect(path) as conn:
        tables = {name for name, in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        return tuple(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] if table in tables else 0
                     for table in ("messages", "api_web_generations", TABLE))


def lose_transaction(store, exit_point):
    original = store.db

    @contextmanager
    def db(**kwargs):
        with original(**kwargs) as conn:
            yield conn
            if exit_point == "before":
                os._exit(74)
        if exit_point == "after":
            os._exit(75)

    store.db = db


class AdmissionTest(_support.NoNetworkMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "canonical.sqlite"
        create_db(self.path)
        self.store = Store(self.path)
        self.store.initialize()

    def accept(self, key="request-a", **changes):
        return self.store.accept_idempotent(input_for(key, **changes), context_metadata=dict)

    def test_atomic_admission_and_canonical_exact_replay(self):
        msg = self.accept()
        self.assertEqual(msg["text"], "message")
        self.assertEqual(msg["meta"]["client_request_id"], CORRELATION)
        with sqlite3.connect(self.path) as conn:
            receipt = conn.execute(f"SELECT * FROM {TABLE}").fetchone()
            self.assertEqual(receipt[:5], ("request-a", input_for().sha, "api-a", msg["id"], f'api-gen-{msg["id"]}'))
            self.assertNotIn("synthetic.png", repr(receipt))
        self.assertEqual(self.store.read("api-a")["status"], "queued")
        before = self.path.read_bytes()
        replay = self.store.accept_idempotent(
            input_for(text="message", attachments=[dict(reversed(list(BODY["attachments"][0].items())))]),
            context_metadata=lambda: self.fail("replay reread context"),
        )
        self.assertEqual(replay, msg)
        self.assertEqual(counts(self.path), (1, 1, 1))
        self.assertEqual(before, self.path.read_bytes())

    def test_every_bound_input_conflicts_without_another_message(self):
        self.accept()
        for changed in ({"text": "other"}, {"attachments": []}, {"api_session": "api-b"},
                        {"timezone": "UTC"}, {"client_request_id": "22222222-aaaa-4aaa-8aaa-222222222222"}):
            with self.subTest(changed=changed), self.assertRaisesRegex(ApiGenerationError, "admission_conflict"):
                self.accept(**changed)
        absent = {key: value for key, value in BODY.items() if key != "timezone"}
        with self.assertRaisesRegex(ApiGenerationError, "admission_conflict"):
            self.store.accept_idempotent(Admission.from_body("request-a", absent, max_text=64000),
                                         context_metadata=dict)
        self.assertEqual(counts(self.path), (1, 1, 1))

    def test_distinct_key_with_same_correlation_uses_busy_and_closed_rules(self):
        first = self.accept()
        with self.assertRaisesRegex(ApiGenerationError, "generation_busy"):
            self.accept("request-b")
        self.store.stop("api-a", first["id"])
        second = self.accept("request-b")
        self.assertNotEqual(first["id"], second["id"])
        with self.store.db() as conn:
            conn.execute("INSERT INTO api_web_closed_sessions VALUES ('api-closed')")
        with self.assertRaisesRegex(ApiGenerationError, "generation_not_found"):
            self.accept("request-c", api_session="api-closed")
        self.assertEqual(counts(self.path), (2, 2, 2))

    def test_global_active_limit(self):
        for number in range(32):
            self.accept(f"request-{number}", api_session=f"api-{number}")
        with self.assertRaisesRegex(ApiGenerationError, "generation_unavailable"):
            self.accept("request-over-limit", api_session="api-over-limit")
        self.assertEqual(counts(self.path), (32, 32, 32))

    def test_concurrent_exact_retry_one_write(self):
        with ThreadPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(lambda _: self.accept(), range(4)))
        self.assertTrue(all(msg == results[0] for msg in results))
        self.assertEqual(counts(self.path), (1, 1, 1))

    def test_replay_rejects_tampered_canonical_evidence(self):
        message = self.accept()
        mid = message["id"]
        original_meta = json.dumps(message["meta"])
        changes = [
            ("UPDATE messages SET text='tampered'", "UPDATE messages SET text='message'"),
            ("UPDATE messages SET kind='reply'", "UPDATE messages SET kind='user'"),
            ("UPDATE messages SET direction='out'", "UPDATE messages SET direction='in'"),
            ("UPDATE messages SET meta='[]'", ("UPDATE messages SET meta=?", (original_meta,))),
            ("UPDATE messages SET meta='{\"source\":\"other\",' || substr(meta,2)",
             ("UPDATE messages SET meta=?", (original_meta,))),
            ("UPDATE messages SET meta=json_set(meta,'$.source','other')",
             ("UPDATE messages SET meta=?", (original_meta,))),
            ("UPDATE messages SET meta=json_set(meta,'$.api_generation_id','api-gen-99')",
             ("UPDATE messages SET meta=?", (original_meta,))),
            ("UPDATE api_web_generations SET session_id='api-b'",
             "UPDATE api_web_generations SET session_id='api-a'"),
            (f"UPDATE {TABLE} SET generation_id='api-gen-99'",
             (f"UPDATE {TABLE} SET generation_id=?", (f"api-gen-{mid}",))),
        ]
        for tamper, restore in changes:
            with self.subTest(tamper=tamper):
                with self.store.db() as conn:
                    conn.execute(tamper)
                with self.assertRaisesRegex(ApiGenerationError, "admission_conflict"):
                    self.accept()
                with self.store.db() as conn:
                    conn.execute(restore) if isinstance(restore, str) else conn.execute(*restore)
        with self.store.db() as conn:
            conn.execute("DELETE FROM api_web_generations")
        with self.assertRaisesRegex(ApiGenerationError, "admission_conflict"):
            self.accept()
        self.assertEqual(counts(self.path), (1, 0, 1))

    def test_actual_main_database_must_match(self):
        foreign = Path(self.path.parent) / "foreign.sqlite"
        create_db(foreign)
        original = sqlite3.connect
        with patch("sqlite3.connect", side_effect=lambda *_, **kwargs: original(foreign, **kwargs)):
            with self.assertRaisesRegex(ApiGenerationError, "generation_unavailable"):
                self.store.read("api-a")
            with self.assertRaisesRegex(ApiGenerationError, "generation_unavailable"):
                self.accept()
        self.assertEqual(counts(self.path), (0, 0, 0))

    def test_admission_rollback_before_commit(self):
        self.crash("admit-before", expected=74)
        self.assertEqual(counts(self.path), (0, 0, 0))
        with self.store.db() as conn:
            self.assertFalse(self.store._has_table(conn, TABLE))
        self.accept()
        self.assertEqual(counts(self.path), (1, 1, 1))

    def test_provider_state_after_real_claim_crash_is_terminalized_only(self):
        first = self.accept()
        other = self.accept("request-b", api_session="api-b")
        stopping = self.accept("request-c", api_session="api-c")
        self.assertTrue(self.store.claim("api-c", stopping["id"], stopping["text"]))
        self.assertTrue(self.store.stop("api-c", stopping["id"]))
        self.crash("claim-after", first["id"], expected=75)
        self.assertEqual(self.store.read("api-a")["status"], "running")

        async def reopen():
            runtime = ApiWebRuntime(SimpleNamespace(RELAY_DB=self.path))
            runtime._run = AsyncMock(side_effect=AssertionError("provider redispatch"))
            runtime.start()
            for msg, unknown in ((first, True), (other, False), (stopping, True)):
                sid = msg["meta"]["api_session"]
                state = runtime.status(sid)["generation"]
                self.assertEqual(state["error"], "api_process_restarted")
                self.assertEqual(state["status"], "failed")
                self.assertEqual(state["upstream_result_unknown"], unknown)
                await runtime.ingest({"id": msg["id"], "session_id": sid, "text": msg["text"]})
                self.assertEqual((await runtime.stop(sid, state["id"]))["generation"], state)
            before = self.path.read_bytes()
            runtime.start()
            self.assertEqual(self.path.read_bytes(), before)
            self.assertEqual(runtime.tasks, {})
            runtime._run.assert_not_called()

        asyncio.run(reopen())

    def test_finish_reply_and_terminal_state_same_transaction(self):
        msg = self.accept()
        mid = msg["id"]
        self.assertTrue(self.store.claim("api-a", mid, msg["text"]))
        self.assertFalse(self.store.claim("api-a", mid, msg["text"]))
        self.store.route(mid, "recorded-model")
        self.assertEqual(self.store.read("api-a")["model"], "recorded-model")
        self.crash("finish-before", mid, expected=74)
        self.assertEqual(self.store.read("api-a")["status"], "running")
        self.assertEqual(counts(self.path), (1, 1, 1))

        self.crash("finish-after", mid, expected=75)
        reopened = Store(self.path)
        committed = reopened.read("api-a")
        self.assertEqual(committed["status"], "completed")
        self.assertEqual(counts(self.path), (2, 1, 1))
        for phase in ("completed", "interrupted", "failed"):
            reopened.finish("api-a", mid, status=phase, text="late")
        reopened.route(mid, "late-model")
        self.assertEqual(reopened.read("api-a"), committed)
        first = reopened.notification("api-a", mid)
        replay = self.store.notification("api-a", mid)
        self.assertFalse(first["duplicate"])
        self.assertTrue(replay["duplicate"])
        self.assertEqual(replay["message"], first["message"])
        self.assertEqual(replay["message"]["id"], committed["reply_id"])
        self.assertEqual(counts(self.path), (2, 1, 1))

    def test_deleted_canonical_source_cannot_create_reply(self):
        msg = self.accept()
        self.store.claim("api-a", msg["id"], msg["text"])
        with self.store.db() as conn:
            conn.execute("DELETE FROM messages WHERE id=?", (msg["id"],))
        with self.assertRaisesRegex(ApiGenerationError, "generation_not_found"):
            self.store.finish("api-a", msg["id"], status="completed", text="no resurrection")
        with self.assertRaisesRegex(ApiGenerationError, "admission_conflict"):
            self.accept()
        self.assertEqual(counts(self.path), (0, 1, 1))

    def crash(self, phase, mid=0, *, expected):
        result = subprocess.run([sys.executable, "-m", MODULE, phase, str(self.path), str(mid)],
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, expected, result.stderr + result.stdout)


def worker(phase, path, mid):
    store = Store(path)
    if phase == "admit-before":
        lose_transaction(store, "before")
        store.accept_idempotent(input_for(), context_metadata=dict)
    elif phase == "claim-after":
        runtime = ApiWebRuntime(SimpleNamespace(RELAY_DB=path))
        runtime._run = AsyncMock(side_effect=AssertionError("provider started"))
        lose_transaction(runtime.store, "after")
        asyncio.run(runtime.ingest({"id": mid, "session_id": "api-a", "text": "message"}))
    elif phase.startswith("finish-"):
        lose_transaction(store, phase.removeprefix("finish-"))
        store.finish("api-a", mid, status="completed", text="synthetic SQL reply")
    raise AssertionError("fault point not reached")


if __name__ == "__main__":
    phase, path, mid = sys.argv[1:]
    worker(phase, path, int(mid))
