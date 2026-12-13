"""Synthetic continuity checks. No model requests, account state or chat data."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend import web_session_context as ctx
from backend.api_web_generation import input_messages
from backend.codex_generation_images import load_image_web_message
from backend.web_continuation import preview
from backend.web_public_process import snapshot as public_facts
from backend.web_session_context_routes import install_loop, install_relay


class StateCapsuleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "fixture.db"
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY,ts,direction,kind,text,meta)")
        self.base = {**ctx.defaults(), "user_name": "读者", "assistant_name": "灯塔",
                     "identity": "故事校对员", "relationship": "阅读搭档", "tone": "简明",
                     "avoid": "空泛评价", "recent": "读完第一章", "project": "校对到第二章",
                     "agreements": "只看原文", "unresolved": "附录日期待查", "short_term": "今天在路上",
                     "short_term_until": "2099-01-01T00:00:00.000Z", "timezone": "Asia/Singapore"}
        self.old = ctx.compatible(ctx.defaults())

    def save(self, revision=0, sid="a", **changes):
        return ctx.save(self.path, sid, {"revision": revision, "config": {**self.base, **changes}})

    def test_frozen_user_background_matches_both_providers_and_public_facts_hide_content(self):
        self.save()
        frozen = ctx.snapshot(self.path, "a")
        meta = {"api_session": "a", "source": "relay", "channel": "web", ctx.META_KEY: frozen}
        with self.db:
            mid = self.db.execute("INSERT INTO messages(ts,direction,kind,text,meta) VALUES('now','in','user','继续',?)",
                                  (json.dumps(meta),)).lastrowid
        self.save(1, identity="新设定", short_term="明天再约")
        legacy = SimpleNamespace(RELAY_DB=self.path, build_ingest_messages=lambda text, **kw: [
            {"role": "system", "content": "base persona"}, {"role": "user", "content": text}])
        api = input_messages(legacy, "a", mid, "继续")
        native = load_image_web_message(self.path, api_session="a", canonical_message_id=mid,
                                        upload_dir=self.path.parent, include_context=True)
        self.assertEqual(api[0], {"role": "system", "content": "base persona"})
        self.assertEqual(api[-1], {"role": "user", "content": "继续"})
        self.assertEqual(api[-2], {"role": "user", "content": ctx.prompt(meta)})
        self.assertTrue(native.startswith(api[-2]["content"]))
        for text in ("故事校对员", "附录日期待查", "今天在路上", "阅读搭档", "校对到第二章", "简明"):
            self.assertEqual(native.count(text), 1)
        self.assertNotIn("新设定", native)
        for provider in ("api", "codex"):
            facts = public_facts(self.db, provider, "a", mid, meta)
            self.assertEqual(facts["context"], ["state", "relationship", "time"])
            self.assertNotIn("故事校对员", str(facts))
        self.assertIn("新设定", ctx.prompt({ctx.META_KEY: ctx.snapshot(self.path, "a")}))

    def test_expiration_uses_admission_time_even_when_clock_hidden(self):
        self.save(time_enabled=False)
        before = ctx.snapshot(self.path, "a", now=datetime(2098, 12, 31, 23, 59, 59, tzinfo=timezone.utc))
        at = ctx.snapshot(self.path, "a", now=datetime(2099, 1, 1, tzinfo=timezone.utc))
        self.assertEqual(before["revision"], at["revision"])
        self.assertIn("今天在路上", ctx.prompt({ctx.META_KEY: before}))
        self.assertNotIn("今天在路上", ctx.prompt({ctx.META_KEY: at}))
        self.assertIsNone(at["time"])
        self.assertEqual(at["state"]["unresolved"], "附录日期待查")
        self.assertNotEqual(ctx.prompt_parts({ctx.META_KEY: before})[0], ctx.prompt_parts({ctx.META_KEY: at})[0])
        self.save(1, short_term_until="2001-01-01T00:00:00.000Z")
        self.assertNotIn("今天在路上", preview(self.path, "a", "标题")["text"])

    def test_master_pause_keeps_values_out_of_send_and_review_without_erasing(self):
        self.save(capsule_enabled=False)
        now = ctx.snapshot(self.path, "a")
        self.assertTrue(all(now[k] is None for k in ("state", "relationship", "time")))
        self.assertIn("旧设置停用", ctx.prompt({ctx.META_KEY: now}))
        self.assertIsNone(ctx.review_identity(self.path, "a")["identity"])
        text = preview(self.path, "a", "标题")["text"]
        for value in ("故事校对员", "今天在路上", "附录日期待查", "简明"):
            self.assertNotIn(value, text)
        self.assertEqual(ctx.get(self.path, "a")["config"]["identity"], "故事校对员")
        self.save(1, state_enabled=False)
        self.assertIsNone(ctx.snapshot(self.path, "a")["state"])
        self.assertNotIn("附录日期待查", preview(self.path, "a", "标题")["text"])
        self.save(2, relationship_enabled=False)
        self.assertIsNone(ctx.review_identity(self.path, "a")["identity"])
        text = preview(self.path, "a", "标题")["text"]
        self.assertNotIn("故事校对员", text)
        self.assertIn("附录日期待查", text)
        self.assertIn("2099-01-01", text)

    def test_old_sqlite_and_client_keep_extension_and_cannot_unpause(self):
        ctx.get(self.path, "a")
        with self.db:
            self.db.execute("INSERT INTO web_session_context VALUES('a',1,?,'old')",
                            (json.dumps({**self.old, "project": "旧项目"}),))
        self.assertEqual(ctx.get(self.path, "a")["config"], {**ctx.defaults(), "project": "旧项目"})
        self.save(1, capsule_enabled=False)
        legacy = ctx.save(self.path, "a", {"revision": 2, "config": {**self.old, "project": "新项目"}})
        self.assertFalse(legacy["config"]["capsule_enabled"])
        self.assertEqual(legacy["config"]["project"], "新项目")
        self.assertEqual(legacy["config"]["identity"], "故事校对员")
        self.assertIsNone(ctx.snapshot(self.path, "a")["relationship"])
        self.save(3, state_enabled=False)
        with self.assertRaisesRegex(ctx.ContextError, "revision_conflict"):
            ctx.save(self.path, "a", {"revision": 4, "config": self.old})

    def test_versions_share_branch_is_independent_and_other_root_is_empty(self):
        self.save()
        with self.db:
            self.db.execute("CREATE TABLE web_message_versions(version_id TEXT PRIMARY KEY, root_id TEXT)")
            self.db.execute("INSERT INTO web_message_versions VALUES('v','a')")
        self.assertEqual(ctx.review_identity(self.path, "v"), ctx.review_identity(self.path, "a"))
        ctx.copy_branch(self.path, "v", "fork")
        self.save(1, sid="v", identity="修改后", unresolved="已修改")
        ctx.copy_branch(self.path, "a", "fork")
        self.assertEqual(ctx.snapshot(self.path, "fork")["state"]["unresolved"], "附录日期待查")
        self.assertEqual(ctx.snapshot(self.path, "a")["relationship"]["identity"], "修改后")
        self.assertEqual(ctx.review_identity(self.path, "other")["identity"], {})

    def test_reject_unknown_partial_and_invalid_limits_before_any_write(self):
        for extra in (dict(unknown="extra"), dict(short_term_until="2026-02-31T00:00:00.000Z"),
                      dict(short_term_until="2026-12-01"), dict(short_term=""), dict(capsule_enabled=1),
                      dict(unresolved="a"*601), dict(identity="a"*401), dict(short_term="a"*301),
                      dict(identity="\ud800"), dict(short_term_until=None)):
            with self.assertRaises(ctx.ContextError):
                self.save(**extra)
        with self.assertRaises(ctx.ContextError):
            ctx.save(self.path, "a", {"revision": 0, "config": {**self.old, "identity": "incomplete"}})
        self.assertEqual(ctx.get(self.path, "a")["revision"], 0)
        self.save(**{k:'"'*limit for k, limit in ctx.TEXT_LIMITS.items() if k != "timezone"})
        self.assertIn("short_term", ctx.prompt({ctx.META_KEY: ctx.snapshot(self.path, "a")}))
        self.save(1, **{k:"🌿"*limit for k, limit in ctx.TEXT_LIMITS.items() if k != "timezone"})
        report = preview(self.path, "a", "🌿"*240)
        self.assertTrue(report["partial"])
        self.assertIn("部分设置过长", report["text"])
        self.assertLessEqual(len(report["text"].encode("utf-16-le"))//2, 12000)

    def test_authenticated_identity_projection_only_returns_enabled_persona(self):
        def auth(request):
            if request.headers.get("x-fixture") != "allow":
                raise HTTPException(401)
        ok = {"x-fixture": "allow"}
        loop = FastAPI()
        legacy = SimpleNamespace(RELAY_DB=self.path, check_internal_auth=auth, read_internal_json=lambda req: req.json())
        integration = SimpleNamespace(_session_lock=threading.Lock(),
            session_authority=SimpleNamespace(row_for_session=lambda sid: sid == "a"))
        install_loop(loop, legacy, integration)
        with TestClient(loop) as internal:
            path = "/loop/sessions/a/context"
            self.assertEqual(internal.get(path+"/identity").status_code, 401)
            self.assertEqual(internal.get("/loop/sessions/b/context/identity", headers=ok).status_code, 404)
            result = internal.get(path, headers=ok).json()
            self.assertEqual(result["config"], self.old)
            self.assertEqual(result["capsule_version"], 1)
            result = internal.patch(path, headers=ok, json={"revision":0, "config":self.base}).json()
            self.assertEqual(result["config"], self.base)
            relay = SimpleNamespace(app=FastAPI(), check_auth=auth,
                loop_json=lambda route: internal.get(route, headers=ok).json(), dispatch_human_message=None)
            install_relay(relay)
            with TestClient(relay.app) as web:
                url = "/app/sessions/a/context/identity"
                self.assertEqual(web.get(url).status_code, 401)
                response = web.get(url, headers=ok)
                self.assertIn("no-store", response.headers["cache-control"])
                self.assertEqual(response.json(), {"ok":True, "contract_version":1, "root_id":"a", "revision":1,
                    "identity":{key:self.base[key] for key in ctx.PERSONA_FIELDS}})
