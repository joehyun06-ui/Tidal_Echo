"""Isolated shelf, real image codecs and local relay tests. No cloud calls."""
import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI, HTTPException
from PIL import Image

from backend import web_stickers as shelf
from backend.codex_generation_images import ImageMessageInput
from backend.codex_mcp_chat import McpCodexWorker
from backend.tests import test_codex_web_completion as completions


def picture(fmt="GIF", color="red", size=(18, 18)):
    stream = io.BytesIO()
    extra = {}
    if fmt == "GIF":
        extra = dict(save_all=True, append_images=[Image.new("RGB", size, "blue")], duration=60)
    Image.new("RGB", size, color).save(stream, format=fmt, **extra)
    return stream.getvalue()


class PrivateShelf(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "relay.db"
        app = FastAPI()

        def auth(req):
            if req.headers.get("authorization") != "Bearer fixture":
                raise HTTPException(401)

        shelf.install(SimpleNamespace(app=app, DB_PATH=str(self.path), check_auth=auth))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost/app/stickers/",
            headers={"Authorization": "Bearer fixture"}, follow_redirects=True,
        ))

    async def add(self, raw, name="抱抱"):
        # File name and MIME are intentionally untrusted.
        return await self.client.post("", data={"name": name}, files={"file": ("name.txt", raw, "text/plain")})

    async def test_no_url_tokens_or_anonymous_access_including_media(self):
        for url in ("", "?token=fixture", "12345678/image", "12345678/thumb"):
            self.client.headers.clear()
            for auth in ("", "Bearer bad"):
                res = await self.client.get(url, headers={"Authorization": auth})
                self.assertEqual(res.status_code, 401)
                self.assertIn("no-store", res.headers["cache-control"])
        self.client.headers["Authorization"] = "Bearer fixture"
        self.assertEqual((await self.client.get("?secret=fixture")).status_code, 400)
        self.assertEqual((await self.client.get("")).json()["items"], [])
        self.assertEqual((await self.client.get("12345678/image")).status_code, 404)
        self.assertFalse(shelf.database(self.path).exists())

    async def test_media_bytes_permissions_versions_and_removal(self):
        gif = picture()
        result = (await self.add(gif)).json()
        key = result["id"]
        self.assertEqual(result["items"], [dict(id=key, name="抱抱", size=len(gif),
                                                 animated=True, allowed=False, version=1)])
        self.assertEqual((await self.add(gif)).status_code, 409)
        image = await self.client.get(key + "/image")
        self.assertEqual(image.content, gif)
        self.assertEqual(image.headers["content-type"], "image/gif")
        self.assertIn("no-store", image.headers["cache-control"])
        self.assertEqual(image.headers["x-content-type-options"], "nosniff")
        thumb = await self.client.get(key + "/thumb")
        self.assertEqual(Image.open(io.BytesIO(thumb.content)).format, "PNG")
        change = dict(version=1, name="贴贴", allowed=True)
        self.assertEqual((await self.client.patch(key, json={**change, "allowed": 1})).status_code, 400)
        updated = (await self.client.patch(key, json=change)).json()["items"][0]
        self.assertEqual((updated["name"], updated["allowed"], updated["version"]), ("贴贴", True, 2))
        self.assertEqual((await self.client.patch(key, json=change)).status_code, 409)
        for v, status in ((1, 409), (2, 200)):
            self.assertEqual((await self.client.request("DELETE", key, json={"version": v})).status_code, status)
        for suffix in ("/thumb", "/image"):
            self.assertEqual((await self.client.get(key + suffix)).status_code, 404)
        with patch.object(shelf.secrets, "randbelow", side_effect=[int(key)-10_000_000,
                                                                  (int(key)+1) % 90_000_000]):
            new = (await self.add(gif)).json()
        self.assertNotEqual(key, new["id"])
        self.assertFalse(new["items"][0]["allowed"])

    async def test_types_bounds_and_validation(self):
        raw = picture("PNG")
        for name in ("a\nb", "a"*25, "  ", "[sticker:12345678]", "a\u202eb"):
            self.assertEqual((await self.add(raw, name)).status_code, 400)
        for data, status in [(b"<svg></svg>", 415), (picture("PNG", size=(4097, 1)), 413),
                             (b"0" * (shelf.MAX_FILE+1), 413)]:
            self.assertEqual((await self.add(data)).status_code, status)
        self.assertFalse(shelf.database(self.path).exists())
        for fmt in ("PNG", "JPEG", "WEBP"):
            res = await self.add(picture(fmt), fmt)
            self.assertEqual(res.status_code, 200)
            self.assertFalse(res.json()["items"][0]["animated"])
        for field in ("MAX_TOTAL", "MAX_COUNT"):
            with patch.object(shelf, field, 2):
                self.assertEqual((await self.add(picture())).status_code, 507)
        self.assertEqual(len((await self.client.get("")).json()["items"]), 3)

    def create_pair(self):
        enabled = shelf.change(self.path, "POST", {"name": "贴贴"}, raw=picture())["id"]
        blocked = shelf.change(self.path, "POST", {"name": "仅自己"}, raw=picture("PNG"))["id"]
        shelf.change(self.path, "PATCH", dict(version=1, allowed=True, name="贴贴"), enabled)
        return enabled, blocked

    def test_provider_only_gets_authorized_list_and_user_chosen_label(self):
        enabled, blocked = self.create_pair()
        prompt = [{"role": "system", "content": "system"},
                  {"role": "assistant", "content": f"[sticker:{blocked}]"},
                  {"role": "user", "content": [{"type": "text", "text": "今天好呀"},
                                               {"type": "image_url", "image_url": {"url": "fixture"}}]}]
        sent = shelf.api_messages(self.path, prompt)
        self.assertIn(enabled, str(sent))
        self.assertNotIn(blocked, str(sent))
        self.assertNotIn("仅自己", str(sent))
        self.assertEqual(sent[-1], prompt[-1])
        self.assertIn(blocked, str(prompt))
        prompt[-1]["content"][0]["text"] = f"[sticker:{blocked}]"
        sent = shelf.api_messages(self.path, prompt, voice=True)
        self.assertEqual(len(sent), len(prompt))
        self.assertIn("【表情包：仅自己】", str(sent[-1]))
        self.assertNotIn(enabled, str(sent))
        self.assertNotIn(blocked, str(sent))

    def test_reply_selection_revocation_and_voice(self):
        enabled, blocked = self.create_pair()
        marker = f"[sticker:{enabled}]"
        meta = dict(finish_reason="completed")
        text = shelf.finalize(self.path, f"你好\n[sticker:{blocked}]{marker}{marker}", {}, meta)
        self.assertEqual(text, "你好\n" + marker)
        self.assertEqual(meta["sticker_id"], enabled)
        for reason, source in (("completed", {"web_context_v1": {"voice_request": 1}}),
                               ("interrupted", {}), ("failed", {})):
            meta = dict(finish_reason=reason)
            self.assertEqual(shelf.finalize(self.path, "hello" + marker, source, meta), "hello")
            self.assertNotIn("sticker_id", meta)
        meta = dict(finish_reason="completed")
        sample = chr(96) + marker + chr(96)
        self.assertEqual(shelf.finalize(self.path, sample, {}, meta), sample)
        self.assertNotIn("sticker_id", meta)
        shelf.change(self.path, "PATCH", dict(version=2, allowed=False, name="贴贴"), enabled)
        self.assertEqual(shelf.finalize(self.path, marker, {}, meta), "【表情暂不可用】")
        self.assertNotIn("sticker_id", meta)

    async def test_native_codex_dispatch_with_images(self):
        enabled, blocked = self.create_pair()
        worker = object.__new__(McpCodexWorker)
        worker.runtime = SimpleNamespace(relay_db=self.path)
        worker.chat_mcp = SimpleNamespace(active={"api_session": "fixture", "canonical_message_id": 1})
        worker.store_path = None
        input_msg = ImageMessageInput(f"[sticker:{blocked}]", (object(),))
        with patch("backend.private_inline.prepare", AsyncMock(return_value="")), \
             patch("backend.codex_wake.preceding", return_value=""), \
             patch.object(McpCodexWorker.__mro__[1], "_dispatch_turn", new_callable=AsyncMock) as dispatch:
            await worker._dispatch_turn(3, object(), input_msg, "fixture")
        sent = dispatch.await_args.args[2]
        self.assertEqual(sent.images, input_msg.images)
        self.assertIn("【表情包：仅自己】", sent.text)
        self.assertNotIn(blocked, sent.text)
        self.assertIn(enabled, sent.text)
        self.assertIn(blocked, input_msg.text)

    def test_codex_callback_replay_is_stable_after_revocation(self):
        f = completions.CodexWebCompletionTest()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.path = f.path
        enabled, _ = self.create_pair()
        text = "嗯。\n【表情包：贴贴】"
        reply = f.complete(text=text)["message"]
        self.assertEqual(reply["text"], f"嗯。\n[sticker:{enabled}]")
        self.assertEqual(reply["meta"]["sticker_id"], enabled)
        shelf.change(self.path, "DELETE", {"version": 2}, enabled)
        self.assertTrue(f.complete(text=text)["duplicate"])
        with self.assertRaisesRegex(completions.codex_web_completion.CodexWebCompletionError, "conflict"):
            f.complete(text=text+"!")
