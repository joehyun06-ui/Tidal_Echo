"""Conversational pending items. All model responses and browser identities are local fixtures."""

import asyncio
import json
import re
import unittest
from types import SimpleNamespace

import httpx
from fastapi import FastAPI, HTTPException

from backend import pending_thoughts as later
from backend import private_inline as inline
from backend import web_nest
from backend import web_private_room as room
from backend.tests import test_nest_gifts as gifts
from backend.tests import test_private_inline as fixture
from backend.web_worlds import Error

TEXT = "我还想问她，那首小提琴曲的最后一段听起来像什么。"
PHRASE = "那段尾声，你听着像什么？"


def frame(prompt, body="好，先忙。", **fields):
    nonce = re.search(r'"gt_later":"([a-f0-9]{16})"', prompt)[1]
    return (
        body
        + "\n<gt-later>"
        + json.dumps(
            {"gt_later": nonce, **(fields or {"text": TEXT, "trigger": "小提琴", "allow": True})},
            ensure_ascii=False,
        )
        + "</gt-later>"
    )


def enable(path, value=True, rev=0):
    return later.change(path, {"op": "enabled", "value": value, "rev": rev})


def action(path, item, op, **kwargs):
    return later.change(path, {"op": op, "rev": item["rev"], "id": item["id"], **kwargs})["item"]


def waiting(path):
    return later.page(path)["items"]


def archive(path):
    return later.page(path, "archive")["items"]


def age(path, seconds=later.COOLDOWN + 1):
    with room.transaction(path) as db:
        db.execute("UPDATE assistant_pending_thought SET created_at=created_at-?", (seconds,))
        db.execute("UPDATE web_pending_settings SET last_offer=max(0,last_offer-?)", (seconds,))


class Projection(unittest.TestCase):
    def test_never_stream_disclose_or_forward_malformed_or_extra_frames(self):
        raw = frame('{"gt_later":"1234567890abcdef"}', "正在说的话")
        for size in range(len("正在说的话"), len(raw) + 1):
            self.assertEqual(inline.project(raw[:size], live=True)[0], "正在说的话")
        for broken in (
            raw[:-1],
            raw + raw,
            raw + "after",
            raw + "\n<gt-private>broken",
            raw.replace("<gt-later>", ""),
            raw.replace("gt-later", "GT_LATER"),
            raw.replace("<", "&lt;"),
        ):
            thoughts = []
            self.assertEqual(inline.project(broken, thoughts=thoughts), ("正在说的话", None))
            self.assertEqual(thoughts, [])
        self.assertTrue(inline.private_arguments({"query": raw}, "other"))
        self.assertEqual(inline.project('正常回答：{"trigger":"test"}')[0], '正常回答：{"trigger":"test"}')


