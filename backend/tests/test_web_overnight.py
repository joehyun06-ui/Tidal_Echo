"""Temporary databases, synthetic clips, simulated providers and mobile timeouts."""
import base64
import json
import re
import time
import unittest
import uuid
from unittest.mock import patch
from fastapi import HTTPException

from backend.tests import test_web_calls as calls, test_call_scene as scene
from backend import web_calls as wc, web_overnight as night, web_private_room as room, private_inline
from backend.codex_canary_controller import CodexCanaryController

PCM = base64.b64encode(bytes(range(256))*32).decode()
PREF = dict(comfort=False, morning=0, share=False, clips=False)


def run(path, op, sid="s", **body):
    return wc.manage(path, dict(action="night_"+op, session_id=sid, **body))


class Service(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = calls.Calls.asyncSetUp
    start = calls.Calls.start
    do = calls.Calls.do
    meta = calls.Calls.meta
    ask = calls.Calls.ask

    def on(self, **kwargs):
        self.start()
        return run(self.path, "on", key=self.key, **{**PREF, **kwargs})["id"]

    async def test_opt_in_limit_and_lease(self):
        ref = self.on()
        with self.assertRaises(wc.el.VoiceError):
            run(self.path, "clip", key=self.key, at=0, kind="voice", pcm=PCM)
        with self.assertRaises(wc.el.VoiceError):
            run(self.path, "log", key=self.key, seq=1, events=[[1,"invented"]], spans=[])
        with self.assertRaises(wc.el.VoiceError):
            run(self.path, "log", key=self.key, seq=1, events=[], spans=[[0,2],[1,3]])
        t = int(time.time())
        with patch.object(wc.time, "time", return_value=t+8*3600):
            with self.assertRaises(wc.el.VoiceError):
                self.do("ping", key=self.key)
            run(self.path, "resume", key=self.key)
            self.do("ping", key=self.key)
            run(self.path, "log", key=self.key, seq=3, events=[[90,"watch"]], spans=[[0,180]])
            run(self.path, "end", key=self.key, seq=2, events=[], spans=[])
            self.assertEqual(run(self.path, "read", id=ref)["spans"], [[0,180]])
            with self.assertRaises(wc.el.VoiceError):
                run(self.path, "resume", key=self.key)
        self.tts.assert_not_called()

    async def test_history_boundary_and_retention(self):
        ref = self.on(clips=True)
        self.ask()
        for i in range(3):
            run(self.path, "clip", key=self.key, at=i, kind="rustle", pcm=PCM)
        self.do("end", key=self.key)
        report = run(self.path, "read", id=ref)
        self.assertEqual([x["text"] for x in report["captions"]], ["给我发语音","我在听。"])
        self.assertEqual(len(report["clips"]), 3)
        one, two, three = [x["id"] for x in report["clips"]]
        for action, ident in [("play",one),("read",ref),("drop",three),("remove",ref)]:
            with self.assertRaises(wc.el.VoiceError):
                run(self.path, action, "other", id=ident)
        self.assertEqual(run(self.path, "play", id=one)[44:], base64.b64decode(PCM))
        run(self.path, "pin", id=two, enabled=True)
        msg = self.meta("昨夜拾音")
        del msg["_call"]
        msg["_night_pickup"] = three
        row = self.store.accept("s", "昨夜拾音", msg)
        self.assertNotIn(three, str(row))
        ids = [row["id"]]
        self.assertEqual(run(self.path, "cards", mids=ids)["items"][0]["id"], three)
        with patch.object(wc.time, "time", return_value=time.time()+8*86400):
            kept = run(self.path, "read", id=ref)["clips"]
            self.assertEqual([x["id"] for x in kept], [two,three])
            with self.assertRaises(wc.el.VoiceError):
                run(self.path, "play", id=one)
        run(self.path, "remove", id=ref)
        self.assertEqual(run(self.path, "cards", mids=ids)["items"], [])
        with self.assertRaises(wc.el.VoiceError):
            run(self.path, "play", id=three)

    async def test_can_hang_up_after_a_hidden_gap_without_reopening_or_reusing_call(self):
        ref = self.on()
        self.assertTrue(run(self.path, "list", before=0)["running"])
        with patch.object(wc.time, "time", return_value=time.time()+400):
            for _ in range(2):
                run(self.path, "end", key=self.key, seq=1, events=[[9,"pause"]], spans=[[0,8]])
            self.assertFalse(run(self.path,"list",before=0)["running"])
            report = run(self.path, "read", id=ref)
            self.assertGreaterEqual(report["stop"]-report["start"],400)
            self.assertEqual(report["spans"],[[0,8]])
            with self.assertRaises(wc.el.VoiceError):
                run(self.path, "resume", key=self.key)

    async def test_superseded_call_and_secret_audio_do_not_reopen(self):
        self.on(clips=True)
        with self.assertRaises(wc.el.VoiceError):
            run(self.path, "clip", key=self.key, at=0, kind="voice", pcm="bad!")
        with patch.object(wc.time, "time", return_value=time.time()+170):
            other = scene.start(self.path)
            with self.assertRaises(wc.el.VoiceError):
                run(self.path, "resume", key=self.key)
            self.do("ping", key=other)

    async def test_authenticated_codec_and_greeting(self):
        ref = self.on(clips=True, comfort=True, morning=8)
        req = dict(action="night_clip", session_id="s", key=self.key, at=1, kind="cough", pcm=PCM)
        url = "/app/calls/pickup"
        self.assertEqual((await self.client.post(url, json=req, headers={"Authorization":""})).status_code, 401)
        self.assertEqual((await self.client.post(url, json=req)).status_code, 200)
        body = dict(action="night_say", session_id="s", key=self.key, kind="morning")
        with self.assertRaises(wc.el.VoiceError):
            await wc.speak(self.path, body)
        with patch.object(wc.time, "time", return_value=time.time()+16):
            run(self.path, "log", key=self.key, seq=1, events=[[2,"cough"],[9,"cough"]], spans=[[0,13]])
            for kind in ["morning","cough"]:
                body["kind"] = kind
                self.assertTrue((await wc.speak(self.path, body))[0].startswith(b"ID3"))
                with self.assertRaises(wc.el.VoiceError):
                    await wc.speak(self.path, body)
            self.assertEqual(self.tts.await_count, 2)
            self.do("end", key=self.key)
        clip = run(self.path, "read", id=ref)["clips"][0]
        get = dict(action="night_play", session_id="s", id=clip["id"])
        r = await self.client.post("/app/calls", json=get)
        self.assertEqual(r.headers["content-type"], "audio/wav")
        self.assertIn("no-store", r.headers["cache-control"])

    def test_invalid_pick_suppression(self):
        for s in ["<gt-pick>", "<gt-pi", "<gt_pick>", '{"gt_pick":1}']:
            self.assertEqual(private_inline.project("文字\n"+s, live=True)[0].strip(), "文字")


class API(unittest.IsolatedAsyncioTestCase):
    setUp = scene.API.setUp
    asyncSetUp = scene.API.asyncSetUp
    say = scene.API.say

    async def test_api_context_and_assistant_pick(self):
        key = scene.start(self.path)
        n = run(self.path, "on", key=key, **{**PREF, "clips":True,"share":True})
        run(self.path, "log", key=key, seq=1, events=[[0,"watch"],[1,"cough"]], spans=[[0,1]])
        run(self.path, "clip", key=key, at=1, kind="cough", pcm=PCM)
        self.reply = lambda _: "在呢。"
        await self.say("你在吗", client_request_id=calls.uid(), _call=scene.call(key,None))
        self.assertIn("疑似咳嗽1次", str(self.calls[-1]))
        self.assertNotIn(PCM, str(self.calls))
        self.assertNotIn(key, str(self.calls))
        run(self.path, "end", key=key, seq=2, events=[[1,"cough"]], spans=[[0,1]])
        def reply(prompt):
            token = re.search(r'"gt_pick":"([a-f0-9]+)"', prompt)[1]
            return '一起听听。\n<gt-pick>{"gt_pick":"'+token+'","index":1,"pin":true}</gt-pick>'
        self.reply = reply
        m = await self.say("昨晚有声音吗？", client_request_id=calls.uid())
        self.assertEqual(m["text"], "一起听听。")
        self.assertNotIn("gt-pick", str(self.events))
        cards = run(self.path,"cards",mids=[m["id"]])["items"]
        self.assertTrue(cards[0]["pinned"])
        run(self.path, "unshare", id=n["id"])
        self.reply = lambda _: "早。"
        await self.say("昨晚有声音吗？", client_request_id=calls.uid())
        self.assertNotIn("仅本次同眠", str(self.calls[-1]))


class Codex(unittest.IsolatedAsyncioTestCase):
    setUp = scene.Native.setUp
    native_fixture = scene.Native.native_fixture
    start_web_chat = scene.Native.start_web_chat
    start_companion = scene.Native.start_companion

    async def test_codex_same_chat_no_cross_turn(self):
        sid = "call-native"
        key = scene.start(self.relay, sid)
        run(self.relay, "on", sid, key=key, **PREF)
        run(self.relay, "log", sid, key=key, seq=1, events=[[0,"voice"]], spans=[])
        prompts = []
        def respond(request, n, reply):
            prompts.append(str(request["input"]))
            reply["phase"] = "final_answer"
            reply["content"][0]["text"] = "在呢。"
            return reply
        foundation, _, send = await self.start_companion(sid, respond)
        admit = CodexCanaryController.admit_if_pinned
        def fixture(controller, **kwargs):
            mid = kwargs["canonical_message_id"]
            with room.transaction(self.relay) as db:
                raw = db.execute("SELECT meta FROM messages WHERE id=?", (mid,)).fetchone()[0]
                meta = dict(json.loads(raw), client_request_id=str(uuid.uuid4()), _call=scene.call(key,None))
                meta = wc.admit(db, sid, meta, kwargs["ingress_text"])
                db.execute("UPDATE messages SET meta=? WHERE id=?", (json.dumps(meta), mid))
            return admit(controller, **kwargs)
        try:
            with patch.object(CodexCanaryController, "admit_if_pinned", fixture):
                await send("你还在吗")
            self.assertIn("疑似人声1次", prompts[-1])
            self.assertNotIn(key, str(prompts))
            run(self.relay, "end", sid, key=key, seq=2, events=[], spans=[])
            await send("你好")
            self.assertNotIn("仅本次同眠", prompts[-1])
        finally:
            await foundation.close()
