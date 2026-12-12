from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from backend import codex_web_completion


class CodexWebCompletionTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "relay.db"
        with sqlite3.connect(self.path) as conn:
            conn.execute("""CREATE TABLE messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                direction TEXT NOT NULL,
                kind TEXT NOT NULL,
                text TEXT NOT NULL,
                meta TEXT NOT NULL DEFAULT '{}')""")
            conn.execute(
                "INSERT INTO messages(id,ts,direction,kind,text,meta) VALUES(?,?,?,?,?,?)",
                (
                    41,
                    "2026-08-27T11:59:59+00:00",
                    "in",
                    "user",
                    "hello",
                    json.dumps({
                        "channel": "web",
                        "source": "relay",
                        "api_session": "api-canary",
                        "attachments": [],
                    }),
                ),
            )

    def complete(self, *, text="answer", callback="codex-callback-1", **fields):
        return codex_web_completion.complete_codex_web_generation(
            self.path,
            callback_identity=callback,
            generation_id="codex-gen-1",
            client_message_id="codex-client-1",
            api_session="api-canary",
            reply_to=41,
            text=text,
            ts="2026-08-27T12:00:00+00:00",
            usage={"input_tokens": 4, "output_tokens": 2}, **fields,
        )

    def test_completion_cannot_insert_canonical_reply(self):
        before = self.path.read_bytes()
        for text in ("answer", "different"):
            with self.assertRaisesRegex(codex_web_completion.CodexWebCompletionError,
                                        "blocked_by_upstream_capability"):
                self.complete(text=text)
        self.assertEqual(self.path.read_bytes(), before)

    def test_turn_timing_cannot_reopen_automatic_completion(self):
        before = self.path.read_bytes()
        with self.assertRaisesRegex(codex_web_completion.CodexWebCompletionError,
                                    "blocked_by_upstream_capability"):
            self.complete(turn_timing={"model": "synthetic"})
        self.assertEqual(self.path.read_bytes(), before)

    def test_cached_legacy_reply_cannot_be_replayed_or_overwritten(self):
        with sqlite3.connect(self.path) as conn:
            conn.execute("INSERT INTO messages(ts,direction,kind,text,meta) VALUES(?,?,?,?,?)",
                         ("fixture", "out", "reply", "legacy answer",
                          json.dumps({"codex_callback_identity": "codex-callback-1"})))
        before = self.path.read_bytes()
        with self.assertRaisesRegex(codex_web_completion.CodexWebCompletionError,
                                    "blocked_by_upstream_capability"):
            self.complete()
        self.assertEqual(self.path.read_bytes(), before)

    def test_missing_completion_database_is_not_created(self):
        self.path.unlink()
        with self.assertRaisesRegex(codex_web_completion.CodexWebCompletionError,
                                    "blocked_by_upstream_capability"):
            self.complete()
        self.assertFalse(self.path.exists())

    def test_no_new_table_or_index_is_required(self):
        with self.assertRaises(codex_web_completion.CodexWebCompletionError):
            self.complete()
        with sqlite3.connect(self.path) as conn:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
            indexes = list(conn.execute("SELECT name FROM sqlite_master WHERE type='index' AND sql IS NOT NULL"))
        self.assertEqual(tables, {"messages"})
        self.assertEqual(indexes, [])


if __name__ == "__main__":
    unittest.main()
