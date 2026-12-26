"""Isolated owner endpoint and real httpx wire format; no live keys or speech."""

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend import web_elevenlabs as el

ROUTE = "/app/elevenlabs"
KEY = "offline-" + "test-only" * 4
VID = "ExampleVoice00000001"
SOUND = b"ID3" + bytes(50)
CFG = {**el.DEFAULT, "voice_id": VID, "speed": 105, "stability": 36, "similarity": 80}
SAMPLE = {"text": "把灯留着。我还想再听一会儿。", "profile": CFG, "attempt": "e" * 32}


class Voice(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "relay.db"
        self.calls = []
        self.handler = self.ok
        original = httpx.AsyncClient

        def factory(**kw):
            self.assertFalse(kw["follow_redirects"])
            self.assertFalse(kw["trust_env"])
            return original(**kw, transport=httpx.MockTransport(self.wire))

        self.enterContext(patch.object(el.httpx, "AsyncClient", factory))

        def auth(req):
            if req.headers.get("authorization") != "Bearer local-test":
                raise HTTPException(401)

        owner = SimpleNamespace(app=FastAPI(), check_auth=auth, DB_PATH=self.path)
        el.install(owner)
        self.client = self.enterContext(TestClient(owner.app))
        self.client.headers.update({"authorization": "Bearer local-test"})
        self.rev = 0

    def wire(self, req):
        self.assertEqual(req.url.scheme, "https")
        self.assertEqual(req.url.host, "api.elevenlabs.io")
        self.assertEqual(req.headers["xi-api-key"], KEY)
        self.assertNotIn("authorization", req.headers)
        self.assertNotIn(KEY, str(req.url))
        self.calls.append(req)
        return self.handler(req)

    def ok(self, req):
        if req.url.path == "/v1/user":
            return httpx.Response(
                200, json={"user_id": "private-account", "api_key": KEY, "email": "private@example.com"}
            )
        if req.url.path == "/v2/voices":
            return httpx.Response(
                200,
                json={
                    "voices": [
                        {
                            "voice_id": VID,
                            "name": "归汀",
                            "preview_url": "https://invalid.local",
                            "labels": {"personal": True},
                        },
                        {"voice_id": "../private", "name": "invalid"},
                        {"voice_id": "invalid00", "name": KEY},
                    ],
                    "has_more": True,
                    "next_page_token": "second-page",
                },
            )
        self.assertEqual(req.url.path, "/v1/text-to-speech/" + VID)
        return httpx.Response(200, headers={"content-type": "audio/mpeg", "x-sensitive": KEY}, content=SOUND)

    def read(self):
        r = self.client.get(ROUTE)
        self.assertEqual(r.status_code, 200)
        self.assertIn("no-store", r.headers["cache-control"])
        self.assertNotIn(KEY, r.text)
        return r.json()

    def post(self, op, code=200, **kw):
        rev = kw.pop("revision", self.rev)
        r = self.client.post(ROUTE, json={"action": op, "revision": rev, **kw})
        self.assertEqual(r.status_code, code)
        self.assertIn("no-store", r.headers["cache-control"])
        self.assertNotIn(KEY.encode(), r.content)
        self.assertNotIn(KEY, str(r.headers))
        if r.headers["content-type"] == "audio/mpeg":
            return r.content
        self.assertNotIn("private-account", r.text)
        self.assertNotIn("private@example.com", r.text)
        data = r.json()
        if "revision" in data:
            self.assertEqual(data["revision"], self.rev + 1)
            self.rev = data["revision"]
        return data

    def connect(self):
        r = self.post("connect", key=KEY)
        self.assertFalse(r["enabled"])
        self.assertTrue(r["connected"])

    def enable(self):
        self.connect()
        self.assertTrue(self.post("enable", enabled=True)["enabled"])

    def test_private_routing_defaults_only_for_legacy_config_and_never_audition(self):
        self.connect()
        self.post("save", profile=CFG)
        old = el.current(self.path)["config"]
        pair = {"voice_en": {"id": "ExampleEnglish0001", "label": "First"},
                "voice_zh": {"id": "ExampleChinese0002", "label": "Second"}}
        with patch.dict(os.environ, {"GUITING_SPEECH_VOICES": json.dumps(pair)}):
            view = self.read()
            self.assertTrue(view["language_voices"])
            self.assertEqual(view["voice_labels"], {"voice_en": "First", "voice_zh": "Second"})
            self.assertEqual(el.current(self.path)["config"], old)
            self.assertEqual(view["profile"]["voice_id"], VID)
            for lang in ("en", "zh"):
                self.assertEqual(el.speaking_profile(CFG, lang),
                                 {**CFG, "voice_id": pair["voice_" + lang]["id"], "model_id": "eleven_v4"})
            custom = {**CFG, "voice_en": "SelectedVoice0001", "voice_zh": ""}
            self.post("save", profile=custom)
            self.post("save", profile={**CFG, "speed": 110})
            result = self.read()["profile"]
            self.assertEqual(result, {**custom, "speed": 110})
            self.assertEqual(el.speaking_profile(result, "zh")["voice_id"], VID)
            self.assertEqual(el.speaking_profile(result, "en")["voice_id"], custom["voice_en"])
            for invalid in ({"voice_en": VID}, {"voice_en": "", "voice_zh": "sk_" + VID},
                            {"voice_zh": "", "voice_en": "../wrong"}):
                self.post("save", 400, profile={**CFG, **invalid})
            self.post("disconnect")
            self.assertEqual(self.read()["voice_labels"], {})
        for broken in ("[", "{}", '{"voice_en": false}'):
            with patch.dict(os.environ, {"GUITING_SPEECH_VOICES": broken}):
                self.assertEqual(el.saved_profile(CFG), CFG)
        self.assertEqual(len(self.calls), 1)

    def test_bearer_required_and_settings_do_not_dial(self):
        self.assertFalse(self.read()["connected"])
        self.assertEqual(self.read()["profile"], el.DEFAULT)
        self.post("preview", 409, **SAMPLE)
        self.post("save", 409, profile=CFG)
        self.post("voices", 409, cursor="")
        self.client.headers.pop("authorization")
        for method in ("get", "post"):
            self.assertEqual(self.client.request(method, ROUTE + "?token=local-test").status_code, 401)
            self.assertEqual(
                self.client.request(method, ROUTE, headers={"authorization": "Bearer wrong"}).status_code, 401
            )
        self.assertFalse(self.calls)

    def test_account_is_checked_and_encrypted_with_separate_owner_key(self):
        self.connect()
        self.assertEqual(self.calls[0].method, "GET")
        self.assertEqual(self.calls[0].url.path, "/v1/user")
        self.assertNotIn(KEY.encode(), self.path.read_bytes())
        self.assertNotIn(b"private-account", self.path.read_bytes())
        self.assertEqual(Path(str(self.path) + ".elevenlabs.mcp-key").stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.read()["revision"], 1)
        self.post("connect", 409, key=KEY)
        self.post("preview", 403, **SAMPLE)
        self.assertEqual(len(self.calls), 1)
        self.post("verify")
        self.assertEqual(len(self.calls), 2)

    def test_bad_key_and_upstream_error_never_log_out_or_reveal_provider_body(self):
        for code, want in ((401, 403), (403, 403), (429, 429), (500, 502), (307, 502)):
            self.handler = lambda req, code=code: httpx.Response(
                code, headers={"location": "https://other.invalid"}, text=KEY
            )
            self.post("connect", want, key=KEY)
        self.assertFalse(self.read()["connected"])
        self.assertEqual(len(self.calls), 5)
        self.assertFalse(Path(str(self.path) + ".elevenlabs.mcp-key").exists())

    def test_voices_paging_exposes_only_names_and_ids(self):
        self.connect()
        data = self.post("voices", cursor="")
        self.assertEqual(data, {"ok": True, "voices": [{"name": "归汀", "id": VID}], "cursor": "second-page"})
        self.assertEqual(self.calls[-1].url.params["page_size"], "100")
        self.handler = lambda req: httpx.Response(200, json={"voices": [], "has_more": False})
        self.assertFalse(self.post("voices", cursor=data["cursor"])["cursor"])
        self.assertEqual(self.calls[-1].url.params["next_page_token"], data["cursor"])

    def test_preview_only_explicit_sample_and_duplicate_not_charged(self):
        self.enable()
        self.assertEqual(self.post("preview", **SAMPLE), SOUND)
        call = self.calls[-1]
        self.assertEqual(call.method, "POST")
        self.assertEqual(call.url.params["output_format"], "mp3_44100_128")
        self.assertEqual(
            json.loads(call.content),
            {
                "text": SAMPLE["text"],
                "model_id": "eleven_multilingual_v2",
                "voice_settings": {"speed": 1.05, "stability": 0.36, "similarity_boost": 0.8},
            },
        )
        self.assertEqual(self.read()["profile"], el.DEFAULT)
        self.assertNotIn(SAMPLE["text"].encode(), self.path.read_bytes())
        self.assertEqual(self.post("preview", 409, **SAMPLE)["error"], "duplicate")
        self.assertEqual(len(self.calls), 2)

    def test_save_pause_and_disconnect_are_local_and_revision_scoped(self):
        self.enable()
        self.post("save", profile=CFG)
        self.post("enable", enabled=False)
        self.assertEqual(self.read()["profile"], CFG)
        self.post("preview", 403, **SAMPLE)
        self.post("enable", 409, revision=1, enabled=True)
        self.post("disconnect")
        self.assertFalse(self.read()["connected"])
        self.assertFalse(self.read()["enabled"])
        self.assertEqual(self.read()["profile"], el.DEFAULT)
        self.assertIsNone(el.current(self.path)["token"])
        self.assertEqual(len(self.calls), 1)
        self.post("preview", 409, revision=2, **SAMPLE)

    def test_reject_unknown_keys_bodies_and_untrusted_voice_parameters(self):
        for raw in ('{"action":"connect","action":"connect","revision":0}', "[]", "null"):
            self.assertEqual(
                self.client.post(
                    ROUTE, content=raw, headers={"content-type": "application/json"}
                ).status_code,
                400,
            )
        self.assertEqual(self.client.post(ROUTE, content=KEY).status_code, 400)
        self.post("connect", 413, key="x" * 17000)
        self.post("connect", 400, revision=False, key=KEY)
        self.post("connect", 400, key=KEY + "\n")
        self.post("connect", 400, key=KEY, url="https://example.org")
        self.enable()
        self.post("enable", 400, enabled=1)
        for values in (
            {"speed": 69},
            {"speed": 121},
            {"similarity": -1},
            {"stability": True},
            {"stability": 101},
            {"voice_id": "../inject/path"},
            {"voice_id": "sk_" + VID},
            {"model_id": "unknown"},
            {"session": "x"},
        ):
            self.post("save", 400, profile={**CFG, **values})
            self.post("preview", 400, **{**SAMPLE, "profile": {**CFG, **values}})
        for value in ("", "  ", "<speech>", "x" * 121, KEY):
            self.post("preview", 400, **{**SAMPLE, "text": value})
        self.post("preview", 400, **SAMPLE, message_id=53)
        self.assertEqual(len(self.calls), 1)

    def test_timeout_no_retry_including_repeat_with_same_attempt(self):
        self.enable()

        def timeout(req):
            raise httpx.ReadTimeout(KEY)

        self.handler = timeout
        self.post("preview", 502, **SAMPLE)
        self.post("preview", 409, **SAMPLE)
        self.assertEqual(len(self.calls), 2)

    def test_v4_preview_uses_performance_script_and_supported_settings_only(self):
        self.enable()
        cfg = {**CFG, "model_id": "eleven_v4"}
        self.post("save", profile=cfg)
        text = "Really? You’re still awake?"
        self.assertEqual(self.post("preview", **{**SAMPLE, "profile": cfg, "text": text}), SOUND)
        self.assertEqual(
            json.loads(self.calls[-1].content),
            {
                "model_id": "eleven_v4",
                "text": "[amused] Really? ... You’re still awake? [small chuckle]",
                "voice_settings": {"stability": 0.36, "similarity_boost": 0.8},
            },
        )
        self.assertEqual(self.read()["profile"], cfg)
        self.assertNotIn(b"small chuckle", self.path.read_bytes())
        self.assertEqual(len(self.calls), 2)

    def test_disconnect_during_preview_discards_audio(self):
        self.enable()

        def disconnect(req):
            el.save(self.path, el.current(self.path), enabled=0, token=None, verified=0)
            return self.ok(req)

        self.handler = disconnect
        self.assertEqual(self.post("preview", 409, **SAMPLE)["error"], "changed")
        self.assertFalse(self.read()["connected"])

    def test_inflight_and_stale_previews_cannot_spend_twice(self):
        self.enable()
        el.reserve(self.path, self.rev, "f" * 32)
        self.post("preview", 429, **SAMPLE)
        self.post("preview", 409, revision=1, **SAMPLE)
        self.assertEqual(len(self.calls), 1)

    def test_preview_rejects_wrong_or_oversized_content(self):
        self.enable()
        for n, (mime, data) in enumerate(
            (
                ("text/html", b"<html>"),
                ("audio/mpeg", b"not audio"),
                ("audio/mpeg", b"ID3" + b"x" * el.MAX_MP3),
            )
        ):
            self.handler = lambda req, m=mime, d=data: httpx.Response(
                200, headers={"content-type": m}, content=d
            )
            with patch.object(el.time, "time", return_value=1900000000 + n * 15):
                self.post("preview", 502, **{**SAMPLE, "attempt": str(n) * 32})

    def test_corrupt_credentials_can_still_be_disconnected(self):
        self.enable()
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE web_elevenlabs SET token=x'0012'")
        self.post("verify", 503)
        self.post("disconnect")
        self.assertFalse(self.read()["connected"])
        self.assertEqual(len(self.calls), 1)
