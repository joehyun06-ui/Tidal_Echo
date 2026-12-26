"""Synthetic chat and wake turns, no external delivery or real user material."""

import time
import unittest
from unittest.mock import patch

from backend import chat_choices as choices
from backend import chat_rhythm as rhythm
from backend import (
    codex_wake,
    web_worlds,
)
from backend.tests import test_wake_attention as fixtures
from backend.tests import test_web_send_receipt as receipt
from backend.tests._support import request


def change(path, key, sid="s", value=True):
    v = choices.settings(path, {"op": "get", "sid": sid})["rhythm"]
    return choices.settings(
        path, {"op": key, "sid": sid, "value": value, "rev": v["rev"]}
    )["rhythm"]


def signal(path, kind="clear", stamp=1, sid="s", **extra):
    with codex_wake.connection(path) as db:
        q = {
            "op": "input",
            "sid": sid,
            "rev": rhythm.state(db, sid)["rev"],
            "kind": kind,
            "stamp": stamp,
            "anchor": rhythm.latest(db, sid),
            "size": "一小句" if kind in rhythm.REASONS else "",
        }
    return choices.settings(path, {**q, **extra})["ok"]


def ready(path, run="prompt", sid="s"):
    with patch.object(rhythm.time, "time", return_value=time.time() - 41):
        assert signal(path, sid=sid)
    assert rhythm.poll(path, time.time(), run)


class Split(unittest.TestCase):
    def test_boundaries(self):
        for item in (
            "[sticker:12345678]",
            "🌕",
            "`x|||y`",
            "![a](x|||y)",
            "```py\na|||b\n```",
            "~~~\na|||b\n~~~",
        ):
            self.assertEqual(
                rhythm.paragraphs("前|||" + item + "|||后"), ["前", item, "后"]
            )
        self.assertEqual(
            rhythm.paragraphs("甲" * 25 + "|||乙|||丙"), ["甲" * 25 + "\n乙", "丙"]
        )
        self.assertEqual(
            rhythm.paragraphs("原样保留\n\n另起一段"), ["原样保留\n\n另起一段"]
        )


class Receipt(receipt.NoNetworkMixin, unittest.IsolatedAsyncioTestCase):
    asyncSetUp = receipt.WebSendReceiptTests.asyncSetUp

    async def test_server_stores_one_request(self):
        text = "刚到|||路上看到一只猫"
        response = await request(
            self.module,
            "POST",
            "/app/send",
            headers=self.auth,
            json={
                "text": text,
                "chat_batch": True,
                "session_id": "s",
                "client_request_id": self.rid,
            },
        )
        history = await request(
            self.module, "GET", "/app/history?session_id=s", headers=self.auth
        )
        (row,) = history.json()["messages"]
        self.assertEqual(row["id"], response.json()["id"])
        self.assertEqual(row["text"], text)
        self.assertTrue(row["meta"]["chat_batch"])


