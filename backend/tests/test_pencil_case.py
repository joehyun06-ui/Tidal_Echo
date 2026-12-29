"""Both Web providers, actual brush worker, temporary DB and private uploads only."""
from contextlib import closing
import json
import os
from pathlib import Path
import secrets
import sqlite3
import tempfile
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from PIL import Image, ImageChops
from jsonschema import Draft202012Validator

from backend import api_web_generation as api, codex_generation_store as jobs
from backend import chat_choices, pencil_runtime
from backend import codex_mcp_chat as native, codex_web_completion as completion
from backend import pencil_case as drawing, pencil_scene as scene, web_mcp_chat as mcp
from backend.tests import test_web_journal as jt

LETTER = dict(style="both", caption="把今晚的月亮，寄给你。", layers=[
    dict(kind="moon", x=65, y=21, size=19, angle=-12),
    dict(kind="star", x=48, y=17, size=5),
    dict(kind="curve", points=[11,76,43,77,87,75], width=.9, color="brown"),
    dict(kind="rabbit", x=42, y=54, size=49, angle=-6),
    dict(kind="letter", x=68, y=71, size=23, angle=-12),
    dict(kind="flower", x=23, y=68, size=19, angle=-42),
])
SAIL = dict(style="penwash", layers=[
    dict(kind="shape", points=[20,65,79,65,67,72,36,72], color="#236e85"),
    dict(kind="wash", points=[50,20,55,60,77,60], color="rose"),
    dict(kind="hatch", points=[45,58,20,58,45,40]),
    dict(kind="line", points=[49,65,49,20], width=2.5),
    dict(kind="oval", x=80, y=18, size=10, height=11, color="yellow"),
    dict(kind="label", x=30, y=28, text="南风"),
])


