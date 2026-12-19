from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import autonomous_wake_worker_notification_compat as compat  # noqa: E402
from backend import web_message_versions as versions  # noqa: E402


class AutonomousWakeCanonicalRelayTests(unittest.TestCase):
    def make_db(self, path: Path) -> None:
        with sqlite3.connect(path) as conn:
            conn.execute(
                """CREATE TABLE messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    text TEXT NOT NULL,
                    meta TEXT NOT NULL DEFAULT '{}'
                )"""
            )
            rows = [
                ("2026-08-25T10:00:00+00:00", "out", "reply", "other session", {"api_session": "api-b"}),
                ("2026-08-25T10:01:00+00:00", "in", "user", "current user",
                 {"api_session": "api-a", "channel": "web", "source": "relay"}),
                ("2026-08-25T10:02:00+00:00", "out", "reply", "current assistant", {"api_session": "api-a"}),
                ("2026-08-25T10:03:00+00:00", "in", "user", "legacy user", {}),
            ]
            conn.executemany(
                "INSERT INTO messages (ts,direction,kind,text,meta) VALUES (?,?,?,?,?)",
                [(ts, direction, kind, text, json.dumps(meta)) for ts, direction, kind, text, meta in rows],
            )
            conn.commit()

    def test_context_is_scoped_to_active_api_session(self):
        with tempfile.TemporaryDirectory() as temp:
            db_path = Path(temp) / "relay.db"
            self.make_db(db_path)
            with mock.patch.dict(os.environ, {"RELAY_DB": str(db_path)}, clear=False), mock.patch.object(
                compat, "_active_api_session", return_value="api-a"
            ):
                context = compat._canonical_context()

        self.assertEqual(context["api_session"], "api-a")
        self.assertTrue(context["has_user_context"])
        self.assertEqual(
            [(item["role"], item["content"]) for item in context["recent_messages"]],
            [("user", "current user"), ("assistant", "current assistant")],
        )

    def test_legacy_context_excludes_tagged_sessions(self):
        with tempfile.TemporaryDirectory() as temp:
            db_path = Path(temp) / "relay.db"
            self.make_db(db_path)
            with mock.patch.dict(os.environ, {"RELAY_DB": str(db_path)}, clear=False), mock.patch.object(
                compat, "_active_api_session", return_value=""
            ):
                context = compat._canonical_context()

        self.assertEqual(context["api_session"], "")
        self.assertTrue(context["has_user_context"])
        self.assertEqual(
            [(item["role"], item["content"]) for item in context["recent_messages"]],
            [("user", "legacy user")],
        )

    def send(self, db, sid, text, *, kind="user", **meta):
        return db.execute("INSERT INTO messages (ts,direction,kind,text,meta) VALUES (?,'in',?,?,?)",
                          ("2026-08-25T10:05:00+00:00", kind, text, json.dumps(
                              {"api_session": sid, "channel": "web", "source": "relay", **meta}))).lastrowid

    def test_replays_do_not_move_wake_but_a_new_send_with_identical_words_does(self):
        target = compat.autonomous_wake_session_guard.selected_wake_version
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "relay.db"
        self.make_db(path)
        with closing(versions.connect(path)) as db, db:
            db.execute("INSERT INTO web_message_versions VALUES ('v','api-a','api-a','regenerate',3,3,2)")
            self.send(db, "v", "copy", version_copy=True, source="web_fork")
            self.send(db, "v", "current user")
            self.assertEqual(target(db, "v"), "api-a")
            self.send(db, "v", "current user")
            self.assertEqual(target(db, "api-a"), "v")
            db.execute("INSERT INTO web_message_versions VALUES ('fresh','api-a','api-a','regenerate',3,3,2)")
            self.send(db, "fresh", "a different question after a failed retry")
            self.assertEqual(target(db, "v"), "fresh")
            db.execute("INSERT INTO web_message_versions VALUES ('rewrite','api-a','api-a','regenerate',3,3,2)")
            db.execute("INSERT INTO messages(ts,direction,kind,text,meta) VALUES (?,'out','reply',?,?)",
                       ("2026-08-25", "rewritten", json.dumps({"api_session": "rewrite", "source": "web_rewrite"})))
            self.assertEqual(target(db, "api-a"), "fresh")
            self.send(db, "rewrite", "current user")
            self.assertEqual(target(db, "api-a"), "rewrite")

    def test_api_context_follows_last_nested_send_and_revalidates_provider(self):
        import examples

        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "relay.db"
        self.make_db(path)
        with closing(versions.connect(path)) as db, db:
            db.executemany("INSERT INTO web_message_versions VALUES (?,?,?,?,?,?,?)", [
                ("v1", "api-a", "api-a", "edit", 2, 2, 2),
                ("v2", "api-a", "v1", "regenerate", 6, 6, 2),
            ])
            self.send(db, "v1", "edited question")
            db.execute("INSERT INTO messages(ts,direction,kind,text,meta) VALUES (?,'out','reply',?,?)",
                       ("2026-08-25T10:05:00+00:00", "old response", json.dumps({"api_session": "v1"})))
            self.send(db, "v2", "edited question")
            db.execute("INSERT INTO web_version_selections VALUES ('api-a','v2')")
        rows = [{"id": sid, "provider": "api"} for sid in ("api-b", "api-a", "v1", "v2")]
        self.enterContext(mock.patch.object(examples, "api_loop", create=True)).session_rows.return_value = rows
        self.enterContext(mock.patch.dict(os.environ, {
            "RELAY_DB": str(path), "LOOP_CONFIG": "", "CODEX_GENERATION_ENABLED": "false",
            "CODEX_GENERATION_DB": str(path.parent / "unused.db"), "AUTONOMOUS_WAKE_API_SESSION": "api-a"
        }))
        self.assertEqual(compat._canonical_context()["api_session"], "v1")
        with sqlite3.connect(path) as db:
            self.send(db, "v2", "new version")
            db.execute("UPDATE web_version_selections SET version_id='api-a'")
            self.send(db, "v1", "copied", version_copy=True)
            self.send(db, "api-a", "forked", branch_origin={"session_id": "v1"})
            self.send(db, "api-a", "hidden", web_deleted=1)
            self.send(db, "api-b", "other conversation")
        context = compat._canonical_context()
        self.assertEqual(context["api_session"], "v2")
        self.assertEqual([m["content"] for m in context["recent_messages"]], ["edited question", "new version"])
        rows[-1]["provider"] = "codex"
        with self.assertRaisesRegex(RuntimeError, "autonomous_wake_codex_session_forbidden"):
            compat._canonical_context()
        with sqlite3.connect(path) as db:
            db.execute("UPDATE web_version_selections SET version_id='v2'")
            self.send(db, "api-a", "back on original", kind="voice")
        context = compat._canonical_context()
        self.assertEqual(context["api_session"], "api-a")
        self.assertEqual(context["recent_messages"][-1]["content"], "back on original")
        self.assertNotIn("hidden", str(context["recent_messages"]))

    def test_api_delivery_checks_version_inside_the_relay_write(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "relay.db"
        self.make_db(path)
        with closing(versions.connect(path)) as db, db:
            db.execute("INSERT INTO web_message_versions VALUES ('v','api-a','api-a','edit',2,2,2)")
            db.execute("INSERT INTO web_version_selections VALUES ('api-a','api-a')")
            self.send(db, "v", "last real send")
        # Import the production relay with isolated paths and no network or startup hooks.
        env = dict(PATH=os.environ.get("PATH", ""), PYTHONPATH=os.environ.get("PYTHONPATH", ""),
                   RELAY_DB=str(path), RELAY_SECRET="test-only-" * 5,
                   RELAY_BRAIN_FILE=str(path.parent / "brain"), RELAY_UPLOAD_DIR=str(path.parent / "uploads"),
                   LEGACY_CHAT_BRIDGE_TOKEN="test-only-" * 5, API_LOOP_INTERNAL_TOKEN="test-only-" * 5,
                   LOOP_CONFIG="", CODEX_GENERATION_ENABLED="false",
                   CODEX_GENERATION_DB=str(path.parent / "unused.db"))
        result = subprocess.run([sys.executable, "-c", """
import os
from unittest.mock import AsyncMock
from fastapi.testclient import TestClient
from backend import legacy_chat_bridge_app as bridge
bridge.relay_app.push_to_all = AsyncMock()
client = TestClient(bridge.app)
def send(sid):
    return client.post('/internal/autonomous-wake/out',
        headers={'X-Internal-Token': os.environ['API_LOOP_INTERNAL_TOKEN']},
        json=dict(api_session=sid, run_id='unit-test', message='hello'))
assert send('api-a').status_code == 409
assert send('v').json()['duplicate'] is False
assert send('v').json()['duplicate'] is True
"""], cwd=ROOT, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        with sqlite3.connect(path) as db:
            self.assertEqual(db.execute("SELECT json_extract(meta,'$.api_session') FROM messages WHERE id>5")
                             .fetchall(), [("v",)])

    def test_direct_execution_bootstraps_repo_root_without_pythonpath(self):
        with tempfile.TemporaryDirectory() as temp:
            env = os.environ.copy()
            env.pop("PYTHONPATH", None)
            env["AUTONOMOUS_WAKE_ENABLED"] = "true"
            env["AUTONOMOUS_WAKE_BRIDGE_URL"] = ""
            env["AUTONOMOUS_WAKE_TOKEN"] = ""
            completed = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS / "autonomous_wake_worker_notification_compat.py"),
                ],
                cwd=temp,
                env=env,
                text=True,
                capture_output=True,
                timeout=30,
            )

        self.assertEqual(completed.returncode, 2, completed.stderr)
        self.assertNotIn("ModuleNotFoundError", completed.stdout + completed.stderr)
        self.assertIn("invalid_autonomous_wake_bridge_url", completed.stdout)


if __name__ == "__main__":
    unittest.main()
