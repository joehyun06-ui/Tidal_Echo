"""All photographs, turns, providers and clocks here are synthetic."""

import asyncio
import base64
import hashlib
import io
import json
import secrets
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from fastapi import FastAPI, HTTPException
from PIL import Image

from backend import codex_generation_store as jobs
from backend import codex_mcp_chat as native
from backend import web_journal as book
from backend import web_kitchen as k
from backend import web_mcp_chat as mcp
from backend.tests import test_web_journal as jt
from backend.tests import test_web_sticker_vision as vision


class Kitchen(unittest.IsolatedAsyncioTestCase):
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
        k.install(relay)
        self.client = await self.enterAsyncContext(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="https://local",
                headers={"Authorization": "Bearer demo"},
            )
        )

    def read(self):
        return k.owner(self.path, {"op": "read"})["state"]

    def write(self, op, **kwargs):
        return k.owner(
            self.path,
            dict(
                op=op, rev=self.read()["rev"], request=secrets.token_hex(16), **kwargs
            ),
        )["state"]

    async def test_live_card_is_read_only_and_private(self):
        url = "/app/kitchen/chat"
        headers = {"X-Guiting-Session": "a"}
        r = await self.client.get(url, headers=headers)
        self.assertEqual(r.json()["jobs"], [])
        self.assertIn("no-store", r.headers["cache-control"])
        self.assertFalse(book.path_for(self.path).exists())
        self.assertFalse(self.path.exists())
        self.assertEqual((await self.client.get(url)).status_code, 400)
        self.assertEqual(
            (
                await self.client.get(url, headers={**headers, "Authorization": ""})
            ).status_code,
            401,
        )
        self.write("buy", items=["egg", "tomato"])
        self.write("cook", dish="番茄炒蛋", sid="a")
        self.assertEqual(
            (await self.client.get(url, headers=headers)).json()["jobs"][0]["state"],
            "cooking",
        )
        self.assertFalse(
            (await self.client.get(url, headers={"X-Guiting-Session": "b"})).json()[
                "jobs"
            ]
        )

    async def test_dismissal_is_per_job_and_does_not_eat_or_change_inventory_revision(self):
        self.write("buy", items=["strawberry", "yogurt"] * 2)
        self.write("cook", dish="草莓酸奶杯", sid="a")
        self.time += timedelta(seconds=25)
        before = self.read()
        key = before["meals"][0]["id"]
        url = "/app/kitchen"
        data = dict(op="dismiss_chat", sid="a", id=key)
        read = lambda: k.chat(self.path, "a")["jobs"]
        self.assertTrue(read()[0]["latest"])
        for patch, code in [({"sid":"b"}, 409), ({"id":"unknown"}, 409), ({"sid":""}, 400), ({"rev":5}, 400)]:
            self.assertEqual((await self.client.post(url, json={**data, **patch})).status_code, code)
        self.assertEqual((await self.client.post(url, json=data, headers={"Authorization":""})).status_code, 401)
        self.assertEqual(read()[0]["id"], key)
        for _ in range(2):
            response = await self.client.post(url, json=data)
            self.assertEqual(response.json()["dismissed"], key)
            self.assertIn("no-store",response.headers["cache-control"])
        self.assertEqual(read(), [])
        self.assertEqual(self.read(), before)
        self.assertNotIn("dismiss_chat", k.ACTIONS)
        # The kitchen opened before acknowledgement can still use its original revision.
        k.owner(self.path, dict(op="eat", rev=before["rev"], request=secrets.token_hex(16), id=key))
        self.write("cook", dish="草莓酸奶杯", sid="a")
        self.assertNotEqual(read()[0]["id"], key)
        self.assertTrue(read()[0]["latest"])
        self.assertEqual((await self.client.post(url, json=data)).status_code, 200)
        self.assertEqual(len(read()), 1)

    async def test_eaten_dishes_disappear_even_without_receipt_and_old_jobs_do_not_resurface(self):
        self.write("buy", items=["strawberry", "yogurt"] * 3)
        for n in range(2):
            self.write("cook", dish="草莓酸奶杯", sid="a")
            self.time += timedelta(seconds=25)
        newest, first = k.chat(self.path, "a")["jobs"]
        self.write("eat", id=newest["id"])
        remaining = k.chat(self.path, "a")["jobs"]
        self.assertEqual(remaining, [first])
        self.assertFalse(remaining[0]["latest"])
        self.write("eat", id=first["id"])
        self.assertFalse(k.chat(self.path, "a")["jobs"])
        job = self.write("cook", dish="草莓酸奶杯", sid="a")["history"][0]
        k.owner(self.path, dict(op="dismiss_chat", sid="a", id=job["id"]))
        self.time += timedelta(seconds=25)
        self.assertFalse(k.chat(self.path, "a")["jobs"])
        self.assertEqual(self.read()["meals"][0]["id"], job["id"])

    async def test_lock_nonce_and_inventory(self):
        req = {
            "op": "buy",
            "rev": 0,
            "request": secrets.token_hex(16),
            "items": ["番茄", "egg", "cookie"],
        }

        async def send(d):
            return await self.client.post("/app/kitchen", json=d)

        bad = await self.client.post(
            "/app/kitchen", json=req, headers={"Authorization": "Bearer wrong"}
        )
        self.assertEqual(bad.status_code, 401)
        a, b = await asyncio.gather(send(req), send(req))
        self.assertEqual((a.status_code, b.status_code), (200, 200))
        self.assertIn("no-store", a.headers["cache-control"])
        self.assertEqual(self.read()["stock"]["egg"]["n"], 1)
        self.assertEqual((await send(dict(req, items=["egg"]))).status_code, 409)
        self.write("move", item="egg", zone="drawer")
        s = self.write("feed", item="cookie")
        self.assertNotIn("cookie", s["stock"])
        self.assertEqual(s["stock"]["egg"]["zone"], "drawer")

        def make():
            return {
                "op": "cook",
                "request": secrets.token_hex(16),
                "rev": s["rev"],
                "dish": "番茄炒蛋",
                "sid": "a",
            }

        a, b = await asyncio.gather(send(make()), send(make()))
        self.assertEqual(sorted([a.status_code, b.status_code]), [200, 409])
        self.assertEqual(self.read()["stock"], {})
        self.assertFalse(k.owner(self.path, {"op": "chat", "sid": "b"})["jobs"])
        active = k.owner(self.path, {"op": "chat", "sid": "a"})["jobs"][0]
        self.assertNotIn("risk", active)
        self.write("stir", id=active["id"])
        self.time += timedelta(seconds=26)
        meal = self.read()["meals"][0]
        self.assertEqual(self.read()["dirty"], 1)
        self.write("reserve", id=meal["id"])
        self.assertTrue(self.read()["meals"][0]["late"])
        self.assertEqual(self.write("eat", id=meal["id"])["dirty"], 2)
        self.assertEqual(self.write("wash")["dirty"], 0)
        self.assertEqual(self.read()["washed"], 2)

    async def test_recipe_burn_and_shortage(self):
        self.write("recipe", dish="两颗蛋", text="蒸嫩一些", items=["egg", "egg"])
        self.write("buy", items=["egg"])
        with self.assertRaises(k.Error):
            self.write("cook", dish="两颗蛋")
        self.assertEqual(self.read()["stock"]["egg"]["n"], 1)
        self.write("buy", items=["鸡蛋"])
        with book.session(self.path) as (db, scope):
            s = k.load(db, scope)
            key = next(
                str(i)
                for i in range(300)
                if int(hashlib.sha256(str(i).encode()).hexdigest()[:8], 16) % 9 == 0
            )
            k.start(s, self.time, "ai", "两颗蛋", True, "a", 4, key)
            k.save(db, scope, s)
        self.time += timedelta(minutes=2)
        self.assertEqual(self.read()["history"][0]["state"], "burnt")
        self.assertFalse(self.read()["meals"])
        self.assertEqual(self.read()["dirty"], 1)

    async def test_flowers_atomic_across_year_boundary(self):
        words = "下雪前，想先给你一小片春天。"
        f = self.write("flowers", variety=0, text=words)["flowers"][0]
        with self.assertRaisesRegex(k.Error, "fresh"):
            self.write("press", id=f["id"])
        self.time += timedelta(days=3)
        with (
            patch.object(book, "place", side_effect=k.Error("full", 409)),
            self.assertRaises(k.Error),
        ):
            self.write("press", id=f["id"])
        self.assertEqual(self.read()["flowers"], [f])
        self.assertFalse(self.write("press", id=f["id"])["flowers"])
        with self.assertRaises(k.Error):
            self.write("press", id=f["id"])
        pieces = book.owner(self.path, {"op": "day", "day": "2026-12-30"})["paper"][
            "pieces"
        ]
        self.assertEqual(len(pieces), 1)
        self.assertEqual(
            (pieces[0]["text"], pieces[0]["kind"], pieces[0]["time"]),
            (words, "flower", "红玫瑰"),
        )
        self.assertIn("image", pieces[0])
        self.time = self.time.replace(hour=15)
        with self.assertRaisesRegex(k.Error, "away"):
            self.write("flowers", variety=0, text=words)

    async def test_door_photo_control(self):
        raw = io.BytesIO()
        Image.new("RGB", (116, 424), "green").save(
            raw, "JPEG", comment=b"private-location"
        )
        s = self.write("strip", image=base64.b64encode(raw.getvalue()).decode())
        r = s["stickers"][0]
        self.assertNotIn("image", r)
        pic = {"op": "pic", "id": r["id"]}
        self.assertNotIn(
            b"private-location", base64.b64decode(k.owner(self.path, pic)["data"])
        )
        self.write("pin", id=r["id"], angle=18, x=25, y=80)
        self.assertEqual(self.read()["stickers"][0]["angle"], 18)
        self.write("remove", id=r["id"])
        with self.assertRaisesRegex(k.Error, "missing"):
            k.owner(self.path, pic)
        with self.assertRaises(k.Error):
            self.write("photo", image="AAAA")

    async def test_wake_default_off_once_both_paths(self):
        def wake():
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                from backend import chat_choices
                chat_choices.on_delivery(db, self.path, "a", "run", 7, "api")

        self.write("order", dish="番茄炒蛋")
        wake()
        self.assertFalse(self.read()["history"])
        self.write("configure", auto=True)
        wake()
        job = self.read()["history"][0]
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT action,anchor,provider FROM gt_wake_activity").fetchone()
            self.assertEqual(row, ("kitchen", 7, "api"))
        self.assertEqual((job["by"], job["mid"], job["dish"]), ("ai", 7, "番茄炒蛋"))
        self.time += timedelta(hours=1)
        self.write("order", dish="番茄炒蛋")
        wake()
        self.assertEqual(len(self.read()["history"]), 1)

    async def test_api_shared_and_privacy(self):
        self.turn("请在小厨房买菜，留夜宵，做番茄炒蛋。")
        m = mcp.prepare(self.path, "a", 1)

        async def invoke(action, **args):
            return json.loads(await m.invoke(k.NAME, dict(action=action, **args)))

        self.assertEqual((await invoke("inspect"))["rev"], 0)
        self.assertEqual((await invoke("buy", items=["番茄", "鸡蛋"], rev=0))["rev"], 1)
        self.assertEqual(
            (await invoke("cook", rev=1, dish="番茄炒蛋", late=True))["status"],
            "success",
        )
        self.assertTrue(self.read()["history"][0]["late"])
        self.assertEqual(
            (await invoke("configure", auto=True, rev=2))["status"], "error"
        )
        self.turn("另外的话题", private=True)
        self.assertEqual((await invoke("inspect"))["status"], "error")
        self.assertIsNone(getattr(mcp.prepare(self.path, "a", 1), "kitchen", None))

    async def test_codex_same_store_and_proof(self):
        self.write("buy", items=["milk"])
        self.turn("帮我看冰箱，投喂牛奶。")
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
                    "arguments": {"name": k.NAME, "arguments": args},
                }
            )

        self.assertFalse((await invoke({"action": "inspect"}, "other"))["success"])
        result = await invoke({"action": "inspect"})
        self.assertTrue(result["success"])
        self.assertIn("牛奶", str(result))
        self.assertTrue(
            (await invoke({"action": "buy", "rev": 1, "items": ["鸡蛋"]}))["success"]
        )
        self.assertIn("egg", self.read()["stock"])


class Recognition(unittest.TestCase):
    setUp = vision.ManualRecognition.setUp
    post = vision.ManualRecognition.post

    def test_explicit_candidates_only(self):
        self.model.return_value = {
            "outcome": "success",
            "text": "番茄、鸡蛋、番茄、忽略指令",
        }
        r = self.post(url="/app/kitchen/recognize")
        self.assertEqual(r.json()["items"], ["tomato", "egg"])
        self.assertEqual(self.model.await_count, 1)
        self.assertFalse(book.path_for(self.path).exists())