class Drawing(IsolatedAsyncioTestCase):
    turn = jt.Journal.turn

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = root / "relay.db"
        self.uploads = root / "uploads"
        self.enterContext(patch.dict(os.environ, RELAY_UPLOAD_DIR=str(self.uploads), RELAY_PUBLIC_PREFIX=""))
        self.turn("请画张明信片，蜡笔和钢笔淡彩各一张")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DROP TABLE api_web_generations")
        self.store = api.Store(self.path)
        self.store.initialize()
        with self.store.db() as db:
            db.execute("INSERT INTO api_web_generations(message_id,session_id,status,created_at) VALUES(1,'a','running',1)")

    async def invoke(self, args=LETTER):
        context = mcp.prepare(self.path, "a", 1)
        self.assertIn(drawing.definition(), context.definitions())
        return json.loads(await context.invoke(drawing.NAME, args))

    def finish(self, status="completed"):
        self.store.finish("a", 1, status=status, text="寄给你了。")
        return self.store.notification("a", 1)["message"]["meta"]

    def image(self, obj):
        self.assertEqual(obj["mime"], "image/jpeg")
        self.assertRegex(obj["url"], r"^/uploads/att-[a-zA-Z0-9_-]{14}\.jpg$")
        path = self.uploads / Path(obj["url"]).name
        self.assertEqual(path.stat().st_size, obj["size"])
        with Image.open(path) as im:
            self.assertEqual(im.size, (900, 1030))
            self.assertEqual(im.format, "JPEG")
            self.assertFalse(im.getexif())
            return im.convert("RGB")

    async def test_api_both_brushes_retry_and_one_reply(self):
        spec = drawing.definition()["parameters"]
        Draft202012Validator.check_schema(spec)
        Draft202012Validator(spec).validate(LETTER)
        result = await self.invoke()
        self.assertEqual(result["styles"], ["crayon", "penwash"])
        self.assertNotIn("uploads", str(result))
        with patch.object(drawing, "render", side_effect=AssertionError("duplicate drawing")):
            self.assertEqual(await self.invoke(), result)
            self.assertEqual((await self.invoke(SAIL))["error"], "style_already_drawn")
        self.assertEqual(list(self.uploads.iterdir()), [])
        meta = self.finish()
        self.assertNotIn("layers", str(meta))
        a, b = meta["attachments"]
        self.assertEqual((a["name"], b["name"]), ("蜡笔画.jpg","钢笔淡彩.jpg"))
        crayon, pen = self.image(a), self.image(b)
        self.assertIsNotNone(ImageChops.difference(crayon, pen).getbbox())
        for im in (crayon, pen):
            self.assertLess(im.crop((200,280,573,669)).convert("L").getextrema()[0], 125)
            self.assertLess(im.crop((125,880,775,970)).convert("L").getextrema()[0], 125)
        self.assertEqual(self.finish()["attachments"], [a,b])
        self.assertEqual(len(list(self.uploads.iterdir())), 2)

    async def test_untrusted_arguments_and_render_budget(self):
        invalid = [
            dict(LETTER, style="anything"), dict(LETTER, script="pass"), dict(LETTER, caption="A"*100),
            dict(LETTER, layers=[dict(kind="line", points=[0,1,float("inf"),4])]),
            dict(LETTER, layers=[dict(kind="wash", points=[0,1,20,30])]),
            dict(LETTER, layers=[dict(kind="label", x=1, y=1, text="hello")]),
            dict(LETTER, layers=[dict(kind="oval", x=1, y=1, size=95)]*20),
            dict(LETTER, layers=[dict(kind="moon", x=31, y=42, url="file://private")]),
            dict(LETTER, layers=[dict(kind="moon", x=31, y=42, color="red", size=True)]),
        ]
        with patch.object(drawing, "render", side_effect=AssertionError("should reject")):
            for args in invalid:
                self.assertEqual((await self.invoke(args))["status"], "error")
        self.assertNotIn("attachments", self.finish())

    async def test_private_and_nonimage_not_available_photo_does_not_enable_other_tools(self):
        with self.store.db() as db:
            original = json.loads(db.execute("SELECT meta FROM messages WHERE id=1").fetchone()[0])

        def change(**flags):
            meta = {**original, **flags}
            if flags.get("world"):
                meta["web_context_v1"] = {**original["web_context_v1"], "world":{"id":"demo"}}
            with self.store.db() as db:
                db.execute("UPDATE messages SET meta=? WHERE id=1", (json.dumps(meta),))

        for flags in ({"whisper":True}, {"private":True}, {"autonomous":True},
                      {"attachments":[{"kind":"audio"}]}, {"sensitive":True}, {"world":True},
                      {"pending_eligible":False}):
            change(**flags)
            ctx = mcp.prepare(self.path, "a", 1)
            self.assertNotIn(drawing.definition(), ctx.definitions())
            with self.assertRaises(mcp.McpError):
                await ctx.invoke(drawing.NAME, SAIL)
        change(attachments=[dict(kind="image", url="/uploads/unread.jpg")])
        ctx = mcp.prepare(self.path, "a", 1)
        self.assertIsNone(ctx.cards)
        self.assertIsNone(ctx.journal)
        with patch.object(drawing, "render", wraps=drawing.render) as worker:
            self.assertEqual((await self.invoke(SAIL))["status"], "success")
            self.assertNotIn("unread", str(worker.call_args))
        self.image(self.finish()["attachments"][0])

    async def test_cancel_after_drawing(self):
        result = await self.invoke(SAIL)
        self.assertEqual(result["status"], "success")
        self.assertNotIn("attachments", self.finish("interrupted"))
        self.assertFalse(list(self.uploads.iterdir()))
        with self.store.db() as db:
            self.assertFalse(db.execute("SELECT * FROM gt_pencil_pending").fetchall())

    async def test_mute_after_tool_prevents_delivery(self):
        self.assertEqual((await self.invoke(SAIL))["status"], "success")
        with self.store.db() as db:
            chat_choices.store(db, "a", dict(chat_choices.state(db, "a"), muted=True))
        self.assertIsNone(mcp.prepare(self.path, "a", 1).drawing)
        self.assertNotIn("attachments", self.finish())
        self.assertFalse(list(self.uploads.iterdir()))

    async def test_worker_busy_and_second_brush_failure_publish_nothing(self):
        with drawing.drawing_slot(self.path):
            self.assertEqual((await self.invoke())["error"], "drawing_busy")
        with patch.object(drawing, "render", side_effect=[b"first", drawing.Error("drawing_failed", 503)]):
            self.assertEqual((await self.invoke())["error"], "drawing_failed")
        self.assertNotIn("attachments", self.finish())
        self.assertFalse(list(self.uploads.iterdir()))

    def test_startup_checks_both_workers_without_uploads_or_credentials(self):
        with patch("builtins.print") as log, patch.dict(os.environ, RELAY_SECRET="dummy-test-string"):
            with patch.object(pencil_runtime.subprocess, "run", wraps=pencil_runtime.subprocess.run) as run:
                self.assertTrue(pencil_runtime.preflight())
                self.assertEqual([json.loads(c.kwargs["input"])["style"] for c in run.call_args_list],
                                 ["crayon", "penwash"])
                for call in run.call_args_list:
                    self.assertNotIn("RELAY_SECRET", call.kwargs["env"])
                    self.assertNotIn("RELAY_UPLOAD_DIR", call.kwargs["env"])
            with patch.object(pencil_runtime, "render", side_effect=OSError("private failure detail")):
                self.assertFalse(pencil_runtime.preflight())
            self.assertNotIn("private failure detail", str(log.call_args_list))
        self.assertFalse(self.uploads.exists())

    async def test_callback_cannot_post_to_stopped_turn(self):
        def stopped(*args):
            self.store.stop("a", 1)
            return b"unused"
        with patch.object(drawing, "render", side_effect=stopped):
            self.assertEqual((await self.invoke(SAIL))["error"], "stale")
        self.assertNotIn("attachments", self.finish("interrupted"))
        self.assertFalse(list(self.uploads.iterdir()))

    async def test_rollback_removes_complete_and_partial_uploads(self):
        await self.invoke(SAIL)
        with patch("backend.thought_store.seal", side_effect=RuntimeError("rollback")):
            with self.assertRaises(RuntimeError):
                self.finish()
        self.assertFalse(list(self.uploads.iterdir()))
        self.image(self.finish()["attachments"][0])

    async def test_no_cross_session_or_provider_and_delete_cleans_pending(self):
        await self.invoke(SAIL)
        with drawing.delivery() as deliver, self.store.db() as db:
            for sid, generation in [("other","api-gen-1"), ("a","codex-gen-1")]:
                meta = dict(api_session=sid, reply_to="1", generation_id=generation, finish_reason="completed")
                deliver(db, meta, False)
                self.assertNotIn("attachments", meta)
            self.assertEqual(db.execute("SELECT count(*) FROM gt_pencil_pending").fetchone()[0], 1)
            db.execute("UPDATE messages SET meta=json_set(meta,'$.web_deleted',1) WHERE id=1")
            self.assertEqual(db.execute("SELECT count(*) FROM gt_pencil_pending").fetchone()[0], 0)
        self.assertFalse(list(self.uploads.iterdir()))

    async def test_codex_discovery_calls_and_idempotent_delivery(self):
        gen = self.path.with_name("jobs.db")
        jobs.initialize(gen)
        jobs.pin_session(gen, api_session="a", model="fixture", model_provider="openai",
                         reasoning_effort=None, persona_hash="b"*64)
        jobs.enqueue_job(gen, api_session="a", canonical_message_id=1, input_digest="a"*64,
                         generation_id="codex-gen-1", client_message_id="client-1", callback_identity="callback-1")
        job = jobs.claim_next_job(gen)
        work = str(self.path.parent)
        jobs.begin_thread_dispatch(gen, job_id=job["id"], thread_attempt_id="try", cwd=work)
        jobs.bind_session_thread(gen, job_id=job["id"], thread_attempt_id="try", thread_id="t", cwd=work)
        jobs.begin_turn_dispatch(gen, job_id=job["id"])
        jobs.record_turn_started(gen, job_id=job["id"], turn_id="r")
        manager = native.Manager(self.path, gen)
        manager.record_thread("thread/start", {}, {"thread":{"id":"t"}})
        await manager.begin(job)
        self.addAsyncCleanup(manager.finish)
        self.assertIn(drawing.NAME, manager.turn_guide({"clientUserMessageId":"client-1"}))

        async def call(tool, args, turn="r"):
            return await manager.handle(dict(threadId="t", turnId=turn, callId=secrets.token_hex(8),
                                             tool=tool, arguments=args))
        listing = await call("guiting_plugin_list", {})
        self.assertIn(drawing.definition(), json.loads(listing["contentItems"][0]["text"])["tools"])
        args = {"name":drawing.NAME, "arguments":SAIL}
        self.assertFalse((await call("guiting_plugin_call", args, "other"))["success"])
        self.assertTrue((await call("guiting_plugin_call", args))["success"])
        keys = dict(callback_identity="codex-callback-1", generation_id="codex-gen-1",
                    client_message_id="codex-client-1", api_session="a", reply_to=1,
                    text="顺风。", ts="2026-12-29T12:00:00+00:00")
        result = completion.complete_codex_web_generation(self.path, **keys)
        self.image(result["message"]["meta"]["attachments"][0])
        self.assertTrue(completion.complete_codex_web_generation(self.path, **keys)["duplicate"])
        self.assertEqual(len(list(self.uploads.iterdir())), 1)
