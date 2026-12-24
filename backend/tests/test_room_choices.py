"""Signed-in room preferences, isolated generations and visibility with local fixtures."""

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend import private_inline, web_nest
from backend import web_private_room as room
from backend import web_private_room_routes as routes
from backend.tests import test_nest_gifts as gifts
from backend.tests import test_private_inline as inline
from backend.tests import test_web_private_room as diary
from backend.tests.test_web_nest import act, new
from backend.web_session_context import ContextError

LINE = "留盏灯，等唱片转完这一面。"
DISPLAY = {"cover": "vinyl", "ornament": "moth", "status": LINE}


def page(path):
    return room.web(path, include_choices=True)


def request(path, op):
    state = page(path)
    return {
        "action": op,
        "relationship_id": state["relationship_id"],
        "revision": state["revision"],
        "choices_revision": state["choices"]["rev"],
    }


def switch(path, op="choices_on"):
    return room.web(path, request(path, op), include_choices=True)


def items(path):
    return page(path)["choices"]["items"]


class Display(unittest.TestCase):
    setUp = diary.PrivateRoom.setUp
    call = diary.PrivateRoom.call
    request = diary.PrivateRoom.request
    start = diary.PrivateRoom.start
    complete = diary.PrivateRoom.complete
    turn = diary.PrivateRoom.turn
    entries = diary.PrivateRoom.entries

    def plan(self):
        return asyncio.run(room.prepare(self.path, "chat", self.start()))

    def test_default_off_no_forgery_and_no_unrequested_response_change(self):
        self.assertEqual(page(self.path)["choices"], {"enabled": False, "items": {}, "saved": False, "rev": 0})
        cmd = {"room_choice": DISPLAY}
        self.assertNotIn("room_choice", self.turn(cmd).instruction)
        self.assertFalse(items(self.path))
        post = request(self.path, "choices_on")
        for body in (
            {**post, "room_choice": DISPLAY},
            {**post, "choices_revision": False},
            {**post, "action": "ai"},
            {**post, "relationship_id": "0" * 32},
            {**post, "revision": -1},
        ):
            with self.assertRaises(ContextError):
                room.web(self.path, body, include_choices=True)
        with self.assertRaises(ContextError):
            room.web(self.path, post)
        switch(self.path)
        self.assertNotIn("choices", room.web(self.path))
        p = self.turn({})
        self.assertIn("room_choice", p.instruction)
        self.assertEqual(items(self.path), {})

    def test_patch_and_clear_do_not_edit_diary_or_grant(self):
        switch(self.path)
        plan = self.turn({"room_choice": DISPLAY, **diary.draft(give="excerpt")})
        before = items(self.path)
        self.assertEqual({k: v["value"] for k, v in before.items()}, DISPLAY)
        self.assertNotIn("ONLY-ALPHA", str(page(self.path)))
        self.assertEqual(self.entries()[0]["access"], "excerpt")
        with room.transaction(self.path) as db:
            self.assertEqual(db.execute("SELECT DISTINCT source FROM web_room_objects").fetchone()[0], plan.source)
        next_plan = self.turn({"room_choice": {"ornament": None, "cover": "chapel"}})
        self.assertNotIn(LINE, next_plan.instruction)
        self.assertEqual(items(self.path)["status"], before["status"])
        self.assertNotIn("ornament", items(self.path))
        self.assertEqual(items(self.path)["cover"]["value"], "chapel")
        self.assertEqual(switch(self.path, "choices_off")["choices"]["items"], {})
        self.assertTrue(page(self.path)["choices"]["saved"])
        switch(self.path)
        self.assertEqual(items(self.path)["status"], before["status"])
        switch(self.path, "choices_clear")
        self.assertFalse(page(self.path)["choices"]["saved"])
        self.assertFalse(page(self.path)["choices"]["enabled"])
        self.assertEqual(self.call("open", id=self.entries()[0]["id"])["paragraphs"], ["GIVEN-BETA"])

    def test_reject_illegal_user_controls_and_sealed_text(self):
        switch(self.path)
        for bad in (
            {"cover": "url(https://bad)"},
            {"ornament": "<img>"},
            {"push": True},
            {"pause": True},
            {"status": "字" * 49},
            {"status": "<script>"},
            {"status": "https://test"},
            {"status": "换\n行"},
            {"status": "只留 ONLY-Alpha"},
            {"paper": True},
            {"paper": 1},
            {"delete": True},
            {"export": True},
        ):
            self.turn({"room_choice": {"cover": "roses", **bad}, **diary.draft()})
            self.assertEqual(items(self.path), {})
        self.assertEqual(len(self.entries()), 13)

    def test_race_control_changes_and_old_turns_cannot_republish(self):
        switch(self.path)
        older, newer = self.plan(), self.plan()
        old = request(self.path, "choices_off")
        self.complete(newer, {"room_choice": DISPLAY})
        self.complete(older, {"room_choice": {"status": "过期的状态"}})
        self.assertEqual(items(self.path)["status"]["value"], LINE)
        with self.assertRaises(ContextError):
            room.web(self.path, old, include_choices=True)
        slow = self.plan()
        switch(self.path, "choices_clear")
        switch(self.path)
        self.complete(slow, {"room_choice": DISPLAY, **diary.draft()})
        self.assertEqual(items(self.path), {})
        self.assertEqual(len(self.entries()), 1)
        self.assertIsNone(asyncio.run(room.prepare(self.path, "chat", slow.mid)))
        p = self.plan()
        self.time += 1801
        self.complete(p, {"room_choice": DISPLAY})
        self.assertEqual(items(self.path), {})

    def test_pause_clear_and_same_turn_legacy_client(self):
        switch(self.path)
        self.turn({"room_choice": DISPLAY})
        pending = self.plan()
        self.call("pause")
        self.assertNotIn("choices", page(self.path))
        self.call("enable")
        self.complete(pending, {"room_choice": {"status": "旧许可"}})
        self.assertFalse(page(self.path)["choices"]["enabled"])
        switch(self.path)
        self.assertEqual(items(self.path)["status"]["value"], LINE)
        self.call("clear")
        self.call("enable")
        self.assertFalse(page(self.path)["choices"]["saved"])
        self.assertFalse(items(self.path))

    def test_other_locked_window_without_pending_thoughts(self):
        from backend.pending_thoughts import narrow

        switch(self.path)
        for allowed in ([], ["other"], ["chat"]):
            limited = narrow(self.path, "chat", allowed)
            mid = self.start()
            with room.transaction(self.path) as db:
                self.assertIsNone(
                    db.execute("SELECT 1 FROM sqlite_master WHERE name='assistant_pending_thought'").fetchone()
                )
                db.execute(
                    "UPDATE messages SET meta=json_set(meta,'$.pending_eligible',json(?)) WHERE id=?",
                    (json.dumps(limited), mid),
                )
            p = self.turn({"room_choice": DISPLAY}, mid=mid)
            self.assertEqual(p.choices is not None, "chat" in allowed)
            self.assertEqual(bool(items(self.path)), "chat" in allowed)

    def test_context_and_sensitive_checks_on_both_sides(self):
        switch(self.path)

        def mark(mid):
            with room.transaction(self.path) as db:
                db.execute(
                    "UPDATE messages SET meta=json_set(meta,'$.pending_eligible',json('false')) WHERE id=?", (mid,)
                )

        mid = self.start()
        mark(mid)
        self.assertIsNone(room.reserve(self.path, "chat", mid).choices)
        p = self.plan()
        mark(p.mid)
        self.complete(p, {"room_choice": DISPLAY})
        self.assertEqual(items(self.path), {})
        with patch("backend.web_room_choices.bound", return_value="world"):
            self.assertIsNone(self.plan().choices)

    def test_two_http_hops_no_store_revision_and_future_fields_rejected(self):
        def auth(req):
            if req.headers.get("authorization") != "Bearer test":
                raise HTTPException(401)

        headers = {"authorization": "Bearer test"}
        app = FastAPI()
        routes.install_loop(app, SimpleNamespace(RELAY_DB=self.path, check_internal_auth=auth))
        with TestClient(app) as inner:

            def via(path, method, body):
                r = inner.request(method, path, json=body, headers=headers)
                if not r.is_success:
                    raise HTTPException(r.status_code)
                return r.json()

            proxy = SimpleNamespace(app=FastAPI(), check_auth=auth, loop_json=via)
            routes.install_relay(proxy)
            with TestClient(proxy.app) as outer:
                url = "/app/private-room?choices=1"
                for client, path in ((inner, "/loop/private-room?choices=1"), (outer, url)):
                    self.assertEqual(client.get(path).status_code, 401)
                    self.assertEqual(client.post(path, json={}).status_code, 401)
                    self.assertIn("no-store", client.get(path, headers=headers).headers["cache-control"])
                post = request(self.path, "choices_on")
                self.assertEqual(outer.post(url, json=post, headers=headers).status_code, 200)
                self.assertEqual(outer.post(url, json=post, headers=headers).status_code, 409)
                self.turn({"room_choice": DISPLAY, **diary.draft()})
                result = outer.get(url, headers=headers)
                self.assertIn(LINE, result.text)
                self.assertNotIn("ONLY-ALPHA", result.text)
                self.assertNotIn(LINE, outer.get("/app/private-room", headers=headers).text)
                broken = result.json()
                broken["choices"]["items"]["status"]["paragraphs"] = ["secret"]
                proxy.loop_json = lambda *a, **kw: broken
                reject = outer.get(url, headers=headers)
                self.assertEqual(reject.status_code, 502)
                self.assertNotIn("secret", reject.text)

    def test_hidden_stream_partial_malformed_and_tool(self):
        body = "回复"
        raw = diary.frame('"gt_private":"1234567890abcdef"', {"room_choice": DISPLAY}, body)
        for n in range(len(body), len(raw) + 1):
            self.assertEqual(private_inline.project(raw[:n], live=True)[0], body)
        self.assertEqual(private_inline.project(body + "\n" + json.dumps({"room_choice": DISPLAY})), (body, None))
        self.assertTrue(private_inline.private_arguments({"args": {"room_choice": DISPLAY}}, "nonce"))
        self.assertIsNone(private_inline.project(raw[:-1])[1])


