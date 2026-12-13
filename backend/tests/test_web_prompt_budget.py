"""Synthetic Web input, native thread reuse and cache reporting."""
from __future__ import annotations

import hashlib
import importlib
import json
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from backend import web_session_context as ctx
from backend.api_web_generation import input_messages
from backend.web_codex_context import BOUNDARY, resumed_input
from backend.web_context_budget import usage_fields
from backend.web_history_budget import roll_history, HISTORY_CHARS, MARKER
from backend.web_public_process import snapshot as facts


class PromptBudget(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "relay.db"
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY,ts,direction,kind,text,meta)")
        self.settings = {**ctx.defaults(), "agreements": "保留目录编号", "tone": "自然"}
        ctx.save(self.path, "a", {"revision": 0, "config": self.settings})

    def add(self, text, *, sid="a", direction="in", **changes):
        meta = {"api_session": sid, "channel": "web", "source": "relay", **changes}
        with self.db:
            return self.db.execute("INSERT INTO messages(ts,direction,kind,text,meta) VALUES(?,?,?,?,?)",
                ("2026-12-12T16:00:00.250000+00:00", direction, "user" if direction == "in" else "reply",
                 text, json.dumps(meta))).lastrowid

    def snap(self, sec=31):
        return ctx.snapshot(self.path, "a", "Asia/Singapore",
                            now=datetime(2026, 12, 12, 16, 0, sec, 123456, tzinfo=timezone.utc))

    def api(self, text, frozen, limit=24):
        mid = self.add(text, **{ctx.META_KEY: frozen})
        with patch.dict("os.environ", {"API_LOOP_INTERNAL_TOKEN": "fixture" * 6, "RENDER_TELEGRAM_MVP": "false"}):
            loop = importlib.import_module("examples.api_loop")
        evidence = {}
        with patch.multiple(loop, RELAY_DB=self.path, PERSONA="persona", TRANSIENT_CONTINUITY_ENABLED=False,
                            history_n=lambda: limit):
            messages = input_messages(loop, "a", mid, text, evidence=evidence)
        return messages, evidence

    def test_legacy_rendering_is_byte_stable_and_never_rolled(self):
        legacy = dict(version=1, revision=7, state={"mode": "合成"}, relationship=None, time=None)
        wire = ctx.prompt({ctx.META_KEY: legacy}) + BOUNDARY + "测试"
        self.assertEqual(hashlib.sha256(wire.encode()).hexdigest(),
                         "116e5e7ce9cb62420e9d0412728830dc0fca4a93499412273ed4e2d1c231b12f")
        for _ in range(6):
            self.add("甲" * 8000)
        messages, evidence = self.api("测试", legacy)
        self.assertNotIn("history_excerpted", evidence)
        self.assertEqual(messages[1]["content"], "甲" * 8000)
        self.assertEqual(messages[-2]["content"] + BOUNDARY + "测试", wire)

    def test_fixed_user_prefix_and_only_current_clock(self):
        self.add("不要覆盖时间")
        self.add("历史回答", direction="out")
        first, second = self.snap(), self.snap(40)
        prefix, time = ctx.prompt_parts({ctx.META_KEY: first})
        self.assertEqual(prefix, ctx.prompt_parts({ctx.META_KEY: second})[0])
        self.assertNotIn("local_time", prefix)
        self.assertIn('"gap_seconds":30', time)
        self.assertIn("2026-12-13T00:00:31+08:00", time)
        messages, _ = self.api("晚安", first)
        again, _ = self.api("请继续", second)
        self.assertEqual(messages[:4], again[:4])
        self.assertEqual([m["role"] for m in messages], ["system", "user", "user", "assistant", "user", "user"])
        self.assertEqual(messages[0]["content"], "persona")
        self.assertEqual(messages[1]["content"], prefix)
        self.assertEqual(messages[-2]["content"], time)
        self.assertEqual(messages[-1]["content"], "晚安")
        self.assertEqual(str(again).count("保留目录编号"), 1)
        self.assertEqual(str(again).count("local_time"), 1)
        self.assertNotIn("00:00:31", str(again))

    def test_off_resets_preferences_and_malformed_snapshots_rejected(self):
        ctx.save(self.path, "a", {"revision": 1, "config": {**self.settings, **dict.fromkeys(ctx.SWITCHES, False)}})
        frozen = self.snap()
        brief = ctx.prompt({ctx.META_KEY: frozen})
        self.assertIn("旧设置停用", brief)
        self.assertNotIn("保留目录编号", brief)
        self.assertNotIn("local_time", brief)
        for patch_ in (dict(version=True), dict(version=3), dict(state={"extra": "x"}), dict(time={}),
                       dict(relationship={"tone": "a"*501}), dict(revision=-1)):
            with self.assertRaises(ctx.ContextError):
                ctx.prompt({ctx.META_KEY: {**frozen, **patch_}})

    def test_rolling_cards_are_visible_scoped_verbatim_and_ephemeral(self):
        text = "开头" + "甲"*8500 + "纸灯档案的编号是4817" + "乙"*8500 + "末尾"
        self.add("窗外", sid="other")
        self.add("已删", web_deleted=True)
        mid = self.add(text)
        for i in range(7):
            self.add(str(i) * 4200, direction="out" if i % 2 == 0 else "in")
        current = "「纸灯档案」的编号？"
        messages, evidence = self.api(current, self.snap())
        self.assertEqual(evidence["history_messages"], 8)
        self.assertGreater(evidence["history_excerpted"], 0)
        self.assertEqual(messages[2]["role"], "user")
        self.assertIn("纸灯档案的编号是4817", messages[2]["content"])
        self.assertEqual(messages[2]["content"].count(MARKER), 2)
        self.assertLessEqual(sum(len(m["content"]) for m in messages[2:-2]), HISTORY_CHARS)
        self.assertNotIn("已删", str(messages))
        self.assertNotIn("窗外", str(messages))
        self.assertEqual([m["content"] for m in messages[-6:-2]], [str(i)*4200 for i in range(3, 7)])
        self.assertEqual(messages[-1]["content"], current)
        self.assertEqual(self.db.execute("SELECT text FROM messages WHERE id=?", (mid,)).fetchone()[0], text)
        next_turn, _ = self.api("继续", self.snap())
        self.assertNotIn("4817", str(next_turn))
        self.db.execute("DELETE FROM messages WHERE id=?", (mid,))
        self.db.commit()
        following, _ = self.api(current, self.snap())
        self.assertNotIn("4817", str(following))
        none, evidence = self.api(current, self.snap(), limit=0)
        self.assertEqual(evidence["history_messages"], 0)
        self.assertEqual(len(none), 3)
        self.assertNotIn(MARKER, str(none))

    def test_budget_does_not_charge_images_or_change_handoff(self):
        content = [dict(type="image_url", image_url={"url": "x"*50_000})]
        image = dict(role="user", content=content)
        handoff = dict(role="developer", content="unchanged")
        messages = [dict(role="system", content="role"), image, dict(role="assistant", content="x"*HISTORY_CHARS)]
        messages += [dict(role="user", content="y"*10)] * 4 + [handoff, dict(role="user", content="now")]
        self.assertEqual(roll_history(messages, 6, "test"), 1)
        self.assertIs(messages[1], image)
        self.assertIs(messages[-2], handoff)
        self.assertEqual(messages[2]["role"], "assistant")
        self.assertEqual(roll_history(messages, 6, "test"), 0)

    def test_public_facts_include_count_only(self):
        source = {"api_session": "a", "channel": "web", "source": "relay", ctx.META_KEY: self.snap()}
        result = facts(self.db, "api", "a", 2, source, details={"history_excerpted": 3, "private": "secret"})
        self.assertEqual(result["context"], ["state", "relationship", "time"])
        self.assertEqual(result["history_excerpted"], 3)
        self.assertNotIn("secret", str(result))
        self.assertNotIn("保留目录编号", str(result))

    def test_cache_is_optional_bounded_and_never_added_to_input(self):
        for raw, codex in [({"inputTokens": 9, "cachedInputTokens": 5}, True),
                           ({"input_tokens": 9, "input_tokens_details": {"cached_tokens": 5}}, False),
                           ({"prompt_tokens": 9, "prompt_tokens_details": {"cached_tokens": 5}}, False),
                           ({"prompt_tokens": 9, "prompt_cache_hit_tokens": 5, "prompt_cache_miss_tokens": 4}, False)]:
            self.assertEqual(usage_fields(raw, codex=codex), dict(input_tokens=9, cached_input_tokens=5))
        for raw in ({"prompt_cache_hit_tokens": 6, "prompt_cache_miss_tokens": 5},
                    {"prompt_cache_hit_tokens": 2, "prompt_tokens_details": {"cached_tokens": 4}},
                    {"prompt_cache_hit_tokens": 12}, {"prompt_cache_hit_tokens": True}, {}):
            self.assertEqual(usage_fields({"prompt_tokens": 9, **raw}), dict(input_tokens=9))

    def test_reference_requires_exact_receipt_visible_anchor_and_headroom(self):
        self.db.execute("CREATE TABLE web_context_observations(session_id,payload)")
        jobs = self.path.parent / "jobs.db"
        with closing(sqlite3.connect(jobs)) as conn, conn:
            conn.execute("""CREATE TABLE codex_generation_jobs(
                id,api_session,thread_id,status,turn_id,client_message_id,canonical_message_id,created_at)""")
            conn.execute("INSERT INTO codex_generation_jobs VALUES(1,'a','thread','completed','t1','c1',1,'2026-01-01')")
        first = {ctx.META_KEY: self.snap()}
        self.add("前一句", **first)
        second = {ctx.META_KEY: self.snap(45)}
        self.add("当前", **second)
        body = ctx.prompt(first) + BOUNDARY + "前一句"
        current = ctx.prompt(second) + BOUNDARY + "当前"
        item = dict(type="userMessage", clientId="c1", content=[dict(type="text", text=body)])
        turn = dict(id="t1", status="completed", items=[item])
        job = dict(id=2, thread_id="thread", api_session="a", canonical_message_id=2)

        def use(*, turns=None, text=current, **budget):
            data = dict(canonical_message_id=1, context_window=100000, context_tokens=900)
            with self.db:
                self.db.execute("DELETE FROM web_context_observations")
                self.db.execute("INSERT INTO web_context_observations VALUES('a',?)", (json.dumps({**data, **budget}),))
            return resumed_input(self.path, jobs, job, job, text, {"data": [turn] if turns is None else turns})

        self.assertNotIn("保留目录编号", use())
        self.assertIn('"gap_seconds":44', use())
        self.assertTrue(use().endswith(BOUNDARY + "当前"))
        for bad in (dict(canonical_message_id=0), dict(context_tokens=80000), dict(context_window=None),
                    dict(compaction=dict(status="unknown")), dict(compaction=dict(status="completed", observed_at="2026-01-02")),
                    dict(turns=[]), dict(turns=[{**turn, "status": "failed"}]), dict(turns=[{**turn, "id": "elsewhere"}]),
                    dict(turns=[{**turn, "items": [item, {"type": "contextCompaction"}]}]),
                    dict(turns=[{**turn, "items": [{**item, "clientId": "wrong"}]}])):
            self.assertEqual(use(**bad), current)
        self.assertEqual(use(text=current + "!"), current + "!")
        with self.db:
            self.db.execute("DELETE FROM messages WHERE id=1")
        self.assertEqual(use(), current)
