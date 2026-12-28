"""Web Push for the single-owner relay. No account data in delivery signals."""
import asyncio
import base64
import hashlib
import json
import os
import re
import time
from urllib.parse import urlsplit

RECEIPT_WINDOW = 1.5
TEST_DELAY = 8
TEST_TTL = 60
PROVIDERS = {
    "web.push.apple.com", "fcm.googleapis.com", "updates.push.services.mozilla.com",
    "push.services.mozilla.com", "android.googleapis.com",
}


def device_id(endpoint):
    return hashlib.sha256(endpoint.encode("utf-8")).hexdigest()


def signer(private, public, subject):
    """Fail closed for a missing dependency, invalid subject or mismatched keys."""
    if not private or not public or not subject:
        return None
    try:
        from cryptography.hazmat.primitives import serialization
        from py_vapid import Vapid

        if private.startswith("-----BEGIN"):
            key = Vapid.from_pem(private.encode())
        elif os.path.isfile(private):
            key = Vapid.from_file(private)
        else:
            key = Vapid.from_string(private)
        raw = key.public_key.public_bytes(serialization.Encoding.X962,
                                          serialization.PublicFormat.UncompressedPoint)
        if base64.urlsafe_b64encode(raw).decode().rstrip("=") != public.rstrip("="):
            return None
        key.sign({"aud": "https://web.push.apple.com", "sub": subject})
        return key
    except Exception:  # noqa: BLE001 - optional library, do not expose key parser errors
        return None


def valid_subscription(sub):
    """Only browser push services. Validate existing rows too before sending."""
    try:
        from cryptography.hazmat.primitives.asymmetric import ec

        endpoint = sub["endpoint"]
        if not isinstance(endpoint, str) or len(endpoint) > 4096 or not re.fullmatch(r"https://[!-~]+", endpoint):
            return False
        url = urlsplit(endpoint)
        host = url.hostname or ""
        if (url.netloc != host or not url.path.strip("/") or url.fragment or "\\" in endpoint or
                not (host in PROVIDERS or host.endswith((".push.apple.com", ".notify.windows.com")))):
            return False
        keys = sub["keys"]
        key, auth = keys["p256dh"], keys["auth"]
        if not re.fullmatch(r"[A-Za-z0-9_-]{87}=?", key) or not re.fullmatch(r"[A-Za-z0-9_-]{22}(==)?", auth):
            return False
        raw = base64.urlsafe_b64decode(key.rstrip("=") + "=")
        if raw[0] != 4:
            return False
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), raw)
        return len(base64.urlsafe_b64decode(auth.rstrip("=") + "==")) == 16
    except (KeyError, IndexError, TypeError, ValueError, ImportError):
        return False


class DirectPost:
    """pywebpush requests adapter. Don't follow a provider redirect."""
    @staticmethod
    def post(*args, **kwargs):
        import requests
        return requests.post(*args, allow_redirects=False, **kwargs)


class Delivery:
    """Transient, per-device acknowledgements and opt-in diagnostics."""
    def __init__(self):
        self.pending = {}
        self.tests = {}
        self.tasks = set()

    def spawn(self, coro):
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def close(self):
        tasks = tuple(self.tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.tests.clear()
        self.pending.clear()

    def acknowledge(self, mid, device):
        if mid in self.pending and device in self.pending[mid]:
            self.pending[mid].discard(device)

    def queue(self, mid, devices, wait, deliver):
        if mid in self.pending:
            return
        self.pending[mid] = set(devices)

        async def run():
            try:
                if wait:
                    await asyncio.sleep(RECEIPT_WINDOW)
                if self.pending[mid]:
                    await deliver(self.pending[mid])
            except Exception:  # noqa: BLE001 - isolate asynchronous provider work
                print("[web-push] delivery unavailable", flush=True)
            finally:
                self.pending.pop(mid, None)

        self.spawn(run())

    def cancel_test(self, device):
        self.tests.pop(device, None)

    def test(self, device, check_only, deliver):
        now = time.monotonic()
        self.tests = {k: v for k, v in self.tests.items() if now - v["start"] < 300}
        previous = self.tests.get(device)
        if check_only:
            return previous["state"] if previous else "unknown"
        if previous and (previous["state"] == "pending" or now - previous["start"] < 15):
            return "busy"
        info = self.tests[device] = {"state": "pending", "start": now}

        async def run():
            try:
                await asyncio.sleep(TEST_DELAY)
                if self.tests.get(device) is not info:
                    return
                data = json.dumps({"version": 1, "kind": "device-test"})
                info["state"] = await deliver(device, data)
            except Exception:  # noqa: BLE001 - isolate asynchronous provider work
                info["state"] = "failed"
            print("[web-push] device test " + info["state"], flush=True)

        self.spawn(run())
        return "pending"
