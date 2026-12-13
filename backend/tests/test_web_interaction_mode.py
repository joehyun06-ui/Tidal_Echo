"""V108. Local settings, relay/loop auth and frozen inputs for both providers."""
from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3
from types import SimpleNamespace
import unittest

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend import web_interaction_mode as modes, web_session_context as ctx
from backend import web_session_context_routes as routes
from backend.api_web_generation import input_messages
from backend.codex_generation_images import load_image_web_message
from backend.codex_generation_protocol import input_digest
from backend.tests import test_web_session_context as chat, test_usage_ledger_creation as creation


def patch(mode, revision=0, root="a"):
    return dict(root_id=root, revision=revision, mode=mode)


class InteractionModeTests(unittest.TestCase):
    setUp = chat.SessionContextTests.setUp
    message = chat.SessionContextTests.message

    def test_get_does_not_initialize_and_does_not_read_out_other_fields(self):
        first = modes.read(self.db, "a")
        self.assertEqual((first["mode"], first["revision"]), ("", 0))
        self.assertEqual(len(first["presets"]), 6)
        with sqlite3.connect(self.db) as conn:
            self.assertFalse(conn.execute("SELECT 1 FROM sqlite_master WHERE name='web_session_context'").fetchone())
        ctx.save(self.db, "a", dict(revision=0, config=self.config, sleep_enabled=False))
        response = modes.save(self.db, "a", patch("安慰", 1))
        self.assertNotIn("config", response)
        self.assertNotIn(self.config["user_name"], json.dumps(response, ensure_ascii=False))
        restored = ctx.get(self.db, "a")
        self.assertEqual(restored["config"], dict(self.config, mode="安慰"))
        self.assertFalse(restored["sleep_enabled"])
        self.assertEqual(modes.read(self.db, "a"), response)
        self.assertEqual(modes.save(self.db, "a", patch("安慰", 2)), response)

    def test_all_presets_persist_until_changed_and_reset_preserves_preferences(self):
        ctx.save(self.db, "a", dict(revision=0, config=self.config))
        for i, (_, name, cue) in enumerate(modes.PRESETS, 1):
            modes.save(self.db, "a", patch(name, i))
            for _ in range(2):
                snap = ctx.snapshot(self.db, "a")
                self.assertEqual(snap["state"]["mode"], name + " · " + cue)
                self.assertLessEqual(len(snap["state"]["mode"]), ctx.TEXT_LIMITS["mode"])
                self.assertIn(cue, ctx.prompt({ctx.META_KEY: snap}))
                self.assertEqual(modes.read(self.db, "a")["mode"], name)
        modes.save(self.db, "a", patch("", 7))
        self.assertNotIn("mode", ctx.snapshot(self.db, "a")["state"])
        self.assertEqual(ctx.get(self.db, "a")["config"], self.config)

    def test_legacy_names_and_custom_values(self):
        for key, label in modes.ALIASES.items():
            ctx.save(self.db, key, dict(revision=0, config=dict(self.config, mode=key)))
            self.assertEqual(modes.read(self.db, key)["selected"], label)
            self.assertIn(modes.CUES[label], ctx.snapshot(self.db, key)["state"]["mode"])
            self.assertEqual(ctx.get(self.db, key)["config"]["mode"], key)
        raw = "想说说书里的插图 🌷"
        modes.save(self.db, "a", patch(raw))
        self.assertEqual(ctx.snapshot(self.db, "a")["state"]["mode"], raw)
        self.assertEqual(modes.read(self.db, "a")["selected"], raw)

    def test_disabled_capsule_or_state_never_reenabled(self):
        for key in ("capsule_enabled", "state_enabled"):
            ctx.save(self.db, key, dict(revision=0, config={**self.config, key: False}))
            result = modes.save(self.db, key, patch("玩闹", 1, key))
            self.assertFalse(result[key])
            snap = ctx.snapshot(self.db, key)
            self.assertIsNone(snap["state"])
            self.assertNotIn("玩闹", ctx.prompt({ctx.META_KEY: snap}))
            self.assertEqual(ctx.get(self.db, key)["config"]["mode"], "玩闹")

    def test_frozen_inputs_and_historical_replay(self):
        modes.save(self.db, "a", patch("技术工作"))
        frozen = ctx.snapshot(self.db, "a", "UTC")
        mid = self.message(snapshot=frozen)
        legacy = SimpleNamespace(RELAY_DB=self.db, build_ingest_messages=lambda text, **kw: [
            {"role": "system", "content": "original persona"}, {"role": "user", "content": text}])
        api = input_messages(legacy, "a", mid, "合成问题")
        codex = load_image_web_message(self.db, canonical_message_id=mid, api_session="a",
                                       upload_dir=self.uploads, include_context=True, expected_text="合成问题")
        self.assertEqual(api[0]["content"], "original persona")
        self.assertEqual(api[-1]["content"], "合成问题")
        self.assertEqual(api[-2]["role"], "user")
        self.assertIn(modes.CUES["技术工作"], api[-2]["content"])
        self.assertTrue(codex.startswith(api[-2]["content"]))
        modes.save(self.db, "a", patch("安静陪伴", 1))
        self.assertEqual(codex, load_image_web_message(self.db, canonical_message_id=mid, api_session="a",
                         upload_dir=self.uploads, include_context=True, expected_digest=input_digest(codex)))
        self.assertIn(modes.CUES["安静陪伴"], ctx.snapshot(self.db, "a")["state"]["mode"])
        old = dict(frozen, state={"mode": "技术工作"})
        self.assertNotIn(modes.CUES["技术工作"], ctx.prompt({ctx.META_KEY: old}))

    def test_version_sharing_fork_and_replay(self):
        with sqlite3.connect(self.db) as conn:
            conn.execute("CREATE TABLE web_message_versions(version_id TEXT PRIMARY KEY, root_id TEXT)")
            conn.execute("INSERT INTO web_message_versions VALUES ('v','a')")
        modes.save(self.db, "v", patch("写作 / AU"))
        self.assertEqual(modes.read(self.db, "a")["mode"], "写作 / AU")
        ctx.copy_branch(self.db, "v", "b")
        self.assertEqual(modes.read(self.db, "b")["mode"], "写作 / AU")
        modes.save(self.db, "b", patch("玩闹", 1, "b"))
        ctx.copy_branch(self.db, "v", "b")
        self.assertEqual(modes.read(self.db, "b")["mode"], "玩闹")
        self.assertEqual(modes.read(self.db, "v")["mode"], "写作 / AU")
        self.assertEqual(modes.read(self.db, "unrelated")["mode"], "")

    def test_stale_form_and_two_devices(self):
        def choose(mode):
            try:
                return modes.save(self.db, "a", patch(mode))["revision"]
            except ctx.ContextError as exc:
                return exc.status
        with ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(pool.map(choose, ["安慰", "技术工作"]), [1, 409])
        with self.assertRaisesRegex(ctx.ContextError, "revision_conflict"):
            ctx.save(self.db, "a", dict(revision=0, config=self.config))
        ctx.save(self.db, "a", dict(revision=1, config=self.config))
        with self.assertRaisesRegex(ctx.ContextError, "revision_conflict"):
            modes.save(self.db, "a", patch("玩闹", 1))
        self.assertEqual(ctx.get(self.db, "a")["config"], self.config)

    def test_invalid_payload_and_wrong_root(self):
        for invalid in [None, {}, patch(True), patch("x", True), patch("a\x00b"), patch("z"*81),
                        patch("x", -1), patch("x", 2**53), patch("\ud800"), dict(patch(""), tone="other")]:
            with self.assertRaises(ctx.ContextError):
                modes.save(self.db, "a", invalid)
        with self.assertRaisesRegex(ctx.ContextError, "revision_conflict"):
            modes.save(self.db, "a", patch("玩闹", 0, "b"))
        self.assertEqual(modes.read(self.db, "a")["revision"], 0)