class Api(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.Api.setUp
    asyncSetUp = fixtures.Api.asyncSetUp
    say = fixtures.Api.say
    dispatch = fixtures.Api.dispatch
    invoke = fixtures.Api.invoke
    run_wake = fixtures.Api.run_wake

    async def test_api_round_trip(self):
        self.assertEqual(
            choices.settings(self.path, {"op": "get", "sid": "s"})["rhythm"],
            {"split": False, "burst": False, "hesitation": False, "rev": 0},
        )
        self.reply = lambda _: "红|||蓝|||🌕"
        self.assertEqual((await self.say("一"))["text"], "红|||蓝|||🌕")
        change(self.path, "split")
        change(self.path, "burst")
        row = await self.say("二|||三", chat_batch=True)
        self.assertIn("分段气泡已开启", str(self.calls))
        self.assertIn("连发", str(self.calls))
        self.assertEqual(row["text"], "红\n蓝\n\n🌕")
        self.assertEqual(row["meta"]["chat_parts"], [3, 1])
        self.assertNotIn("|||", row["text"])
        with codex_wake.connection(self.path) as db:
            self.assertNotIn("chat_rhythm", choices.history_status(db, "other"))
            self.assertTrue(choices.history_status(db, "s")["chat_rhythm"]["split"])
        with self.assertRaises(web_worlds.Error):
            signal(self.path)

    async def test_delay_cancel_restart_and_cap(self):
        await self.say("纸风车")
        change(self.path, "hesitation")
        for extra in ({"draft": "unsent"}, {"size": 7}, {"kind": "arbitrary"}):
            with self.assertRaises(web_worlds.Error):
                signal(self.path, **extra)
        t = time.time()
        self.assertTrue(signal(self.path))
        self.assertIsNone(rhythm.poll(self.path, t + 39, "before"))
        signal(self.path, "typing", 3)
        signal(self.path, "leave", 2)
        self.assertIsNone(rhythm.poll(self.path, t + 45, "typing"))
        signal(self.path, "cancel", 4)
        self.assertFalse(rhythm.poll(self.path, t + 46, "canceled"))
        with patch.object(rhythm.time, "time", return_value=t - 45):
            self.assertTrue(signal(self.path, "idle", 5))
        self.assertTrue(rhythm.poll(self.path, t, "once"))
        self.assertTrue(choices.ready(self.path, "s", "once"))
        self.assertFalse(choices.ready(self.path, "other", "once"))
        self.assertFalse(rhythm.poll(self.path, t + 5, "again"))
        self.assertIn("停下", rhythm.hint(self.path, "s", "once"))
        signal(self.path, "typing", 6)
        self.assertFalse(choices.ready(self.path, "s", "once"))
        await self.say("已经想好了")
        self.assertFalse(rhythm.poll(self.path, t + 60, "sent"))
        signal(self.path, "clear", 7)
        self.assertFalse(rhythm.poll(self.path, t + 80, "cap"))
        change(self.path, "hesitation", value=False)
        self.assertFalse(rhythm.poll(self.path, t + 90, "off"))

    async def test_api_wake_has_only_a_coarse_hint(self):
        await self.say("纸风车")
        change(self.path, "hesitation")
        ready(self.path)
        self.response = dict(fixtures.QUIET, did="打了一小句")
        await self.run_wake("prompt")
        guidance = str(self.model.await_args.args)
        self.assertIn("打了一小句", guidance)
        self.assertIn("不追问", guidance)
        self.assertNotIn("一小句", str(self.bridge.await_args_list))
        self.assertNotIn("一小句", str(self.store.mock_calls))

    async def test_input_during_generation_blocks_even_a_completed_message(self):
        await self.say("纸风车")
        change(self.path, "hesitation")
        ready(self.path)

        async def resume_typing(*args, **kwargs):
            signal(self.path, "typing", 2)
            return await self.invoke(*args, **kwargs)

        self.model.side_effect = resume_typing
        self.response = dict(fixtures.native.MESSAGE)
        await self.run_wake("prompt")
        self.model.assert_awaited_once()
        self.assertFalse(choices.ready(self.path, "s", "prompt"))
        self.assertFalse(
            any(c.args[2]["op"] == "deliver" for c in self.bridge.await_args_list)
        )
        self.store.schedule_wakeup.assert_not_called()

    async def test_mute_and_revocation(self):
        await self.say("纸风车")
        change(self.path, "hesitation")
        ready(self.path)
        choices.settings(
            self.path, {"sid": "s", "op": "muted", "rev": 0, "value": True}
        )
        self.assertFalse(signal(self.path, stamp=2))
        self.assertFalse(choices.ready(self.path, "s", "prompt"))
        self.assertFalse(rhythm.hint(self.path, "s", "prompt"))


class Native(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.Codex.setUp
    asyncSetUp = fixtures.native.TestWake.asyncSetUp
    native_fixture = fixtures.Codex.native_fixture
    start_web_chat = fixtures.Codex.start_web_chat
    select = fixtures.Codex.select
    run_wake = fixtures.Codex.run_wake
    bridge_op = fixtures.Codex.bridge_op

    async def start_companion(self, sid, respond):
        def scripted(request, n, reply):
            result = respond(request, n, reply)
            if "分段气泡已开启" in str(request["input"]):
                result["content"][0]["text"] = "山|||海|||🌕"
            return result

        return await fixtures.native.TestWake.start_companion(self, sid, scripted)

    async def test_native_turn_and_selected_wake(self):
        sid = fixtures.native.SID
        change(self.relay, "split", sid)
        await self.send("再看一眼")
        self.assertIn("分段气泡已开启", str(self.requests[-1]))
        with codex_wake.connection(self.relay) as db:
            row = db.execute("""SELECT text,json_extract(meta,'$.chat_parts') FROM messages
                             WHERE kind='reply' ORDER BY id DESC LIMIT 1""").fetchone()
            self.assertEqual(row[0], "山\n海\n\n🌕")
            self.assertIsNotNone(row[1])
        change(self.relay, "hesitation", sid)
        ready(self.relay, "native-input", sid)
        self.output = dict(fixtures.QUIET)
        await self.run_wake("native-input")
        self.assertIn("打了一小句", str(self.requests[-1]))
        self.api.assert_not_called()
