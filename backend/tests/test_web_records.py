"""Two real generation paths with synthetic providers and no music service."""

import json
import re
import unittest
import uuid
from types import SimpleNamespace

import httpx
from fastapi import FastAPI, HTTPException

from backend import web_private_room as room
from backend import web_records as music
from backend.tests import test_web_bubbles as base, test_web_handoff as web

PL = "a" * 32
ITEM = {
    "title": "雪线以南",
    "artist": "试音小组",
    "note": "留给等车的你",
    "song": "123",
}
ASK = "请送我一首歌。"


def frame(prompt, **more):
    token = re.search(r'"gt_song":"([a-f0-9]+)"', prompt)[1]
    data = {
        "gt_song": token,
        "title": "湖畔散步",
        "artist": "测试乐团",
        "note": "愿你今天走得慢一点",
    }
    return (
        "选好啦。\n<gt-song>"
        + json.dumps(data | more, ensure_ascii=False)
        + "</gt-song>"
    )


def shelf(path, sid="s", op="library", **kw):
    return music.owner(path, dict(op=op, sid=sid, **kw))


class API(unittest.IsolatedAsyncioTestCase):
    setUp = base.API.setUp
    asyncSetUp = base.API.asyncSetUp
    say = base.API.say

    def q(self, op="library", **kw):
        return shelf(self.path, op=op, **kw)

    async def give(self):
        self.reply = lambda _: "我收下了。"
        await self.say(
            music.caption(ITEM), client_request_id=str(uuid.uuid4()), _song_gift=ITEM
        )
        return self.q()["cards"][0]["id"]

    async def test_human_gift_and_one_shot_request(self):
        self.assertFalse(self.q()["enabled"])
        first = await self.give()
        self.assertNotIn("gt_song", str(self.calls))
        self.assertEqual(self.q()["cards"][0]["by"], "me")
        self.reply = frame
        reply = await self.say(ASK)
        self.assertEqual(reply["text"], "选好啦。")
        self.assertNotIn("gt-song", str(self.events))
        self.assertNotIn("gt_song", str(self.events))
        cards = self.q("cards", ids=[first, reply["id"]])["cards"]
        self.assertEqual([c["by"] for c in cards], ["partner", "me"])
        self.assertEqual(cards[0]["note"], "愿你今天走得慢一点")
        self.assertEqual(cards[1]["song"], "123")
        self.assertFalse(self.q()["enabled"])
        self.assertFalse(shelf(self.path, "other", "cards", ids=[first])["cards"])
        self.reply = lambda _: "好。"
        await self.say("不要给我推荐歌")
        self.assertNotIn("gt_song", str(self.calls[-1]))
        self.assertNotIn("愿你今天走得慢一点", str(self.calls[-1]))

    async def test_protect_private_text_and_partial_cards(self):
        def copied(prompt):
            tag = re.search(r'"gt_song":"([a-f0-9]+)"', prompt)[1]
            diary = {"gt_private": tag, "write": {"paragraphs": ["愿你今天走得慢一点"]}}
            return frame(prompt) + "\n<gt-private>" + json.dumps(diary) + "</gt-private>"

        for respond in (copied, lambda p: frame(p)[:-2], lambda p: frame(p) + "\n" + frame(p)):
            self.reply = respond
            self.assertEqual((await self.say(ASK))["text"], "选好啦。")
            self.assertFalse(self.q()["cards"])

    async def test_visibility_and_atomic_consent(self):
        self.q("toggle", rev=0, enabled=True)
        self.assertFalse(shelf(self.path, "other")["enabled"])
        self.reply = frame
        sent = await self.say("刚刚散步回来了")
        self.assertEqual(len(self.q()["cards"]), 1)
        with self.assertRaises(music.Error):
            self.q("toggle", rev=0, enabled=False)

        def revoke(prompt):
            self.q("toggle", rev=1, enabled=False)
            return frame(prompt)

        self.reply = revoke
        await self.say("收到了。")
        self.assertEqual(len(self.q()["cards"]), 1)
        with room.transaction(self.path) as db:
            db.execute("DELETE FROM messages WHERE id=?", (sent["id"],))
        self.assertFalse(self.q()["cards"])

    async def test_two_readers_ordering_and_deleted_source(self):
        first = await self.give()
        self.reply = frame
        second = (await self.say(ASK))["id"]
        self.q("create", id=PL, name="窗边", rev=0)
        self.q("add", id=PL, mid=first, rev=1)
        self.q("add", id=PL, mid=second, rev=2)
        for op, rev in [("remove", 2), ("add", 3)]:
            with self.assertRaises(music.Error):
                self.q(op, id=PL, mid=first, rev=rev)
        self.q("up", id=PL, mid=second, rev=3)
        self.q("rename", id=PL, name="晚归", rev=4)
        self.assertEqual(
            shelf(self.path)["lists"],
            [{"id": PL, "name": "晚归", "items": [second, first]}],
        )
        self.assertFalse(shelf(self.path, "other")["lists"])
        with room.transaction(self.path) as db:
            row = db.execute(
                "SELECT payload FROM gt_song_cards WHERE mid=?", (second,)
            ).fetchone()
            self.assertNotIn("湖畔".encode(), row[0])
            db.execute("UPDATE messages SET text='edited' WHERE id=?", (first,))
        self.assertEqual(self.q()["lists"][0]["items"], [second])
        self.q("remove", id=PL, mid=second, rev=5)
        self.q("delete", id=PL, rev=6)
        self.assertFalse(self.q()["lists"])
        self.assertEqual(len(self.q()["cards"]), 1)

    async def test_malformed_frame_and_unauthorized_payload(self):
        for v in (
            {"gt_song": "no"},
            {"extra": "unused"},
            {"song": "42"},
            {"title": "abc\nnext"},
            {"artist": ""},
        ):
            self.reply = lambda prompt, details=v: frame(prompt, **details)
            self.assertEqual((await self.say(ASK))["text"], "选好啦。")
        self.assertFalse(self.q()["cards"])
        for data in (
            ITEM | {"song": "unknown"},
            ITEM | {"url": "file"},
            ITEM | {"note": "other"},
        ):
            with self.assertRaises(HTTPException):
                await self.say(
                    music.caption(ITEM),
                    _song_gift=data,
                    client_request_id=str(uuid.uuid4()),
                )
        self.assertFalse(self.q()["cards"])

    async def test_post_private_no_store(self):
        def authorize(req):
            if req.headers.get("authorization") != "Bearer fixture":
                raise HTTPException(401)

        app = FastAPI()
        music.install(SimpleNamespace(app=app, check_auth=authorize, DB_PATH=self.path))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local"
        ) as client:
            path = "/app/records"
            q = {"op": "library", "sid": "s"}
            self.assertEqual((await client.post(path, json=q)).status_code, 401)
            client.headers["authorization"] = "Bearer fixture"
            r = await client.post(path, json=q)
            self.assertTrue(r.json()["ok"])
            self.assertIn("no-store", r.headers["cache-control"])
            for bad in (
                {"op": "fake"},
                q | {"actor": "partner"},
                q | {"op": "cards", "ids": [False]},
                q | {"op": "toggle", "rev": 0, "enabled": 1},
            ):
                self.assertEqual((await client.post(path, json=bad)).status_code, 400)


