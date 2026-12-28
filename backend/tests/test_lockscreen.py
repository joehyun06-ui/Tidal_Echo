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

from backend import lockscreen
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
        for path in ("subscribe", "unsubscribe", "push_device_test", "push_receipt", "push_test", "vapid_public"):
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
