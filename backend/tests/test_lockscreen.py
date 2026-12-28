"""Loopback-only Web Push checks with a real sender and ephemeral recipient."""
import asyncio
import base64
import json
import os
import tempfile
import unittest
from unittest.mock import patch

import http_ece
import requests
from cryptography.hazmat.primitives import serialization as ser
from cryptography.hazmat.primitives.asymmetric import ec

from backend import homecoming, lockscreen
from backend.tests._support import NoNetworkMixin, load_app, request

AUTH = {"Authorization": "Bearer test-relay-secret"}
ORIGIN = "https://app.example.com"


def encode(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def public(key):
    return encode(key.public_key().public_bytes(ser.Encoding.X962, ser.PublicFormat.UncompressedPoint))


class TestPush(NoNetworkMixin, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        key = ec.generate_private_key(ec.SECP256R1())
        self.pem = key.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption()).decode()
        os.environ.update(VAPID_PRIVATE_PEM=self.pem, VAPID_PUBLIC_KEY=public(key), VAPID_SUBJECT=ORIGIN)
        self.m = load_app(self.temp.name, telegram=False, brain="desktop")
        self.addAsyncCleanup(self.m.push_delivery.close)
        self.phone = ec.generate_private_key(ec.SECP256R1())
        self.auth = os.urandom(16)
        self.sub = {"endpoint": "https://web.push.apple.com/test-phone", "preview": "minimal",
                    "keys": {"p256dh": public(self.phone), "auth": encode(self.auth)}}
        self.calls = []
        self.code = 201
        for stub in (patch("requests.post", self.provider), patch.object(lockscreen, "TEST_DELAY", 0.04),
                     patch.object(lockscreen, "RECEIPT_WINDOW", 0.04)):
            stub.start()
            self.addCleanup(stub.stop)

    def provider(self, endpoint, **kwargs):
        self.calls.append((endpoint, kwargs))
        result = requests.Response()
        result.status_code = self.code
        result._content = b""
        return result

    def decode(self, index=0):
        return json.loads(http_ece.decrypt(self.calls[index][1]["data"], private_key=self.phone,
                                           auth_secret=self.auth, version="aes128gcm"))

    async def post(self, path, body, code=200):
        response = await request(self.m, "POST", path, json=body, headers=AUTH)
        self.assertEqual(response.status_code, code)
        return response.json()

    async def enroll(self, **changes):
        res = await self.post("/app/subscribe", {**self.sub, **changes})
        return res["device"]

    async def finish(self):
        await asyncio.gather(*tuple(self.m.push_delivery.tasks))

    async def test_key_pair_and_auth(self):
        for path in ("subscribe", "unsubscribe", "push_device_test", "push_receipt", "push_test", "vapid_public", "homecoming"):
            res = await request(self.m, "GET" if path == "vapid_public" else "POST", "/app/" + path, json={})
            self.assertEqual(res.status_code, 401)
        r = await request(self.m, "GET", "/app/vapid_public", headers=AUTH)
        self.assertEqual(r.json()["key"], self.m.VAPID_PUBLIC_KEY)
        self.assertIsNone(lockscreen.signer(self.pem, public(self.phone), ORIGIN))
        self.assertIsNone(lockscreen.signer("invalid", public(self.phone), ORIGIN))
        with patch.object(self.m, "PUSH_KEY", None):
            await self.post("/app/subscribe", self.sub, 503)
            r = await request(self.m, "GET", "/app/vapid_public", headers=AUTH)
            self.assertFalse(r.json()["key"])

    async def test_validation_and_no_custom_test_target(self):
        for change in [{"endpoint": "https://other.example.com/address"}, {"endpoint": "http://web.push.apple.com/key"},
                       {"keys": {}}, {"preview": "wrong"}, {"keys": {"auth": "invalid", "p256dh": "invalid"}}]:
            await self.post("/app/subscribe", {**self.sub, **change}, 400)
        await self.post("/app/push_device_test", {"endpoint": self.sub["endpoint"], "action": "send"}, 400)
        self.assertFalse(self.calls)

    async def test_encrypted_device_test_only_after_delay(self):
        device = await self.enroll()
        await self.enroll(endpoint="https://fcm.googleapis.com/test-desktop")
        data = {"device": device, "action": "send"}
        self.assertEqual((await self.post("/app/push_device_test", data))["state"], "pending")
        self.assertEqual((await self.post("/app/push_device_test", data))["state"], "busy")
        self.assertFalse(self.calls)
        await self.finish()
        data["action"] = "check"
        self.assertEqual((await self.post("/app/push_device_test", data))["state"], "accepted")
        self.assertEqual(len(self.calls), 1)
        endpoint, args = self.calls[0]
        self.assertEqual(endpoint, self.sub["endpoint"])
        self.assertFalse(args["allow_redirects"])
        self.assertEqual(int(args["headers"]["ttl"]), 60)
        self.assertEqual(args["headers"]["content-encoding"], "aes128gcm")
        self.assertTrue(args["headers"]["authorization"].endswith("k=" + self.m.VAPID_PUBLIC_KEY))
        self.assertEqual(self.decode(), {"version": 1, "kind": "device-test"})
        with self.m.db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM messages").fetchone()[0], 0)

    async def test_desktop_does_not_silence_phone_and_one_receipt_is_scoped(self):
        await self.enroll()
        desktop = await self.enroll(endpoint="https://fcm.googleapis.com/test-desktop")
        self.m.app_subs.add(asyncio.Queue())
        msg = await self.post("/channel/out", {"type": "reply", "text": "sensitive", "api_session": "private"})
        await self.post("/app/push_receipt", {"device": desktop, "id": msg["id"]})
        await self.finish()
        self.assertEqual([s for s, _ in self.calls], [self.sub["endpoint"]])
        self.assertEqual(self.decode()["body"], "你有一条新消息")
        self.assertNotIn("session", self.decode())
        self.assertEqual(int(self.calls[0][1]["headers"]["ttl"]), 300)

    async def test_stream_only_final_reply_and_restart(self):
        await self.enroll(preview="full")
        self.m.init_db()
        chunk = {"type": "reply_delta", "stream_id": "s1", "api_session": "a", "text": "一封来信"}
        await self.post("/channel/out", chunk)
        await self.post("/channel/out", {"type": "thinking", "text": "private"})
        await self.finish()
        self.assertFalse(self.calls)
        await self.post("/channel/out", {**chunk, "done": True, "text": ""})
        await self.finish()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.decode()["body"], "一封来信")
        self.assertEqual(self.decode()["session"], "a")

    async def test_unsubscribe_cancels_pending_alerts(self):
        device = await self.enroll()
        self.m.app_subs.add(asyncio.Queue())
        await self.post("/channel/out", {"type": "reply", "text": "pending"})
        await self.post("/app/push_device_test", {"device": device, "action": "send"})
        await self.post("/app/unsubscribe", {"endpoint": self.sub["endpoint"]})
        await self.finish()
        self.assertFalse(self.calls)
        self.assertFalse(self.m.list_subscriptions())

    async def test_provider_errors(self):
        for code, expected in [(429, "failed"), (500, "failed"), (410, "expired"), (404, "expired")]:
            await self.enroll()
            self.code = code
            self.assertEqual(await self.m.send_subscription(self.sub, "{}"), expected)
            self.assertEqual(bool(self.m.list_subscriptions()), expected == "failed")
        with patch.object(self.m, "webpush", side_effect=self.m.WebPushException("offline")):
            self.assertEqual(await self.m.send_subscription(self.sub, "{}"), "failed")

    async def enable(self, device, on=True, quiet=False):
        return await self.post("/app/homecoming", {"op": "configure", "device": device, "enabled": on, "quiet": quiet})

    async def test_invite_is_opaque_bound_and_acknowledged_once(self):
        device = await self.enroll()
        other = await self.enroll(endpoint="https://fcm.googleapis.com/other")
        await self.enable(device)
        meta = {"api_session": "secret-room", "autonomous": True, "source": "autonomous_wake"}
        msg = self.m.save_message("out", "reply", "private", meta)
        await self.m.push_to_all(self.m.notification_from_message(msg), message=msg)
        await self.finish()
        self.assertEqual(len(self.calls), 2)
        idx = next(i for i, (target, _) in enumerate(self.calls) if target == self.sub["endpoint"])
        push = self.decode(idx)
        self.assertEqual(push["kind"], "invite")
        self.assertNotIn("home", self.decode(1 - idx))
        self.assertNotIn("secret-room", str(push))
        self.assertNotIn("private", str(push))
        item = {"ticket": push["home"], "device": device, "op": "resolve"}
        self.assertEqual((await request(self.m, "POST", "/app/homecoming", json=item)).status_code, 401)
        await self.enable(other)
        await self.post("/app/homecoming", dict(item, device=other), 410)
        await self.post("/app/homecoming", dict(item, ticket="bad"), 400)
        self.assertEqual(await self.post("/app/homecoming", item),
                         {"sid": "secret-room", "mid": msg["id"], "kind": "invite"})
        for _ in range(2):
            self.assertTrue((await self.post("/app/homecoming", dict(item, op="arrive")))["arrived"])
        await self.post("/app/homecoming", item, 410)
        with self.m.db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM messages").fetchone()[0], 1)

    async def test_trial_and_revoke(self):
        device = await self.enroll()
        await self.enable(device)
        trial = {"device": device, "op": "trial", "sid": "sample"}
        await self.post("/app/homecoming", trial, 404)
        self.m.save_message("in", "user", "test", {"api_session": "sample"})
        with patch.object(homecoming, "DELAY", 0.08):
            await self.post("/app/homecoming", trial)
            await self.post("/app/homecoming", trial, 429)
            self.assertFalse(self.calls)
            await self.finish()
            self.assertEqual(self.decode()["kind"], "trial")
            state = await self.post("/app/homecoming", {"op": "state", "device": device})
            self.assertEqual(state["trial"], "accepted")
            data = {"op": "resolve", "device": device, "ticket": self.decode()["home"]}
            self.assertEqual((await self.post("/app/homecoming", data))["mid"], 0)
            await self.enable(device, False)
            await self.post("/app/homecoming", data, 410)
            await self.enable(device)
            await self.post("/app/homecoming", trial)
            await self.post("/app/unsubscribe", {"endpoint": self.sub["endpoint"]})
            await self.finish()
            self.assertEqual(len(self.calls), 1)

    async def test_regular_tap_is_one_way_without_receipt(self):
        device = await self.enroll()
        await self.enable(device)
        await self.post("/channel/out", {"text": "hi", "type": "reply", "api_session": "a"})
        await self.finish()
        item = {"device": device, "op": "resolve", "ticket": self.decode()["home"]}
        await self.post("/app/homecoming", dict(item, op="arrive"), 410)
        self.assertEqual((await self.post("/app/homecoming", item))["kind"], "reply")
        await self.post("/app/homecoming", item, 410)
        with self.m.db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM gt_home_pass").fetchone()[0], 0)

    async def test_quiet_scope_and_expiry(self):
        self.assertTrue(homecoming.silent(True, 15 * 3600))
        self.assertTrue(homecoming.silent(True, 23 * 3600))
        self.assertFalse(homecoming.silent(True, 0))
        self.assertFalse(homecoming.silent(True, 14 * 3600))
        device = await self.enroll()
        await self.enable(device, quiet=True)
        with patch.object(homecoming, "silent", return_value=True):
            await self.post("/channel/out", {"text": "quiet", "type": "reply", "autonomous": True,
                                            "source": "autonomous_wake", "api_session": "a"})
            await self.finish()
            self.assertFalse(self.calls)
            await self.post("/channel/out", {"text": "normal", "type": "reply", "api_session": "a"})
            await self.finish()
            self.assertEqual(self.decode()["kind"], "reply")
        with self.m.db() as db:
            db.execute("UPDATE gt_home_pass SET created=1")
        await self.post("/app/homecoming", {"device": device, "op": "resolve", "ticket": self.decode()["home"]}, 410)

    async def test_homecall_from_canonical_turn_to_followup(self):
        from backend import api_web_generation as generation
        from backend import api_web_generation_relay
        from backend import web_mcp_chat as mcp
        from backend import web_relationship as rel
        from backend import web_session_context as ctx
        api_web_generation_relay.install(self.m)
        store = generation.Store(self.m.DB_PATH)
        store.initialize()
        device = await self.enroll()
        await self.enable(device)

        def turn(text):
            with self.m.db() as db:
                frozen = {"version": ctx.CURRENT_VERSION, "remarks": rel.freeze(db)}
            row = store.accept("a", text, {"channel": "web", "source": "relay", "api_session": "a",
                              "client_request_id": os.urandom(16).hex(), ctx.META_KEY: frozen})
            self.assertTrue(store.claim("a", row["id"], text))
            return row["id"], mcp.prepare(self.m.DB_PATH, "a", row["id"])

        mid, tools = turn("哥哥，喊我回家。")
        self.assertEqual(json.loads(await tools.invoke(homecoming.NAME, {"action": "call"}))["status"], "success")
        store.finish("a", mid, status="completed", text="回家啦。")
        with patch.object(homecoming, "DELAY", 0.05):
            for _ in range(2):
                await self.post("/channel/out", {"type": "reply", "channel": "web", "source": "api_generation",
                                "provider": "api", "api_session": "a", "generation_id": f"api-gen-{mid}"})
            await self.finish()
        self.assertEqual(len(self.calls), 1)
        push = self.decode()
        self.assertEqual(push["kind"], "invite")
        _, tools = turn("看得见我到家了吗？")

        async def status():
            return json.loads(await tools.invoke(homecoming.NAME, {"action": "status"}))["invitation"]
        data = {"op": "resolve", "device": device, "ticket": push["home"]}
        await self.post("/app/homecoming", data)
        self.assertEqual(await status(), "unconfirmed")
        await self.post("/app/homecoming", dict(data, op="arrive"))
        self.assertEqual(await status(), "arrived")

    async def test_only_requested_final_reply_is_delayed(self):
        device = await self.enroll()
        await self.enable(device)
        import time
        with self.m.db() as db:
            db.execute("INSERT INTO gt_home_request VALUES('a',1,?,?)", (device, int(time.time())))
        meta = {"channel": "web", "source": "codex_generation", "api_session": "a", "reply_to": "1", "finish_reason": "completed"}
        msg = self.m.save_message("out", "reply", "回家啦", meta)
        with patch.object(homecoming, "DELAY", 0.06):
            await self.m.push_to_all(self.m.notification_from_message(msg), message=msg)
            await self.post("/app/push_receipt", {"device": device, "id": msg["id"]})
            self.assertFalse(self.calls)
            await self.finish()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.decode()["kind"], "invite")
        with self.m.db() as db:
            db.execute("DELETE FROM messages")
        await self.post("/app/homecoming", {"device": device, "op": "resolve", "ticket": self.decode()["home"]}, 410)
