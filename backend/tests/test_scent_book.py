"""Synthetic end-to-end heart cards, sealed entries, and exact bubble excerpts."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from fastapi import FastAPI, HTTPException

from backend import private_inline, thought_routes, thought_store, trace_preferences
from backend import web_bubbles as bubbles
from backend.tests import test_web_bubbles as base


def read(path, sid="s", query="", cursor=0):
    return bubbles.owner(
        path, {"op": "scent_list", "sid": sid, "cursor": cursor, "query": query}
    )


def change(path, key, value=True, sid="s"):
    return bubbles.owner(
        path,
        {
            "op": "scent_set",
            "sid": sid,
            "rev": read(path, sid)["mode"]["rev"],
            "key": key,
            "value": value,
        },
    )["mode"]


def card(path, tid, sid="s"):
    return bubbles.owner(path, {"op": "scent_read", "sid": sid, "tid": tid})["card"]


def turn(mode="冬天的橘子皮", **extra):
    obj = {
        "voice": "我想把窗台的阳光留在这一页。",
        "scent": mode,
        "want": "再坐一会儿",
        "held": "没翻到下一页",
    }
    return (
        "<gt-heart>"
        + json.dumps({**obj, **extra}, ensure_ascii=False)
        + "</gt-heart>\n今天读到这里。"
    )


class Api(unittest.IsolatedAsyncioTestCase):
    setUp = base.API.setUp
    say = base.API.say
    choose = base.API.choose
    q = base.API.q

    async def asyncSetUp(self):
        await base.API.asyncSetUp(self)
        trace_preferences.preference(self.path, {"mode": "companion", "revision": 0})
        self.reply = lambda _: turn()

        def auth(r):
            if r.headers.get("authorization") != "Bearer sample":
                raise HTTPException(401)

        app = FastAPI()
        relay = SimpleNamespace(app=app, DB_PATH=self.path, check_auth=auth)
        bubbles.install(relay)
        thought_routes.install(relay)
        self.client = await self.enterAsyncContext(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://local"
            )
        )

    async def test_default_off_route_and_preview(self):
        v = read(self.path)
        self.assertEqual(v["mode"], {"rev": 0, "writing": False, "recall": False})
        uri = "/app/bubbles"
        q = {"op": "scent_set", "sid": "s", "rev": 0, "key": "writing", "value": True}
        self.assertEqual((await self.client.post(uri, json=q)).status_code, 401)
        self.client.headers["authorization"] = "Bearer sample"
        self.assertTrue((await self.client.post(uri, json=q)).json()["mode"]["writing"])
        self.assertEqual((await self.client.post(uri, json=q)).status_code, 409)
        self.assertEqual(
            (
                await self.client.post(uri, json={**q, "rev": 1, "body": "invalid"})
            ).status_code,
            400,
        )
        reply = await self.say("一起读书吧")
        self.assertEqual(reply["text"], "今天读到这里。")
        self.assertIn("气味心迹", str(self.calls[0]))
        self.assertEqual(len(self.calls), 1)
        self.assertNotIn("橘子", str(self.events))
        tid = reply["meta"]["thought_id"]
        path = "/api/thoughts/" + tid + "?session_id=s"
        preview = await self.client.get(path + "&preview=1")
        self.assertIn("no-store", preview.headers["cache-control"])
        self.assertEqual(preview.json()["summary"], "冬天的橘子皮")
        self.assertNotIn("facets", preview.json())
        self.assertNotIn("content", preview.json())
        data = (await self.client.get(path)).json()
        self.assertEqual(data["facets"], {"want": "再坐一会儿", "held": "没翻到下一页"})
        self.assertEqual(read(self.path, query="别的")["cards"], [])
        self.assertEqual(read(self.path, query="橘子")["cards"][0]["tid"], tid)
        self.assertEqual(read(self.path, "other")["cards"], [])
        with self.assertRaises(bubbles.Error):
            card(self.path, tid, "other")

    async def test_lock_has_no_public_read_translation_index_or_recall(self):
        change(self.path, "writing")
        change(self.path, "recall")
        self.reply = lambda _: turn(
            "海盐薄荷", locked=True, voice="我想藏起一段蓝色的梦。", summary="蓝色的梦"
        )
        reply = await self.say("小小的船")
        tid = reply["meta"]["thought_id"]
        self.assertNotIn("蓝色的梦", str(self.events) + str(reply))
        self.client.headers["authorization"] = "Bearer sample"
        url = "/api/thoughts/" + tid
        for suffix in ("", "&preview=1"):
            data = await self.client.get(url + "?session_id=s" + suffix)
            self.assertEqual(
                data.json(),
                {"thought_id": tid, "message_id": reply["id"], "locked": True},
            )
        r = await self.client.post(
            url + "/translate?session_id=s", json={"target_language": "zh-CN"}
        )
        self.assertEqual(r.status_code, 404)
        self.assertEqual(read(self.path)["cards"], [])
        with self.assertRaises(bubbles.Error):
            card(self.path, tid)
        with thought_store.connect(self.path) as db:
            self.assertEqual(
                db.execute(
                    "SELECT content FROM thoughts WHERE id=?", (tid,)
                ).fetchone()[0],
                "",
            )
            blob = db.execute(
                "SELECT sealed FROM gt_scent_locks WHERE tid=?", (tid,)
            ).fetchone()[0]
            self.assertGreater(len(blob), 80)
            self.assertNotIn("蓝色的梦".encode(), blob)
        bubbles.owner(self.path, base.create([base.pick(self.choose()[0])]))
        self.reply = lambda _: "是春天呀。"
        await self.say("海盐薄荷")
        self.assertNotIn("气味召回", str(self.calls[-1]))
        self.assertNotIn("蓝色的梦", str(self.calls[-1]))
        with thought_store.connect(self.path) as db:
            db.execute("DELETE FROM messages WHERE id=?", (reply["id"],))
            self.assertIsNone(db.execute("SELECT 1 FROM gt_scent_locks").fetchone())

    async def test_recall_only_saved_excerpt_with_consent(self):
        change(self.path, "writing")
        m = await self.say("半页阳光与一封信")
        tid = m["meta"]["thought_id"]
        self.assertEqual(card(self.path, tid)["links"], [])
        b = bubbles.owner(
            self.path,
            base.create([base.pick(self.choose()[0], {"start": 0, "end": 4})]),
        )["item"]
        self.assertEqual(card(self.path, tid)["links"], [b["id"]])
        b = self.q(
            "comment",
            id=b["id"],
            rev=b["rev"],
            share=False,
            text="保密的留言",
            parent="",
        )["item"]
        self.reply = lambda _: "今天又是晴天。"
        await self.say("路上看到橘子")
        self.assertNotIn("气味召回", str(self.calls[-1]))
        change(self.path, "recall")
        await self.say("今天买了橘子")
        ctx = str(self.calls[-1])
        self.assertIn("气味召回", ctx)
        self.assertIn("半页阳光", ctx)
        for text in ("与一封信", "私有扉页", "保密的留言", "再坐一会儿", "窗台的阳光"):
            self.assertNotIn(text, ctx)
        await self.say("又看见橘子")
        self.assertNotIn("气味召回", str(self.calls[-1]))
        self.q("delete", id=b["id"], rev=b["rev"])
        self.assertEqual(card(self.path, tid)["links"], [])
        with thought_store.connect(self.path) as db:
            db.execute("UPDATE messages SET text='新版本' WHERE id=?", (m["id"],))
        self.assertEqual(read(self.path)["cards"], [])

    async def test_same_turn_auto_save_and_private_side_effects(self):
        change(self.path, "writing")
        base.enabled(self.path)
        self.reply = lambda prompt: (
            turn(locked=False).split("\n")[0] + "\n" + base.frame(prompt)
        )
        m = await self.say("今天一起折纸吧")
        self.assertEqual(m["text"], "正文。")
        (b,) = self.q("list", cursor="")["items"]
        self.assertEqual(card(self.path, m["meta"]["thought_id"])["links"], [b["id"]])
        self.reply = lambda prompt: (
            turn(locked=True).split("\n")[0] + "\n" + base.frame(prompt)
        )
        private = await self.say("换一张纸吧")
        self.assertIn("thought_id", private["meta"])
        self.assertEqual(len(self.q("list", cursor="")["items"]), 1)
        self.assertEqual(len(read(self.path)["cards"]), 1)

    async def test_rolling_limit_and_recall_only(self):
        change(self.path, "writing")
        for idx, label in enumerate(("薄荷茶", "香草荚", "热牛奶", "青草香")):
            self.reply = lambda _, label=label: turn(label)
            await self.say("一件小事" + str(idx))
            pick = base.pick(self.choose()[-2])
            bubbles.owner(self.path, base.create([pick], id=f"{idx + 1:032x}"))
        change(self.path, "writing", False)
        change(self.path, "recall")
        self.reply = lambda _: "我也喜欢。"
        for idx, label in enumerate(("薄荷茶", "香草荚", "热牛奶", "青草香")):
            await self.say("我刚闻到了" + label)
            self.assertNotIn("气味心迹", str(self.calls[-1]))
            self.assertEqual("气味召回" in str(self.calls[-1]), idx < 3)
        with thought_store.connect(self.path) as db:
            db.execute("UPDATE gt_scent_seen SET stamp=stamp-86401")
        await self.say("还有青草香")
        self.assertIn("气味召回", str(self.calls[-1]))

    async def test_revoke_while_generating_and_protect_tools(self):
        change(self.path, "writing")

        def revoke(_):
            change(self.path, "writing", False)
            return turn(locked=True)

        self.reply = revoke
        m = await self.say("玻璃风铃")
        self.assertNotIn("thought_id", m["meta"])
        self.assertEqual(m["text"], "今天读到这里。")
        self.assertEqual(read(self.path)["cards"], [])
        self.assertTrue(
            private_inline.private_arguments({"text": turn(locked=True)}, "guard")
        )
        self.assertTrue(
            private_inline.private_arguments(
                {"locked": True, "voice": "private"}, "guard"
            )
        )
        self.assertTrue(
            private_inline.private_arguments(
                {"text": json.dumps({"locked": True})}, "guard"
            )
        )

    async def test_late_invalid_hidden_header_does_not_enter_reply(self):
        change(self.path, "writing")
        for header in (
            '<gt-heart>{"voice":"不能展示","locked":"true"}</gt-heart>',
            '<gt-heart>{"voice":"不能展示","locked":true,"locked":false}</gt-heart>',
            '<gt-heart>{"voice":"不能展示","locked":true}',
        ):
            self.reply = lambda _, h=header: h + "\n树上的叶子。"
            m = await self.say("夏天的树荫")
            self.assertNotIn("thought_id", m["meta"])
            self.assertNotIn("不能展示", str(m) + str(self.events))

    async def test_legacy_and_natural(self):
        change(self.path, "writing")
        trace_preferences.preference(self.path, {"mode": "natural", "revision": 1})
        self.reply = lambda p: turn() if "气味心迹" in p else "温柔的回答。"
        await self.say("晚安")
        self.assertNotIn("气味心迹", str(self.calls[-1]))
        with patch.dict("os.environ", GUITING_TRACE_ENGINE="legacy"):
            await self.say("我特别想你")
        self.assertNotIn("gt-heart", str(self.events))


class Codex(unittest.IsolatedAsyncioTestCase):
    setUp = base.Codex.setUp
    native_fixture = base.Codex.native_fixture
    start_web_chat = base.Codex.start_web_chat
    start_companion = base.Codex.start_companion

    async def test_disposable_native_turn_history_and_locks(self):
        sid = "scent-native"
        prompts = []

        def respond(request, n, reply):
            prompts.append(str(request["input"]))
            reply["phase"] = "final_answer"
            reply["content"][0]["text"] = turn(locked=n > 1)
            return reply

        change(self.relay, "writing", sid=sid)
        trace_preferences.preference(self.relay, {"mode": "companion", "revision": 0})
        foundation, _, send = await self.start_companion(sid, respond)
        try:
            await send("帮我挑一枚书签")
            self.assertIn("气味心迹", prompts[-1])
            self.assertEqual(len(read(self.relay, sid)["cards"]), 1)
            picks = bubbles.owner(
                self.relay, {"op": "choose", "sid": sid, "anchor": 0}
            )["lines"]
            bubbles.owner(
                self.relay,
                base.create([base.pick(picks[0], {"start": 4, "end": 7})], sid=sid),
            )
            change(self.relay, "recall", sid=sid)
            await send("想起了橘子")
            self.assertIn("气味召回", prompts[-1])
            self.assertIn("枚书签", prompts[-1])
            self.assertNotIn("私有扉页", prompts[-1])
            self.assertNotIn("窗台的阳光", str(self.runtime.progress.turns))
            self.assertNotIn("窗台的阳光", prompts[-1])
            self.assertEqual(len(read(self.relay, sid)["cards"]), 1)
            with thought_store.connect(self.relay) as db:
                self.assertEqual(
                    db.execute("SELECT count(*) FROM gt_scent_locks").fetchone()[0], 1
                )
            self.assertEqual(len(prompts), 2)
        finally:
            await foundation.close()
