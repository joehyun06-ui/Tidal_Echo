"""Real turn boundaries with fake providers, temporary databases and no audio requests."""

import json
import re
import time
import unittest
import uuid
from unittest.mock import patch

from fastapi import HTTPException

from backend import web_calls as wc
from backend import web_private_room as room
from backend.codex_canary_controller import CodexCanaryController
from backend.tests import test_web_bubbles as base
from backend.tests import test_web_calls as calls

OFF = {"id": "", "state": "stopped"}
REPORT = {"count": 2, "main": OFF, "bed": OFF, "remaining": 0}
PLAY = {"main": ["piano", "2"], "bed": "rain", "minutes": 20, "loop": True}


def start(path, sid="s"):
    key = str(uuid.uuid4())
    wc.manage(
        path,
        {
            "action": "start",
            "session_id": sid,
            "key": key,
            "invite": 0,
            "scribe": False,
        },
    )
    return key


def collect(path, key, mid, sid="s"):
    return wc.manage(
        path, {"action": "sound", "session_id": sid, "key": key, "mid": mid}
    )


def frame(prompt, action=PLAY):
    token = re.search(r'"gt_sound":"([a-f0-9]+)"', prompt)[1]
    return (
        "试试这段吧。\n<gt-sound>"
        + json.dumps({"gt_sound": token, **action})
        + "</gt-sound>"
    )


def call(key, report=REPORT):
    return {
        "key": key,
        "cue": "typed",
        "cut": False,
        **({"scene": report} if report else {}),
    }


class API(unittest.IsolatedAsyncioTestCase):
    setUp = base.API.setUp
    asyncSetUp = base.API.asyncSetUp
    say = base.API.say

    async def send(self, key, report=REPORT):
        return await self.say(
            "陪我画一会儿", client_request_id=str(uuid.uuid4()), _call=call(key, report)
        )

    async def test_off_default_verified_delivery_no_replay(self):
        key = start(self.path)
        self.reply = lambda _: "听见啦。"
        await self.send(key, None)
        self.assertNotIn("gt_sound", str(self.calls))
        self.reply = frame
        m = await self.send(key)
        self.assertEqual(m["text"], "试试这段吧。")
        self.assertNotIn("gt-sound", str(self.events))
        self.assertNotIn(key, str(self.calls))
        with self.assertRaises(wc.el.VoiceError):
            collect(self.path, key, m["id"], "wrong")
        with self.assertRaises(wc.el.VoiceError):
            collect(self.path, str(uuid.uuid4()), m["id"])
        self.assertEqual(collect(self.path, key, m["id"])["command"], PLAY)
        self.assertIsNone(collect(self.path, key, m["id"])["command"])
        self.reply = lambda _: "好的。"
        await self.send(
            key, {**REPORT, "bed": {"id": "rain", "state": "paused"}, "remaining": 84}
        )
        self.assertIn("窗雨暂停", str(self.calls[-1]))
        self.assertIn("84", str(self.calls[-1]))
        await self.send(key, None)
        self.assertNotIn("gt_sound", str(self.calls[-1]))
        with room.transaction(self.path) as db:
            self.assertNotIn(
                "gt_sound",
                str([tuple(x) for x in db.execute("SELECT text,meta FROM messages")]),
            )
            self.assertFalse(db.execute("SELECT 1 FROM web_call_scene").fetchone())

    async def test_older_lease_and_incomplete_frame(self):
        key = start(self.path)
        with room.transaction(self.path) as db:
            db.execute("DROP TABLE web_call_scene")
        self.reply = lambda p: frame(p).replace("\n", "")
        reply = await self.send(key)
        self.assertEqual(reply["text"], "试试这段吧。")
        self.assertIsNone(collect(self.path, key, reply["id"])["command"])
        self.reply = frame
        reply = await self.send(key)
        self.assertEqual(collect(self.path, key, reply["id"])["command"], PLAY)

    async def test_reject_unavailable_track_invalid_ticket_and_replay(self):
        key = start(self.path)
        for cmd in (
            {"main": ["3"]},
            {"main": ["1", "1"]},
            {"url": "external"},
            {"loop": 1},
            {"minutes": 121},
            {"minutes": True},
            {"bed": "arbitrary"},
            {"gt_sound": "bad", "bed": "sea"},
        ):
            self.reply = lambda prompt, cmd=cmd: frame(prompt, cmd)
            m = await self.send(key)
            self.assertEqual(m["text"], "试试这段吧。")
            self.assertIsNone(collect(self.path, key, m["id"])["command"])
        self.reply = frame
        first = await self.send(key)
        other = await self.send(key)
        with self.assertRaises(wc.el.VoiceError):
            collect(self.path, key, first["id"])
        with patch.object(time, "time", return_value=time.time() + 20):
            self.assertIsNone(collect(self.path, key, other["id"])["command"])
        final = await self.send(key)
        wc.manage(self.path, {"action": "end", "key": key, "session_id": "s"})
        with self.assertRaises(wc.el.VoiceError):
            collect(self.path, key, final["id"])
        key = start(self.path)
        self.assertIsNone(collect(self.path, key, final["id"])["command"])

    async def test_delete_or_hangup_during_generation(self):
        key = start(self.path)
        self.reply = frame
        m = await self.send(key)
        with room.transaction(self.path) as db:
            db.execute("DELETE FROM messages WHERE id=?", (m["id"],))
        self.assertIsNone(collect(self.path, key, m["id"])["command"])

        def hangup(p):
            wc.manage(self.path, {"action": "end", "key": key, "session_id": "s"})
            return frame(p)

        self.reply = hangup
        self.assertEqual((await self.send(key))["text"], "试试这段吧。")
        with room.transaction(self.path) as db:
            self.assertFalse(db.execute("SELECT 1 FROM web_call_scene").fetchone())


