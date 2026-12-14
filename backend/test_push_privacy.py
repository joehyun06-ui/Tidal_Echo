"""Temporary SQLite only. No production delivery or credentials."""
import json
import sqlite3
import unittest

from backend import push_privacy as policy


class NotificationPrivacy(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("""CREATE TABLE push_subscriptions (
            endpoint TEXT PRIMARY KEY, p256dh TEXT NOT NULL, auth TEXT NOT NULL,
            ua TEXT, created TEXT NOT NULL, last_ok TEXT)""")
        for endpoint in ["legacy", "one", "two"]:
            self.conn.execute("INSERT INTO push_subscriptions VALUES (?,?,?,NULL,?,NULL)",
                              (endpoint, "fixture", "fixture", "today"))
        self.conn.commit()
        self.old = {"id": 73, "title": "legacy title", "body": "short preview"}
        self.message = {"kind": "reply", "text": "保留正文" * 100,
                        "meta": {"api_session": "a", "internal": "not-for-notifications"}}

    def test_no_implicit_migration_or_legacy_payload_changes(self):
        self.assertEqual([m for _, m in policy.subscriptions(self.conn)], [None] * 3)
        self.assertFalse(policy.installed(self.conn))
        self.assertEqual(json.loads(policy.payload(self.old, None, self.message)), self.old)

    def test_policy_is_per_subscription_and_revocable(self):
        policy.remember(self.conn, "one", "minimal")
        policy.remember(self.conn, "two", "hide")
        policy.remember(self.conn, "one", "full")
        modes = {s["endpoint"]: m for s, m in policy.subscriptions(self.conn)}
        self.assertEqual(modes, {"legacy": None, "one": "full", "two": "hide"})
        policy.forget(self.conn, "one")
        self.conn.execute("DELETE FROM push_subscriptions WHERE endpoint='two'")
        self.assertEqual(self.conn.execute("SELECT count(*) FROM web_push_preview").fetchone()[0], 0)

    def test_invalid_policy_and_rollback(self):
        with self.assertRaises(ValueError):
            policy.remember(self.conn, "one", "untrusted")
        self.conn.execute("BEGIN")
        policy.remember(self.conn, "one", "hide")
        self.conn.rollback()
        self.assertFalse(policy.installed(self.conn))

    def test_minimal_omits_text_session_and_title(self):
        for mode in ("minimal", "invalid"):
            self.assertEqual(json.loads(policy.payload(self.old, mode, self.message)),
                             {"version": 1, "title": "归汀", "id": 73, "body": policy.GENERIC})

    def test_body_and_session_only_for_known_reply(self):
        for mode in ("hide", "full"):
            value = json.loads(policy.payload(self.old, mode, self.message))
            self.assertEqual(value["body"], self.message["text"])
            self.assertEqual(value["session"], "a")
            self.assertNotIn("meta", value)
            for change in ({"kind": "thinking"}, {"meta": {}}, {"meta": None},
                           {"meta": {"api_session": ""}}):
                self.assertEqual(json.loads(policy.payload(self.old, mode, {**self.message, **change}))["body"],
                                 policy.GENERIC)

    def test_utf8_payload_budget_and_no_partial_codepoint(self):
        value = policy.payload(self.old, "full", {**self.message, "text": "桂花🌸" * 2000})
        self.assertLessEqual(len(value.encode()), policy.LIMIT)
        self.assertTrue(json.loads(value)["body"].endswith("…"))
        self.assertNotIn("�", value)


if __name__ == "__main__":
    unittest.main()