class Web(unittest.IsolatedAsyncioTestCase):
    setUp = web.Handoff.setUp

    async def test_codex_gift_receipt_and_private_shelf(self):
        q = dict(session_id="next", text=music.caption(ITEM), client_request_id=str(uuid.uuid4()), song_gift=ITEM)
        response = await web.request(self.a, "POST", "/app/send", headers=web.AUTH, json=q)
        self.assertEqual(response.status_code, 200, response.text)
        mid = response.json()["id"]
        with self.a.db() as db:
            meta = db.execute("SELECT meta FROM messages WHERE id=?", (mid,)).fetchone()[0]
        self.assertNotIn("_song_gift", meta)
        self.assertNotIn("_song_gift", str(self.calls))
        self.assertEqual(shelf(self.db, "next")["cards"][0]["id"], mid)
        saved = shelf(self.db, "next", "create", rev=0, name="小路", id=PL, mid=mid)
        self.assertEqual(saved["lists"][0]["items"], [mid])
        self.assertFalse(shelf(self.db, "room")["cards"])
        self.assertFalse(shelf(self.db, "room")["lists"])


class Native(unittest.IsolatedAsyncioTestCase):
    setUp = base.Codex.setUp
    native_fixture = base.Codex.native_fixture
    start_web_chat = base.Codex.start_web_chat
    start_companion = base.Codex.start_companion

    async def test_codex_same_turn_only(self):
        sid = "record-native"
        prompts = []

        def respond(request, n, reply):
            prompt = str(request["input"])
            prompts.append(prompt)
            reply["phase"] = "final_answer"
            reply["content"][0]["text"] = frame(prompt) if n in (2, 3) else "在这里。"
            return reply

        foundation, _, send = await self.start_companion(sid, respond)
        try:
            await send("晚安")
            self.assertNotIn("gt_song", prompts[-1])
            await send(ASK)
            self.assertEqual(len(shelf(self.relay, sid)["cards"]), 1)
            shelf(self.relay, sid, "toggle", rev=0, enabled=True)
            await send("最近怎么样？")
            self.assertEqual(len(shelf(self.relay, sid)["cards"]), 2)
            self.assertNotIn("gt-song", str(self.runtime.progress.turns))
            shelf(self.relay, sid, "toggle", rev=1, enabled=False)
            await send("下次聊。")
            self.assertNotIn("gt_song", prompts[-1])
        finally:
            await foundation.close()
