"""Check the branch, time, provider and privacy boundaries with a temporary relay."""

import json
import tempfile
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from backend import codex_wake, web_relationship
from backend import wake_recall as recall


class Recall(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(tmp) / "relay.db"
        with codex_wake.connection(self.path, True) as db:
            web_relationship.freeze(db)
            db.execute(
                "CREATE TABLE messages(id INTEGER PRIMARY KEY,ts TEXT,direction TEXT,kind TEXT,text TEXT,meta TEXT)"
            )

    def add(self, text="提问", sid="a", wake=None, age=0, **extra):
        meta = {"api_session": sid, "source": "relay", "channel": "web"}
        if wake:
            meta = {
                "api_session": sid,
                "source": "autonomous_wake",
                "autonomous": True,
                "autonomous_wake_run_id": wake,
            }
        meta.update(extra)
        ts = (datetime.now(UTC) - timedelta(seconds=age)).isoformat()
        with codex_wake.connection(self.path, True) as db:
            return db.execute(
                "INSERT INTO messages(ts,direction,kind,text,meta) VALUES(?,?,?,?,?)",
                (
                    ts,
                    "out" if wake else "in",
                    "reply" if wake else "user",
                    text,
                    json.dumps(meta),
                ),
            ).lastrowid

    def prompt(self, mid, mode="api"):
        return recall.recall(self.path, "a", mode, mid=mid)

    def test_scope_time_and_origin(self):
        self.add()
        self.add("另一个房间", "b", wake="one")
        self.add("另一个通道", wake="two", wake_provider="codex")
        self.add("定时提醒", wake="three", source="appointment")
        self.add("不是主动发的", wake="four", autonomous=False)
        self.add("真正发出的原话", wake="five")
        mid = self.add()
        self.add("以后的话", wake="six")
        api = self.prompt(mid)
        self.assertIn("真正发出的原话", api)
        for unrelated in (
            "另一个房间",
            "另一个通道",
            "定时提醒",
            "不是主动发的",
            "以后的话",
        ):
            self.assertNotIn(unrelated, api)
        native = self.prompt(mid, "codex")
        self.assertIn("另一个通道", native)
        self.assertNotIn("真正发出的原话", native)
        self.assertFalse(
            self.prompt(
                self.add(web_context_v1={"remarks": {"relationship_id": "other"}})
            )
        )

    def test_private_and_copied_material(self):
        for flag in (
            "private",
            "private_room",
            "group_chat",
            "synthetic",
            "web_deleted",
            "branch_origin",
            "version_copy",
            "fork_origin",
            "ephemeral",
            "incomplete",
        ):
            with self.subTest(flag=flag):
                self.add("藏起来", wake="omitted", **{flag: True})
                self.assertFalse(self.prompt(self.add()))
        self.add("不要带到私室", wake="normal")
        self.assertFalse(self.prompt(self.add(private=True)))
        self.assertFalse(self.prompt(self.add(web_context_v1={"world": "au"})))

    def test_committed_once_only_no_body_and_branch_erasure(self):
        anchor = self.add()
        with (
            self.assertRaises(RuntimeError),
            codex_wake.connection(self.path, True) as db,
        ):
            recall.record(db, "a", "api", "lost", anchor, "kitchen")
            raise RuntimeError()
        for _ in range(2):
            recall.completed(self.path, "a", "api", "r1", anchor, "quiet")
        recall.completed(self.path, "a", "api", "r1", anchor, "unknown")
        self.add("只在聊天表", wake="r2")
        mid = self.add()
        prompt = self.prompt(mid)
        self.assertNotIn("开始做饭", prompt)
        self.assertEqual(prompt.count("没有发聊天消息"), 1)
        self.assertNotIn("没有发聊天消息", self.prompt(mid, "codex"))
        with codex_wake.connection(self.path, True) as db:
            records = db.execute("SELECT * FROM gt_wake_activity").fetchall()
            self.assertEqual(len(records), 1)
            self.assertNotIn("只在聊天表", str(tuple(records[0])))
            recall.forget(db, "a")
            self.assertEqual(
                db.execute("SELECT count(*) FROM gt_wake_activity").fetchone()[0], 0
            )

    def test_trip_starts_only_for_queued_card_and_disappears_on_failure(self):
        from backend import chat_choices, web_postcards

        mid = self.add("出门啦", wake="trip")
        with web_postcards.transaction(self.path) as (db, scope):
            db.execute("UPDATE gt_post_prefs SET wander=1 WHERE scope=?", (scope,))
            chat_choices.on_delivery(db, self.path, "a", "trip", mid, "api")
        follow = self.add()
        self.assertIn("发起了明信片旅行", self.prompt(follow))
        with web_postcards.transaction(self.path) as (db, scope):
            db.execute("UPDATE gt_post SET phase='failed' WHERE scope=?", (scope,))
        self.assertNotIn("发起了明信片旅行", self.prompt(follow))
        self.assertIn("出门啦", self.prompt(follow))

    def test_expiry_revoke_and_timing(self):
        anchor = self.add()
        codex_wake.settings(self.path, {"surf": True, "surf_rev": 0})
        grant = recall.Visit(lambda: True, self.path, "a", "api", "r1", anchor, 1)
        grant.read("sky_tonight")
        mid = self.add()
        self.assertIn("看了今夜的天空", self.prompt(mid))
        codex_wake.settings(self.path, {"surf": False, "surf_rev": 1})
        codex_wake.settings(self.path, {"surf": True, "surf_rev": 2})
        self.assertFalse(self.prompt(mid))
        with patch.object(recall.time, "time", return_value=time.time() + 2):
            recall.completed(self.path, "a", "api", "later", anchor, "quiet")
        self.assertFalse(self.prompt(mid))
        with patch.object(
            recall.time, "time", return_value=time.time() + recall.TTL + 5
        ):
            recall.completed(self.path, "a", "api", "new", anchor, "quiet")
        with codex_wake.connection(self.path) as db:
            self.assertEqual(
                [r[0] for r in db.execute("SELECT run FROM gt_wake_activity")], ["new"]
            )

    def test_late_direct_reply_across_native_wake_threads(self):
        self.add(age=recall.TTL + 60)
        self.add("很久以前发的", wake="r1", age=recall.TTL + 45, wake_provider="codex")
        self.assertIn("很久以前发的", self.prompt(self.add(), "codex"))
        self.assertFalse(self.prompt(self.add(), "codex"))

    def test_keep_last_speech_through_quiet_runs_and_deduplicate(self):
        text = "我刚才在想那本书。"
        anchor = self.add(text, wake="real")
        for i in range(7):
            recall.completed(self.path, "a", "api", str(i), anchor, "quiet")
        mid = self.add()
        prompt = self.prompt(mid)
        self.assertIn(text, prompt)
        self.assertEqual(prompt.count("没有发聊天消息"), 3)
        compact = recall.recall(
            self.path,
            "a",
            "api",
            mid=mid,
            recent=[{"role": "assistant", "content": text}],
        )
        self.assertNotIn(text, compact)
        self.assertIn("倒数第1条助手消息", compact)
