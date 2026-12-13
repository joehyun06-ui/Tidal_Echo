"""Offline time, consent and replay boundaries with synthetic turns."""
import asyncio
import json
import sqlite3
import threading
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend import web_session_context as ctx, web_turn_time as clock
from backend.api_web_generation import input_messages
from backend.codex_generation_images import load_image_web_message
from backend.tests import test_web_session_context as fixture
from backend.web_session_context_routes import install_loop, install_relay
from backend.web_public_process import snapshot as public_facts


START = datetime(2026, 12, 13, 15, 55, 0, 500000, tzinfo=timezone.utc)


class TurnTimeTests(unittest.TestCase):
    setUp = fixture.SessionContextTests.setUp
    message = fixture.SessionContextTests.message

    def snap(self, sec=0, text="继续", sid="a", tz="Asia/Singapore"):
        return ctx.snapshot(self.db, sid, tz, now=START+timedelta(seconds=sec), text=text)

    def send(self, sec=0, text="晚安哥哥🌙", sid="a"):
        frozen = self.snap(sec, text, sid)
        return self.message(sid, snapshot=frozen, text=text, ts=(START+timedelta(seconds=sec)).isoformat())

    def test_only_standalone_farewells(self):
        for text in ("晚安", "晚安哥哥🌙", "哥哥，晚安啦！", "我要睡了，晚安", "我先去睡觉了",
                     "我睡了", "Good night!", "宝贝晚安呀", "晚安，papa", "我去睡觉啦"):
            self.assertTrue(clock.signoff(text), text)
        for text in ("", "今天先不睡", "别说晚安", "还没发出「晚安」", "晚安是什么意思", "他说晚安",
                     "晚安？", "翻译 good night", "你说晚安", "晚安\n继续", "晚安，帮我处理一个问题",
                     "‘晚安’", "睡不着", "晚安好梦怎么说", "这是晚安测试", "我睡了吗", "night shift", "x"*4000, None):
            self.assertFalse(clock.signoff(text), text)

    def test_two_real_intervals_and_midnight(self):
        self.send()
        self.message(direction="out", ts=(START+timedelta(seconds=590)).isoformat())
        now = self.snap(600)["time"]
        self.assertEqual(now["gap_seconds"], 10)
        self.assertEqual(now["previous_role"], "assistant")
        self.assertEqual(now["user_gap_seconds"], 600)
        self.assertEqual(now["weekday"], "周一")
        self.assertEqual(now["previous_user_time"], "2026-12-13T23:55:00+08:00")
        self.assertEqual(now["local_time"], "2026-12-14T00:05:00+08:00")
        self.assertEqual(now["rest"], "soon")

    def test_short_return_later_return_expiry_and_repeat(self):
        self.assertEqual(self.snap(0, "晚安")["time"]["rest"], "goodnight")
        self.send()
        for gap, expected in ((0, "soon"), (1799, "soon"), (1800, "later"),
                              (43199, "later"), (43200, None), (90000, None)):
            frozen = self.snap(gap)
            self.assertEqual(frozen["time"].get("rest"), expected)
            self.assertIn("local_time", ctx.prompt({ctx.META_KEY: frozen}))
        self.assertEqual(self.snap(20, "晚安")["time"]["rest"], "goodnight")
        self.send(60, "等下再聊")
        self.assertNotIn("rest", self.snap(120)["time"])

    def test_no_guess_from_time_of_day_previous_text_or_assistant(self):
        self.message(ts=START.isoformat(), text="晚安")
        self.message(ts=START.isoformat(), text="晚安", direction="out")
        self.assertNotIn("rest", self.snap(60)["time"])
        self.assertNotIn("rest", self.snap(80, "今天忘了说晚安")["time"])

    def test_relative_time_crosses_dst_in_both_directions(self):
        ny = ZoneInfo("America/New_York")
        for sid, then, now, expected in [
                ("fall", "2026-11-01T01:45:00-04:00", datetime(2026, 11, 1, 1, 15, tzinfo=ny, fold=1), 1800),
                ("spring", "2026-03-08T01:55:00-05:00", datetime(2026, 3, 8, 3, 5, tzinfo=ny), 600)]:
            self.message(sid, ts=then)
            frozen = ctx.snapshot(self.db, sid, "America/New_York", now=now)
            self.assertEqual(frozen["time"]["user_gap_seconds"], expected)
            self.assertEqual(frozen["time"]["gap_seconds"], expected)
            self.assertIn(then, ctx.prompt({ctx.META_KEY: frozen}))

    def test_timezone_and_broken_dates(self):
        ctx.save(self.db, "a", dict(revision=0, config={**self.config, "timezone": "Asia/Tokyo"}))
        self.assertEqual(self.snap(tz="UTC")["time"]["timezone"], "Asia/Tokyo")
        self.assertEqual(self.snap(sid="new", tz="../bad")["time"]["timezone"], "UTC")
        for value in ("2026-12-13T15:54:00", None, "invalid", (START+timedelta(seconds=2)).isoformat()):
            self.message(ts=value)
            value = self.snap()["time"]
            self.assertNotIn("gap_seconds", value)
            self.assertNotIn("user_gap_seconds", value)
            self.assertNotIn("rest", value)

    def test_other_version_new_branch_and_hidden_messages(self):
        self.send()
        with sqlite3.connect(self.db) as db:
            db.execute("CREATE TABLE web_message_versions(version_id TEXT PRIMARY KEY,root_id TEXT)")
            db.execute("INSERT INTO web_message_versions VALUES('v','a')")
        ctx.copy_branch(self.db, "a", "fork")
        for sid in ("fork", "v", "b"):
            self.assertNotIn("user_gap_seconds", self.snap(20, sid=sid)["time"])
        for key in ("web_deleted", "whisper", "private"):
            sid = key
            mid = self.send(sid=sid)
            with sqlite3.connect(self.db) as db:
                db.execute("UPDATE messages SET meta=json_set(meta,?,1) WHERE id=?", ("$."+key, mid))
            self.assertNotIn("user_gap_seconds", self.snap(15, sid=sid)["time"])
        with sqlite3.connect(self.db) as db:
            db.execute("UPDATE messages SET meta=json_set(meta,'$.source','web_fork') WHERE id=1")
        self.assertNotIn("rest", self.snap(25)["time"])

    def test_deleting_return_does_not_revive_cue(self):
        self.send()
        mid = self.send(50, "新问题")
        with sqlite3.connect(self.db) as db:
            db.execute("UPDATE messages SET meta=json_set(meta,'$.web_deleted',1) WHERE id=?", (mid,))
        self.assertNotIn("rest", self.snap(80)["time"])

    def test_time_capsule_and_sleep_can_be_switched_off(self):
        self.send()
        for i, flag in enumerate(("time_enabled", "capsule_enabled")):
            ctx.save(self.db, "a", dict(revision=i, config={**self.config, flag: False}))
            self.assertIsNone(self.snap(30, "晚安")["time"])
            self.assertIsNone(ctx.clock_preview(self.db, "a")["time"])
        ctx.save(self.db, "a", dict(revision=2, config=self.config, sleep_enabled=False))
        self.assertNotIn("rest", self.snap(100, "晚安")["time"])
        self.assertEqual(self.snap(100)["time"]["user_gap_seconds"], 100)
        ctx.save(self.db, "a", dict(revision=3, config=self.config, sleep_enabled=True))
        self.assertNotIn("rest", self.snap(120)["time"])
        self.assertEqual(self.snap(120, "晚安")["time"]["rest"], "goodnight")

    def test_preference_survives_legacy_saves_copies_and_replays(self):
        for bad in (0, 1, None, "true", []):
            with self.assertRaises(ctx.ContextError):
                ctx.save(self.db, "a", dict(revision=0, config=self.config, sleep_enabled=bad))
        ctx.save(self.db, "a", dict(revision=0, config=self.config, sleep_enabled=False))
        old = ctx.save(self.db, "a", dict(revision=1, config=ctx.compatible(self.config)))
        self.assertFalse(old["sleep_enabled"])
        self.assertNotIn("sleep_enabled", old["config"])
        with self.assertRaisesRegex(ctx.ContextError, "revision_conflict"):
            ctx.save(self.db, "a", dict(revision=0, config=self.config, sleep_enabled=True))
        ctx.copy_branch(self.db, "a", "b")
        self.assertFalse(ctx.get(self.db, "b")["sleep_enabled"])
        ctx.save(self.db, "b", dict(revision=1, config=self.config, sleep_enabled=True))
        ctx.copy_branch(self.db, "a", "b")
        self.assertTrue(ctx.get(self.db, "b")["sleep_enabled"])
        self.assertFalse(ctx.get(self.db, "a")["sleep_enabled"])
        with ctx.database(self.db) as db:
            ctx.delete(db, "a")
        self.assertTrue(ctx.get(self.db, "a")["sleep_enabled"])

    def test_both_providers_get_frozen_cue_not_in_public_details(self):
        self.send()
        frozen = self.snap(200)
        mid = self.message(text="继续", snapshot=frozen)
        legacy = SimpleNamespace(RELAY_DB=self.db, build_ingest_messages=lambda text, **kw: [
            {"role": "system", "content": "persona"}, {"role": "user", "content": text}])
        ctx.save(self.db, "a", dict(revision=0, config=self.config, sleep_enabled=False))
        api = input_messages(legacy, "a", mid, "继续")
        native = load_image_web_message(self.db, api_session="a", canonical_message_id=mid,
                                        upload_dir=self.uploads, include_context=True)
        self.assertEqual(api[-1], {"role": "user", "content": "继续"})
        self.assertIn("不催睡", api[-2]["content"])
        self.assertIn(api[-2]["content"], native)
        self.assertNotIn("晚安", api[0]["content"])
        with sqlite3.connect(self.db) as db:
            meta = json.loads(db.execute("SELECT meta FROM messages WHERE id=?", (mid,)).fetchone()[0])
            facts = public_facts(db, "api", "a", mid, meta)
            self.assertIn("time", facts["context"])
            self.assertNotIn("soon", json.dumps(facts))
            self.assertNotIn("23:55", json.dumps(facts))

    def test_legacy_snapshot_bytes_and_corruption(self):
        old = dict(version=2, revision=1, state=None, relationship=None,
                   time={"timezone": "UTC", "local_time": "2026-12-13T16:00:00+00:00"})
        self.assertEqual(ctx.prompt_parts({ctx.META_KEY: old})[1],
                         '接收时间，勿推断作息或情绪。{"timezone":"UTC","local_time":"2026-12-13T16:00:00+00:00"}')
        self.send()
        frozen = self.snap(600)
        for change in [dict(weekday="周五"), dict(user_gap_seconds=-1), dict(rest="later"), dict(rest="x"),
                       dict(previous_user_time="wrong"), dict(timezone="\ninput"), dict(gap_seconds=True)]:
            with self.assertRaises(ctx.ContextError):
                ctx.prompt({ctx.META_KEY: {**frozen, "time": {**frozen["time"], **change}}})

    def test_read_only_preview_and_authentication(self):
        with sqlite3.connect(self.db) as db:
            self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name='web_session_context'").fetchone())
        self.assertIsNotNone(ctx.clock_preview(self.db, "a", "UTC")["time"])
        with sqlite3.connect(self.db) as db:
            self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name='web_session_context'").fetchone())

        def auth(request):
            if not request.headers.get("x-ok"):
                raise HTTPException(401)
        ok = {"x-ok": "1"}
        loop = FastAPI()
        legacy = SimpleNamespace(RELAY_DB=self.db, check_internal_auth=auth, read_internal_json=lambda r: r.json())
        install_loop(loop, legacy, SimpleNamespace(_session_lock=threading.Lock(),
                     session_authority=SimpleNamespace(row_for_session=lambda sid: sid == "a")))
        ctx.save(self.db, "a", dict(revision=0, config={**self.config, "tone": "hidden preference"}))
        self.send()
        with TestClient(loop) as internal:
            relay = SimpleNamespace(app=FastAPI(), check_auth=auth, dispatch_human_message=None,
                                    loop_json=lambda path: internal.get(path, headers=ok).json())
            install_relay(relay)
            with TestClient(relay.app) as web:
                url = "/app/sessions/a/context/clock?timezone=Asia%2FSingapore"
                self.assertEqual(web.get(url).status_code, 401)
                self.assertEqual(internal.get(url.replace("/app", "/loop")).status_code, 401)
                self.assertEqual(internal.get("/loop/sessions/foreign/context/clock", headers=ok).status_code, 404)
                res = web.get(url, headers=ok)
                self.assertIn("no-store", res.headers["cache-control"])
                self.assertEqual(res.json()["time"]["timezone"], "Asia/Singapore")
                self.assertNotIn("hidden", res.text)
                self.assertNotIn("晚安", res.text)
                self.assertNotIn("config", res.json())

    def test_dispatch_preserves_original_text_and_skips_replays(self):
        original = AsyncMock()
        relay = SimpleNamespace(app=FastAPI(), DB_PATH=self.db, brain_target=lambda: "loop",
                                dispatch_human_message=original)
        install_relay(relay)
        extra = dict(channel="web", source="relay", client_timezone="Asia/Tokyo")
        asyncio.run(relay.dispatch_human_message("晚安", api_session="a", extra_meta=extra))
        saved = original.await_args.kwargs["extra_meta"]
        self.assertEqual(original.await_args.args[0], "晚安")
        self.assertEqual(saved[ctx.META_KEY]["time"]["rest"], "goodnight")
        self.assertNotIn("client_timezone", saved)
        asyncio.run(relay.dispatch_human_message("晚安", api_session="a", extra_meta=extra,
                                                existing_message={"id": 1}))
        self.assertNotIn(ctx.META_KEY, original.await_args.kwargs["extra_meta"])