class API(unittest.IsolatedAsyncioTestCase):
    setUp = fixture.ApiTests.setUp
    asyncSetUp = fixture.ApiTests.asyncSetUp
    start = fixture.ApiTests.start
    send = fixture.ApiTests.send

    def pause_diary(self):
        v = room.web(self.path)
        room.web(
            self.path, {"action": "pause", "relationship_id": v["relationship_id"], "revision": v["revision"]}
        )

    async def say(self, text, sid="s", **meta):
        snapshot = fixture.context.snapshot(self.path, sid, "Asia/Singapore")
        msg = self.runtime.store.accept(
            sid,
            text,
            {"api_session": sid, "channel": "web", "source": "relay", "web_context_v1": snapshot, **meta},
        )
        mid = msg["id"]
        await self.runtime.ingest({"id": mid, "session_id": sid, "text": text})
        await self.runtime.tasks[mid]
        self.assertEqual(self.runtime.store.get(sid, mid)["status"], "completed")
        return self.runtime.store.notification(sid, mid)["message"]

    async def test_default_off_authenticated_only_no_user_forgery(self):
        app = FastAPI()

        def auth(req):
            if req.headers.get("authorization") != "test":
                raise HTTPException(401)

        later.install_relay(SimpleNamespace(app=app, DB_PATH=self.path, check_auth=auth))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
        ) as client:
            uri = "/app/nest/later"
            self.assertEqual((await client.get(uri)).status_code, 401)
            self.assertEqual((await client.post(uri, json={})).status_code, 401)
            client.headers["authorization"] = "test"
            res = await client.get(uri)
            self.assertIn("no-store", res.headers["cache-control"])
            self.assertEqual(res.json()["setting"], {"enabled": False, "rev": 0})
            self.reply = lambda p: "不写"
            await self.send()
            self.assertNotIn("gt_later", str(self.calls))
            for data in (
                {"op": "create", "text": TEXT},
                {"op": "enabled", "value": True, "rev": False},
                {"op": "mentioned", "id": "a" * 32, "rev": 1},
                {"op": "allow", "id": "x", "rev": 1, "value": 0},
            ):
                self.assertEqual((await client.post(uri, json=data)).status_code, 400)
            req = {"op": "enabled", "rev": 0, "value": True}
            self.assertTrue((await client.post(uri, json=req)).json()["setting"]["enabled"])
            self.assertEqual((await client.post(uri, json=req)).status_code, 409)
            self.assertEqual((await client.get(uri + "?view=all")).status_code, 400)
            self.assertEqual((await client.get(uri + "?before=0")).status_code, 400)
            self.assertEqual(waiting(self.path), [])

    async def test_optional_without_inbox_diary_or_extra_calls_cross_window_and_revisions(self):
        self.pause_diary()
        enable(self.path)
        self.reply = frame
        m = await self.send()
        self.assertEqual(m["text"], "好，先忙。")
        (one,) = waiting(self.path)
        self.assertEqual(
            (one["state"], one["allowed"], one["text"], one["trigger"]), ("pending", True, TEXT, "小提琴")
        )
        self.assertEqual(one["source"]["sessionId"], "s")
        self.assertEqual(one["source"]["messageId"], int(m["meta"]["reply_to"]))
        self.assertNotIn(TEXT, str(self.events) + str(m))
        self.assertNotIn("gt_later", str(self.events) + str(m))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(room.web(self.path)["entries"], [])
        self.assertEqual(web_nest.read(self.path, "note", "")["items"], [])
        self.reply = lambda p: "静静地听。"
        await self.say("小提琴", "new")
        self.assertNotIn(TEXT, str(self.calls[-1]))
        age(self.path)
        for t in ("刚去喝水了", "小提琴先别提", "今天不要再问小提琴"):
            await self.say(t, "new")
            self.assertNotIn(TEXT, str(self.calls[-1]))
        off = action(self.path, one, "allow", value=False)
        with self.assertRaises(Error):
            action(self.path, one, "dismiss")
        await self.say("小提琴", "new")
        self.assertNotIn(TEXT, str(self.calls[-1]))
        action(self.path, off, "allow", value=True)
        self.reply = lambda p: frame(p, body=PHRASE, quote=PHRASE)
        msg = await self.say("接着聊小提琴吧", "new")
        self.assertIn(TEXT, str(self.calls[-1]))
        self.assertEqual(waiting(self.path), [])
        (mentioned,) = archive(self.path)
        self.assertEqual(mentioned["state"], "mentioned")
        self.assertEqual(mentioned["mentioned"]["sessionId"], "new")
        self.assertEqual(mentioned["mentioned"]["messageId"], msg["id"])
        self.assertEqual(mentioned["source"], one["source"])
        self.assertEqual(action(self.path, mentioned, "resolve")["state"], "resolved")
        self.reply = lambda p: "好"
        age(self.path)
        await self.say("你还有什么想问我的吗？", "third")
        self.assertNotIn(TEXT, str(self.calls[-1]))

    async def test_model_may_skip_and_must_quote_actual_answer_and_respect_cooldown(self):
        enable(self.path)
        self.reply = frame
        await self.send()
        for i in range(2):
            self.reply = (lambda p: "不打断。") if i == 0 else lambda p: frame(p, body="晚点聊", quote=PHRASE)
            await self.say("你有没有想问我的？", "other")
            self.assertIn(TEXT, str(self.calls[-1]))
            self.assertEqual(waiting(self.path)[0]["state"], "pending")
            self.reply = lambda p: "嗯"
            await self.say("你有没有想问我的？", "next")
            self.assertNotIn(TEXT, str(self.calls[-1]))
            age(self.path)

    async def test_six_items_replay_protection_and_no_recreation_after_dismiss(self):
        enable(self.path)
        for i in range(later.LIMIT + 2):
            self.reply = lambda p, i=i: (
                frame(p, text=TEXT + str(i), trigger="", allow=False) if "gt_later" in p else "普通回答"
            )
            await self.send()
        self.assertEqual(len(waiting(self.path)), later.LIMIT)
        self.assertNotIn("gt_later", str(self.calls[-1]))
        item = waiting(self.path)[-1]
        dropped = action(self.path, item, "dismiss")
        self.assertEqual(dropped["state"], "dismissed")
        self.assertFalse(dropped["allowed"])
        with self.assertRaises(Error):
            action(self.path, dropped, "allow", value=True)
        self.reply = lambda p: frame(p, text=item["text"] + "。", trigger="", allow=True)
        await self.send("other")
        self.assertEqual(len(waiting(self.path)), later.LIMIT - 1)
        self.assertEqual(archive(self.path), [dropped])
        self.assertEqual(later.page(self.path, "archive", before="1")["items"], [])

    async def test_prompt_and_save_do_not_escape_current_permissions_or_modified_sources(self):
        enable(self.path)
        self.reply = frame
        await self.send()
        (one,) = waiting(self.path)
        self.assertEqual(later.narrow(self.path, "other", ["other"]), [])
        self.assertEqual(later.narrow(self.path, "other", ["other", "s"]), [one["id"]])
        self.assertFalse(later.narrow(self.path, "s", []))
        self.reply = lambda p: "没事。"
        for flag in (False, []):
            await self.say("你还想说什么？", "other", pending_eligible=flag)
            self.assertNotIn(TEXT, str(self.calls[-1]))
            if flag is False:
                self.assertNotIn("gt_later", str(self.calls[-1]))
        with room.transaction(self.path) as db:
            db.execute("UPDATE messages SET text='edited' WHERE id=?", (one["source"]["messageId"],))
        await self.say("你还想说什么？", "other")
        self.assertNotIn(TEXT, str(self.calls[-1]))
        self.assertEqual(waiting(self.path), [one])

    async def test_revoked_during_turn_no_revival_and_malformed_or_interrupted_never_commit(self):
        enable(self.path)

        def revoke(p):
            enable(self.path, False, 1)
            enable(self.path, True, 2)
            return frame(p)

        for reply in (
            revoke,
            lambda p: frame(p)[:-1],
            lambda p: frame(p).replace('"gt_later": "', '"gt_later": "bad'),
            lambda p: frame(p, text=TEXT, allow=True, trigger="", state="mentioned"),
            lambda p: frame(p, text=TEXT, trigger="", allow="yes"),
            lambda p: frame(p, text=TEXT, trigger="", allow=True, body=TEXT),
        ):
            self.reply = reply
            await self.send()
        self.assertEqual(waiting(self.path), [])
        self.reply = frame
        self.events.clear()  # The previous duplicate deliberately used the thought as public prose.
        self.block = asyncio.Event()
        _, gid, task = await self.start()
        await asyncio.wait_for(self.block.wait(), 3)
        self.assertEqual(self.runtime.status("s")["snapshot"]["text"], "好，先忙。")
        await self.runtime.stop("s", gid)
        await task
        self.assertEqual(waiting(self.path), [])
        self.assertNotIn(TEXT, str(self.events))

    async def test_one_pass_with_heart_note_diary_and_no_cross_copy(self):
        enable(self.path)
        gifts.switch(self.path)
        fixture.trace_preferences.preference(self.path, {"mode": "companion", "revision": 0})
        self.reply = lambda p: fixture.frame(
            p, fixture.draft(), gifts.frame(p, body=frame(p, fixture.HEART + "一段回答"))
        )
        msg = await self.send()
        self.assertEqual(msg["text"], "一段回答")
        self.assertEqual(len(self.calls), 1)
        self.assertIn("thought_id", msg["meta"])
        self.assertEqual(len(room.web(self.path)["entries"]), 1)
        self.assertEqual(len(gifts.inbox(self.path)["items"]), 1)
        self.assertEqual(len(waiting(self.path)), 1)
        self.assertNotIn(fixture.SECRET, str(waiting(self.path)))
        self.reply = lambda p: fixture.frame(
            p, fixture.draft(), frame(p, text=fixture.SECRET, trigger="", allow=True)
        )
        await self.send()
        self.assertEqual(len(waiting(self.path)), 1)

    async def test_busy_user_can_save_for_later_but_is_not_prompted(self):
        enable(self.path)
        self.reply = frame
        await self.say("我先忙，晚点再说。")
        (item,) = waiting(self.path)
        age(self.path)
        self.reply = lambda p: "回头再聊。"
        await self.say("小提琴等一下，我先忙。")
        self.assertNotIn(TEXT, str(self.calls[-1]))
        await self.say("小提琴有多少根弦？")
        self.assertIn(TEXT, str(self.calls[-1]))
        self.assertEqual(waiting(self.path), [item])
        enable(self.path, False, 1)
        age(self.path)
        await self.say("你还有什么想问的？")
        self.assertNotIn(TEXT, str(self.calls[-1]))
        self.assertEqual(waiting(self.path), [item])

    async def test_dismiss_during_recall_wins_and_does_not_roll_back_reply(self):
        enable(self.path)
        self.reply = frame
        await self.send()
        (item,) = waiting(self.path)

        def revoke(p):
            action(self.path, item, "dismiss")
            return frame(p, body=PHRASE, quote=PHRASE)

        self.reply = revoke
        await self.say("你还想说什么？")
        self.assertEqual(archive(self.path)[0]["state"], "dismissed")
        self.assertEqual(waiting(self.path), [])


