import json
import sqlite3
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend import web_branch_map as branches, web_session_context as ctx
from backend.tests import test_web_session_fork as api_fixture, test_web_codex_fork as native
from backend.tests import test_web_message_versions as versions
from backend.web_session_context_routes import install_loop, install_relay
from backend.web_session_fork import fork_conversation


class BranchTests(unittest.TestCase):
    setUp = api_fixture.WebSessionForkTests.setUp
    fork = api_fixture.WebSessionForkTests.fork
    rows = api_fixture.WebSessionForkTests.rows
    version = versions.MessageVersionTests.version

    def read(self, target="a", source=None):
        return branches.read(self.path, self.authority, target, source)

    def write(self, source, body, target="a"):
        return branches.merge(self.path, self.authority, target, source, body)

    def note(self, sid, **changes):
        old = ctx.get(self.path, sid)
        ctx.save(self.path, sid, {"revision": old["revision"], "config": {**old["config"], **changes}})

    def add(self, sid, text, **meta):
        with sqlite3.connect(self.path) as db:
            return db.execute("INSERT INTO messages(ts,direction,kind,text,meta) VALUES ('now','out','reply',?,?)",
                              (text, json.dumps({"api_session": sid, **meta}))).lastrowid

    def test_nested_version_fork_and_sibling(self):
        sibling = self.fork()["created"]["id"]
        edge, _ = self.version()
        version = edge["version_id"]
        mid = self.add(version, "confidential")
        branch = fork_conversation(self.authority, version, dict(self.body, request_id=str(uuid.uuid4()), message_id=mid),
                                   relay_db=self.path)["created"]["id"]
        tree = self.read(branch)
        self.assertEqual(tree["api_session"], branch)
        self.assertFalse(tree["partial"])
        self.assertNotIn("confidential", json.dumps(tree))
        nodes = {n["id"]: n for n in tree["nodes"]}
        self.assertEqual(set(nodes), {"a", sibling, version, branch})
        self.assertEqual(nodes[branch]["parent_id"], version)
        self.assertEqual(nodes[branch]["point"], {"role": "assistant", "message_id": mid})
        self.assertEqual(nodes[version]["kind"], "regenerate")
        self.assertEqual(nodes[version]["root_id"], "a")
        self.assertEqual(nodes[sibling]["parent_id"], "a")
        self.assertEqual(nodes[sibling]["root_id"], sibling)
        with patch.object(branches, "MAX_NODES", 3):
            limited = self.read(branch)
            self.assertTrue(limited["partial"])
            self.assertEqual([n["id"] for n in limited["nodes"]], ["a", version, branch])

    def test_legacy_receipt_required_and_read_never_migrates(self):
        sid = self.fork()["created"]["id"]
        with sqlite3.connect(self.path) as db:
            db.execute("DROP TABLE web_branch_points")
            db.execute("DROP TABLE web_session_context")
        self.assertEqual(self.read(sid)["nodes"][1]["point"]["message_id"], 4)
        self.assertEqual(self.read("a", sid)["target_revision"], 0)
        with sqlite3.connect(self.path) as db:
            self.assertFalse(branches._exists(db, "web_branch_points"))
            self.assertFalse(branches._exists(db, "web_session_context"))
            db.execute("UPDATE web_session_forks SET fingerprint='bad'")
        self.assertEqual(self.read(sid)["nodes"][0]["kind"], "unknown")
        self.assertEqual(len(self.read()["nodes"]), 1)
        with self.assertRaisesRegex(ctx.ContextError, "unrelated"):
            self.read("a", sid)

    def test_closed_or_missing_origin(self):
        sid = self.fork()["created"]["id"]
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE messages SET meta=json_set(meta,'$.web_deleted',1) WHERE id=4")
        self.assertIsNone(self.read()["nodes"][1]["point"])
        with sqlite3.connect(self.path) as db:
            branches.forget(db, "a")
            self.assertEqual(db.execute("SELECT count(*) FROM web_branch_points").fetchone()[0], 0)
        self.authority.save_sessions([self.authority.row_for_session(sid)], sid)
        self.assertEqual(self.read(sid)["nodes"][0]["kind"], "unknown")
        with self.assertRaisesRegex(ctx.ContextError, "missing"):
            self.read("a")

    def test_unrelated_and_cross_provider_absent(self):
        for provider in ["codex", "api"]:
            self.authority.publish_row(dict(id=provider, provider=provider, title="secret"), activate=False)
            self.assertNotIn("secret", str(self.read()))
            with self.assertRaisesRegex(ctx.ContextError, "unrelated"):
                self.read("a", provider)
        with self.assertRaisesRegex(ctx.ContextError, "unrelated"):
            self.read("a", "a")

    def test_excerpt_limits_and_omissions(self):
        sid = self.fork()["created"]["id"]
        self.assertFalse(self.read("a", sid)["excerpts"])
        for i in range(16):
            self.add(sid, str(i))
        self.add(sid, "好" * 601)
        for meta in [{"private": True}, {"whisper": "x"}, {"web_deleted": {}}, {"voice": True},
                     {"attachments": [{}]}, {"attachments": "invalid"}, {"version_copy": True}]:
            self.add(sid, "hidden", **meta)
        result = self.read("a", sid)
        self.assertNotIn("hidden", str(result))
        self.assertEqual(len(result["excerpts"]), 12)
        first = result["excerpts"][0]
        self.assertEqual(first["text"], "好"*600)
        self.assertTrue(first["truncated"])

    def test_selection_only_unchanged_history_and_no_replay(self):
        self.note("a", recent="之前", project="原项目", identity="隐私", tone="语气", unresolved="待办")
        sid = self.fork()["created"]["id"]
        self.note(sid, project="新进度")
        source = ctx.get(self.path, sid)
        old = ctx.get(self.path, "a")
        messages = [self.rows(k) for k in ["a", sid]]
        review = self.read("a", sid)
        self.assertNotIn("隐私", str(review))
        self.assertNotIn("待办", str(review))
        self.assertEqual(review["suggestions"]["project"], "新进度")
        body = dict(proof=review["proof"], entries={"recent": " 结论 ", "agreements": "只在本窗"})
        saved = self.write(sid, body)
        self.assertEqual(saved["applied"], ["agreements", "recent"])
        self.assertEqual(saved["revision"], 2)
        with self.assertRaisesRegex(ctx.ContextError, "review_changed"):
            self.write(sid, body)
        self.assertEqual(ctx.get(self.path, "a")["config"], {**old["config"], "recent": "之前\n结论", "agreements": "只在本窗"})
        self.assertEqual(ctx.get(self.path, sid), source)
        self.assertEqual([self.rows(k) for k in ["a", sid]], messages)

    def test_shared_version_uses_one_root(self):
        edge, _ = self.version(message_id=3, mode="edit")
        sid = edge["version_id"]
        self.note("a", project="共用")
        review = self.read(sid, "a")
        self.assertIsNone(review["suggestions"])
        self.assertEqual(review["target"]["kind"], "edit")
        self.write("a", dict(proof=review["proof"], entries={"project": "补充"}), sid)
        self.assertEqual(ctx.get(self.path, sid), ctx.get(self.path, "a"))
        self.assertEqual(ctx.get(self.path, sid)["config"]["project"], "共用\n补充")

    def test_stale_preview_on_message_settings_and_title(self):
        sid = self.fork()["created"]["id"]
        for change in (lambda: self.add(sid, "新内容"), lambda: self.note(sid, recent="变更"),
                       lambda: self.authority.patch_session(sid, {"title": "新标题"}),
                       lambda: self.note("a", state_enabled=False)):
            proof = self.read("a", sid)["proof"]
            change()
            with self.assertRaisesRegex(ctx.ContextError, "review_changed"):
                self.write(sid, dict(proof=proof, entries={"recent": "追加"}))
        self.assertIsNone(self.read("a", sid)["current"])
        self.assertIsNone(self.read(sid, "a")["suggestions"])
        with self.assertRaisesRegex(ctx.ContextError, "review_changed"):
            self.write(sid, dict(proof=self.read("a", sid)["proof"], entries={"recent": "追加"}))
        self.assertFalse(ctx.get(self.path, "a")["config"]["recent"])

    def test_invalid_payload_limits_duplicates_and_rollback(self):
        sid = self.fork()["created"]["id"]
        self.note("a", project="先\n旧\n值\n后", recent="原")
        proof = self.read("a", sid)["proof"]
        old = ctx.get(self.path, "a")
        for entries in ({}, [], {"tone": "abc"}, {"recent": " "}, {"recent": False}, {"project": "\0"},
                        {"recent": "好", "project": "旧\n值"}, {"recent": "🪶"*999}):
            with self.assertRaises(ctx.ContextError):
                self.write(sid, dict(proof=proof, entries=entries))
        with self.assertRaises(ctx.ContextError):
            self.write(sid, dict(proof=proof, entries={"project": "ok"}, overwrite=True))
        self.assertEqual(ctx.get(self.path, "a"), old)
        self.write(sid, dict(proof=proof, entries={"recent": "🪶"*998}))
        self.assertEqual(len(ctx.get(self.path, "a")["config"]["recent"]), 1000)

    def test_competing_submissions_commit_once(self):
        sid = self.fork()["created"]["id"]
        proof = self.read("a", sid)["proof"]

        def submit(i):
            try:
                return self.write(sid, dict(proof=proof, entries={"project": str(i)}))["revision"]
            except ctx.ContextError as error:
                return error.status
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(submit, [1, 2])), [1, 409])

    def test_both_authenticated_layers(self):
        sid = self.fork()["created"]["id"]

        def auth(request):
            if not request.headers.get("x-fixture"):
                raise HTTPException(401)

        ok = {"x-fixture": "yes"}
        loop = FastAPI()
        legacy = SimpleNamespace(RELAY_DB=self.path, check_internal_auth=auth, read_internal_json=lambda req: req.json())
        install_loop(loop, legacy, SimpleNamespace(_session_lock=threading.Lock(), session_authority=self.authority))
        with TestClient(loop) as internal:
            def proxy(path, method="GET", body=None):
                res = internal.request(method, path, json=body, headers=ok)
                if res.status_code >= 400:
                    raise HTTPException(res.status_code)
                return res.json()
            relay = SimpleNamespace(app=FastAPI(), check_auth=auth, loop_json=proxy, dispatch_human_message=None)
            install_relay(relay)
            with TestClient(relay.app) as web:
                url = "/app/sessions/a/branch-merge/" + sid
                for method, path in (("GET", url), ("POST", url), ("GET", "/app/sessions/a/branch-map")):
                    self.assertEqual(web.request(method, path).status_code, 401)
                    self.assertEqual(internal.request(method, path.replace("/app/", "/loop/")).status_code, 401)
                    self.assertIn("no-store", web.get(path, headers=ok).headers["cache-control"])
                review = web.get(url, headers=ok).json()
                body = dict(proof=review["proof"], entries={"project": "本周"})
                self.assertEqual(web.post(url, json=body, headers=ok).json()["revision"], 1)
                self.assertEqual(web.post(url, json=body, headers=ok).status_code, 409)
                self.assertEqual(web.get(url+"x", headers=ok).status_code, 409)


class NativeBranchTests(unittest.IsolatedAsyncioTestCase):
    setUp = native.WebCodexForkTests.setUp
    fork = native.WebCodexForkTests.fork

    async def test_empty_prefix_first_question_and_replay(self):
        sid = (await self.fork(message_id=1))["created"]["id"]
        self.assertEqual((await self.fork(message_id=1))["created"]["id"], sid)
        result = branches.read(self.relay, self.authority, sid)
        self.assertEqual(result["nodes"][1]["point"], {"role": "user", "message_id": 1})
        with sqlite3.connect(self.relay) as db:
            db.execute("DROP TABLE web_branch_points")
        self.assertEqual(branches.read(self.relay, self.authority, sid)["nodes"][0]["kind"], "unknown")

    async def test_legacy_question_uses_receipt_not_last_reply(self):
        sid = (await self.fork(message_id=3))["created"]["id"]
        with sqlite3.connect(self.relay) as db:
            db.execute("DROP TABLE web_branch_points")
        result = branches.read(self.relay, self.authority, sid)
        self.assertEqual(result["nodes"][1]["point"], {"role": "user", "message_id": 3})
