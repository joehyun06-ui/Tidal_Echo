"""Opt-ins, revocations, delivery proofs, no content exposure. Local fixtures only."""
import json
import re
import unittest
from types import SimpleNamespace

import httpx
from fastapi import FastAPI, HTTPException
from backend import chat_choices as c, private_inline
from unittest.mock import AsyncMock, patch
from backend.tests.test_autonomous_wake_canonical_relay import compat
from backend.tests import test_web_bubbles as fixture
from backend.api_web_generation import ApiGenerationError


def frame(prompt, action, text="🌙"):
    nonce = re.search(r'"gt_chat":"([a-f0-9]+)"', prompt)[1]
    return text+"\n<gt-chat>"+json.dumps(dict(gt_chat=nonce, action=action))+"</gt-chat>"


def read(path, sid="s"):
    return c.settings(path, dict(op="get", sid=sid))


def toggle(path, op, value=True, sid="s"):
    return c.settings(path, dict(op=op, value=value, sid=sid, rev=read(path, sid)["rev"]))


class API(unittest.IsolatedAsyncioTestCase):
    setUp = fixture.API.setUp
    asyncSetUp = fixture.API.asyncSetUp
    say = fixture.API.say
    start = fixture.API.start

    async def test_private_permission_contract(self):
        def auth(req):
            if req.headers.get("authorization") != "Bearer local":
                raise HTTPException(401)
        app = FastAPI()
        c.install(SimpleNamespace(app=app, DB_PATH=self.path, check_auth=auth))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://local") as client:
            q = dict(sid="s", op="get")
            uri="/app/nest/chat-choices"
            self.assertEqual((await client.post(uri, json=q)).status_code, 401)
            client.headers["authorization"]="Bearer local"
            r=await client.get(uri,params={"sid":"s"})
            self.assertEqual(r.status_code,200)
            self.assertEqual(r.json(),(await client.post(uri,json=q)).json())
            self.assertEqual((await client.get(uri,params={"sid":"s","op":"muted"})).status_code,400)
            self.assertIn("no-store",r.headers["cache-control"])
            self.assertFalse(any(r.json()[k] for k in ("muted","follow","allow","pending")))
            self.assertEqual((await client.post(uri,json=dict(q,anchor=44))).status_code,400)
            toggle(self.path,"follow")
            self.assertEqual((await client.post(uri,json=dict(sid="s",op="allow",rev=0,value=True))).status_code,409)

    def test_expression_classes_and_split_boundary(self):
        for good in ("(՞•Ꙫ•՞)ﾉ???","૮₍ ˶ᵔ ᵕ ᵔ˶ ₎ა","ʕ•ᴥ•ʔ","🥲","❤️‍🔥","(￣へ￣)","(｡•́︿•̀｡)","T_T","🥺🌊","(づ｡◕‿‿◕｡)づ","[sticker:12345678]","> ⤙ < ྀི","QAQ"):
            self.assertTrue(c.expressive(good),good)
        for bad in ("","hello 😍","看看🎉","https://guiting.test","[sticker:12345678]abc","🥺\u202e","<gt-chat>","123","今天"):
            self.assertFalse(c.expressive(bad),bad)
        raw=frame('{"gt_chat":"1234"}',"禁言")
        for i in range(len(raw)+1):
            safe,_=private_inline.project(raw[:i],live=True)
            self.assertIn(safe,("","🌙"))

    async def test_no_auto_and_reply_before_delivery(self):
        self.reply=lambda p: "收到了"
        await self.say("一张小卡")
        self.assertNotIn("gt_chat",str(self.calls))
        toggle(self.path,"follow")
        self.reply=lambda p: frame(p,"续话","我还有一点想说。")
        msg=await self.say("我想听故事")
        self.assertEqual(msg["text"],"我还有一点想说。")
        self.assertTrue(read(self.path)["pending"])
        self.assertFalse(read(self.path,"other")["pending"])
        self.assertTrue(c.plan(self.path,"s",msg["id"],"first"))
        self.assertTrue(c.ready(self.path,"s","first"))
        self.reply=lambda p: "嗯"
        await self.say("我先来了")
        self.assertFalse(read(self.path)["pending"])
        self.assertFalse(c.ready(self.path,"s","first"))
        self.assertNotIn("</gt-chat>", msg["text"])

    async def test_wake_loses_permission_between_decision_and_notification(self):
        toggle(self.path,"follow")
        self.reply=lambda p:frame(p,"续话")
        await self.say("关于明天")
        with patch.object(compat,"_relay_database_path",return_value=self.path), patch.object(
            compat,"_active_api_session",return_value="s"), patch.object(
            compat,"_original_bridge",new=AsyncMock(return_value={"status":"ready"})), patch.object(
            compat,"_original_delivery_bridge",new_callable=AsyncMock) as send:
            body={"op":"prepare","run_id":"synthetic-run"}
            prepared=await compat._canonical_delivery_bridge(None,None,body)
            self.assertTrue(prepared["_follow"])
            self.reply=lambda p:"收到"
            await self.say("接上了")
            with self.assertRaises(RuntimeError):
                await compat._canonical_delivery_bridge(None,None,dict(body,op="deliver",message="later",model="local"))
            send.assert_not_awaited()


    async def test_manual_cancel_and_boundary(self):
        toggle(self.path,"follow")
        self.reply=lambda p: frame(p,"续话")
        msg=await self.say("散步吗")
        self.assertTrue(c.plan(self.path,"s",msg["id"],"second"))
        toggle(self.path,"cancel",False)
        self.assertFalse(c.ready(self.path,"s","second"))
        self.reply=lambda p: "晚安"
        await self.say("先睡了，晚安")
        self.assertNotIn("gt_chat",str(self.calls[-1]))

    async def test_model_start_user_stop_and_model_stop(self):
        toggle(self.path,"allow")
        self.reply=lambda p:frame(p,"禁言")
        self.assertEqual((await self.say("玩个游戏"))["text"],"🌙")
        self.assertTrue(read(self.path)["muted"])
        self.assertFalse(c.ready(self.path,"s","normal"))
        with self.assertRaises(ApiGenerationError):
            await self.say("文字")
        self.reply=lambda p:"不会露出来的文字"
        self.assertEqual((await self.say("🫧"))["text"],"🤐")
        self.assertFalse(toggle(self.path,"muted",False)["muted"])
        toggle(self.path,"muted")
        self.reply=lambda p:frame(p,"解除","(￣へ￣)")
        self.assertEqual((await self.say("🥺"))["text"],"(￣へ￣)")
        self.assertFalse(read(self.path)["muted"])

    async def test_no_permission_or_stale_same_turn(self):
        toggle(self.path,"follow")
        self.reply=lambda p:frame(p,"禁言")
        await self.say("来玩")
        self.assertFalse(read(self.path)["muted"])
        def late(p):
            toggle(self.path,"follow",False)
            return frame(p,"续话")
        self.reply=late
        await self.say("继续")
        self.assertFalse(read(self.path)["pending"])


class Codex(unittest.IsolatedAsyncioTestCase):
    setUp = fixture.Codex.setUp
    native_fixture = fixture.Codex.native_fixture
    start_web_chat = fixture.Codex.start_web_chat
    start_companion = fixture.Codex.start_companion

    async def test_follow_and_emoji_in_isolated_turns(self):
        actions=iter(["续话","禁言","解除"])
        def respond(request, n, reply):
            reply["phase"]="final_answer"
            reply["content"][0]["text"]=frame(str(request["input"]),next(actions))
            return reply
        sid="native-choices"
        toggle(self.relay,"follow",sid=sid)
        toggle(self.relay,"allow",sid=sid)
        foundation,_,send=await self.start_companion(sid,respond)
        try:
            await send("今天去散步")
            self.assertTrue(read(self.relay,sid)["pending"])
            await send("我们玩吧")
            self.assertTrue(read(self.relay,sid)["muted"])
            self.assertFalse(read(self.relay,sid)["pending"])
            await send("🫧")
            self.assertFalse(read(self.relay,sid)["muted"])
            self.assertNotIn("gt_chat",str(self.runtime.progress.turns))
        finally:
            await foundation.close()