class Codex(unittest.IsolatedAsyncioTestCase):
    setUp = fixture.NativeTests.setUp
    native_fixture = fixture.NativeTests.native_fixture
    start_web_chat = fixture.NativeTests.start_web_chat
    start_companion = fixture.NativeTests.start_companion

    async def test_api_to_codex_uses_only_the_allowed_item_and_survives_session_change(self):
        original = self.runtime
        self.enterContext(fixture.patch.object(fixture.api_mcp_model, "prepare", return_value=None))
        self.path, self.calls, self.events, self.reply = self.relay, [], [], frame
        enable(self.relay)
        await fixture.ApiTests.asyncSetUp(self)
        await API.say(self, "可以下次再问我。", "origin")
        self.reply = lambda p: frame(p, text="这件事情只能收起来", trigger="", allow=False)
        await API.say(self, "先收好。", "origin")
        self.runtime = original
        prompts = []

        def respond(request, n, reply):
            p = str(request["input"])
            prompts.append(p)
            reply["phase"] = "final_answer"
            reply["content"][0]["text"] = frame(p, body=PHRASE, quote=PHRASE)
            return reply

        foundation, _, send = await self.start_companion("new-codex", respond)
        await send("你有什么想问我的？")
        self.assertEqual(len(prompts), 1)
        self.assertIn(TEXT, prompts[0])
        self.assertNotIn("这件事情只能收起来", prompts[0])
        self.assertNotIn("可以下次再问我", prompts[0])
        (item,) = archive(self.relay)
        self.assertEqual(item["provider"], "api")
        self.assertEqual(item["mentioned"]["sessionId"], "new-codex")
        self.assertEqual(item["source"]["sessionId"], "origin")
        await foundation.close()

    async def test_native_single_pass_and_retrieval_without_hidden_history(self):
        prompts = []

        def respond(request, n, reply):
            p = str(request["input"])
            prompts.append(p)
            reply["phase"] = "final_answer"
            reply["content"][0]["text"] = {
                1: lambda: frame(p),
                3: lambda: frame(p, body=PHRASE, quote=PHRASE),
            }.get(n, lambda: "继续吧。")()
            return reply

        enable(self.relay)
        foundation, _, send = await self.start_companion("later-native", respond)
        await send("下次可以问我。")
        (one,) = waiting(self.relay)
        self.assertEqual(one["provider"], "codex")
        await send("今天天气不错。")
        self.assertNotIn(TEXT, prompts[-1])
        await send("你还有什么想问我的吗？")
        self.assertIn(TEXT, prompts[-1])
        self.assertEqual(archive(self.relay)[0]["state"], "mentioned")
        await send("说得好")
        self.assertNotIn(TEXT, prompts[-1])
        self.assertEqual(len(prompts), 4)
        self.assertNotIn(TEXT, str(self.runtime.progress.turns))
        await foundation.close()
