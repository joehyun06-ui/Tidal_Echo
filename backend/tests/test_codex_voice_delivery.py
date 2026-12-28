"""Check actual App Server inputs against a loopback Responses provider."""

import json
import os
import sqlite3
import unittest
from unittest.mock import patch

from backend import web_elevenlabs as el
from backend import web_voice_reply as voice
from backend.tests.test_web_elevenlabs import CFG, KEY


class CodexDeliveryTests(unittest.IsolatedAsyncioTestCase):
    from backend.tests.test_codex_image_deletion_native import (
        NativeImageDeletionTests as _Native,
    )

    setUp = _Native.setUp
    native_fixture = _Native.native_fixture
    start_web_chat = _Native.start_web_chat

    @patch.dict(os.environ, GUITING_INNER_TRACE="0")
    async def test_unregistered_resumed_thread_gets_voice_without_new_tools(self):
        requests = []

        def respond(request, n, reply):
            requests.append(request)
            return reply

        foundation, _, _, send = await self.start_web_chat("voice-legacy", respond)
        manager = self.runtime.chat_mcp
        foundation.generation.install_chat_mcp(None)
        await send("之前的聊天")
        foundation.generation.install_chat_mcp(manager)
        with patch.object(el, "verify"):
            await el.operate(
                self.relay, {"action": "connect", "revision": 0, "key": KEY}
            )
        await el.operate(self.relay, {"action": "save", "revision": 1, "profile": CFG})
        await el.operate(
            self.relay, {"action": "enable_chat", "revision": 2, "enabled": True}
        )
        await send("用语音回复我")
        self.assertEqual(requests[-1]["tools"], [])
        guide = [m for m in requests[-1]["input"] if m.get("role") == "developer"]
        self.assertIn("本轮语音", str(guide))
        self.assertIn("之前的聊天", str(requests[-1]["input"]))
        self.assertIsNone(manager.delivery)
        self.assertIsNone(manager.voice_guide({"clientUserMessageId": "other"}))

    @patch.dict(os.environ, GUITING_INNER_TRACE="0")
    async def test_feature_discovery_then_one_voice_on_the_same_thread(self):
        requests = []

        def respond(request, n, reply):
            requests.append(request)
            if n == 1:
                return {
                    "type": "function_call",
                    "id": "fc_list",
                    "call_id": "list_1",
                    "name": "guiting_plugin_list",
                    "arguments": "{}",
                    "status": "completed",
                }
            reply["content"][0]["text"] = "晚安。"
            return reply

        sid = "voice-wire"
        _, _, _, send = await self.start_web_chat(sid, respond)
        with patch.object(el, "verify"):
            await el.operate(
                self.relay, {"action": "connect", "revision": 0, "key": KEY}
            )
        await el.operate(self.relay, {"action": "save", "revision": 1, "profile": CFG})
        await el.operate(
            self.relay, {"action": "enable_chat", "revision": 2, "enabled": True}
        )

        def guide(request):
            items = [
                m
                for m in request["input"]
                if m.get("role") == "developer" and "guiting_voice" in str(m)
            ]
            self.assertTrue(items, "Voice delivery missing from the real Codex turn")
            return str(items[-1])

        async def turn(text, spoken):
            mid = await send(text)
            with sqlite3.connect(self.relay) as db:
                row = db.execute(
                    """SELECT id,meta FROM messages WHERE direction='out'
                    AND json_extract(meta, '$.reply_to')=? AND json_extract(meta, '$.api_session')=?""",
                    (str(mid), sid),
                ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(bool(json.loads(row[1]).get("voice_reply")), spoken)
            return row[0]

        with patch.object(el, "synthesize", return_value=b"ID3" + b"x" * 16000) as tts:
            await turn("归汀有没有其他语音触发方式？请检查你能用的工具。", False)
            self.assertEqual(len(requests), 2)
            self.assertIn("已开启", guide(requests[0]))
            self.assertIn("我想听语音", guide(requests[0]))
            listed = json.loads(requests[1]["input"][-1]["output"])
            self.assertTrue(listed["voice_reply"]["enabled"])
            self.assertFalse(listed["voice_reply"]["this_turn"])
            self.assertNotIn("voice_reply", [t["name"] for t in listed["tools"]])
            tts.assert_not_called()

            await turn("你能发语音吗？", False)
            self.assertIn("本轮文字", guide(requests[-1]))
            reply = await turn("我想听语音", True)
            self.assertIn("本轮语音", guide(requests[-1]))
            self.assertIn("无需调用工具", guide(requests[-1]))
            await voice.produce(self.relay, reply, sid)
            tts.assert_awaited_once_with(KEY, {**CFG, "model_id": "eleven_v4"}, "[softly, unhurried] 晚安。")
            await turn("晚安", False)
            self.assertIn("本轮文字", guide(requests[-1]))
            await el.operate(
                self.relay, {"action": "enable_chat", "revision": 3, "enabled": False}
            )
            await turn("我想听语音", False)
            self.assertIn("未开启", guide(requests[-1]))
            self.assertEqual(tts.await_count, 1)
        self.assertNotIn(KEY, str(requests))
        self.assertNotIn(CFG["voice_id"], str(requests))
        for request in requests:
            tools = request["tools"]
            self.assertEqual(len(tools), 4)
            self.assertEqual({t["name"] for t in tools if t["type"] == "function"},
                             {"guiting_plugin_list", "guiting_plugin_call", "relationship_set_user_remark"})
            self.assertEqual([t.get("external_web_access") for t in tools if t["type"] == "web_search"], [True])
