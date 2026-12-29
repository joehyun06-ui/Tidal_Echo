"""Synthetic AU sessions. Provider replies and identities never leave the test."""
import asyncio
import sqlite3
import unittest
from threading import Lock
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend import web_au_play as game, web_au_draft as draft, web_worlds as books
from backend import web_elsewhere as story, web_session_context as ctx, web_world_routes, api_web_generation
from backend.tests import test_web_elsewhere as base, test_web_worlds as fixture

A, B = fixture.A, fixture.B
MODE = dict(opening="live", pace="slow", narrator="auto", cast="auto", tone="tender")
WORDS = dict(world="悬空城", human="修复师", partner="乐师", bond="笔友", object="玻璃钥匙",
             air="悬疑", start="停电", where="回廊", wish="保守秘密", state="即将启程")


class WorldPlayTests(unittest.TestCase):
    setUp = base.Elsewhere.setUp
    message = base.Elsewhere.message
    deliver = base.Elsewhere.deliver

    def begin(self, key=A, provider="api"):
        books.save(self.db, {**base.world(key), "play": MODE})
        return books.reserve(self.db, key, provider, 1)[0]

    def test_pools_authenticated_revisioned_and_not_part_of_a_world(self):
        def auth(request):
            if request.headers.get("authorization") != "test":
                raise HTTPException(401)

        relay = SimpleNamespace(app=FastAPI(), check_auth=auth, DB_PATH=self.db)
        web_world_routes.install_relay(relay)
        with TestClient(relay.app) as client:
            path = "/app/au/words"
            headers = {"authorization": "test"}
            self.assertEqual(client.get(path).status_code, 401)
            self.assertEqual(client.post(path).status_code, 401)
            self.assertEqual(client.get(path, headers=headers).json()["rev"], 0)
            payload = dict(rev=0, pools={"object": [" 种子 ", "种子", "7"], "air": []})
            saved = client.post(path, json=payload, headers=headers)
            self.assertEqual(saved.json()["rev"], 1)
            self.assertIn("no-store", saved.headers["cache-control"])
            self.assertEqual(client.get(path, headers=headers).json()["pools"], dict(object=["种子", "7"], air=[]))
            self.assertEqual(client.post(path, json=payload, headers=headers).status_code, 409)
            for invalid in ({"other": []}, {"object": [1]}, {"air": ["a"]*81},
                            {"air": ["a"*41]}, {"object": ["a\nb"]}, {"air": "x"}):
                self.assertEqual(client.post(path, json=dict(rev=1,pools=invalid), headers=headers).status_code,400)
            self.assertEqual(game.words(self.db)["rev"], 1)
            self.assertNotIn("种子", books.dump(ctx.snapshot(self.db, self.begin())))
            self.assertEqual(game.words(self.db, dict(rev=1, pools={}))["pools"], {})

    def test_both_draft_adapters_draw_once_without_publishing(self):
        card = dict(title="玻璃城", setting="桥上", first="修复师", second="乐师",
                    meeting="桥上相遇", opening="灯灭了", items="钥匙")
        output = {"outcome": "success", "text": books.dump(card)}
        for provider, rid in (("api", A), ("codex", B)):
            b = draft.validate(dict(idea="", roll=WORDS, sid="main", provider=provider, request=rid))
            loop = SimpleNamespace(_session_lock=Lock(), session_authority=SimpleNamespace(
                row_for_session=lambda sid:dict(provider=provider)))
            legacy = SimpleNamespace(RELAY_DB=self.db, run_model=AsyncMock(return_value=output))
            with patch("backend.web_codex_rewrite.generate", new=AsyncMock(return_value=output)) as native:
                value = asyncio.run(draft.generate(b, legacy, loop, object(), None))["draft"]
                call = legacy.run_model if provider=="api" else native
                call.assert_awaited_once()
                body = str(call.await_args.args)
                self.assertTrue(all(s in body for s in WORDS.values()))
                self.assertNotIn("现实代号", body)
                self.assertEqual(value["play"]["opening"], "live")
                self.assertIn("玻璃钥匙", value["fields"]["items"])
                self.assertTrue(all(s in books.dump(value) for s in WORDS.values()))
                self.assertEqual(value["profile"]["mode"], "none")
        self.assertFalse(books.shelf(self.db,"main")["books"])
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM messages").fetchone()[0],0)
        for bad in ({}, {"fake": "a"}, {"object": "x"*41}, {"world": False}):
            with self.assertRaises(books.Error):
                draft.validate(dict(idea="", roll=bad, sid="main", provider="api", request=A))

    def test_directions_survive_edits_and_only_apply_in_world(self):
        sid = self.begin()
        def prompt(text):
            return books.prompt(ctx.snapshot(self.db,sid,text=text)["world"])
        frozen = ctx.snapshot(self.db,sid,text="【场外·旁白】风声")["world"]
        self.assertIn("只写一小段【旁白】", books.prompt(frozen))
        self.assertIn("待演的第一幕", prompt("【场外·继续】"))
        self.assertIn("自己往下演一拍", prompt("【场外·继续】"))
        self.assertIn("只让点到的配角", prompt("【场外·配角】守门人"))
        self.assertIn("已明确出戏", prompt("【停】"))
        self.assertIn("直接让那人回答", prompt("你看见了吗"))
        self.assertNotIn("world",ctx.snapshot(self.db,"main",text="【场外·继续】"))
        legacy = {**base.world(rev=1), "title": "另一个标题"}
        self.assertEqual(books.save(self.db,legacy)["play"], MODE)
        opts={**MODE, "pace":"brisk", "cast":"manual", "narrator":"manual", "opening":"prologue"}
        self.assertEqual(books.save(self.db,{**legacy,"play":opts,"rev":2})["rev"],3)
        self.assertIn("已经发生的开场",prompt("重开"))
        self.assertIn("不代其他人物",prompt("重开"))
        self.assertIn("放慢镜头", books.prompt(frozen))
        self.assertNotIn("放慢镜头",prompt("重开"))
        with self.assertRaises(books.Error):
            books.save(self.db, {**legacy,"play":{**MODE,"pace":"lost"},"rev":3})

    def test_action_uses_existing_api_turn_and_never_crosses_timelines(self):
        sid = self.begin()
        other = books.reserve(self.db,A,"codex",1)[0]
        q = "【场外·继续】"
        snap = ctx.snapshot(self.db,sid,text=q)
        mid = self.message(sid=sid,text=q,snapshot=snap)
        legacy = SimpleNamespace(RELAY_DB=self.db,build_messages=lambda t,**kw:[
            {"role":"system","content":"现实底稿"},{"role":"user","content":t}])
        history = books.dump(api_web_generation.input_messages(legacy,sid,mid,q))
        self.assertIn("自己往下演一拍",history)
        self.assertNotIn("现实底稿",history)
        self.deliver(sid,q="【停】",answer="停下了。",event="不进剧情")
        self.assertFalse(story.timeline(self.db,A,"api")["points"])
        first = self.deliver(sid,q=q,answer="【旁白】雾散了。",event="雾散")
        self.deliver(sid,q="【场外·配角】守门人",answer="【配角·守门人】我在。",event="开口")
        points = story.timeline(self.db,A,"api")["points"]
        self.assertEqual([p["action"] for p in points],["guest","next"])
        self.assertFalse(ctx.snapshot(self.db,sid)["world"]["scene"]["first"])
        self.assertTrue(ctx.snapshot(self.db,other)["world"]["scene"]["first"])
        branch=story.branch(self.db,A,{"sid":sid,"point":first})
        self.assertEqual(branch["play"], {**MODE,"opening":"prologue"})
        self.assertNotIn("开口",books.dump(branch))
        self.assertNotIn("不进剧情",books.dump(ctx.snapshot(self.db,sid)))
        self.assertNotIn("雾散",books.dump(ctx.snapshot(self.db,other)))

    def test_recap_preserves_early_and_recent_landmarks_with_fixed_budget(self):
        rows = [dict(state={"event":str(i)+"幕"*220}) for i in reversed(range(80))]
        past = story.memory(rows)
        self.assertEqual(len(past),10)
        self.assertTrue(all(len(x)<=180 for x in past))
        self.assertTrue(past[0].startswith("0幕") and past[-1].startswith("79幕"))


