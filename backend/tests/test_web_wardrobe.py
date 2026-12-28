"""All photographs, turns, providers and clocks here are synthetic."""

import asyncio
import base64
import hashlib
import io
import json
import secrets
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from fastapi import FastAPI, HTTPException
from PIL import Image

from backend import codex_generation_store as jobs
from backend import codex_mcp_chat as native
from backend import web_journal as book
from backend import web_mcp_chat as mcp
from backend import web_stopover as travel
from backend import web_wardrobe as w
from backend.tests import test_web_journal as jt


class Wardrobe(unittest.IsolatedAsyncioTestCase):
    turn = jt.Journal.turn

    async def asyncSetUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(root) / "relay.db"
        self.time = datetime(2026, 12, 30, 18, 2, tzinfo=book.TZ)
        self.enterContext(patch.object(book, "now", side_effect=lambda: self.time))
        app = FastAPI()

        def auth(r):
            if r.headers.get("authorization") != "Bearer demo":
                raise HTTPException(401)

        relay = SimpleNamespace(app=app, DB_PATH=self.path, check_auth=auth)
        travel.install(relay)
        w.install(relay)
        self.client = await self.enterAsyncContext(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="https://local",
                headers={"Authorization": "Bearer demo"},
            )
        )

    async def test_codex_same_store_and_proof(self):
        self.turn("哥哥，去衣帽间帮我们换一套冬天的情侣装。")
        gen = self.path.with_name("jobs.db")
        jobs.initialize(gen)
        jobs.pin_session(
            gen,
            api_session="a",
            model="fixture",
            model_provider="openai",
            reasoning_effort=None,
            persona_hash=hashlib.sha256(b"fixture").hexdigest(),
        )
        jobs.enqueue_job(
            gen,
            api_session="a",
            canonical_message_id=1,
            input_digest="a" * 64,
            generation_id="codex-gen-1",
            client_message_id="client-1",
            callback_identity="callback-1",
        )
        job = jobs.claim_next_job(gen)
        jobs.begin_thread_dispatch(
            gen, job_id=job["id"], thread_attempt_id="try", cwd=str(self.path.parent)
        )
        jobs.bind_session_thread(
            gen,
            job_id=job["id"],
            thread_attempt_id="try",
            thread_id="t",
            cwd=str(self.path.parent),
        )
        jobs.begin_turn_dispatch(gen, job_id=job["id"])
        jobs.record_turn_started(gen, job_id=job["id"], turn_id="r")
        manager = native.Manager(self.path, gen)
        manager.record_thread("thread/start", {}, {"thread": {"id": "t"}})
        await manager.begin(job)
        self.addAsyncCleanup(manager.finish)

        async def invoke(args, thread="t"):
            return await manager.handle(
                {
                    "threadId": thread,
                    "turnId": "r",
                    "callId": secrets.token_hex(8),
                    "tool": "guiting_plugin_call",
                    "arguments": {"name": w.NAME, "arguments": args},
                }
            )

        self.assertFalse((await invoke({"action": "look"}, "other"))["success"])
        result = await invoke({"action": "look"})
        self.assertTrue(result["success"])
        self.assertIn("bunny", str(result))
        self.assertTrue(
            (await invoke({"action": "dress", "rev": 0, "set": "winter"}))["success"]
        )
        self.assertEqual(self.read_closet()["pair"]["partner"]["scarf"], "red")

    def read(self):
        return travel.owner(self.path, {"op": "state"})["state"]

    def do(self, method, path, **kwargs):
        return travel.owner(
            self.path,
            {
                "op": "change",
                "method": method,
                "path": path,
                "body": kwargs,
                "nonce": secrets.token_hex(16),
                "rev": self.read()["rev"],
            },
        )

    def trip(self):
        return self.do("POST", "checkin/rome", origin="shanghai")["checkin"]["id"]

    def pic(self, tid):
        b = io.BytesIO()
        Image.new("RGB", (32, 16), (112, 60, 54)).save(b, "JPEG")
        return self.do(
            "POST",
            f"trip/{tid}/upload",
            image=base64.b64encode(b.getvalue()).decode(),
            caption="夜里下雨",
        )["photo"]["id"]

    def read_closet(self):
        return w.owner(self.path, {"op": "state"})["state"]

    def apply(self, op, **data):
        return w.owner(
            self.path,
            {
                "op": op,
                "nonce": secrets.token_hex(16),
                "rev": self.read_closet()["rev"],
                "body": data,
            },
        )

    async def test_turn_and_mixed_pair(self):
        self.turn("能去衣帽间帮我换一顶帽子，你也换上红围巾吗？")
        m = mcp.prepare(self.path, "a", 1)

        async def run(action, **kw):
            return json.loads(await m.invoke(w.NAME, dict(action=action, **kw)))

        target = {"who": "me", "hat": "straw"}
        self.assertEqual(
            (await run("dress", rev=0, **target))["error"], "inspect_first"
        )
        self.assertNotIn("trips", await run("look"))
        self.apply("save")
        self.assertEqual(
            (await run("dress", rev=0, **target))["error"], "inspect_first"
        )
        await run("look")
        self.assertEqual((await run("dress", rev=1, **target))["status"], "success")
        s = self.read_closet()
        self.assertEqual(s["pair"]["me"]["hat"], "straw")
        self.assertEqual(s["pair"]["partner"], s["saved"][0]["pair"]["partner"])
        self.assertEqual(s["by"], "partner")
        self.assertNotIn("saved", await run("look"))
        self.assertEqual((await run("dress", rev=2, set="cafe"))["status"], "error")
        pair = await run("dress", rev=2, who="partner", scarf="red")
        self.assertEqual(pair["pair"]["partner"]["scarf"], "red")
        self.assertEqual(self.read_closet()["pair"]["me"]["hat"], "straw")
        self.apply("remove", id=1)
        self.assertFalse(self.read_closet()["saved"])

    async def test_no_consent(self):
        self.turn("只看看衣帽间，不要换衣服。")
        m = mcp.prepare(self.path, "a", 1)
        await m.invoke(w.NAME, {"action": "look"})
        self.assertIn(
            "ask_first",
            await m.invoke(w.NAME, {"action": "dress", "set": "post", "rev": 0}),
        )
        self.assertEqual(self.read_closet()["rev"], 0)

    async def test_transport(self):
        endpoint = "/app/wardrobe"
        d = {"op": "save", "body": {}, "rev": 0, "nonce": "f" * 32}
        p = self.client.post
        self.assertEqual(
            (await p(endpoint, json=d, headers={"Authorization": ""})).status_code, 401
        )
        self.assertEqual((await p(endpoint + "?q=1", json=d)).status_code, 400)
        self.assertEqual(
            (await p(endpoint, json=dict(d, op="wear", body={"me": "x"}))).status_code,
            400,
        )
        pair = self.read_closet()["pair"]
        pair["partner"]["avatar"] = "../x"
        self.assertEqual(
            (await p(endpoint, json=dict(d, op="wear", body=pair))).status_code, 400
        )
        a, b = await asyncio.gather(p(endpoint, json=d), p(endpoint, json=d))
        self.assertEqual({x.json().get("replay", False) for x in (a, b)}, {True, False})
        self.assertEqual(a.headers["cache-control"], "private, no-store")
        self.assertEqual(
            (await p(endpoint, json=dict(d, nonce="c" * 32))).status_code, 409
        )
        self.assertEqual(
            (await p(endpoint, json=dict(d, op="remove", body={"id": 1}))).status_code,
            409,
        )
        self.assertEqual(len(self.read_closet()["saved"]), 1)

    def test_new_and_existing_pass(self):
        q = {
            "op": "pack",
            "body": {"id": 0, "city": "rome", "travel_rev": 0},
            "nonce": "a" * 32,
            "rev": 0,
        }
        tid = w.owner(self.path, q)["trip"]
        self.assertEqual(w.owner(self.path, q)["trip"], tid)
        self.assertEqual(len(self.read()["checkins"]), 1)
        with self.assertRaisesRegex(w.Error, "packed"):
            self.apply("pack", id=tid, city="", travel_rev=1)
        another = self.trip()
        with self.assertRaisesRegex(w.Error, "changed"):
            self.apply("pack", id=another, city="", travel_rev=1)
        self.apply("pack", id=another, city="", travel_rev=2)
        self.assertEqual(
            w.owner(self.path, {"op": "trips"})["trips"][0]["packed"], True
        )
        self.assertEqual(self.read_closet()["rev"], 2)

    def test_calendar_print_and_deletion(self):
        tid = self.trip()
        self.apply("pack", id=tid, city="", travel_rev=1)
        orig = self.read_closet()["pair"]
        self.apply("wear", **w.suit(orig, "winter"))
        photo = self.pic(tid)
        day = "2026-12-29"
        self.do("POST", f"trip/{tid}/calendar", photo_id=photo, day=day, version=1)
        self.do("DELETE", f"trip/{tid}")
        with book.session(self.path) as (db, scope):
            row = next(p for p in book.pieces(db, scope, day) if p["kind"] == "photo")
            self.assertEqual(row["outfits"], w.snapshot(orig))
            self.assertEqual(book.pieces(db, "other", day), [])
            self.assertEqual(w.load(db, "other")["rev"], 0)
            pic = book.paper.sprite(row)
            base = book.paper.sprite(dict(row, outfits=None))
            self.assertNotEqual(
                pic.crop((160, 240, 286, 295)).tobytes(),
                base.crop((160, 240, 286, 295)).tobytes(),
            )
            for k, items in w.ITEMS.items():
                for item in items:
                    layer = book.paper.wardrobe_layers()[k, item]
                    self.assertEqual(
                        bool(layer.getbbox()), item not in ("bare", "loose")
                    )
            book.write(
                db,
                scope,
                "user",
                {
                    "op": "remove",
                    "what": "piece",
                    "id": row["id"],
                    "rev": row["rev"],
                },
                "foo",
            )
            self.assertEqual(
                db.execute("SELECT count(*) FROM book.travel_looks").fetchone()[0], 0
            )
