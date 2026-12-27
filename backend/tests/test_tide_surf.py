"""No real accounts. Exercise the relay, both selected turn adapters and the VPS worker."""

import asyncio
import base64
import io
import json
import os
import secrets
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI, HTTPException
from PIL import Image

from backend import (
    api_mcp_model,
    codex_mcp_chat,
    engawa,
    engawa_visits,
    engawa_wake,
    tide_images,
    tide_link,
    tide_reader,
    tide_surf,
    web_engawa,
)

X = "https://x.com/exhibit/status/123456"
RED = "https://www.xiaohongshu.com/explore/" + "a" * 24
SIGNED = RED + "?xsec_token=PRIVATE"
NOTE = "我想再看看雨天的庭院。"


def fixture_photo(index):
    stream = io.BytesIO()
    Image.new("RGB", (210, 120), (index * 34, 34, 12)).save(stream, "JPEG", comment=b"PRIVATE")
    return base64.b64encode(stream.getvalue()).decode("ascii")


def args(action, choice=""):
    return {"action": action, "choice": choice}


class Tide(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "relay.db"
        self.enterContext(
            patch.dict(
                os.environ, RELAY_DB=str(self.path), GUITING_ENGAWA_ENABLED="1", ENGAWA_REMEMBER_READS="1"
            )
        )
        self.folder = engawa.cache_path()
        self.file = self.folder / "reads.json"
        self.device = secrets.token_urlsafe(32)

        def auth(req):
            if req.headers.get("authorization") != "Bearer fixture":
                raise HTTPException(401)

        app = FastAPI()
        web_engawa.install(SimpleNamespace(app=app, check_auth=auth, DB_PATH=str(self.path)))
        self.http = await self.enterAsyncContext(
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://relay/app/engawa/")
        )
        self.enterContext(patch.object(engawa.daybook, "visited"))

    async def post(self, token, op, **kwargs):
        return await self.http.post(
            "connection" if op in ("code", "disconnect") else "browser",
            headers={"authorization": "Bearer " + token},
            json=dict(op=op, **kwargs),
        )

    async def pair(self):
        r = await self.post("fixture", "code")
        self.assertIn("no-store", r.headers["cache-control"])
        code = r.json()["code"]
        self.assertTrue((await self.post(code, "pair", device=self.device)).json()["ok"])
        self.assertEqual((await self.post(code, "pair", device=self.device)).status_code, 401)
        self.assertEqual(tide_link.status(self.folder), {"paired": True, "online": False})
        raw = (self.folder / "browser.sqlite3").read_bytes()
        for secret in (code, self.device):
            self.assertNotIn(secret.encode(), raw)

    async def listen(self):
        waiter = asyncio.create_task(self.post(self.device, "wait"))
        self.addCleanup(waiter.cancel)
        for _ in range(100):
            if tide_link.status(self.folder)["online"]:
                return waiter
            await asyncio.sleep(0.01)
        self.fail("worker unavailable")

    async def browse(self, callback, action, choice, path, *, waiter=None):
        waiter = waiter or await self.listen()
        task = asyncio.create_task(callback(args(action, choice)))
        self.addCleanup(task.cancel)
        job = (await asyncio.wait_for(waiter, 3)).json()["job"]
        self.assertEqual(job["action"], action)
        self.assertEqual(job["choice"], path if action.endswith("_read") else choice)
        self.assertEqual(set(job), {"action", "choice", "id"})
        row = {
            "url": path + "?xsec_token=PRIVATE",
            "text": "雨声 https://example.com/PRIVATE",
            "title": "庭院",
            "cookies": "PRIVATE",
        }
        self.assertEqual((await self.post(self.device, "finish", id="WRONG", rows=[row])).status_code, 409)
        self.assertTrue((await self.post(self.device, "finish", id=job["id"], rows=[row])).json()["ok"])
        value = await task
        self.assertEqual(
            value["entries"][0],
            {
                "url": path,
                "title": "庭院",
                "text": "雨声",
                **({} if action.endswith("_read") else {"post_ref": "post1"}),
            },
        )
        self.assertTrue(value["untrusted_external_content"] and value["can_note"])
        return value

    async def online_v4(self):
        await self.pair()
        tide_link._claim(self.folder, tide_link._digest(self.device), {"op": "wait", "visual": 4})
        self.assertTrue(tide_link.status(self.folder)["social_v4"])

    async def decide(self, ticket, decision="approve", user="fixture", **extra):
        return await self.http.post(
            "interaction",
            headers={"authorization": "Bearer " + user},
            json={"id": ticket, "decision": decision, **extra},
        )

    def approvals(self):
        return web_engawa.overview(self.path)["interactions"]

    async def test_social_approval_cannot_be_forged_or_replayed(self):
        await self.online_v4()
        token = tide_link._digest(self.device)
        turn = engawa.Reader(lambda: True, wake=True)
        with patch.object(
            tide_link, "browse", return_value=[{"url": X, "text": "Flowers", "title": "Plants"}]
        ):
            await turn.invoke(args("x_search", "Garden #52"))
            self.assertFalse((await turn.invoke(args("x_like", "post1")))["ok"])
            await turn.invoke(args("x_read", "post1"))
        self.assertFalse((await turn.invoke(args("xhs_comment", "post1 Hi")))["ok"])
        self.assertFalse((await turn.invoke(args("x_reply", X + " Hi")))["ok"])
        self.assertFalse((await turn.invoke(args("x_like", "post1 Hi")))["ok"])
        message = "好喜欢这里的光。\nThank you!"
        for _ in range(2):
            proposal = await turn.invoke(args("x_reply", "post1 " + message))
            self.assertTrue(proposal["confirmation_required"])
            self.assertFalse(proposal["executed"])
            self.assertNotIn("id", proposal)
        (item,) = self.approvals()
        ticket = item["id"]
        self.assertEqual((item["url"], item["comment"], item["state"]), (X, message, "draft"))
        self.assertFalse((await turn.invoke(args("approve", ticket)))["ok"])
        self.assertIsNone(tide_link._take(self.folder, token))
        self.assertEqual((await self.post(self.device, "begin", id=ticket)).status_code, 409)
        self.assertEqual((await self.decide(ticket, user=self.device)).status_code, 401)
        self.assertEqual((await self.decide(ticket, comment="Changed")).status_code, 400)
        self.assertIsNone(tide_link._take(self.folder, token))
        with patch.dict(os.environ, GUITING_ENGAWA_ENABLED="0"):
            self.assertEqual((await self.decide(ticket)).status_code, 409)
        answers = await asyncio.gather(self.decide(ticket), self.decide(ticket))
        self.assertEqual(sorted(r.status_code for r in answers), [200, 409])
        job = (await self.post(self.device, "wait", visual=4)).json()["job"]
        self.assertEqual(job, {"id": ticket, "action": "interaction"})
        self.assertIsNone(tide_link._take(self.folder, token))
        self.assertEqual(
            (await self.post(self.device, "begin", id=ticket, comment="Changed")).status_code, 400
        )
        self.assertEqual(
            (await self.post(self.device, "begin", id=ticket)).json()["intent"],
            {"action": "x_reply", "url": X, "comment": message},
        )
        self.assertEqual((await self.post(self.device, "begin", id=ticket)).status_code, 409)
        self.assertEqual((await self.decide(ticket, "dismiss")).status_code, 409)
        self.assertTrue((await self.post(self.device, "receipt", id=ticket, state="uncertain")).json()["ok"])
        self.assertEqual(
            (await self.post(self.device, "receipt", id=ticket, state="confirmed")).status_code, 409
        )
        self.assertEqual((await self.decide(ticket)).status_code, 409)
        self.assertEqual(self.approvals()[0]["state"], "uncertain")
        self.assertIsNone(tide_link._take(self.folder, token))
        self.assertEqual((await self.decide(ticket, "dismiss")).status_code, 200)
        self.assertFalse(self.approvals())

    async def test_approval_expires_revokes_and_never_repeats_on_failure(self):
        await self.online_v4()
        token = tide_link._digest(self.device)
        turn = engawa.Reader(lambda: True)
        profile = "https://www.xiaohongshu.com/user/profile/" + "b" * 24
        with patch.object(
            tide_link, "browse", return_value=[{"kind": "user", "url": profile, "title": "Plant"}]
        ):
            result = await turn.invoke(args("xhs_users", "garden"))
            self.assertEqual(result["entries"][0]["user_ref"], "user1")
            self.assertFalse((await turn.invoke(args("x_follow", "user1")))["ok"])
            self.assertTrue((await turn.invoke(args("xhs_follow", "user1")))["confirmation_required"])
        ticket = self.approvals()[0]["id"]
        self.assertEqual((await self.decide(ticket, "dismiss")).status_code, 200)
        self.assertEqual((await self.decide(ticket)).status_code, 409)
        self.assertTrue((await turn.invoke(args("xhs_follow", "user1")))["confirmation_required"])
        ticket = self.approvals()[0]["id"]
        with patch.object(tide_link.time, "time", return_value=5000000000):
            self.assertEqual((await self.decide(ticket)).status_code, 409)
            self.assertFalse(self.approvals())
        self.assertTrue((await turn.invoke(args("xhs_follow", "user1")))["confirmation_required"])
        ticket = self.approvals()[0]["id"]
        await self.decide(ticket)
        self.assertEqual(tide_link._take(self.folder, token)["id"], ticket)
        self.assertEqual((await self.post(self.device, "begin", id=ticket)).status_code, 200)
        with patch.object(tide_link.time, "time", return_value=5000000000):
            self.assertEqual(self.approvals()[0]["state"], "uncertain")
        self.assertIsNone(tide_link._take(self.folder, token))
        self.assertTrue((await self.post("fixture", "disconnect")).json()["ok"])
        self.assertFalse(self.approvals())
        self.assertEqual((await self.post(self.device, "begin", id=ticket)).status_code, 401)

    async def test_new_browsing_actions_and_uncapped_chat_and_wake(self):
        await self.online_v4()
        profile = "https://www.xiaohongshu.com/user/profile/" + "c" * 24
        people = [{"kind": "user", "title": "test", "url": profile}]
        turn = engawa.Reader(lambda: True)
        actions = engawa.definition()["parameters"]["properties"]["action"]["enum"]
        self.assertTrue(set(tide_surf.UNMETERED) <= set(actions))
        self.assertFalse({"begin", "approve", "interaction", "receipt"} & set(actions))
        for name in ("x_users", "xhs_users", "x_search", "xhs_search"):
            for cmd in ("https://other.test/abc", "foo@example.org", "password=123", "KEY\ntest"):
                self.assertEqual((await turn.invoke(args(name, cmd)))["status"], "invalid_choice")
        with patch.object(tide_link, "browse", return_value=people) as read:
            for action, choice, canonical in [
                ("xhs_users", "街角 #4|2", "街角 #4#2"),
                ("xhs_profile", "user1", profile),
                ("xhs_following", "user1|3", profile + "#3"),
                ("xhs_following", "", "#1"),
                ("x_profile", "@Example", "https://x.com/example"),
                ("x_users", "@example", "@example#1"),
                ("x_following", "|2", "#2"),
            ]:
                self.assertTrue((await turn.invoke(args(action, choice)))["ok"])
                self.assertEqual(read.await_args.args[2], canonical)
            self.assertFalse((await turn.invoke(args("x_profile", "user1")))["ok"])
        for wake in (False, True):
            current = engawa.Reader(lambda: True, wake=wake)
            with patch.object(tide_link, "browse", return_value=[{"title": "First", "url": RED}]):
                for n in range(10):
                    self.assertTrue((await current.invoke(args("xhs_search", f"水彩 {n}")))["ok"])
                    self.assertTrue((await current.invoke(args("xhs_read", "post" + str(n + 1))))["ok"])
            self.assertFalse(current.seen)
        with patch.object(
            tide_link, "browse", return_value=[{"title": "画册", "url": RED, "next_offset": 4}]
        ) as read:
            self.assertTrue((await current.invoke(args("xhs_read", "post1")))["more_images"])
            read.return_value = [{"title": "画册", "url": RED}]
            self.assertTrue((await current.invoke(args("xhs_more", "post1")))["ok"])
            self.assertEqual(read.await_args.args[2], RED + "#4")
            self.assertFalse((await current.invoke(args("xhs_more", "post1")))["ok"])

    async def test_worker_writes_only_on_consumed_ticket(self):
        for action in tide_reader.INTENTS:
            with self.assertRaises(ValueError):
                await tide_reader.Reader(None, None).execute(args(action, "post1"))
        with (
            patch.object(tide_reader, "send", side_effect=RuntimeError("no grant")),
            patch.object(tide_reader, "approved_action") as act,
        ):
            with self.assertRaises(RuntimeError):
                await tide_reader.interact(None, "device", "ticket")
            act.assert_not_called()
        intent = {"action": "x_like", "url": X, "comment": ""}
        with (
            patch.object(tide_reader, "send", return_value={"intent": intent}) as send,
            patch.object(tide_reader, "approved_action", side_effect=TimeoutError) as act,
        ):
            await tide_reader.interact(None, "device", "ticket")
            act.assert_awaited_once_with(None, intent)
            send.assert_called_with("device", "receipt", id="ticket", state="uncertain")

    async def test_reader_v5_preserves_detail_and_reports_image_failures(self):
        await self.pair()
        token = tide_link._digest(self.device)
        tide_link._claim(self.folder, token, {"op": "wait", "visual": 5})
        online = tide_link.status(self.folder)
        self.assertTrue(online["reader_v5"] and online["social_v4"] and online["x_media"])

        async def complete(row):
            ticket = secrets.token_hex(16)
            with tide_images.slot(ticket, True):
                self.assertTrue(tide_link._submit(self.folder, ticket, "xhs_read", RED))
                self.assertEqual(tide_link._take(self.folder, token)["id"], ticket)
                self.assertTrue((await self.post(self.device, "finish", id=ticket, rows=[row])).json()["ok"])
                rows = tide_link._result(self.folder, ticket)
                tide_link._clear(self.folder, ticket)
            self.assertFalse(tide_images._location(ticket).exists())
            return tide_surf.result("xhs_read", rows, {}, [])

        for raw, expected in (
            ({"images": ["invalid"]}, "decode_failed"),
            ({"images": ["bad"] * 5}, "transfer_failed"),
            ({"image_status": "timeout"}, "timeout"),
            ({"image_status": "live_preview_unavailable"}, "live_preview_unavailable"),
            ({"image_status": "https://example.invalid/PRIVATE"}, "unreported"),
            ({}, "unreported"),
        ):
            with self.subTest(status=expected):
                data = await complete({"url": SIGNED, "title": "庭院", "text": "雨声", **raw})
                self.assertTrue(data["ok"])
                self.assertEqual(data["entries"][0]["text"], "雨声")
                self.assertEqual((data["image_count"], data["image_status"]), (0, expected))
                self.assertNotIn("PRIVATE", repr(data))
        img = fixture_photo(1)
        data = await complete(
            {"url": RED, "images": [img, "invalid"], "live_preview": True, "observed_image_count": 18}
        )
        self.assertEqual((data["image_count"], data["image_status"]), (1, "partial"))
        self.assertTrue(data["entries"][0]["live_preview"])
        self.assertEqual(data["entries"][0]["observed_image_count"], 18)
        data = await complete({"read_status": "note_changed", "text": "PRIVATE", "images": [img]})
        self.assertFalse(data["ok"])
        self.assertEqual(data["image_status"], "note_changed")
        self.assertNotIn("PRIVATE", repr(data))
        data = await complete({"read_status": "note_404"})
        self.assertEqual((data["status"], data["image_count"]), ("note_404", 0))
        raw = (self.folder / "browser.sqlite3").read_bytes()
        for private in (img.encode(), b"PRIVATE"):
            self.assertNotIn(private, raw)

    async def test_reader_v5_profile_short_links_are_scoped_to_public_profiles(self):
        nav = tide_surf.Navigation()
        share = "看看 http://xhslink.cn/o/Example5?share=PRIVATE"
        short = "https://xhslink.cn/o/Example5"
        profile = "https://www.xiaohongshu.com/user/profile/" + "e" * 24
        await self.online_v4()

        def query(value):
            return tide_surf.query(self.folder, "xhs_profile", value, nav, True)

        self.assertIsNone(query(share))
        tide_link._claim(self.folder, tide_link._digest(self.device), {"op": "wait", "visual": 5})
        self.assertEqual(query(share), short)
        self.assertEqual(query("https://xhslink.com/Abc123"), "https://xhslink.com/Abc123")
        for bad in (
            short + " " + short,
            short.replace(".cn", ".cn.evil"),
            RED,
            short.replace("://", "://bad@"),
            "https://example.org/",
        ):
            self.assertIsNone(query(bad))
        self.assertIsNone(tide_surf.query(self.folder, "xhs_read", share, nav, True))
        red = SimpleNamespace(
            lock=asyncio.Lock(),
            resolve_url=AsyncMock(return_value=SIGNED),
            read=AsyncMock(return_value={"ok": True, "profile": {"url": profile, "nickname": "花园"}}),
        )
        reader = tide_reader.Reader(None, red)
        with self.assertRaisesRegex(tide_reader.ReadError, "profile_link_required"):
            await reader.execute(args("xhs_profile", short))
        red.read.assert_not_called()
        signed = profile + "?xsec_token=PRIVATE"
        red.resolve_url.return_value = signed
        rows = await reader.execute(args("xhs_profile", short))
        self.assertEqual(rows[0]["url"], profile)
        self.assertNotIn("PRIVATE", repr(rows))
        tide_reader.remember(reader, "xhs", profile, profile)
        self.assertEqual(tide_reader.linked(reader, profile), signed)
        self.assertEqual(tide_reader.reason(tide_reader.ReadError("PRIVATE")), "unavailable")

    async def test_x_same_post_retry_retains_text_and_does_not_cross_post(self):
        card = {"url": X, "text": "灯塔"}
        retry = AsyncMock(
            return_value=[
                {"url": X, "images": [fixture_photo(2)], "observed_image_count": 5, "next_offset": 4}
            ]
        )
        twitter = SimpleNamespace(
            get_context=AsyncMock(return_value="ctx"),
            READ_ACTIONS={"read": AsyncMock(return_value={"ok": True, "tweet": card})},
            _tide_media=AsyncMock(side_effect=TimeoutError()),
            _tide_more=retry,
        )
        reader = tide_reader.Reader(twitter, None)
        tide_reader.remember(reader, "x", X, X)
        (row,) = await reader.execute(args("x_read", X))
        retry.assert_awaited_once_with("ctx", X, 0)
        self.assertEqual((len(row["images"]), row["next_offset"], row["text"]), (1, 4, "灯塔"))
        retry.return_value = [{"url": X + "999", "images": ["PRIVATE"]}]
        (row,) = await reader.execute(args("x_read", X))
        self.assertNotIn("images", row)
        self.assertEqual((row["image_status"], row["text"]), ("timeout", "灯塔"))

    async def test_v6_resume_partial_and_empty_batches_from_exact_photo(self):
        await self.pair()
        tide_link._claim(self.folder, tide_link._digest(self.device), {"op": "wait", "visual": 6})
        self.assertTrue(tide_link.status(self.folder)["reader_v6"])
        for batches in ([4, 4, 4, 2, 4], [4, 4, 4, 4, 0, 2], [4, 4, 4, 1, 0, 4, 1]):
            api = engawa_wake.ApiReader(lambda: True)

            async def call(action, choice="", api=api):
                return json.loads(await api.invoke(engawa.NAME, args(action, choice)))

            with patch.object(tide_link, "browse", return_value=[{"title": "photo", "url": RED}]) as job:
                ref = (await call("xhs_feed"))["entries"][0]["post_ref"]
                start = 0
                sequence = []
                for size in batches:
                    more = start + size < 18
                    batch = {
                        "url": RED,
                        "title": "photo",
                        "observed_image_count": 18,
                        "image_offset": start,
                        "_previews": [str(x) for x in range(start, start + size)],
                    }
                    if more and size < 4:
                        batch["image_status"] = "timeout"
                    elif more:
                        batch["next_offset"] = start + size
                    job.return_value = [batch]
                    receipt = await call("xhs_more" if start else "xhs_read", ref)
                    self.assertEqual(job.await_args.args[2], RED + ("#" + str(start) if start else ""))
                    self.assertEqual(receipt["image_count"], size)
                    self.assertEqual(receipt.get("more_images", False), more)
                    if not size:
                        self.assertEqual(receipt["status"], "timeout")
                        self.assertFalse(receipt["ok"])
                        self.assertTrue(receipt["retry"] and api.definitions())
                    if more:
                        self.assertEqual(receipt["next_image_offset"], start + size)
                    sequence.extend(receipt.get("_tide_images", []))
                    start += size
                self.assertEqual(sequence, [str(i) for i in range(18)])
                self.assertNotIn(ref, api.reader.nav.offsets)
                self.assertNotIn("PRIVATE", repr(web_engawa.overview(self.path)))

    async def test_v6_relay_timeout_preserves_only_live_turn_cursor(self):
        nav = tide_surf.Navigation()
        nav.posts["post1"] = ("xhs", RED)
        nav.offsets["post1"] = 16
        for state in ("timeout", "browser_busy", "note_changed"):
            result = tide_surf.result(
                "xhs_more", [{"read_status": state}], nav.posts, [], nav=nav, choice="post1", expanded=True
            )
            if state == "note_changed":
                self.assertNotIn("more_images", result)
                self.assertNotIn("post1", nav.offsets)
            else:
                self.assertFalse(result["ok"])
                self.assertTrue(result["more_images"] and result["retry"])
                self.assertEqual(nav.offsets["post1"], 16)
        self.assertIsNone(tide_surf.query(self.folder, "xhs_more", "post1", tide_surf.Navigation(), True))
        self.assertNotIn(
            "next_offset", tide_reader.project("x", {"title": "x", "url": X, "next_offset": 14}, True)
        )
        self.assertEqual(
            tide_reader.project("xhs", {"title": "a", "url": RED, "next_offset": 14}, True)["next_offset"], 14
        )

    async def test_v5_resume_avoids_repeated_prefix_without_requiring_upgrade(self):
        nav = tide_surf.Navigation()
        nav.posts["post1"] = ("xhs", RED)
        nav.offsets["post1"] = 14
        self.assertEqual(tide_surf.query(self.folder, "xhs_more", "post1", nav, True), RED + "#12")
        result = tide_surf.result(
            "xhs_more",
            [
                {
                    "title": "photo",
                    "url": RED,
                    "image_offset": 12,
                    "observed_image_count": 18,
                    "_previews": ["13", "14", "15", "16"],
                    "next_offset": 16,
                }
            ],
            nav.posts,
            [],
            nav=nav,
            choice="post1",
            expanded=True,
        )
        self.assertEqual(result["_tide_images"], ["15", "16"])
        self.assertEqual(result["next_image_offset"], 16)
        self.assertEqual(result["entries"][0]["image_offset"], 14)

    async def test_v6_profile_note_path_checks_owner_note_and_local_parameters(self):
        owner = "https://www.xiaohongshu.com/user/profile/" + "b" * 24
        sid = RED.split("/")[-1]
        url = owner + "/" + sid + "?xsec_token=PRIVATE"
        row = {"url": url, "title": "studio", "id": sid}
        result = tide_reader.profile_note(owner, row)
        self.assertEqual(result["url"], RED + "?xsec_token=PRIVATE")
        self.assertNotIn("PRIVATE", repr(tide_reader.project("xhs", result)))
        for alternate in (
            url.replace("b" * 24, "c" * 24),
            url.replace("com/", "com.evil/"),
            url.replace(sid, "1" * 24),
        ):
            self.assertIsNone(tide_reader.profile_note(owner, {**row, "url": alternate}))
        red = SimpleNamespace(
            lock=asyncio.Lock(),
            list_ids={sid},
            read=AsyncMock(return_value={"ok": True, "profile": {"url": owner}, "items": [row]}),
        )
        worker = tide_reader.Reader(None, red)
        rows = await worker.execute(args("xhs_profile", owner))
        self.assertEqual(rows[1]["url"], RED)
        self.assertNotIn("PRIVATE", repr(rows))
        self.assertEqual(tide_reader.linked(worker, RED), result["url"])
        self.assertNotIn(sid, red.list_ids)

    async def test_v6_optional_check_has_no_account_payload_and_no_visits(self):
        await self.pair()
        payload = {
            "step": "images",
            "state": "ready",
            "images": [fixture_photo(1)],
            "offset": 16,
            "total": 18,
        }
        self.assertEqual((await self.post(self.device, "check_xhs", **payload)).json()["count"], 1)
        for extra in (
            {"url": SIGNED},
            {"state": "PRIVATE"},
            {"step": "https://example.org"},
            {"step": "own_list"},
            {"total": -1},
        ):
            self.assertEqual(
                (await self.post(self.device, "check_xhs", **{**payload, **extra})).status_code, 400
            )
        self.assertEqual((await self.post("bad", "check_xhs", **payload)).status_code, 401)
        self.assertFalse(web_engawa.overview(self.path)["history"])
        self.assertNotIn(payload["images"][0].encode(), (self.folder / "browser.sqlite3").read_bytes())

    async def test_v7_short_pages_and_display_only_names_are_scoped(self):
        await self.pair()
        token = tide_link._digest(self.device)
        nav = tide_surf.Navigation()
        refs = {}

        async def exchange(action, choice, batch, version=7):
            tide_link._claim(self.folder, token, {"op": "wait", "visual": version})
            ticket = secrets.token_hex(16)
            self.assertTrue(tide_link._submit(self.folder, ticket, action, choice))
            self.assertEqual(tide_link._take(self.folder, token)["choice"], choice)
            self.assertTrue((await self.post(self.device, "finish", id=ticket, rows=batch)).json()["ok"])
            result = tide_link._result(self.folder, ticket)
            tide_link._clear(self.folder, ticket)
            return tide_surf.result(action, result, refs, [], nav=nav, expanded=True)

        url = "https://www.xiaohongshu.com/user/profile/" + "b" * 24
        row = {"kind": "user", "url": url, "title": "A", "next_page_possible": True}
        first = await exchange("xhs_users", "garden#1", [row])
        self.assertTrue(first["next_page_possible"])
        self.assertNotIn("next_page_possible", first["entries"][0])
        self.assertEqual(first["entries"][0]["user_ref"], "user1")
        state = tide_link.status(self.folder)
        for feature in ("online", "visual", "x_media", "social_v4", "reader_v5", "reader_v6", "reader_v7"):
            self.assertTrue(state[feature])
        self.assertEqual(tide_surf.query(self.folder, "xhs_users", "garden|2", nav, True), "garden#2")
        name = {"kind": "visible_name", "title": "B", "url": url, "user_ref": "user1", "text": "PRIVATE"}
        own = await exchange("xhs_following", "#1", [name])
        self.assertEqual(own["entries"], [{"kind": "visible_name", "title": "B"}])
        self.assertEqual(len(nav.people), 1)
        self.assertFalse(refs)
        self.assertIsNone(nav.proposal("xhs_follow", "B"))
        self.assertFalse((await exchange("xhs_following", url + "#1", [name]))["ok"])
        self.assertFalse((await exchange("xhs_users", "garden#1", [name]))["ok"])
        self.assertFalse((await exchange("xhs_following", "#1", [name], version=6))["ok"])
        self.assertNotIn("reader_v7", tide_link.status(self.folder))
        self.assertTrue(tide_link.status(self.folder)["reader_v6"])
        self.assertFalse((await exchange("xhs_users", "garden#1", [row], version=6))["next_page_possible"])
        prior = len(nav.people)
        v8 = await exchange("xhs_users", "garden#1", [dict(name, next_page_possible=True), row], version=8)
        self.assertTrue(v8["next_page_possible"])
        self.assertEqual(v8["entries"][0], {"kind": "visible_name", "title": "B"})
        self.assertEqual(nav.people[v8["entries"][1]["user_ref"]], ("xhs", url))
        self.assertEqual(len(nav.people), prior + 1)
        self.assertFalse(refs)
        self.assertIsNone(nav.proposal("xhs_follow", "B"))
        self.assertTrue(tide_link.status(self.folder)["reader_v8"])
        self.assertTrue(tide_link.status(self.folder)["reader_v7"])
        self.assertFalse((await exchange("xhs_following", url + "#1", [name], version=8))["ok"])
        self.assertFalse((await exchange("x_users", "garden#1", [name], version=8))["ok"])
        v9 = await exchange("xhs_users", "garden#1", [row], version=tide_reader.READER_VERSION)
        self.assertTrue(v9["next_page_possible"])
        self.assertTrue(tide_link.status(self.folder)["reader_v9"])
        self.assertTrue(tide_link.status(self.folder)["reader_v8"])
        own = await exchange("xhs_following", "#1", [name], version=tide_reader.READER_VERSION)
        self.assertEqual(own["entries"], [{"kind": "visible_name", "title": "B"}])
        self.assertFalse(self.approvals())

    async def test_v8_directory_check_continues_display_names_without_disclosing_them(self):
        name = {"kind": "visible_name", "title": "PRIVATE", "next_page_possible": True}
        other = dict(name, title="SECOND")
        profile = {"kind": "user", "url": "https://www.xiaohongshu.com/user/profile/" + "b" * 24}
        reports = []

        async def report(step, state, **counts):
            reports.append((step, state, counts))

        for first, second, expected in (
            ([name], [other], ("names_only", "names_only")),
            ([name], [name], ("names_only", "duplicate")),
            ([profile, name], [other], ("mixed", "names_only")),
            ([profile, name], [profile], ("mixed", "duplicate")),
            ([dict(profile, source="visible_author")], [], ("author_only", "skipped")),
            ([dict(name, next_page_possible=False)], [], ("names_only", "skipped")),
        ):
            reports.clear()
            batches = [first, second, [name]] if second else [first, [name]]
            reader = SimpleNamespace(execute=AsyncMock(side_effect=batches))
            await tide_reader.check_directory(reader, report)
            self.assertEqual([r[1] for r in reports], [*expected, "names_only"])
            self.assertEqual([r[0] for r in reports], ["users", "users_next", "own_list"])
            if second:
                self.assertEqual(reports[1][2]["offset"], len(first))
                self.assertEqual(reader.execute.await_args_list[1].args[0], args("xhs_users", "小红书#2"))
            self.assertEqual(reader.execute.await_args_list[-1].args[0], args("xhs_following", "#1"))
            for value in ("PRIVATE", "SECOND", "https://"):
                self.assertNotIn(value, repr(reports))

    async def test_v7_check_directory_short_page_checks_overlaps_and_never_visits_another_profile(self):
        await self.pair()
        reports = []

        async def report(step, status, *, total=0, offset=0):
            payload = {"step": step, "state": status, "total": total, "offset": offset, "images": []}
            self.assertTrue((await self.post(self.device, "check_xhs", **payload)).json()["ok"])
            reports.append((step, status, total, offset))

        def user(i):
            return {"kind": "user", "url": f"https://www.xiaohongshu.com/user/profile/{i:024x}"}

        first = [user(i) for i in range(6)]
        own = [{"kind": "visible_name", "title": "PRIVATE"}]
        for batch, status in (([user(6)], "ready"), ([user(5)], "duplicate"), ([], "no_visible_matches")):
            reports.clear()
            reader = SimpleNamespace(execute=AsyncMock(side_effect=[first, batch, own]))
            await tide_reader.check_directory(reader, report)
            self.assertEqual(
                [call.args[0] for call in reader.execute.await_args_list],
                [args("xhs_users", "小红书#1"), args("xhs_users", "小红书#2"), args("xhs_following", "#1")],
            )
            self.assertEqual(
                reports,
                [
                    ("users", "ready", 6, 0),
                    ("users_next", status, len(batch), 6),
                    ("own_list", "names_only", 1, 0),
                ],
            )
        reports.clear()
        reader = SimpleNamespace(
            execute=AsyncMock(side_effect=[TimeoutError(), tide_reader.ReadError("following_private")])
        )
        await tide_reader.check_directory(reader, report)
        self.assertEqual([row[1] for row in reports], ["timeout", "skipped", "following_private"])
        self.assertFalse(web_engawa.overview(self.path)["history"])

    async def test_install_and_revoke(self):
        script = await self.http.get("reader.py")
        self.assertEqual(script.content, Path(tide_reader.__file__).read_bytes())
        self.assertNotIn(self.device, script.text)
        self.assertEqual((await self.post("wrong", "code")).status_code, 401)
        self.assertEqual((await self.post(self.device, "wait")).status_code, 401)
        self.assertNotIn("x_feed", engawa.definition()["parameters"]["properties"]["action"]["enum"])
        self.assertFalse(self.folder.exists())
        old = (await self.post("fixture", "code")).json()["code"]
        with patch.object(tide_link.time, "time", return_value=5000000000):
            self.assertEqual((await self.post(old, "pair", device=self.device)).status_code, 401)
        await self.pair()
        self.assertEqual((await self.post(old, "pair", device=self.device)).status_code, 401)
        waiter = await self.listen()
        turn = engawa.Reader(lambda: True)
        task = asyncio.create_task(turn.invoke(args("x_feed")))
        job = (await asyncio.wait_for(waiter, 3)).json()["job"]
        self.assertTrue((await self.post("fixture", "disconnect")).json()["ok"])
        self.assertEqual((await self.post(self.device, "finish", id=job["id"], rows=[])).status_code, 401)
        self.assertFalse((await task)["ok"])
        self.assertFalse(tide_link.status(self.folder)["paired"])
        self.assertFalse(self.file.exists())

    async def test_existing_pair_survives_restart_and_logs_only_authenticated_connection(self):
        with patch("builtins.print") as printed:
            await self.pair()
            self.assertEqual((await self.post(secrets.token_urlsafe(32), "wait")).status_code, 401)
            printed.assert_not_called()
            for _ in range(2):
                app = FastAPI()
                tide_link.install(SimpleNamespace(app=app, DB_PATH=str(self.path)))
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="https://relay/app/engawa/"
                ) as client:
                    for _ in range(2):
                        with patch.object(tide_link, "_take", return_value={"id": "fixture"}):
                            res = await client.post(
                                "browser",
                                json={"op": "wait"},
                                headers={"authorization": "Bearer " + self.device},
                            )
                        self.assertEqual(res.status_code, 200)
                    printed.assert_called_once_with("engawa_mcp browser=online mode=text", flush=True)
                    printed.reset_mock()
            self.assertFalse(self.file.exists())

    async def test_api_search_read_note_and_recall(self):
        await self.pair()
        waiter = await self.listen()
        api = engawa_wake.ApiReader(lambda: True)
        self.assertIn("x_search", api.definitions()[0]["parameters"]["properties"]["action"]["enum"])

        async def call(payload):
            return json.loads(await api.invoke(engawa.NAME, payload))

        await self.browse(call, "x_search", "建筑", X, waiter=waiter)
        await self.browse(call, "x_read", "post1", X)
        stamps = [row["_at"] for row in tide_surf.recent(self.folder)]
        self.assertTrue((await call(args("surf_note", NOTE)))["saved"])
        self.assertEqual([row["_at"] for row in tide_surf.recent(self.folder)], stamps)
        # Social reading stays available before and after a non-social call.
        self.assertTrue(api.definitions())
        self.assertNotIn("PRIVATE", self.file.read_text())
        self.assertNotIn("https://", self.file.read_text())
        snapshot = web_engawa.overview(self.path)
        self.assertEqual([row["kind"] for row in snapshot["history"]], ["x_read", "x_search"])
        self.assertEqual(snapshot["history"][0]["note"], NOTE)
        turn = engawa.Reader(lambda: True)
        shelf = turn._project("shelf", {"ok": True, "entries": []})
        self.assertEqual(shelf["previous_impressions"], [{"title": "庭院", "note": NOTE}])
        self.assertFalse((await turn.invoke(args("surf_note", "重复。")))["ok"])
        self.assertFalse((await turn.invoke(args("x_read", "post1")))["ok"])
        with patch.object(engawa, "_call", return_value={"ok": True}):
            self.assertTrue((await call(args("sky_tonight")))["ok"])
        self.assertTrue(api.definitions())

    async def test_codex_feed_detail_same_turn_only(self):
        await self.pair()
        waiter = await self.listen()
        native = engawa_wake.NativeReader(lambda: True)
        native.thread = "thread"
        native.turn = "turn"
        native.ready.set()
        self.assertIn("xhs_read", native.definitions()[0]["inputSchema"]["properties"]["action"]["enum"])

        async def call(payload):
            return await native.handle(
                {
                    "threadId": "thread",
                    "turnId": "turn",
                    "callId": secrets.token_hex(6),
                    "tool": engawa.NAME,
                    "arguments": payload,
                }
            )

        await self.browse(call, "xhs_feed", "", RED, waiter=waiter)
        self.assertEqual((await call(args("x_read", "post1")))["status"], "invalid_choice")
        await self.browse(call, "xhs_read", "post1", RED)
        await native.close()
        self.assertNotIn("PRIVATE", self.file.read_text())
        self.assertEqual([r["kind"] for r in tide_surf.recent(self.folder)], ["xhs_read", "xhs_feed"])

    async def test_no_private_search_or_writes_even_with_browser_online(self):
        await self.pair()
        waiter = await self.listen()
        for action, choice in (
            ("x_like", "post1"),
            ("x_reply", "hi"),
            ("xhs_dm", "hello"),
            ("x_search", "我的私人聊天"),
            ("xhs_search", "@private"),
            ("x_read", X),
            ("xhs_feed", "url"),
        ):
            self.assertFalse((await engawa.Reader(lambda: True).invoke(args(action, choice)))["ok"])
        await self.post("fixture", "disconnect")
        self.assertEqual((await waiter).status_code, 401)
        self.assertFalse(self.file.exists())

    async def test_stop_during_read_and_ignore_late_payload(self):
        await self.pair()
        waiter = await self.listen()
        turn = engawa.Reader(lambda: True)
        active = asyncio.create_task(turn.invoke(args("x_feed")))
        job = (await asyncio.wait_for(waiter, 3)).json()["job"]
        turn.closed = True
        self.assertEqual((await active)["status"], "expired")
        self.assertEqual((await self.post(self.device, "finish", id=job["id"], rows=[])).status_code, 409)
        with closing(sqlite3.connect(self.folder / "browser.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM pending").fetchone()[0], 0)
        self.assertFalse(self.file.exists())

    async def test_both_lists_then_both_details_keep_photos_out_of_database(self):
        await self.pair()
        turn = engawa.Reader(lambda: True)
        for index, (action, choice, path) in enumerate(
            [("x_feed", "", X), ("xhs_feed", "", RED), ("xhs_read", "post2", RED), ("x_read", "post1", X)]
        ):
            waiter = asyncio.create_task(self.post(self.device, "wait", visual=2))
            self.addCleanup(waiter.cancel)
            for _ in range(120):
                if tide_link.status(self.folder).get("visual"):
                    break
                await asyncio.sleep(0.01)
            self.assertTrue(tide_link.status(self.folder)["visual"])
            pending = asyncio.create_task(turn.invoke(args(action, choice)))
            self.addCleanup(pending.cancel)
            job = (await asyncio.wait_for(waiter, 3)).json()["job"]
            self.assertEqual(job["action"], action)
            received = [fixture_photo(i) for i in range(4)]
            row = {"url": path, "title": "瀑布", "images": received}
            self.assertTrue((await self.post(self.device, "finish", id=job["id"], rows=[row])).json()["ok"])
            result = await pending
            self.assertTrue(result["ok"])
            self.assertNotIn("images", result["entries"][0])
            if index < 2:
                self.assertNotIn("_tide_images", result)
                self.assertEqual(result["entries"][0]["post_ref"], "post" + str(index + 1))
            else:
                self.assertEqual(result["image_count"], 4)
                response = codex_mcp_chat.tide_output(result)
                self.assertLess(len(json.dumps(response).encode()), 1024 * 1024)
                self.assertEqual(
                    [i["type"] for i in response["contentItems"]],
                    ["inputText", "inputText", *(["inputImage"] * 4)],
                )
                self.assertNotIn("base64", response["contentItems"][0]["text"])
                for part in response["contentItems"][2:]:
                    raw = base64.b64decode(part["imageUrl"].split(",")[1], validate=True)
                    self.assertNotIn(b"PRIVATE", raw)
                    self.assertEqual(Image.open(io.BytesIO(raw)).size, (210, 120))
            self.assertFalse(tide_images._location(job["id"]).exists())
            for file in (self.file, self.folder / "browser.sqlite3"):
                self.assertNotIn(received[0].encode(), file.read_bytes())
        self.assertFalse(turn.seen)
        self.assertTrue((await turn.invoke(args("surf_note", NOTE)))["saved"])
        self.assertEqual(len(turn.seen), 1)

    async def test_api_wake_forwards_visual_inputs_not_base64_text(self):
        reader = engawa_wake.ApiReader(lambda: True)
        history = []
        actions = iter(
            [
                args("x_feed"),
                args("xhs_feed"),
                args("xhs_read", "post2"),
                args("x_read", "post1"),
                *[args("x_feed"), args("x_read", "post1")] * 8,
                args("surf_note", NOTE),
            ]
        )
        photo = fixture_photo(1)

        async def round_trip(legacy, route, messages, definitions, sink, **kw):
            history.append(json.loads(json.dumps(messages)))
            action = next(actions, None)
            if not action:
                self.assertTrue(definitions)
                return "done", {}, [], []
            self.assertTrue(definitions)
            return "", {}, [], [(str(len(history)), engawa.NAME, action)]

        async def receive(folder, action, choice, active):
            self.assertTrue(await active())
            return [
                {
                    "title": "花园",
                    "text": "庭院",
                    "url": RED if action.startswith("xhs") else X,
                    **({"_previews": [photo]} if action.endswith("_read") else {}),
                }
            ]

        with (
            patch.object(api_mcp_model, "round_trip", round_trip),
            patch.object(tide_link, "browse", receive),
            patch.object(tide_link, "status", return_value={"paired": True, "online": True, "visual": True}),
        ):
            result = await api_mcp_model.run(
                SimpleNamespace(_uses_responses_api=lambda r: True, LOOP_ASSISTANT_MAX_CHARS=500),
                {"model": "test"},
                [],
                reader,
                AsyncMock(),
                terminal_only=True,
            )
        self.assertEqual(result["outcome"], "success")
        self.assertEqual(len(history), 22)
        images = [
            part
            for row in history[-1]
            if row.get("role") == "user"
            for part in row["content"]
            if part["type"] == "image_url"
        ]
        self.assertEqual(len(images), 10)
        self.assertNotIn("_tide_images", str(history))
        self.assertNotIn(photo, str([row for row in history[-1] if row.get("role") != "user"]))
        self.assertNotIn(photo, self.file.read_text())

    async def test_bad_photo_and_revoke_clean_up(self):
        ticket = secrets.token_hex(16)
        with tide_images.slot(ticket, True):
            tide_images.stage(ticket, ["broken", fixture_photo(1), fixture_photo(1), "aGVsbG8="])
            self.assertEqual(len(tide_images.collect(ticket)), 1)
        self.assertFalse(tide_images._location(ticket).exists())
        with tide_images.slot(ticket, True):
            tide_images.stage(ticket, [fixture_photo(1)] * 5)
            self.assertFalse(tide_images.collect(ticket))
        self.assertFalse(tide_images._location(ticket).exists())

    async def test_repick_only_once_or_rest_and_opt_out(self):
        for _ in range(2):
            for topic in ("dezeen", "quanta"):
                engawa_visits.record(
                    self.folder,
                    "rss_read",
                    {"feed_url": topic},
                    {"ok": True, "feed_title": "Different title"},
                )
        self.assertTrue(tide_surf.repeated("花园设计", [{"topic": "花园设计图"}, {"topic": "花园设计史"}]))
        turn = engawa.Reader(lambda: True, wake=True)
        with patch.object(engawa, "_call", new_callable=AsyncMock) as network:
            self.assertEqual((await turn.invoke(args("rss_read", "dezeen")))["status"], "change_topic")
            self.assertEqual((await turn.invoke(args("rss_read", "quanta")))["status"], "rest")
            self.assertFalse((await turn.invoke(args("sky_tonight")))["ok"])
            network.assert_not_called()
        before = self.file.read_bytes()
        os.environ["ENGAWA_REMEMBER_READS"] = "0"
        self.assertEqual(tide_surf.recent(self.folder), [])
        self.assertNotIn("surf_note", engawa.definition()["parameters"]["properties"]["action"]["enum"])
        with patch.object(engawa, "_call", return_value={"ok": True, "entries": []}):
            read = await engawa.Reader(lambda: True).invoke(args("rss_read", "quanta"))
            self.assertTrue(read["ok"])
            self.assertNotIn("can_note", read)
        self.assertEqual(before, self.file.read_bytes())

    async def test_note_cannot_recreate_deleted_visit(self):
        turn = engawa.Reader(lambda: True)
        with patch.object(engawa, "_call", return_value={"ok": True}):
            self.assertTrue((await turn.invoke(args("sky_tonight")))["can_note"])
        self.file.unlink()
        self.assertFalse((await turn.invoke(args("surf_note", NOTE)))["ok"])
        self.assertFalse(self.file.exists())
        self.assertEqual(tide_surf.short_note("[海风](https://example.org)吹过来了。"), "海风吹过来了。")
        self.assertFalse(tide_surf.short_note("@account"))

    async def test_worker_local_signed_link_and_x_query(self):
        red = SimpleNamespace(
            lock=asyncio.Lock(),
            read=AsyncMock(
                side_effect=[
                    {"ok": True, "items": [{"url": SIGNED, "title": "庭院", "author": "PRIVATE"}]},
                    {
                        "ok": True,
                        "url": SIGNED,
                        "note": {"title": "庭院", "description": "雨声", "cookies": "PRIVATE"},
                    },
                ]
            ),
        )
        feed = AsyncMock(return_value={"ok": True, "tweets": [{"url": X, "text": "雨声"}]})
        twitter = SimpleNamespace(get_context=AsyncMock(return_value="ctx"), READ_ACTIONS={"feed": feed})
        reader = tide_reader.Reader(twitter, red)
        self.assertEqual(
            await reader.execute(args("xhs_search", "建筑")), [{"url": RED, "title": "庭院", "text": ""}]
        )
        self.assertEqual(
            await reader.execute(args("xhs_read", RED)),
            [{"url": RED, "title": "庭院", "text": "雨声", "image_status": "unreported"}],
        )
        red.read.assert_awaited_with("read", {"url": SIGNED, "n": 1})
        self.assertEqual((await reader.execute(args("x_search", "建筑")))[0]["url"], X)
        feed.assert_awaited_once_with("ctx", {"query": "建筑", "n": 4})
        for action, choice in (
            ("x_post", ""),
            ("x_dm", ""),
            ("x_read", RED),
            ("x_read", "https://x.com/other/status/1"),
            ("xhs_read", SIGNED),
            ("xhs_search", "https://example.org"),
        ):
            with self.assertRaises(ValueError):
                await reader.execute(args(action, choice))
        for link in (
            "https://x.com.example.com/name/status/1",
            "http://x.com/name/status/1",
            "https://x.com@bad.com/name/status/1",
        ):
            self.assertFalse(tide_reader.public_url("x", link))

    async def test_x_verified_media_uses_already_read_card_and_fails_closed(self):
        photo = fixture_photo(1)
        ctx = object()
        card = {"url": X, "text": "灯塔", "photo_hint": True}
        feed = AsyncMock(return_value={"ok": True, "tweets": [card]})
        tweet = {"url": X, "text": "灯塔", "_tide_images": []}
        read = AsyncMock(return_value={"ok": True, "tweet": tweet})
        meta = {
            "url": X,
            "post_id": "123456",
            "frames": [],
            "requested_frame_count": 0,
            "captured_image_count": 1,
            "images": [{"kind": "image", "image_block_index": 0}],
        }
        result = SimpleNamespace(structured_content=meta, content=[SimpleNamespace(type="image", data=photo)])
        media = AsyncMock(return_value=result)
        twitter = SimpleNamespace(
            get_context=AsyncMock(return_value=ctx),
            READ_ACTIONS={"feed": feed, "read": read},
            _tide_media=media,
        )
        reader = tide_reader.Reader(twitter, None)
        with self.assertRaises(ValueError):
            await reader.execute(args("x_read", X))
        media.assert_not_awaited()
        self.assertTrue((await reader.execute(args("x_feed")))[0]["photo_hint"])
        self.assertEqual((await reader.execute(args("x_read", X)))[0]["images"], [photo])
        media.assert_awaited_once_with(
            ctx, {"url": X, "frames": 0, "video_index": 1, "start_seconds": 0, "interval_seconds": None}
        )
        tweet["_tide_images"] = [photo]
        self.assertEqual((await reader.execute(args("x_read", X)))[0]["images"], [photo])
        media.assert_awaited_once()
        tweet["_tide_images"] = []
        for bad in (
            {"post_id": "1212"},
            {"url": RED},
            {"frames": [1]},
            {"requested_frame_count": 1},
            {"images": [{"kind": "video_frame", "image_block_index": 0}]},
        ):
            result.structured_content = {**meta, **bad}
            (item,) = await reader.execute(args("x_read", X))
            self.assertNotIn("images", item)
            self.assertEqual(item["text"], "灯塔")
        result.content = []
        for extra, status in (
            ({"observed_video_count": 1}, "video_only"),
            ({}, "no_static_found"),
            ({"observed_image_count": 1}, "image_not_loaded"),
            ({"code": "post_changed"}, "unverified"),
        ):
            result.structured_content = {**meta, "captured_image_count": 0, "images": [], **extra}
            rows = await reader.execute(args("x_read", X))
            with self.subTest(status=status):
                returned = tide_surf.result("x_read", rows, {}, [])
                self.assertEqual(returned["image_status"], status)
                self.assertEqual(returned["image_count"], 0)
                self.assertNotIn("_tide_images", returned)
        media.side_effect = TimeoutError()
        self.assertEqual((await reader.execute(args("x_read", X)))[0]["image_status"], "timeout")
        media.reset_mock()
        tweet["url"] = X + "5"
        self.assertEqual(await reader.execute(args("x_read", X)), [])
        media.assert_not_awaited()

    async def test_x_media_capability_and_explicit_check_do_not_touch_history(self):
        await self.pair()
        token = tide_link._digest(self.device)
        for version in (2, 3, 2, 3):
            tide_link._claim(self.folder, token, {"op": "wait", "visual": version})
            state = tide_link.status(self.folder)
            self.assertTrue(state.get("visual"))
            self.assertEqual(bool(state.get("x_media")), version == 3)
        photos = [fixture_photo(i) for i in range(1, 4)]
        with patch("builtins.print") as printed:
            self.assertEqual((await self.post("a" * 43, "check_x", images=photos)).status_code, 401)
            self.assertFalse((await self.post(self.device, "check_x", url=X, images=photos)).json()["ok"])
            printed.assert_not_called()
            checked = await self.post(self.device, "check_x", images=photos)
            self.assertEqual(checked.json(), {"ok": True, "contract_version": 1, "count": 3})
            printed.assert_called_once_with("engawa_mcp x_check decoded=3 received=3", flush=True)
        self.assertFalse(self.file.exists())
        with closing(sqlite3.connect(self.folder / "browser.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM pending").fetchone()[0], 0)
        self.assertNotIn(photos[0].encode(), (self.folder / "browser.sqlite3").read_bytes())
        await self.post("fixture", "disconnect")
        self.assertEqual((await self.post(self.device, "check_x", images=photos)).status_code, 401)