class Api(unittest.IsolatedAsyncioTestCase):
    setUp = inline.ApiTests.setUp
    asyncSetUp = inline.ApiTests.asyncSetUp
    start = inline.ApiTests.start
    send = inline.ApiTests.send

    async def test_api_one_pass_with_private_page_and_unopened_letter(self):
        switch(self.path)
        gifts.switch(self.path)
        self.reply = lambda p: diary.frame(p, {"room_choice": DISPLAY, **diary.draft()}, gifts.frame(p))
        out = await self.send()
        self.assertEqual(out["text"], "正文")
        self.assertEqual(len(self.calls), 1)
        self.assertNotIn(LINE, str(self.events) + str(out))
        self.assertEqual(len(room.web(self.path)["entries"]), 1)
        self.assertEqual(items(self.path)["status"]["provider"], "api")
        self.assertEqual(gifts.inbox(self.path)["items"][0]["text"], "")

    async def test_star_is_reference_only_revoked_on_unstar_or_deletion(self):
        switch(self.path)
        gifts.switch(self.path)
        self.reply = gifts.frame
        await self.send()
        row = gifts.view(self.path, gifts.inbox(self.path)["items"][0])
        personal = web_nest.save(self.path, new(text="PERSONAL-NOTE"))["item"]
        web_nest.save(self.path, act("star", k=personal["id"]))
        self.reply = lambda p: diary.frame(p, {"room_choice": {"paper": 1}})
        await self.send()
        self.assertEqual(items(self.path), {})
        key = row["id"]
        web_nest.save(self.path, act("star", k=key))
        await self.send("another")
        self.assertNotIn("paper 可填", str(self.calls[-1]))
        self.assertEqual(items(self.path), {})
        await self.send()
        for private in (key, "PERSONAL-NOTE", gifts.NOTE["text"], gifts.NOTE["url"]):
            self.assertNotIn(private, str(self.calls[-1]))
        self.assertIn("paper 可填", str(self.calls[-1]))
        self.assertEqual(items(self.path)["paper"]["value"], gifts.NOTE["text"])
        with room.transaction(self.path) as db:
            self.assertEqual(
                db.execute("SELECT value FROM web_room_objects WHERE kind='paper'").fetchone()[0], key
            )
        web_nest.save(self.path, act("star", k=key, value=False, rev=2))
        self.assertNotIn("paper", items(self.path))
        web_nest.save(self.path, act("star", k=key, rev=3))
        self.assertNotIn("paper", items(self.path))
        await self.send()
        self.assertIn("paper", items(self.path))
        web_nest.save(self.path, {"op": "delete", "id": key, "rev": 4, "shelf": "note"})
        self.assertEqual(items(self.path)["paper"]["value"], gifts.NOTE["text"])
        web_nest.save(self.path, {"op": "delete", "id": key, "rev": 5, "shelf": "star"})
        self.assertNotIn("paper", items(self.path))

    async def test_unstar_during_generation_wins(self):
        switch(self.path)
        gifts.switch(self.path)
        self.reply = gifts.frame
        await self.send()
        row = gifts.view(self.path, gifts.inbox(self.path)["items"][0])
        web_nest.save(self.path, act("star", k=row["id"]))

        def revoke(p):
            web_nest.save(self.path, act("star", k=row["id"], rev=2, value=False))
            return diary.frame(p, {"room_choice": {"paper": 1}})

        self.reply = revoke
        self.assertEqual((await self.send())["text"], "public reply")
        self.assertNotIn("paper", items(self.path))


class Native(unittest.IsolatedAsyncioTestCase):
    setUp = inline.NativeTests.setUp
    native_fixture = inline.NativeTests.native_fixture
    start_web_chat = inline.NativeTests.start_web_chat
    start_companion = inline.NativeTests.start_companion

    async def test_native_one_pass_no_private_resume(self):
        prompts = []

        def respond(req, n, reply):
            p = str(req["input"])
            prompts.append(p)
            reply["phase"] = "final_answer"
            reply["content"][0]["text"] = diary.frame(p, {"room_choice": DISPLAY}) if n == 1 else "没有改变。"
            return reply

        diary.enable(self.relay)
        switch(self.relay)
        foundation, _, send = await self.start_companion("room-native", respond)
        try:
            await send("今晚听唱片吧")
            self.assertEqual(items(self.relay)["status"]["provider"], "codex")
            await send("嗯")
            self.assertEqual(len(prompts), 2)
            self.assertIn("vinyl", prompts[-1])
            self.assertNotIn(LINE, prompts[-1])
            self.assertNotIn(LINE, str(self.runtime.progress.turns))
        finally:
            await foundation.close()