class NativeStage(unittest.IsolatedAsyncioTestCase):
    setUp = base.NativeStory.setUp
    native_fixture = base.NativeStory.native_fixture
    start_web_chat = base.NativeStory.start_web_chat
    start_companion = base.NativeStory.start_companion

    async def test_single_native_reply_stage_directions_and_return(self):
        calls=[]
        def respond(req,n,reply):
            calls.append(str(req["input"]))
            reply["phase"]="final_answer"
            reply["content"][0]["text"]="【配角·守门人】桥封了。" if n==1 else "【旁白】雨停了。"
            return reply
        books.save(self.relay,{**base.world(), "play":MODE})
        sid=books.reserve(self.relay,A,"codex",1)[0]
        foundation,_,send=await self.start_companion(sid,respond)
        try:
            await send("【场外·配角】守门人")
            await send("【场外·旁白】")
            self.assertEqual(len(calls),2)
            self.assertIn("只让点到的配角",calls[0])
            self.assertIn("只写一小段【旁白】",calls[1])
            self.assertNotIn("现实代号",str(calls))
            points=story.timeline(self.relay,A,"codex")["points"]
            self.assertEqual([p["action"] for p in points],["narrate","guest"])
            self.assertEqual(points[0]["summary"],"【旁白】雨停了。")
        finally:
            await foundation.close()