class HTTP(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = calls.Calls.asyncSetUp
    do = calls.Calls.do
    start = calls.Calls.start
    meta = calls.Calls.meta

    async def test_owner_route_and_closed_report_schema(self):
        self.start()
        for data in (
            {"filename": "sample"},
            {"count": 13},
            {"remaining": -1},
            {"bed": {"id": "wind", "state": "maybe"}},
        ):
            meta = self.meta("你好")
            meta["_call"]["scene"] = {**REPORT, **data}
            with self.assertRaises(HTTPException):
                self.store.accept("s", "你好", meta)
        req = {"session_id": "s", "action": "sound", "key": self.key, "mid": 1}
        resp = await self.client.post("/app/calls", json=req)
        self.assertIsNone(resp.json()["command"])
        self.assertIn("no-store", resp.headers["cache-control"])
        self.assertEqual(
            (
                await self.client.post(
                    "/app/calls", headers={"authorization": "other"}, json=req
                )
            ).status_code,
            401,
        )


class Native(unittest.IsolatedAsyncioTestCase):
    setUp = base.Codex.setUp
    native_fixture = base.Codex.native_fixture
    start_web_chat = base.Codex.start_web_chat
    start_companion = base.Codex.start_companion

    async def test_native_one_call_and_followup_without_consent(self):
        sid = "call-native"
        key = start(self.relay, sid)
        prompts = []

        def respond(request, n, reply):
            prompt = str(request["input"])
            prompts.append(prompt)
            reply["phase"] = "final_answer"
            reply["content"][0]["text"] = frame(prompt) if n == 1 else "听见啦。"
            return reply

        foundation, _, send = await self.start_companion(sid, respond)
        admit = CodexCanaryController.admit_if_pinned

        def fixture(controller, **kwargs):
            mid = kwargs["canonical_message_id"]
            with room.transaction(self.relay) as db:
                meta = json.loads(
                    db.execute(
                        "SELECT meta FROM messages WHERE id=?", (mid,)
                    ).fetchone()[0]
                )
                meta.update(
                    client_request_id=str(uuid.uuid4()),
                    _call=call(key, REPORT if not prompts else None),
                )
                meta = wc.admit(db, sid, meta, kwargs["ingress_text"])
                db.execute(
                    "UPDATE messages SET meta=? WHERE id=?", (json.dumps(meta), mid)
                )
            return admit(controller, **kwargs)

        try:
            with patch.object(CodexCanaryController, "admit_if_pinned", fixture):
                await send("想听钢琴和雨声")
                with room.transaction(self.relay) as db:
                    m = db.execute(
                        "SELECT id,text FROM messages WHERE kind='reply' ORDER BY id DESC LIMIT 1"
                    ).fetchone()
                self.assertEqual(m["text"], "试试这段吧。")
                self.assertEqual(
                    collect(self.relay, key, m["id"], sid)["command"], PLAY
                )
                self.assertNotIn("gt-sound", str(self.runtime.progress.turns))
                await send("下一页")
                self.assertNotIn("gt_sound", prompts[-1])
                self.assertEqual(len(prompts), 2)
        finally:
            await foundation.close()