class RelayTests(unittest.IsolatedAsyncioTestCase):
    setUp = creation.CreationTests.setUp
    make = creation.CreationTests.make

    async def test_two_authenticated_hops_both_providers_and_revocation(self):
        def auth(r):
            if r.headers.get("authorization") != "synthetic":
                raise HTTPException(401)
        headers = {"authorization": "synthetic"}
        self.legacy.check_internal_auth = auth
        self.legacy.read_internal_json = lambda request: request.json()
        loop = FastAPI()
        routes.install_loop(loop, self.legacy, self.integration)
        with TestClient(loop) as internal:
            def via(path, method, body):
                r = internal.request(method, path, json=body, headers=headers)
                if not r.is_success:
                    raise HTTPException(r.status_code)
                return r.json()
            relay = SimpleNamespace(app=FastAPI(), check_auth=auth, DB_PATH=self.relay,
                                    loop_json=via, dispatch_human_message=None)
            routes.install_relay(relay)
            with TestClient(relay.app) as api:
                for sid in ("a", "b"):
                    path = f"/app/sessions/{sid}/context/mode"
                    for method in ("GET", "PATCH"):
                        self.assertEqual(internal.request(method, path.replace("/app/", "/loop/")).status_code, 401)
                        self.assertEqual(api.request(method, path).status_code, 401)
                    initial = api.get(path, headers=headers)
                    self.assertIn("no-store", initial.headers["cache-control"])
                    self.assertEqual(initial.json()["mode"], "")
                    body = patch("安静陪伴", root=sid)
                    saved = api.patch(path, headers=headers, json=body)
                    self.assertIn("no-store", saved.headers["cache-control"])
                    self.assertEqual(saved.json()["mode"], "安静陪伴")
                    self.assertEqual(api.get(path, headers=headers).json(), saved.json())
                    self.assertEqual(api.patch(path, headers=headers, json=body).status_code, 409)
                    self.assertEqual(api.patch(path, headers=headers, json=None).status_code, 400)
                    self.assertEqual(api.patch(path, headers=headers, content="X"*17000).status_code, 400)
                self.assertEqual(api.get("/app/sessions/missing/context/mode", headers=headers).status_code, 404)
