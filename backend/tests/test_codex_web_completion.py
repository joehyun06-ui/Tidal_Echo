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

    def test_first_completion_inserts_canonical_reply(self):
        result = self.complete()
        self.assertFalse(result["duplicate"])
        msg = result["message"]
        self.assertEqual((msg["direction"], msg["kind"], msg["text"]), ("out", "reply", "answer"))
        self.assertEqual(msg["meta"]["provider"], "codex")
        self.assertEqual(msg["meta"]["codex_callback_identity"], "codex-callback-1")
        self.assertEqual(msg["meta"]["reply_to"], "41")

    def test_plain_callback_does_not_save_or_bind_a_stray_heart(self):
        header = '<gt-heart>{"voice":"不入库"}</gt-heart>'
        with self.assertRaises(codex_web_completion.CodexWebCompletionError):
            self.complete(text=header)
        reply = self.complete(text=header + "\n答案")["message"]
        self.assertEqual(reply["text"], "答案")
        self.assertNotIn("thought_id", reply["meta"])
        self.assertTrue(self.complete(text="答案")["duplicate"])

    def test_web_sources_are_bounded_and_frozen_on_first_completion(self):
        expected = {"kind":"read","url":"https://docs.example/read"}
        result = self.complete(web_sources=[{**expected,"query":"private"},
            {"kind":"read","url":"https://docs.example/?token=x"}, {"kind":"read","url":"javascript:alert(1)"}])
        self.assertEqual(result["message"]["meta"]["web_sources"], [expected])
        duplicate = self.complete(web_sources=[{"kind":"read","url":"https://other.example/"}])
        self.assertEqual(duplicate["message"]["meta"]["web_sources"],[expected])

    def test_process_is_frozen_on_first_completion(self):
        with sqlite3.connect(self.path) as conn:
            conn.execute("CREATE TABLE web_context_observations(session_id,payload)")
            conn.execute("INSERT INTO web_context_observations VALUES('api-canary',?)",
                         (json.dumps(dict(canonical_message_id=41, context_tokens=0, context_window=1024)),))
            conn.execute("CREATE TABLE web_mcp_codex_actions(session_id,message_id,status,created_at)")
            conn.execute("INSERT INTO web_mcp_codex_actions VALUES('api-canary',41,'completed',1)")
        result = self.complete(turn_timing=dict(model="fixture", created_at="2026-01-01T01:00:01Z",
                                                updated_at="2026-01-01T01:00:03Z", raw="secret"))
        facts = result["message"]["meta"]["public_process"]
        self.assertEqual(facts, dict(version=1, question_id=41, images=0, provider="codex",
                                     model="fixture", elapsed_ms=2000, tools=["completed"],
                                     tools_truncated=False, context_tokens=0, context_window=1024))
        with sqlite3.connect(self.path) as conn:
            conn.execute("DELETE FROM web_context_observations")
        self.assertEqual(self.complete()["message"]["meta"]["public_process"], facts)

    def test_same_callback_identity_is_idempotent_and_returns_original_message(self):
        first = self.complete()
        second = self.complete()
        self.assertTrue(second["duplicate"])
        self.assertEqual(second["message"]["id"], first["message"]["id"])
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM messages WHERE direction='out'").fetchone()[0],
                1,
            )

    def test_same_identity_with_different_text_is_conflict(self):
        self.complete()
        with self.assertRaisesRegex(codex_web_completion.CodexWebCompletionError, "completion_conflict"):
            self.complete(text="different")

    def test_same_identity_with_different_correlation_is_conflict(self):
        self.complete()
        with self.assertRaisesRegex(codex_web_completion.CodexWebCompletionError, "completion_conflict"):
            codex_web_completion.complete_codex_web_generation(
                self.path,
                callback_identity="codex-callback-1",
                generation_id="codex-gen-other",
                client_message_id="codex-client-other",
                api_session="api-canary",
                reply_to=41,
                text="answer",
                ts="2026-08-27T12:00:00+00:00",
            )

    def test_duplicate_rows_are_fail_closed_as_corruption(self):
        first = self.complete()
        meta = first["message"]["meta"]
        with sqlite3.connect(self.path) as conn:
            conn.execute(
                "INSERT INTO messages(ts,direction,kind,text,meta) VALUES(?,?,?,?,?)",
                ("2026-08-27T12:00:01+00:00", "out", "reply", "answer", json.dumps(meta)),
            )
        with self.assertRaisesRegex(codex_web_completion.CodexWebCompletionError, "completion_corrupt"):
            self.complete()

    def test_callback_requires_matching_canonical_web_source(self):
        with sqlite3.connect(self.path) as conn:
            conn.execute(
                "UPDATE messages SET meta=? WHERE id=41",
                (json.dumps({"channel": "telegram", "source": "relay", "api_session": "api-canary"}),),
            )
        with self.assertRaisesRegex(
            codex_web_completion.CodexWebCompletionError,
            "codex_web_source_message_mismatch",
        ):
            self.complete()

    def test_callback_requires_existing_source_message(self):
        with sqlite3.connect(self.path) as conn:
            conn.execute("DELETE FROM messages WHERE id=41")
        with self.assertRaisesRegex(
            codex_web_completion.CodexWebCompletionError,
            "codex_web_source_message_missing",
        ):
            self.complete()

    def test_no_new_table_or_index_is_required(self):
        self.complete()
        with sqlite3.connect(self.path) as conn:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
            indexes = list(conn.execute("SELECT name FROM sqlite_master WHERE type='index' AND sql IS NOT NULL"))
        self.assertEqual(tables, {"messages"})
        self.assertEqual(indexes, [])


if __name__ == "__main__":
    unittest.main()
