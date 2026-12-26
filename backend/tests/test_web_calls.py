"""Disposable DB + fake providers, no billable audio."""
import asyncio
from contextlib import closing
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch, AsyncMock
import uuid
import wave

from fastapi import FastAPI, HTTPException
import httpx
from backend import web_calls as wc, web_elevenlabs as el, web_session_context as ctx
from backend import codex_web_completion, web_model_routing
from backend.api_web_generation import Store


def uid():
    return str(uuid.uuid4())


def wav():
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setparams((1, 2, 16000, 0, "NONE", ""))
        w.writeframes(bytes(5000))
    return buf.getvalue()


class Calls(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "relay.db"
        with closing(el.database(self.path)) as db, db:
            db.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY,ts TEXT,direction TEXT,kind TEXT,text TEXT,meta TEXT)")
        self.store = Store(self.path)
        self.store.initialize()
        token = el.cipher(el.key_file(self.path), create=True).encrypt(b"fake-profile-credential")
        el.save(self.path, el.current(self.path), token=token, config=json.dumps(
            {**el.DEFAULT, "voice_id":"saved_unless_id"}))
        el.save(self.path, el.current(self.path), chat_enabled=1)
        self.key = uid()
        self.tts = AsyncMock(return_value=b"ID3"+bytes(64))
        mock = patch.object(el, "synthesize", self.tts)
        mock.start()
        self.addCleanup(mock.stop)
        def auth(request):
            if request.headers["authorization"] != "Bearer test":
                raise HTTPException(401)
        self.app = FastAPI()
        wc.install(SimpleNamespace(app=self.app, DB_PATH=self.path, check_auth=auth,
                   loop_json=lambda _: {"sessions":[dict(id="s", provider="api")]}))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),
            base_url="https://local", headers={"Authorization":"Bearer test"})
        self.addAsyncCleanup(self.client.aclose)

    def do(self, action, **kwargs):
        return wc.manage(self.path, dict(session_id="s",action=action,**kwargs))

    def start(self, invite=0, scribe=False):
        return self.do("start", key=self.key, invite=invite, scribe=scribe)

    def meta(self, text):
        return dict(source="relay", channel="web", api_session="s", attachments=[],
                    client_request_id=uid(), web_context_v1=ctx.snapshot(self.path, "s", text=text, defer_documents=True),
                    _call=dict(key=self.key, cue="soft", cut=False))

    def ask(self, reply="我在听。", status="completed", cue="soft"):
        text = "给我发语音"
        meta=self.meta(text)
        meta["_call"]["cue"]=cue
        row = self.store.accept("s", text, meta)
        self.assertNotIn(self.key, json.dumps(row))
        self.assertNotIn("voice_request", row["meta"]["web_context_v1"])
        self.assertIn(wc.HINT, ctx.prompt_parts(row["meta"], self.path)[1])
        self.store.claim("s", row["id"], text)
        self.store.finish("s", row["id"], status=status, text=reply)
        return self.store.get("s", row["id"])["reply_id"]

    def audio(self, mid, **extra):
        return wc.speak(self.path, {**dict(action="speak",session_id="s",key=self.key,mid=mid,part=0),**extra})

    def wake(self, sid="s", **extra):
        with closing(el.database(self.path)) as db, db:
            payload = dict(api_session=sid,source="autonomous_wake",autonomous=True,autonomous_wake_run_id=uid())
            payload.update(extra)
            return db.execute("INSERT INTO messages(ts,direction,kind,text,meta) VALUES(?,'out','reply','周末好',?)",
                              (datetime.now(timezone.utc).isoformat(),json.dumps(payload))).lastrowid

    async def test_spoken_language_is_per_group_and_never_supplied_by_client(self):
        config = {**el.DEFAULT, "voice_id":"ExampleAudition0001",
                  "voice_en":"ExampleEnglish0002", "voice_zh":"ExampleChinese0003"}
        el.save(self.path, el.current(self.path), config=json.dumps(config))
        self.start()
        first = "Come here, 团团. Walk with me a little longer."
        last = "我们可以再去看看远处的灯。"
        mid = self.ask(first + " " + last, cue="plain")
        self.assertEqual((await self.audio(mid))[1], 1)
        self.assertEqual((await self.audio(mid, part=1))[1], 0)
        self.assertEqual(self.tts.await_count, 2)
        for req, slot, body in zip(self.tts.await_args_list, ("voice_en", "voice_zh"), (first, last)):
            _, cfg, script = req.args
            self.assertEqual(cfg["voice_id"], config[slot])
            self.assertEqual(cfg["model_id"], el.performance.MODEL)
            self.assertEqual(cfg.keys(), el.DEFAULT.keys())
            expected = body.replace(". Walk", ". [soft inhale] Walk")
            self.assertEqual(script, "[warm, low] " + expected)
        with self.assertRaises(el.VoiceError):
            await self.audio(mid, part=2)
        self.assertEqual(self.tts.await_count, 2)

    async def test_real_api_materialization_order_once_and_no_replay(self):
        self.start()
        mid = self.ask("这几句话我都听见了。" * 8)
        with self.assertRaises(el.VoiceError):
            await self.audio(mid,part=1)
        a, b = await asyncio.gather(self.audio(mid),self.audio(mid),return_exceptions=True)
        self.assertEqual(sum(isinstance(x,el.VoiceError) for x in (a,b)),1)
        self.assertEqual(self.tts.await_count,1)
        self.assertEqual(self.tts.await_args.args[1]["voice_id"],"saved_unless_id")
        self.assertEqual(self.tts.await_args.args[1]["model_id"],el.performance.MODEL)
        self.assertIn("low,", self.tts.await_args.args[2])
        self.assertEqual((await self.audio(mid,part=1))[1],1)
        self.do("end",key=self.key)
        with self.assertRaises(el.VoiceError):
            await self.audio(mid,part=2)
        self.assertEqual(self.tts.await_count,2)

    async def test_manual_whisper_is_turn_scoped_and_keeps_voice(self):
        self.start()
        await self.audio(self.ask(cue="whisper"))
        self.assertIn("low,", self.tts.await_args.args[2])
        self.assertEqual(self.tts.await_args.args[1]["voice_id"],"saved_unless_id")
        await self.audio(self.ask(cue="plain"))
        self.assertNotIn("low,", self.tts.await_args.args[2])
        self.assertEqual(self.tts.await_count,2)

    async def test_codex_record_and_no_contamination(self):
        self.start()
        meta = self.meta("嗯")
        with closing(el.database(self.path)) as db,db:
            db.execute("BEGIN IMMEDIATE")
            source = web_model_routing.attach(db,"s","嗯",meta,"codex")
            mid = db.execute("INSERT INTO messages(direction,kind,text,meta) VALUES('in','user','嗯',?)",
                             (json.dumps(source),)).lastrowid
        self.assertNotIn(self.key,json.dumps(source))
        done = codex_web_completion.complete_codex_web_generation(self.path,callback_identity="codex-callback-1",
                generation_id=f"codex-gen-{mid}",client_message_id="codex-client-1",api_session="s",
                reply_to=mid,text="在呢。",ts="2026-12-25T12:00:00Z")["message"]
        self.assertNotIn("voice_reply",done["meta"])
        self.assertEqual((await self.audio(done["id"]))[1],0)
        self.assertNotIn(wc.HINT,ctx.prompt_parts({"web_context_v1":ctx.snapshot(self.path,"s",text="普通文字")})[1])

    async def test_unrelated_deleted_or_revoked(self):
        self.start()
        old = self.ask()
        current = self.ask()
        with self.assertRaises(el.VoiceError):
            await self.audio(old)
        with self.assertRaises(el.VoiceError):
            await self.audio(current,session_id="other")
        with closing(el.database(self.path)) as db, db:
            db.execute("DELETE FROM messages WHERE id=?", (current,))
        with self.assertRaises(el.VoiceError):
            await self.audio(current)
        last = self.ask()
        el.save(self.path,el.current(self.path),chat_enabled=0)
        with self.assertRaises(el.VoiceError):
            await self.audio(last)
        self.tts.assert_not_called()

    async def test_admission_and_lease(self):
        self.start()
        with self.assertRaises(el.VoiceError):
            self.do("start",key=uid(),invite=0,scribe=False)
        for change in (dict(key=uid()),dict(cue="injected"),dict(cut=1)):
            m=self.meta("测试")
            m["_call"].update(change)
            with self.assertRaises(HTTPException):
                self.store.accept("s","测试",m)
        mid=self.ask()
        with closing(el.database(self.path)) as db,db:
            db.execute("UPDATE web_calls SET seen=seen-100, started=started-120")
        with self.assertRaises(el.VoiceError):
            await self.audio(mid)
        self.assertIsNotNone(self.do("info")["last"])
        self.tts.assert_not_called()

    async def test_lost_hangup_can_be_released_without_replaying_or_revealing_the_call(self):
        self.start()
        prior = self.do("info")["ongoing"]
        self.assertEqual(set(prior), {"ticket", "remaining", "same_session"})
        self.assertTrue(prior["same_session"])
        self.assertTrue(0 < prior["remaining"] <= wc.LEASE_SECONDS)
        self.assertNotIn(self.key, json.dumps(prior))
        self.assertNotEqual(prior["ticket"], wc.digest(self.key))
        req = dict(action="release", session_id="s", ticket=prior["ticket"])
        for body, headers, status in [
            (req, {"Authorization": "Bearer wrong"}, 401),
            ({**req, "ticket": "x"}, {}, 400),
            ({**req, "session_id": "missing"}, {}, 404),
            ({**req, "ticket": "a"*64}, {}, 409),
        ]:
            self.assertEqual((await self.client.post("/app/calls", json=body, headers=headers)).status_code, status)
        self.assertEqual(self.do("info")["ongoing"]["ticket"], prior["ticket"])
        response = await self.client.post("/app/calls", json=req)
        self.assertIsNone(response.json()["ongoing"])
        self.assertIsNotNone(response.json()["last"])
        self.assertIn("no-store", response.headers["cache-control"])
        new = uid()
        self.do("start", key=new, scribe=False, invite=0)
        self.assertEqual((await self.client.post("/app/calls", json=req)).status_code, 409)
        for op in ("end", "ping"):
            with self.assertRaises(el.VoiceError):
                self.do(op, key=self.key)
        self.assertTrue(self.do("ping", key=new)["ok"])
        with closing(el.database(self.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 0)
        self.tts.assert_not_called()

    async def test_release_cannot_follow_a_new_heartbeat_or_move_between_dialogs(self):
        self.start()
        with closing(el.database(self.path)) as db,db:
            db.execute("UPDATE web_calls SET started=started-40,seen=seen-35")
        older = self.do("info")["ongoing"]
        self.assertLessEqual(older["remaining"], wc.LEASE_SECONDS-35)
        self.do("ping", key=self.key)
        with self.assertRaises(el.VoiceError) as changed:
            self.do("release", ticket=older["ticket"])
        self.assertEqual(changed.exception.code, "call_changed")
        other = wc.manage(self.path, dict(action="info", session_id="other"))["ongoing"]
        self.assertFalse(other["same_session"])
        with self.assertRaises(el.VoiceError):
            self.do("release", ticket=other["ticket"])
        self.assertTrue(self.do("ping", key=self.key)["ok"])
        with closing(el.database(self.path)) as db,db:
            db.execute("UPDATE web_calls SET started=started-120,seen=seen-100")
        self.assertIsNone(self.do("info")["ongoing"])
        self.assertIsNone(self.do("release", ticket=older["ticket"])["ongoing"])

    async def test_no_speech_for_interrupted_text_or_failed_retries(self):
        self.start()
        for mid in (self.ask("内容","interrupted"),self.ask("https://example.org")):
            with self.assertRaises(el.VoiceError):
                await self.audio(mid)
        self.tts.assert_not_called()
        mid=self.ask()
        self.tts.side_effect=TimeoutError
        with self.assertRaises(TimeoutError):
            await self.audio(mid)
        with self.assertRaises(el.VoiceError):
            await self.audio(mid)
        self.tts.assert_awaited_once()

    async def test_incoming_opt_in_missed_voicemail_and_cleanup(self):
        self.wake()
        self.assertEqual(self.do("info")["entries"],[])
        self.do("incoming",enabled=True)
        self.wake("other")
        self.wake(private=True)
        self.assertEqual(self.do("info")["entries"],[])
        mid=self.wake()
        self.assertEqual(self.do("info")["entries"][0]["mid"],mid)
        self.tts.assert_not_called()
        with closing(el.database(self.path)) as db,db:
            db.execute("UPDATE web_call_invites SET stamp=stamp-46")
        self.assertEqual(self.do("info")["entries"][0]["left"],0)
        with self.assertRaises(el.VoiceError):
            self.start(mid)
        data=dict(action="voicemail",mid=mid,session_id="s")
        a=await wc.speak(self.path,data)
        self.assertTrue(self.do("info")["entries"][0]["saved"])
        self.assertEqual(a,await wc.speak(self.path,data))
        self.tts.assert_awaited_once()
        with closing(el.database(self.path)) as db,db:
            self.assertNotIn(a[0],db.execute("SELECT clip FROM web_call_invites").fetchone()[0])
            db.execute("DELETE FROM messages WHERE id=?", (mid,))
        self.assertEqual(self.do("info")["entries"],[])

    async def test_voicemail_timeout_is_not_a_saved_clip(self):
        self.do("incoming",enabled=True)
        mid=self.wake()
        self.do("info")
        with closing(el.database(self.path)) as db,db:
            db.execute("UPDATE web_call_invites SET stamp=stamp-46")
        self.assertFalse(self.do("info")["entries"][0]["attempted"])
        self.tts.side_effect=TimeoutError
        data=dict(action="voicemail",mid=mid,session_id="s")
        with self.assertRaises(TimeoutError):
            await wc.speak(self.path,data)
        item=self.do("info")["entries"][0]
        self.assertTrue(item["attempted"])
        self.assertFalse(item["saved"])
        with self.assertRaises(el.VoiceError):
            await wc.speak(self.path,data)
        self.tts.assert_awaited_once()

    async def test_accept_and_decline(self):
        for accept in (False,True):
            self.do("incoming",enabled=True)
            mid=self.wake()
            self.do("info")
            if accept:
                self.start(mid)
                self.assertEqual((await self.audio(mid))[1],0)
            else:
                self.do("decline",mid=mid)
                with self.assertRaises(el.VoiceError):
                    self.start(mid)
                with closing(el.database(self.path)) as db, db:
                    db.execute("UPDATE web_call_invites SET stamp=stamp-1000")
        self.tts.assert_awaited_once()

    async def test_http_auth_bounds_and_private_headers(self):
        body=dict(action="info",session_id="s")
        endpoint="/app/calls"
        for url,headers in [(endpoint+"?token=test",{}),(endpoint,{"Authorization":"Bearer nope"})]:
            response=await self.client.post(url,headers=headers,json=body)
            self.assertIn(response.status_code,(400,401))
        self.assertEqual((await self.client.post(endpoint,json={**body,"text":"x"})).status_code,400)
        self.assertEqual((await self.client.post(endpoint,json=dict(body,session_id="other"))).status_code,404)
        self.start()
        result=await self.client.post(endpoint,json=dict(body,action="speak",mid=self.ask(),key=self.key,part=0))
        self.assertEqual(result.status_code,200)
        self.assertIn("no-store",result.headers["cache-control"])
        self.assertEqual(result.headers["x-gt-remaining"],"0")
        self.assertEqual(result.headers["content-type"],"audio/mpeg")

    async def test_cloud_stt_is_explicit_bounded_and_never_persisted(self):
        self.start()
        async def upload(sound):
            return await self.client.post("/app/calls/transcribe",data=dict(key=self.key,session_id="s"),
                        files={"audio":("speech.wav",sound,"audio/wav")})
        with patch.object(wc.httpx,"AsyncClient") as client:
            upstream=client.return_value.__aenter__.return_value.post
            upstream.return_value=httpx.Response(200,json={"text":"测试转写"})
            self.assertEqual((await upload(wav())).status_code,403)
            self.do("end",key=self.key)
            self.key=uid()
            self.start(scribe=True)
            self.assertEqual((await upload(b"not audio")).status_code,400)
            self.assertEqual((await upload(wav())).json()["text"],"测试转写")
            upstream.assert_awaited_once()
        with closing(el.database(self.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM messages").fetchone()[0],0)
