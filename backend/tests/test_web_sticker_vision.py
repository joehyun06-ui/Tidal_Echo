"""Exercise manual-only suggestions without cloud calls or real credentials."""
import base64
import io
import sqlite3
import tempfile
import unittest
import uuid
from contextlib import nullcontext
from pathlib import Path
from threading import RLock
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from PIL import Image, PngImagePlugin

from backend import web_sticker_vision as vision, web_stickers as shelf
from backend.tests import test_codex_generation_protocol as protocol
from backend.tests.test_web_stickers import picture
from backend.web_session_provider_authority import WebSessionProviderAuthority

URL = "/app/stickers/recognize"


class ManualRecognition(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / "relay.db"
        self.config = {"sessions": [{"id": "source", "title": "私人会话", "provider": "api"},
                                    {"id": "native", "title": "另一个会话", "provider": "codex"}],
                       "active_session": "source"}
        self.model = AsyncMock(return_value={"outcome": "success", "text": "小猫伸爪要抱抱"})
        self.runtime = SimpleNamespace(generation_enabled=True)
        self.route = dict(model="test-vision", key="mock", url="http://localhost")
        def auth(req):
            if req.headers.get("authorization") != "Bearer fixture":
                raise HTTPException(401)
        legacy = SimpleNamespace(RELAY_DB=self.path, run_model=self.model, check_internal_auth=auth,
                                 read_internal_json=lambda request: request.json(), load_config=lambda: self.config,
                                 main_chain=lambda: [self.route, {"model": "never-used"}])
        headers = {"Authorization": "Bearer fixture"}
        loop, app = FastAPI(), FastAPI()
        vision.install_loop(loop, legacy, WebSessionProviderAuthority(legacy), RLock(),
                            self.runtime, SimpleNamespace(usage_collector=None))
        self.loop = self.enterContext(TestClient(loop, headers=headers))
        self.proxy = Mock(side_effect=lambda path, method, body: self.loop.request(method, path, json=body).json())
        shelf.install(SimpleNamespace(app=app, DB_PATH=self.path, check_auth=auth, loop_json=self.proxy))
        self.client = self.enterContext(TestClient(app, headers=headers))

    def post(self, *, url=URL, raw=None, key=None, **overrides):
        fields = dict(provider="api", session_id="source", request_id=str(uuid.uuid4()))
        if key:
            fields.update(id=key, version="1")
        fields.update(overrides)
        files = None if key else {"file": ("private-name.gif", raw or picture(), "image/gif")}
        return self.client.post(url, data=fields, files=files)

    def test_no_silent_recognition_or_automatic_write(self):
        raw = picture()
        key = shelf.change(self.path, "POST", {"name": "我的原名"}, raw=raw)["id"]
        before = shelf.read(self.path)
        self.client.get("/app/stickers")
        self.client.get("/app/stickers/"+key+"/thumb")
        self.client.get("/app/stickers/"+key+"/image")
        shelf.api_messages(self.path, [{"role": "user", "content": f"[sticker:{key}]"}])
        self.proxy.assert_not_called()
        self.model.assert_not_awaited()
        res = self.post(key=key)
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()["name"], "小猫伸爪要抱抱")
        self.assertIn("no-store", res.headers["cache-control"])
        self.assertEqual(before, shelf.read(self.path))
        self.assertEqual(shelf.read(self.path, key)[0], raw)
        args, opts = self.model.await_args
        self.assertEqual(opts["selected_route"], self.route)
        self.assertFalse(opts["allow_fallback"])
        self.assertEqual(len(args[0]), 2)
        for s in ("我的原名", "私人会话", key, "private-name", "data:image/gif"):
            self.assertNotIn(s, str(args))
        parts = args[0][1]["content"]
        self.assertEqual([p["type"] for p in parts], ["text", "image_url"])
        data = base64.b64decode(parts[1]["image_url"]["url"].split(",")[1])
        with Image.open(io.BytesIO(data)) as im:
            self.assertEqual(im.size, (448, 224))
            self.assertGreater(im.getpixel((112, 112))[0], 220)
            self.assertGreater(im.getpixel((336, 112))[2], 220)
        with sqlite3.connect(self.path) as db:
            self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name='messages'").fetchone())

    def test_unsaved_file_strips_metadata_and_duplicates_do_not_rebill(self):
        data = io.BytesIO()
        meta = PngImagePlugin.PngInfo()
        meta.add_text("Location", "private-location")
        Image.new("RGBA", (800, 350), (120, 0, 0, 180)).save(data, "PNG", pnginfo=meta)
        rid = str(uuid.uuid4())
        result = self.post(raw=data.getvalue(), request_id=rid)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["request_id"], rid)
        packed = self.proxy.call_args.kwargs["body"]
        self.assertEqual(packed["frames"], 1)
        jpeg = base64.b64decode(packed["jpeg"])
        self.assertNotIn(b"private-location", jpeg)
        self.assertTrue(len(jpeg) < vision.MAX_PREVIEW)
        self.assertFalse(shelf.database(self.path).exists())
        self.assertEqual(self.post(raw=data.getvalue(), request_id=rid).json()["error"], "vision_duplicate")
        self.model.assert_awaited_once()

    def test_reject_bad_input_before_dispatch(self):
        with TestClient(self.client.app) as anonymous:
            self.assertEqual(anonymous.post(URL+"?token=fixture").status_code, 401)
        self.assertEqual(self.loop.post(vision.ROUTE, headers={"Authorization": ""}).status_code, 401)
        for args in (dict(raw=b"<svg/>"), dict(url=URL+"?debug=1"), dict(request_id="bad"),
                     dict(provider="unsupported"), dict(session_id="bad/id"), dict(extra="no")):
            self.assertGreaterEqual(self.post(**args).status_code, 400)
        key = shelf.change(self.path, "POST", {"name": "秘密"}, raw=picture())["id"]
        self.assertEqual(self.post(key=key, version="2").json()["error"], "stale")
        self.proxy.assert_not_called()
        self.assertEqual(self.post(session_id="missing").json()["error"], "vision_session")
        self.assertEqual(self.post(session_id="native").json()["error"], "vision_session")
        self.model.assert_not_awaited()

    def test_uncertain_rejected_or_invalid_results_are_never_retried(self):
        for bad in ("NO_IMAGE", "a\nb", "[sticker:15555555]", "x"*25, "", "<script>"):
            self.model.return_value = {"outcome": "success", "text": bad}
            self.assertEqual(self.post().json(), {"error": "vision_failed"})
        self.model.side_effect = TimeoutError("private error")
        rid = str(uuid.uuid4())
        self.assertEqual(self.post(request_id=rid).json(), {"error": "vision_uncertain"})
        self.assertEqual(self.post(request_id=rid).json(), {"error": "vision_duplicate"})
        self.assertEqual(self.model.await_count, 7)

    def test_native_ephemeral_image_turn_and_cleanup(self):
        fixture = protocol.GenerationProtocolTest()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        transport = fixture.happy_transport()
        transport.close = AsyncMock()
        transport.responses["config/read"] = {"config": {"mcp_servers": {"fixture": {}}}}
        original = transport.responses["thread/start"]
        def ephemeral(params):
            thread = original(params)
            thread["thread"]["ephemeral"] = params["ephemeral"]
            thread["sandbox"] = {"type": "readOnly"}
            thread["approvalPolicy"] = "never"
            return thread
        transport.responses["thread/start"] = ephemeral
        def scope(**kwargs):
            transport.handler = kwargs["handler"]
            return transport
        def finish(params):
            transport.image_path = Path(params["input"][1]["path"])
            transport.image_bytes = transport.image_path.read_bytes()
            turn = {"id": "turn-123", "status": "completed", "items": [
                {"type": "agentMessage", "phase": "final_answer", "text": "猫猫贴贴"}]}
            transport.handler("turn/completed", {"threadId": "thr-123", "turn": turn})
            return {"turn": {"id": "turn-123", "status": "inProgress"}}
        transport.responses["turn/start"] = finish
        self.runtime.config = SimpleNamespace(store_path=fixture.root)
        self.runtime.foundation = SimpleNamespace(activity_gate=SimpleNamespace(generation=nullcontext),
            generation=SimpleNamespace(config=fixture.config()), runtime=SimpleNamespace(scope=scope))
        pin = {"model": "gpt-5.6-sol", "reasoning_effort": "high", "model_provider": "openai"}
        with patch("backend.web_codex_rewrite._pin", return_value=pin):
            res = self.post(provider="codex", session_id="native")
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()["name"], "猫猫贴贴")
        self.model.assert_not_awaited()
        starts = [p for method, p in transport.calls if method == "thread/start"]
        self.assertEqual(len(starts), 1)
        self.assertTrue(starts[0]["ephemeral"])
        self.assertEqual(starts[0]["dynamicTools"], [])
        self.assertEqual(starts[0]["config"]["mcp_servers"]["fixture"], {"enabled": False})
        turns = [p for method, p in transport.calls if method == "turn/start"]
        self.assertEqual(len(turns), 1)
        self.assertEqual([p["type"] for p in turns[0]["input"]], ["text", "localImage"])
        self.assertTrue(transport.image_bytes.startswith(b"\xff\xd8"))
        self.assertFalse(transport.image_path.exists())
        transport.close.assert_awaited_once()

    def test_unavailable_codex_does_not_use_api(self):
        self.runtime.generation_enabled = False
        self.assertEqual(self.post(provider="codex", session_id="native").json()["error"], "vision_unavailable")
        self.model.assert_not_awaited()
