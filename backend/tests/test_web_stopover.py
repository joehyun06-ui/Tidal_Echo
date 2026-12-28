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
from backend import codex_generation_store as jobs
from backend import codex_mcp_chat as native
from backend import web_journal as book
from backend import web_kitchen as k
from backend import web_mcp_chat as mcp
from backend import web_stopover as travel
from backend.tests import test_web_journal as jt
from fastapi import FastAPI, HTTPException
from PIL import Image


class Stopover(unittest.IsolatedAsyncioTestCase):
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
        self.client = await self.enterAsyncContext(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="https://local",
                headers={"Authorization": "Bearer demo"},
            )
        )

    async def test_codex_same_store_and_proof(self):
        self.do("PUT", "wish/rome", note="一起去看落日")
        self.turn("在经停看看我的星星，给罗马点蓝星。")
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
                    "arguments": {"name": travel.NAME, "arguments": args},
                }
            )

        self.assertFalse((await invoke({"action": "look"}, "other"))["success"])
        result = await invoke({"action": "look"})
        self.assertTrue(result["success"])
        self.assertIn("落日", str(result))
        self.assertTrue(
            (await invoke({"action": "wish", "rev": 1, "city": "罗马"}))["success"]
        )
        self.assertEqual([x["by"] for x in self.read()["wishes"]], ["me", "partner"])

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

    async def test_http_concurrent_idempotence_and_rev(self):
        url = "/app/stopover"
        d = {
            "op": "change",
            "method": "POST",
            "path": "checkin/rome",
            "body": {},
            "rev": 0,
            "nonce": secrets.token_hex(16),
        }
        self.assertEqual(
            (
                await self.client.post(url, headers={"Authorization": ""}, json=d)
            ).status_code,
            401,
        )
        self.assertEqual(
            (await self.client.post(url + "?token=x", json=d)).status_code, 400
        )
        a, b = await asyncio.gather(*(self.client.post(url, json=d) for _ in range(2)))
        self.assertEqual((a.status_code, b.status_code), (200, 200))
        self.assertEqual(a.json()["checkin"]["id"], b.json()["checkin"]["id"])
        self.assertIn("no-store", a.headers["cache-control"])
        self.assertEqual(
            (
                await self.client.post(url, json=dict(d, path="checkin/sanya"))
            ).status_code,
            409,
        )
        self.assertEqual(
            (
                await self.client.post(url, json=dict(d, nonce=secrets.token_hex(16)))
            ).status_code,
            409,
        )
        self.assertEqual(len(self.read()["checkins"]), 1)
        with self.assertRaises(travel.Error):
            self.do("PUT", "wish/rome", by="partner")
        with self.assertRaises(travel.Error):
            self.do("PUT", "wish/../private")
        with self.assertRaises(travel.Error):
            self.do("POST", "trip/1/upload", image="b29wcw==")

    def test_catalogue_whole(self):
        data = travel.owner(self.path, {"op": "catalogue"})
        self.assertEqual(len(data["cities"]), 1621)
        count = 0
        for c in data["cities"]:
            page = travel.owner(self.path, {"op": "page", "city": c["id"]})["page"]
            if page:
                count += 1
                self.assertEqual(page["id"], c["id"])
                for recipe in page["recipes"]:
                    self.assertTrue(recipe["dish"])
                    self.assertTrue(
                        all(k in data["ingredients"] for k in recipe["items"])
                    )
        self.assertEqual(count, 852)

    def test_album_removal_and_writes(self):
        tid = self.trip()
        pid = self.pic(tid)
        n = self.do("POST", f"trip/{tid}/note", text="桥下的台阶")["note"]["id"]
        self.do("PUT", f"note/{n}", text="桥上")
        self.do("PUT", f"photo/{pid}", tag="风景")
        self.do("POST", "share", items=[{"type": "trip", "id": tid}])
        p2 = self.pic(tid)
        self.assertNotIn(f"photo:{p2}", travel.shared(self.read()))
        self.assertEqual(self.read()["photos"][0]["tag"], "风景")
        self.assertNotIn("digest", self.read()["photos"][0])
        self.do("DELETE", f"photo/{pid}")
        self.assertTrue(travel.owner(self.path, {"op": "pic", "id": p2})["image"])
        self.do("DELETE", f"trip/{tid}")
        self.assertFalse(
            any(self.read()[k] for k in ["photos", "notes", "checkins", "shares"])
        )
        with book.session(self.path) as (db, _):
            self.assertEqual(
                db.execute("SELECT count(*) FROM book.travel_pixels").fetchone()[0], 0
            )

    def test_pair_snapshot_calendar_and_dates(self):
        tid = self.trip()
        pid = self.pic(tid)
        self.do("PUT", f"trip/{tid}", date_start="2026-12-19", date_end="2026-12-23")
        pair = {
            "version": 1,
            "me": {"avatar": "deer", "items": ["night"], "label": "夜蓝"},
            "partner": {"avatar": "bear", "items": ["red"], "label": "红围巾"},
        }
        self.do("POST", f"trip/{tid}/pack", **pair)
        with self.assertRaises(travel.Error):
            self.do("POST", f"trip/{tid}/pack", **pair)
        pair["me"]["label"] = "另一天"
        with self.assertRaises(travel.Error):
            self.do(
                "POST",
                f"trip/{tid}/calendar",
                version=1,
                day="2026-12-18",
                photo_id=pid,
            )
        self.do(
            "POST", f"trip/{tid}/calendar", version=1, day="2026-12-21", photo_id=pid
        )
        self.assertEqual(
            self.read()["photos"][0]["print"]["outfits"]["me"]["label"], "夜蓝"
        )
        with self.assertRaises(travel.Error):
            self.do(
                "POST",
                f"trip/{tid}/calendar",
                version=1,
                day="2026-12-21",
                photo_id=pid,
            )
        with book.session(self.path) as (db, scope):
            r = db.execute(
                "SELECT kind,text,day FROM book.pieces WHERE scope=?", (scope,)
            ).fetchall()
            self.assertEqual(len(r), 2)
            self.assertEqual({x["day"] for x in r}, {"2026-12-21"})
            self.assertIn("红围巾", "".join(x["text"] for x in r))

    async def test_api_observes_only_shared_and_rechecks_withdrawal(self):
        self.turn(
            "去经停看看罗马，我把旅行照片递给你了，请给照片留言，带一道菜回小厨房。"
        )
        tid = self.trip()
        pid = self.pic(tid)
        m = mcp.prepare(self.path, "a", 1)

        async def call(a, **kw):
            return json.loads(await m.invoke(travel.NAME, dict(action=a, **kw)))

        self.assertEqual((await call("look"))["album"], [])
        self.assertEqual((await call("view", id=pid))["error"], "not_shared")
        sh = self.do("POST", "share", items=[{"type": "photo", "id": pid}])
        r = await call("look")
        self.assertTrue((await call("view", id=pid))["preview"])
        self.assertEqual(
            (
                await call(
                    "comment",
                    target=f"photo:{pid}",
                    text="小雨落在你的镜头上了。",
                    rev=r["rev"],
                )
            )["status"],
            "success",
        )
        self.do("DELETE", "share/" + str(sh["id"]))
        self.assertEqual((await call("view", id=pid))["error"], "inspect_first")
        r = await call("look")
        self.assertFalse(r["album"])
        self.assertEqual((await call("view", id=pid))["error"], "not_shared")
        self.assertEqual(
            (await call("read", city="罗马"))["foods"][0]["name"], "培根蛋面"
        )
        rec = await call(
            "recommend", city="rome", kind="food", i=0, text="来一盘", rev=r["rev"]
        )
        self.assertEqual(rec["status"], "success")
        self.assertEqual(
            (await call("recipe", city="rome", i=0, rev=rec["rev"]))["dish"], "培根蛋面"
        )
        self.do("POST", "recipe", city="rome", i=0)
        result = k.owner(self.path, {"op": "read"})["state"]
        self.assertIn("egg", result["recipes"]["培根蛋面"]["items"])
        self.assertEqual(result["rev"], 1)
        self.assertFalse(result["auto"] or result["stock"] or result["history"])

    async def test_unrelated_conversation(self):
        self.turn("你好呀")
        m = mcp.prepare(self.path, "a", 1)
        self.assertEqual(
            json.loads(await m.invoke(travel.NAME, {"action": "look"}))["error"],
            "ask_first",
        )

    def test_failed_calendar_print_rolls_back_both_pieces(self):
        tid = self.trip()
        pid = self.pic(tid)
        real = book.place

        def fail_second(db, scope, author, entry, photo):
            if not photo:
                raise travel.Error("full", 409)
            return real(db, scope, author, entry, photo)

        rev = self.read()["rev"]
        with patch.object(book, "place", fail_second), self.assertRaises(travel.Error):
            self.do(
                "POST",
                f"trip/{tid}/calendar",
                version=1,
                day="2026-12-21",
                photo_id=pid,
            )
        with book.session(self.path) as (db, scope):
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM book.pieces WHERE scope=?", (scope,)
                ).fetchone()[0],
                0,
            )
        self.assertEqual(rev, self.read()["rev"])
        self.assertNotIn("print", self.read()["photos"][0])

    def test_owner_cannot_replace_prior_pair_or_import_arbitrary_ids(self):
        tid = self.trip()
        person = {"avatar": "deer", "items": ["coat"], "label": "风衣"}
        with self.assertRaises(travel.Error):
            self.do(
                "POST",
                f"trip/{tid}/pack",
                version=1,
                me=dict(person, items=["https://example.invalid/img"]),
                partner=person,
            )
        with self.assertRaises(travel.Error):
            self.do("POST", "recipe", city="rome", i=500000)
        self.assertFalse(k.owner(self.path, {"op": "read"})["state"]["stock"])
        self.assertNotIn("outfits", self.read()["checkins"][0])
