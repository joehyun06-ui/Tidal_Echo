"""Synthetic Web messages and mock MP3; no live accounts or external services."""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend import api_web_generation as api
from backend import api_web_generation_relay, codex_canary_relay_integration
from backend import web_elevenlabs as el
from backend import web_session_context as context
from backend import web_voice_reply as vr
from backend.tests.test_web_elevenlabs import CFG, KEY

URL = "/app/elevenlabs"
SOUND = b"ID3" + b"\xff" * 48000


class VoiceReply(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "relay.db"
        self.store = api.Store(self.path)
        self.store.initialize()
        with self.store.db() as db:
            db.execute(
                "CREATE TABLE messages(id INTEGER PRIMARY KEY, ts TEXT, direction TEXT, kind TEXT, text TEXT, meta TEXT)"
            )

        def auth(req):
            if req.headers.get("authorization") != "Bearer test-only":
                raise HTTPException(401)

        self.relay = SimpleNamespace(
            app=FastAPI(),
            DB_PATH=self.path,
            check_auth=auth,
            telegram_completion_for=lambda msg: None,
            _forward_to_loop_sync=None,
            dispatch_human_message=None,
            now_iso=lambda: "2026-12-18T02:00:00Z",
            DEPLOYMENT=SimpleNamespace(sqlite_busy_timeout_seconds=3),
        )
        codex_canary_relay_integration.install(self.relay)
        api_web_generation_relay.install(self.relay)
        el.install(self.relay)
        self.client = self.enterContext(TestClient(self.relay.app))
        self.client.headers.update({"authorization": "Bearer test-only"})
        self.rev = 0
        self.calls = []
        self.enterContext(patch.object(el, "verify"))
        self.tts = self.enterContext(patch.object(el, "synthesize", self.speak))

    async def speak(self, key, profile, text):
        self.calls.append((key, profile, text))
        return SOUND

    def change(self, action, status=200, **kwargs):
        r = self.client.post(
            URL, json={"action": action, "revision": self.rev, **kwargs}
        )
        self.assertEqual(r.status_code, status, r.text[:120])
        if status == 200:
            self.rev += 1
            self.assertEqual(r.json()["revision"], self.rev)
        return r.json()

    def enable(self):
        self.assertFalse(self.change("connect", key=KEY)["chat_enabled"])
        self.change("save", profile=CFG)
        self.assertFalse(self.change("enable_chat", enabled=True)["enabled"])

    def message(self, text="我想听语音", sid="s", **extra):
        meta = {
            "api_session": sid,
            "source": "relay",
            "channel": "web",
            **extra,
            context.META_KEY: context.snapshot(self.path, sid, text=text),
        }
        if sid == "c":
            with self.store.db() as db:
                mid = db.execute(
                    "INSERT INTO messages VALUES(NULL,?,'in','user',?,?)",
                    (self.relay.now_iso(), text, json.dumps(meta)),
                ).lastrowid
        else:
            mid = self.store.accept(sid, text, meta)["id"]
        return mid, meta

    def complete(self, mid, sid="s", text="我在。慢慢说。", status="completed"):
        provider = "codex" if sid == "c" else "api"
        meta = {
            "api_session": sid,
            "source": provider + "_generation",
            "provider": provider,
            "channel": "web",
            "generation_id": f"{provider}-gen-{mid}",
            "finish_reason": status,
            "reply_to": str(mid),
        }
        if provider == "api":
            self.store.finish(sid, mid, status=status, text=text)
        else:
            meta.update(
                codex_callback_identity=f"identity-{mid}",
                client_message_id=f"client-{mid}",
            )
        return self.relay.telegram_completion_for(
            {"kind": "reply", "text": text, "meta": meta}
        )

    def fetch(self, mid, sid="s", action="status", code=200, **kw):
        result = self.client.post(
            URL + "/voice",
            json={"action": action, "session_id": sid, "message_id": mid, **kw},
        )
        self.assertEqual(result.status_code, code)
        self.assertIn("no-store", result.headers["cache-control"])
        self.assertNotIn(KEY.encode(), result.content)
        return (
            result.content
            if result.headers["content-type"] == "audio/mpeg"
            else result.json()
        )

    async def wait(self):
        if vr._tasks:
            await asyncio.gather(*vr._tasks)

    def test_requests_not_examples_negations_or_discussions(self):
        for text in (
            "我想听语音",
            "哥哥我想听你发语音",
            "给我发个语音听听",
            "我想听英文语音",
            "发语音给我听",
            "用语音说一句英文",
            "用英语给我发条语音",
            "给我发一条英文语音吧",
            "我想听语音呀🥺",
            "哥哥，给我发条语音吧",
            "你能不能发条语音",
            "发条语音说晚安",
            "我想听你的声音",
            "语音回我",
            "用语音回复我，好不好？",
            "可以给我发一条语音吗",
            "想听语音，哄哄我",
            "你下一条回复就发语音条给我",
            "我睡不着，发语音吧",
            "Can you send me a voice note?",
            "I want to hear your voice.",
        ):
            self.assertTrue(vr.requested(text), text)
        for text in (
            "不要语音",
            "你能发语音吗？",
            "你会发语音吗",
            "你现在可以发语音了吗",
            "归汀有没有其他语音触发方式",
            "你检查一下有没有语音生成和发送工具",
            "我想听语音，开关在哪",
            "我想听语音，怎么开启",
            "我想听语音，先别发",
            "我想听语音，看看你有没有工具",
            "我想听语音，能不能先别说话",
            "不用语音回我",
            "我不想听语音",
            "“我想听语音”是什么意思",
            "你能教我怎么发语音吗",
            "我说我想听语音的时候",
            "比如，我想听语音",
            "我想听语音，算了",
            "我在听语音",
            "如果我想听语音，怎么弄",
            "翻译：用语音回我",
            "我想听语音，不要了",
            "给我发语音的功能坏了",
            None,
            "Don't send a voice note.",
        ):
            self.assertFalse(vr.requested(text), text)

    async def test_both_actual_completions_only_next_turn_and_encrypted_replay(self):
        self.enable()
        for sid in ("s", "c"):
            mid, meta = self.message(sid=sid)
            self.assertIn(vr.HINT, context.prompt(meta))
            done = self.complete(mid, sid)
            reply = done["message"]
            self.assertGreater(reply["meta"]["voice_reply"], 0)
            self.assertTrue(self.complete(mid, sid)["duplicate"])
            await asyncio.gather(self.wait(), vr.produce(self.path, reply["id"], sid))
            self.assertEqual(
                self.fetch(reply["id"], sid),
                {"ok": True, "seconds": 3, "status": "ready"},
            )
            for _ in range(2):
                self.assertEqual(self.fetch(reply["id"], sid, "play"), SOUND)
            self.fetch(reply["id"], "other", "play", 404)
            self.fetch(mid, sid, "play", 404)
            self.fetch(reply["id"], sid, "play", 400, text="do not synthesize")
            next_mid, normal = self.message("晚安", sid)
            self.assertNotIn(vr.HINT, context.prompt(normal))
            self.assertNotIn(
                "voice_reply", self.complete(next_mid, sid)["message"]["meta"]
            )
        await self.wait()
        self.assertEqual(self.calls, [(KEY, {**CFG, "model_id": "eleven_v4"}, "[gently reassuring] 我在。慢慢说。")] * 2)
        self.assertNotIn(SOUND[:1024], self.path.read_bytes())

    async def test_existing_connection_stays_off_and_disables_means_no_relay(self):
        self.change("connect", key=KEY)
        self.change("enable_chat", 409, enabled=True)
        self.change("save", profile=CFG)
        self.change("enable", enabled=True)
        with self.store.db() as db:
            db.execute("ALTER TABLE web_elevenlabs DROP COLUMN chat_enabled")
        self.assertFalse(self.client.get(URL).json()["chat_enabled"])
        mid, meta = self.message()
        self.assertNotIn(vr.HINT, context.prompt(meta))
        self.change("enable_chat", enabled=True)
        self.assertNotIn("voice_reply", self.complete(mid)["message"]["meta"])
        second, _ = self.message()
        self.change("enable_chat", enabled=False)
        self.assertNotIn("voice_reply", self.complete(second)["message"]["meta"])
        self.fetch(mid, code=403)
        self.client.headers.pop("authorization")
        self.fetch(mid, code=401)
        await self.wait()
        self.assertFalse(self.calls)

    def test_note_placement_is_bounded_and_conservative(self):
        place = vr.web_voice_scene.placement
        self.assertEqual(place("请在右耳轻声说", "Good night."),
                         {"kind": "sleep", "side": "right"})
        self.assertEqual(place("在左耳说", "I will whisper in your right ear.")["side"], "left")
        self.assertEqual(place("绕到另一只耳朵，退开", "Listen."),
                         {"kind": "around", "side": "auto", "away": True})
        self.assertEqual(place("用语音回我", "我从身后抱紧你。"),
                         {"kind": "behind", "side": "auto", "effect": "cloth"})
        self.assertEqual(place("用语音回我", "我给你一个晚安吻。")["effect"], "kiss")
        self.assertNotIn("effect", place("用语音回我", "亲你一下。"))
        for line in ("早安。", "不要靠近。", "别亲你一下。", "Would you like a kiss?",
                     "I will never kiss you.", "I won't kiss you.", "左耳疼吗？",
                     "“抱紧你”是什么意思？", "[右耳] hello"):
            self.assertIsNone(place("给我发语音", line))
        self.assertIsNone(place("原样读", "Good night."))

    async def test_saved_notes_expose_only_enum_hints_on_authenticated_status(self):
        self.enable()
        for sid, body, kind, side in (("s", "I will hold you close.", "hug", "auto"),
                                      ("c", "Close your eyes.", "sleep", "left")):
            question = "用语音回我，今晚的示例" if sid == "s" else "给我发语音，在左耳说"
            parent, _ = self.message(question, sid)
            reply = self.complete(parent, sid, body)["message"]
            await self.wait()
            count = len(self.calls)
            mid = reply["id"]
            view = self.fetch(mid, sid)
            self.assertEqual((view["scene"]["kind"], view["scene"]["side"]), (kind, side))
            self.assertNotIn("scene", reply["meta"])
            self.assertNotIn(body, str(view))
            self.assertNotIn("今晚的示例", str(view))
            self.assertEqual(self.fetch(mid, sid), view)
            self.assertEqual(self.fetch(mid, sid, "play"), SOUND)
            self.fetch(mid, "wrong-session", code=404)
            self.fetch(mid, sid, code=400, scene={"kind": "close"})
            self.assertEqual(len(self.calls), count)
        self.assertEqual(len(self.calls), 2)

    async def test_one_voice_note_uses_original_language_and_replays_locally(self):
        self.enable()
        cfg = {**CFG, "voice_en": "ExampleEnglish0001", "voice_zh": "ExampleChinese0002"}
        self.change("save", profile=cfg)
        for sid, text, voice in (("s", "Hey, 团团. It is time to go.", "voice_en"),
                                 ("c", "今天一起出门，今天一起出门，怎么样？", "voice_zh")):
            parent, _ = self.message("我想听语音", sid)
            reply = self.complete(parent, sid, text)["message"]
            await self.wait()
            self.assertEqual(reply["text"], text)
            self.assertEqual(self.calls[-1][1], {**CFG, "voice_id": cfg[voice], "model_id": "eleven_v4"})
            self.assertNotIn("出门，今天", self.calls[-1][2])
            self.assertEqual(self.fetch(reply["id"], sid, "play"), SOUND)
        self.assertEqual(len(self.calls), 2)

    async def test_v4_only_speaks_the_private_copy_for_both_providers(self):
        self.enable()
        cfg = {**CFG, "model_id": "eleven_v4"}
        text = "Really? You’re still awake?"
        script = "[amused] Really? ... You’re still awake? [small chuckle]"
        for sid in ("s", "c"):
            if sid == "c":
                self.change("save", profile={**CFG, "model_id": "eleven_flash_v2_5"})
            saved = self.client.get(URL).json()
            self.assertEqual(saved["chat_model_id"], "eleven_v4")
            self.assertEqual(saved["profile"]["model_id"], "eleven_flash_v2_5" if sid == "c" else "eleven_multilingual_v2")
            mid, meta = self.message("我想听语音，sensitive-demo", sid)
            reply = self.complete(mid, sid, text)["message"]
            self.assertTrue(self.complete(mid, sid, text)["duplicate"])
            self.assertEqual(reply["text"], text)
            await self.wait()
            self.assertEqual(self.calls[-1], (KEY, cfg, script))
            self.assertEqual(self.client.get(URL).json(), saved)
            self.assertNotIn("quietly amused", context.prompt(meta))
            self.assertNotIn("small chuckle", json.dumps(reply))
            self.assertNotIn("small chuckle", str(self.fetch(reply["id"], sid)))
            self.assertEqual(self.fetch(reply["id"], sid, "play"), SOUND)
            with self.store.db() as db:
                self.assertEqual(db.execute("SELECT text FROM messages WHERE id=?", (reply["id"],)).fetchone()[0], text)
                self.assertNotIn("quietly amused", "".join(db.iterdump()))
        self.assertEqual(len(self.calls), 2)

    async def test_v4_voice_cues_use_fixed_directions_not_raw_requests(self):
        self.enable()
        self.change("save", profile={**CFG, "model_id":"eleven_v4"})
        prompt = "我想听语音，小声说，private-42 [shouting]"
        mid, _ = self.message(prompt, "c")
        self.complete(mid, "c", "Come closer.")
        await self.wait()
        self.assertEqual(self.calls[0][2], "[in a low, intimate voice] Come closer.")
        self.assertNotIn("private-42", self.calls[0][2])

    async def test_filtered_text_interruption_and_copies_remain_text(self):
        self.enable()
        for extra in (
            {"private": True},
            {"branch_origin": {"id": "s"}},
            {"version_copy": True},
        ):
            source, _ = self.message(**extra)
            self.assertNotIn("voice_reply", self.complete(source)["message"]["meta"])
        for text in ("长" * 501, "https://example.com/", "<gt-private>secret"):
            source, _ = self.message()
            self.assertEqual(
                self.complete(source, text=text)["message"]["meta"]["voice_reply"], -1
            )
        source, _ = self.message()
        self.assertNotIn(
            "voice_reply",
            self.complete(source, status="interrupted")["message"]["meta"],
        )
        await self.wait()
        self.assertFalse(self.calls)

    async def test_uncertain_delivery_is_not_retried(self):
        self.enable()
        mid, _ = self.message()
        with patch.object(
            el, "synthesize", side_effect=httpx.ReadTimeout("no response")
        ) as tts:
            reply = self.complete(mid)["message"]["id"]
            await self.wait()
            await vr.produce(self.path, reply, "s")
            self.assertEqual(self.fetch(reply)["status"], "failed")
            self.fetch(reply, action="play", code=409)
            self.assertEqual(tts.await_count, 1)

    async def test_capability_question_is_text_and_legacy_clip_still_plays(self):
        self.enable()
        mid, _ = self.message("你能发语音吗？")
        api_input = SimpleNamespace(
            RELAY_DB=self.path,
            build_ingest_messages=lambda text, **kw: [{"role": "user", "content": text}],
        )
        messages = api.input_messages(api_input, "s", mid, "你能发语音吗？")
        self.assertIn("本轮文字", messages[-2]["content"])
        self.assertNotIn(KEY, str(messages))
        self.assertNotIn("voice_reply", self.complete(mid)["message"]["meta"])
        await self.wait()
        self.assertFalse(self.calls)

        # A pre-fix release allowed that question to produce a saved clip.
        with patch.object(vr, "requested", return_value=True):
            prior, _ = self.message("你能发语音吗？")
            old = self.complete(prior)["message"]["id"]
            await self.wait()
        self.assertEqual(self.fetch(old, action="play"), SOUND)
        await vr.produce(self.path, old, "s")
        self.assertEqual(len(self.calls), 1)

    async def test_delivery_state_is_bound_to_canonical_turn(self):
        self.enable()
        mid, _ = self.message("我想听语音", "c")
        self.assertEqual(vr.delivery_mode(self.path, "c", mid), "voice")
        self.assertIsNone(vr.delivery_mode(self.path, "other", mid))
        for flag in ("private", "whisper", "version_copy", "branch_origin", "web_deleted"):
            private, _ = self.message("我想听语音", "c", **{flag: True})
            self.assertIsNone(vr.delivery_mode(self.path, "c", private))
        self.change("enable_chat", enabled=False)
        self.assertEqual(vr.delivery_mode(self.path, "c", mid), "off")
        self.change("enable_chat", enabled=True)
        self.assertEqual(vr.delivery_mode(self.path, "c", mid), "text")
        self.assertFalse(self.calls)

    async def test_reconnect_does_not_offer_deleted_audio_as_pending(self):
        self.enable()
        source, _ = self.message()
        reply = self.complete(source)["message"]["id"]
        await self.wait()
        self.change("enable_chat", enabled=False)
        self.change("enable_chat", enabled=True)
        self.assertEqual(self.fetch(reply, action="play"), SOUND)
        self.change("disconnect")
        self.enable()
        self.fetch(reply, code=404)
        self.fetch(reply, action="play", code=404)
        await vr.produce(self.path, reply, "s")
        self.assertEqual(len(self.calls), 1)

    async def test_midflight_revoke_and_deletion(self):
        self.enable()
        started = asyncio.Event()
        done = asyncio.Event()

        async def hold(*args):
            started.set()
            await done.wait()
            return SOUND

        mid, _ = self.message()
        with patch.object(el, "synthesize", hold):
            reply = self.complete(mid)["message"]["id"]
            await asyncio.wait_for(started.wait(), 3)
            self.assertEqual(self.fetch(reply)["status"], "pending")
            self.change("enable_chat", enabled=False)
            done.set()
            await self.wait()
        self.change("enable_chat", enabled=True)
        self.assertEqual(self.fetch(reply)["status"], "failed")
        for op in (
            "UPDATE messages SET meta=json_set(meta,'$.web_deleted',1) WHERE id=?",
            "DELETE FROM messages WHERE id=?",
            "UPDATE messages SET kind='deleted',text='' WHERE id=?",
            "disconnect",
        ):
            mid, _ = self.message()
            reply = self.complete(mid)["message"]["id"]
            await self.wait()
            self.assertEqual(self.fetch(reply, action="play"), SOUND)
            if op == "disconnect":
                self.change("disconnect")
                self.fetch(reply, action="play", code=403)
            else:
                with self.store.db() as db:
                    db.execute(op, (reply,))
                self.fetch(reply, action="play", code=404)
            with self.store.db() as db:
                self.assertIsNone(
                    db.execute(
                        "SELECT clip FROM web_voice_clips WHERE mid=?", (reply,)
                    ).fetchone()
                )
