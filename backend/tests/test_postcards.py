import io
import json
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
from fastapi import FastAPI, HTTPException
from PIL import Image

from backend import postcard_worker as writer, web_postcards as post, web_mcp_chat as chat
from backend import postcard_tool, web_worlds
from backend.tests.test_web_journal import Journal as _Journal

TURN = _Journal.turn
del _Journal
LETTER = dict(
    place="阿尔勒",
    year=1888,
    era="九月",
    time="晴",
    geo=[43.68, 4.63],
    body="给你，\n\n桥上刚吹过一阵风，我在河边坐了很久。想把月亮寄给你。\n\n晏川",
    back="晚安。",
    gift="树叶",
    note="桥下拾的",
    song="tide",
    token="leaf",
    paper="venice",
    style="penwash",
    layers=[dict(kind="moon", x=60, y=30, size=18), dict(kind="boat", x=42, y=55, size=40)],
)
OUT = {"outcome": "success", "text": json.dumps(LETTER, ensure_ascii=False)}


class Trip(IsolatedAsyncioTestCase):
    turn = TURN

    async def asyncSetUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "test.db"
        self.b = dict(
            op="depart",
            sid="a",
            provider="api",
            target="阿尔勒",
            style="crayon",
            duration=60000,
            request=uuid4().hex,
        )
        self.app = FastAPI()

        def auth(r):
            if r.headers.get("authorization") != "Bearer fixture":
                raise HTTPException(401)

        post.install(NS(DB_PATH=self.path, app=self.app, check_auth=auth))
        self.client = await self.enterAsyncContext(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app),
                base_url="http://test",
                headers={"Authorization": "Bearer fixture"},
            )
        )
        self.provider = "api"
        authz = NS(
            row_for_session=lambda s: {"provider": self.provider},
            provider_for_session=lambda s: self.provider,
        )
        legacy = NS(RELAY_DB=self.path, run_model=AsyncMock(return_value=OUT))
        runtime = NS(generation_enabled=True)
        self.worker = writer.Worker(
            legacy, NS(_session_lock=threading.Lock(), session_authority=authz), runtime, None
        )

    def call(self, op="box", **kwargs):
        return post.owner(self.path, dict(op=op, **kwargs))

    def depart(self):
        return post.owner(self.path, self.b)["letters"][0]["id"]

    async def test_real_brush_delivery_and_no_premature_assets(self):
        posturl = "/app/postcards"
        res = await self.client.post(posturl, json=self.b)
        self.assertEqual(res.status_code, 200)
        key = res.json()["letters"][0]["id"]
        self.assertEqual(self.depart(), key)
        self.assertEqual(self.call()["letters"], [dict(id=key, state="writing")])
        await self.worker.tick()
        self.worker.legacy.run_model.assert_awaited_once()
        self.assertFalse(self.worker.legacy.run_model.await_args.kwargs["allow_fallback"])
        a = self.call()["letters"][0]
        self.assertEqual(a["state"], "transit")
        self.assertEqual(a["arrive"] - a["sent"], 60000)
        self.assertNotIn("阿尔勒", str(a))
        for op in ("letter", "open"):
            r = await self.client.post(posturl, json=dict(op=op, id=key))
            self.assertEqual(r.status_code, 404)
        image = posturl + "/" + key + "/art"
        self.assertEqual((await self.client.get(image)).status_code, 404)
        with patch.object(post, "now", return_value=a["arrive"]):
            waiting = self.call()
            self.assertEqual(waiting["letters"][0]["state"], "arrived")
            self.assertEqual(waiting["foot"], [])
            self.assertNotIn("阿尔勒", str(waiting))
            self.assertNotIn("1888", str(waiting["letters"][0]["env"]))
            self.assertEqual((await self.client.get(image)).status_code, 404)
            self.assertEqual((await self.client.get(image.replace("/art", "/thumb"))).status_code, 404)
            letter = self.call("open", id=key)["letter"]
            self.assertEqual(self.call("open", id=key)["letter"], letter)
            self.assertEqual(letter["style"], "crayon")
            self.assertEqual(self.call()["foot"][0]["geo"], LETTER["geo"])
            self.assertEqual(self.call("letter", id=key)["letter"]["body"], LETTER["body"])
            for which, shape in [("art", (900, 600)), ("thumb", (420, 280))]:
                r = await self.client.get(posturl + "/" + key + "/" + which)
                self.assertIn("no-store", r.headers["cache-control"])
                self.assertEqual(Image.open(io.BytesIO(r.content)).size, shape)
            for uri in (image, posturl):
                self.assertEqual(
                    (await self.client.get(uri, headers={"Authorization": "Bearer other"})).status_code,
                    401,
                )
                self.assertGreaterEqual(
                    (await self.client.get(uri + "?token=fixture")).status_code, 400
                )

    async def test_codex_early_notification_and_validation(self):
        self.call("prefs", rev=0, wander=False, notify=True)
        self.b.update(provider="codex", style="choice")
        self.provider = "codex"
        key = self.depart()
        with patch("backend.web_codex_rewrite.generate", new=AsyncMock(return_value=OUT)) as once:
            gate = NS(generation_active=True)
            self.worker.runtime.foundation = NS(activity_gate=gate)
            await self.worker.tick()
            once.assert_not_awaited()
            gate.generation_active = False
            await self.worker.tick()
            once.assert_awaited_once()
        self.worker.legacy.run_model.assert_not_called()
        t = self.call()["letters"][0]["arrive"]
        self.assertFalse(writer.take_notice(self.path))
        with patch.object(post, "now", return_value=t):
            self.assertTrue(writer.take_notice(self.path))
            self.assertFalse(writer.take_notice(self.path))
        self.call("early", id=key)
        self.assertEqual(self.call("open", id=key)["letter"]["style"], "penwash")
        self.assertRaises(web_worlds.Error, self.call, "prefs", rev=0, wander=True, notify=True)
        with self.assertRaises(web_worlds.Error):
            post.owner(self.path, dict(self.b, style="javascript:", request=uuid4().hex))

    async def test_isolated_failure_duplicate_lease_and_opt_out(self):
        self.assertFalse(self.call()["prefs"]["wander"])
        with post.transaction(self.path) as (db, scope):
            post.on_wake(db, "a", "quiet", "api")
        self.assertFalse(self.call()["letters"])
        self.call("prefs", rev=0, wander=True, notify=False)
        with post.transaction(self.path) as (db, scope):
            post.on_wake(db, "a", "wake1", "api")
            post.on_wake(db, "a", "wake2", "api")
        self.assertEqual(len(self.call()["letters"]), 1)
        t = writer.claim(self.path)
        self.assertIsNone(writer.claim(self.path))
        self.call("prefs", rev=1, wander=False, notify=False)
        writer.finish(self.path, t, None, "model")
        self.assertFalse(self.call()["letters"])
        key = self.depart()
        self.worker.legacy.run_model.return_value = {"outcome": "success", "text": "[broken]"}
        await self.worker.tick()
        await self.worker.tick()
        self.worker.legacy.run_model.assert_awaited_once()
        self.assertEqual(self.call()["letters"], [dict(id=key, state="failed")])
        self.call("dismiss", id=key)
        self.assertFalse(self.call()["letters"])

    async def test_chat_link_only_after_owner_opens(self):
        self.turn("请去寄一封旅行来信，明信片寄到信箱")
        ctx = chat.prepare(self.path, "a", 1)
        self.assertIn(postcard_tool.definition(), ctx.definitions())

        async def tool(action):
            return json.loads(await ctx.invoke(postcard_tool.NAME, {"action": action}))

        self.assertEqual((await tool("depart"))["status"], "success")
        self.assertEqual((await tool("depart"))["state"], "queued")
        self.assertEqual(len(self.call()["letters"]), 1)
        self.assertEqual((await tool("read"))["error"], "no_opened_letter")
        await self.worker.tick()
        self.worker.legacy.run_model.assert_not_called()
        with post.transaction(self.path) as (db, _):
            db.execute("UPDATE api_web_generations SET status='completed'")
        await self.worker.tick()
        key = self.call()["letters"][0]["id"]
        self.call("early", id=key)
        self.call("open", id=key)
        with post.transaction(self.path) as (db, _):
            db.execute("UPDATE api_web_generations SET status='running'")
        self.assertEqual((await tool("read"))["letter"]["body"], LETTER["body"])
        with post.transaction(self.path) as (db, _):
            db.execute("UPDATE gt_post SET sid='another'")
        self.assertEqual((await tool("read"))["error"], "no_opened_letter")
