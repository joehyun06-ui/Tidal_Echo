"""Web calls reuse live Web sessions. No background inference, ambient TTS or new credentials."""
import asyncio
from contextlib import closing, contextmanager
from datetime import datetime
import hashlib
import io
import json
import re
import sqlite3
import time
import wave

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, Response

from . import web_elevenlabs as el, web_voice_performance as performance, web_voice_reply as voice
from .codex_generation_progress import safe_id
from .web_relationship_routes import body_of
from .web_session_context import ContextError
from . import web_overnight as night

LEASE_SECONDS = 95
RING_SECONDS = 45
MAX_SECONDS = 4 * 3600
HINT = ("仅此轮在归汀网页电话里。用对话里原有的口吻和语言直接说，一次一到三句，"
        "尽量在 100 字内。不要写动作旁白、格式、标签、表情包或链接。对方说安静陪伴时简短回应即可。"
        "只看实际收到的内容，不假装听见别的声音。下一轮没有通话提示就恢复普通聊天。")
CUES = {
    "plain": "", "soft": "对方在轻声说话，可以放轻声音。",
    "whisper": "对方开启了耳语，请用低声轻柔的语气回答。",
    "noise": "周围可能有背景声，听不清时可简短确认。", "typed": "这句是对方打的字。",
}
KEY = re.compile(r"[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}")
ACTIONS = {
    **night.ACTIONS,
    "info": (), "incoming": ("enabled",), "decline": ("mid",), "release": ("ticket",),
    "start": ("key", "invite", "scribe"), "ping": ("key",), "end": ("key",),
    "sound": ("key", "mid"), "speak": ("key", "mid", "part"), "voicemail": ("mid",),
}


def check(value, code="invalid", status=400):
    if not value:
        raise el.VoiceError(code, status)


def digest(key):
    check(isinstance(key, str) and KEY.fullmatch(key))
    return hashlib.sha256(key.encode()).hexdigest()


def validate(sid, data):
    check(safe_id(sid) and isinstance(data, dict))
    op = data.get("action")
    check(isinstance(op, str) and op in ACTIONS and data.keys() == {"session_id", "action", *ACTIONS[op]})
    if "key" in data:
        digest(data["key"])
    if "ticket" in data:
        check(isinstance(data["ticket"], str) and re.fullmatch(r"[a-f0-9]{64}", data["ticket"]))
    for name in ("mid", "invite", "part"):
        if name in data:
            check(type(data[name]) is int and (1 if name == "mid" else 0) <= data[name] < 2**53)
    for name in ("scribe", "enabled"):
        if name in data:
            check(type(data[name]) is bool)
    return op


def schema(db):
    from . import call_scene
    # Keep only identifiers and timing here. Source text follows the normal message lifecycle.
    db.execute("""CREATE TABLE IF NOT EXISTS web_calls(
        k TEXT PRIMARY KEY, sid TEXT NOT NULL, rev INTEGER NOT NULL, started INTEGER NOT NULL,
        seen INTEGER NOT NULL, ended INTEGER, invite INTEGER NOT NULL, scribe INTEGER NOT NULL,
        last_stt INTEGER DEFAULT 0, last_request TEXT, part INTEGER DEFAULT 0, answer INTEGER DEFAULT 0)""")
    db.execute("""CREATE TABLE IF NOT EXISTS web_call_incoming(
        sid TEXT PRIMARY KEY, after_id INTEGER NOT NULL, enabled INTEGER NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS web_call_invites(
        mid INTEGER PRIMARY KEY, sid TEXT NOT NULL, stamp INTEGER NOT NULL, state TEXT NOT NULL,
        clip BLOB, rev INTEGER)""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS web_call_delete AFTER DELETE ON messages
        BEGIN DELETE FROM web_call_invites WHERE mid=OLD.id; END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS web_call_edit AFTER UPDATE OF kind,text,meta ON messages
        WHEN NEW.kind!=OLD.kind OR NEW.text!=OLD.text OR instr(NEW.meta,'"web_deleted"')>0
        BEGIN DELETE FROM web_call_invites WHERE mid=OLD.id; END""")
    call_scene.setup(db)
    night.setup(db)


def disconnect(db):
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='web_call_invites'").fetchone():
        db.execute("DELETE FROM web_call_invites")
        db.execute("DELETE FROM web_calls")
        db.execute("DELETE FROM web_call_incoming")


@contextmanager
def write(path):
    with closing(el.database(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        schema(db)
        yield db


def active(db, sid, key, now):
    row = db.execute("SELECT * FROM web_calls WHERE k=? AND sid=?", (digest(key), sid)).fetchone()
    check(row and row["ended"] is None and 0 <= now-row["seen"] < LEASE_SECONDS
          and 0 <= now-row["started"] < (night.MAX if night.overnight(db, row["k"]) else MAX_SECONDS), "expired", 409)
    return row


def admit(db, sid, meta, text):
    """Runs inside the API/Codex input transaction. Never persist a bearer or client prompt."""
    data = meta.pop("_call", None)
    if data is None:
        return meta
    try:
        check(isinstance(data, dict) and data.keys() in ({"key", "cue", "cut"}, {"key", "cue", "cut", "scene"}))
        check(type(data["cut"]) is bool and isinstance(data["cue"], str) and data["cue"] in CUES)
        check(db.in_transaction and meta.get("api_session") == sid and meta.get("channel") == "web"
              and meta.get("source") == "relay" and meta.get("client_request_id") and not voice.private(meta)
              and not meta.get("attachments") and 0 < len(text) <= 1200)
        now = int(time.time())
        call = active(db, sid, data["key"], now)
        rid = meta["client_request_id"]
        check(not db.execute("""SELECT 1 FROM messages WHERE id>0 AND direction='in'
            AND json_extract(meta,'$.client_request_id')=? LIMIT 1""", (rid,)).fetchone(), "duplicate", 409)
        db.execute("UPDATE web_calls SET last_request=?,seen=?,part=0,answer=0 WHERE k=?",
                   (rid, now, call["k"]))
        from . import call_scene
        call_scene.bind(db, call["k"], rid, data.get("scene"))
        if night.bind(db, call["k"], rid):
            meta["overnight"] = True
        else:
            meta.pop("still_allowed", None)
        context = dict(meta["web_context_v1"])
        context.pop("voice_request", None)  # do not also create a voice note
        context["web_call"] = {"cue": data["cue"], "cut": data["cut"]}
        return {**meta, "web_context_v1": context}
    except (el.VoiceError, sqlite3.Error, KeyError, TypeError):
        raise HTTPException(409, detail="call_unavailable") from None


def guide(data):
    if (not isinstance(data, dict) or data.keys() != {"cue", "cut"} or type(data["cut"]) is not bool
            or not isinstance(data["cue"], str) or data["cue"] not in CUES):
        raise ContextError("context_snapshot_invalid", 409)
    return HINT + CUES[data["cue"]] + ("上一句可能没有听完，先听这句。" if data["cut"] else "")


def wake(db, sid, mid):
    row = db.execute("SELECT ts,text,meta FROM messages WHERE id=? AND direction='out' AND kind='reply'",
                     (mid,)).fetchone()
    if row:
        meta = json.loads(row["meta"])
        if (meta.get("api_session") == sid and meta.get("autonomous") is True
                and meta.get("source") == "autonomous_wake" and meta.get("autonomous_wake_run_id")
                and not meta.get("reply_to") and not voice.private(meta)):
            return row


def inbox(db, sid, now):
    """A real proactive message can ring in its original chat, never in another session."""
    pref = db.execute("SELECT * FROM web_call_incoming WHERE sid=?", (sid,)).fetchone()
    enabled = bool(pref and pref["enabled"])
    if enabled:
        next_rows = db.execute("""SELECT id FROM messages WHERE id>? AND direction='out' AND kind='reply'
            AND json_extract(meta,'$.api_session')=? AND json_extract(meta,'$.source')='autonomous_wake'
            ORDER BY id DESC LIMIT 12""", (pref["after_id"], sid)).fetchall()
        if next_rows:
            db.execute("UPDATE web_call_incoming SET after_id=? WHERE sid=?", (next_rows[0][0], sid))
            for (mid,) in reversed(next_rows):
                row = wake(db, sid, mid)
                if not row:
                    continue
                try:
                    stamp = int(datetime.fromisoformat(row["ts"].replace("Z", "+00:00")).timestamp())
                except (TypeError, ValueError, AttributeError, OverflowError):
                    continue
                if not 0 <= now-stamp < 7*86400:
                    continue
                busy = db.execute("""SELECT 1 FROM web_calls WHERE started<=?
                    AND COALESCE(ended,seen+?)>=?""", (stamp, LEASE_SECONDS, stamp)).fetchone()
                recent = db.execute("SELECT 1 FROM web_call_invites WHERE sid=? AND stamp>?", (sid, stamp-900)).fetchone()
                if not busy and not recent:
                    db.execute("INSERT OR IGNORE INTO web_call_invites(mid,sid,stamp,state) VALUES(?,?,?,'ringing')",
                               (mid, sid, stamp))
    db.execute("UPDATE web_call_invites SET state='missed' WHERE state='ringing' AND stamp<=?", (now-RING_SECONDS,))
    db.execute("DELETE FROM web_call_invites WHERE stamp<?", (now-7*86400,))
    rows = db.execute("""SELECT mid,stamp,state,rev,clip IS NOT NULL AS ready FROM web_call_invites WHERE sid=?
        AND state IN ('ringing','missed') ORDER BY mid DESC LIMIT 6""", (sid,)).fetchall()
    entries = []
    for item in rows:
        row = wake(db, sid, item["mid"])
        if row:
            entries.append(dict(mid=item["mid"], text=row["text"][:500], stamp=item["stamp"],
                                left=max(0, item["stamp"]+RING_SECONDS-now),
                                saved=bool(item["ready"]), attempted=bool(item["rev"])))
    return dict(incoming=enabled, entries=entries)


def recovery_ticket(row, sid):
    # A reference to this observation only, never the key needed to use a call.
    # A new call or a more recent heartbeat requires another explicit decision.
    return hashlib.sha256(f"release:{row['k']}:{row['seen']}:{sid}".encode()).hexdigest()


def manage(path, data):
    sid = data["session_id"]
    action = validate(sid, data)
    with write(path) as db:
        now = int(time.time())
        if action in ("night_resume", "night_end"):
            return dict(ok=True, session_id=sid, **night.manage(path, db, sid, data, now))
        if action == "night_cards":
            return dict(ok=True, session_id=sid, **night.manage(path, db, sid, data, now))
        db.execute("""UPDATE web_calls SET ended=seen WHERE ended IS NULL AND
                    (seen<=? OR started<=? OR (started<=? AND NOT EXISTS(
                      SELECT 1 FROM gt_nights n WHERE n.k=web_calls.k AND n.stop IS NULL)))""",
                   (now-LEASE_SECONDS, now-night.MAX, now-MAX_SECONDS))
        db.execute("DELETE FROM web_calls WHERE ended<?", (now-7*86400,))
        rev = voice.revision(db)
        result = dict(ok=True, voice=bool(rev), session_id=sid)
        if action in night.ACTIONS:
            extra = night.manage(path, db, sid, data, now)
            if isinstance(extra, bytes):
                return extra
            return {**result, **extra}
        if action == "info":
            night.prune(db, now)
        if action == "incoming":
            after = db.execute("SELECT COALESCE(MAX(id),0) FROM messages").fetchone()[0]
            db.execute("INSERT OR REPLACE INTO web_call_incoming VALUES(?,?,?)", (sid, after, data["enabled"]))
            db.execute("UPDATE web_call_invites SET state='declined' WHERE sid=? AND state='ringing'", (sid,))
        if action in ("info", "incoming", "decline", "release"):
            if action == "decline":
                db.execute("UPDATE web_call_invites SET state='declined' WHERE mid=? AND sid=? AND state='ringing'",
                           (data["mid"], sid))
            row = db.execute("SELECT k,sid,started,seen FROM web_calls WHERE ended IS NULL LIMIT 1").fetchone()
            if action == "release" and row:
                check(data["ticket"] == recovery_ticket(row, sid), "call_changed", 409)
                db.execute("UPDATE web_calls SET ended=seen WHERE k=? AND ended IS NULL", (row["k"],))
                row = None
            ongoing = None
            if row:
                duration = night.MAX if night.overnight(db, row["k"]) else MAX_SECONDS
                remaining = min(row["seen"]+LEASE_SECONDS, row["started"]+duration) - now
                ongoing = dict(ticket=recovery_ticket(row, sid), remaining=max(1, remaining),
                               same_session=row["sid"] == sid)
            last = db.execute("""SELECT started,ended FROM web_calls WHERE sid=? AND ended IS NOT NULL
                ORDER BY started DESC LIMIT 1""", (sid,)).fetchone()
            return dict(result, **inbox(db, sid, now), last=dict(last) if last else None, ongoing=ongoing)
        if action == "start":
            check(not db.execute("SELECT 1 FROM web_calls WHERE ended IS NULL").fetchone(), "busy", 409)
            check(rev or not data["scribe"], "off", 409)
            if data["invite"]:
                check(wake(db, sid, data["invite"]) and db.execute("""UPDATE web_call_invites SET state='accepted'
                    WHERE mid=? AND sid=? AND state='ringing' AND stamp>?""",
                    (data["invite"], sid, now-RING_SECONDS)).rowcount, "expired", 409)
            db.execute("""INSERT OR IGNORE INTO web_calls(k,sid,rev,started,seen,invite,scribe)
                VALUES(?,?,?,?,?,?,?)""", (digest(data["key"]), sid, rev, now, now, data["invite"], data["scribe"]))
            check(db.execute("SELECT changes()").fetchone()[0], "expired", 409)
            return dict(result, started=now)
        call = active(db, sid, data["key"], now)
        if action == "sound":
            from . import call_scene
            return dict(result, **call_scene.consume(db, sid, call, data["mid"], now))
        check(action in ("ping", "end"))
        db.execute("UPDATE web_calls SET seen=?, ended=? WHERE k=?",
                   (now, now if action == "end" else None, call["k"]))
        return dict(result, voice=bool(rev and rev == call["rev"]))


def pieces(text, direction=None):
    """Only the completed, authenticated reply participates. Captions never enter this path."""
    clean = voice.spoken(text)
    check(clean and not re.search(r"\[sticker:|\[\[|【心迹", clean, re.I), "text_only", 422)
    return performance.groups(clean, direction)


def spoken_part(chunks, part, direction):
    line = chunks[part]
    return performance.script(line, direction, final=part == len(chunks)-1), performance.language(line)


def answer(db, sid, call, mid):
    row = db.execute("SELECT text,meta FROM messages WHERE id=? AND direction='out' AND kind='reply'",
                     (mid,)).fetchone()
    check(row, "lost", 404)
    meta = json.loads(row["meta"])
    parent = meta.get("reply_to")
    provider = meta.get("provider")
    check(provider in ("api","codex") and meta.get("source") == provider+"_generation"
          and meta.get("api_session") == sid and meta.get("channel") == "web"
          and meta.get("finish_reason") == "completed" and not voice.private(meta)
          and not meta.get("voice_reply") and isinstance(parent, str) and re.fullmatch("[1-9][0-9]{0,17}", parent),
          "lost", 404)
    source = db.execute("SELECT text,meta FROM messages WHERE id=? AND direction='in' AND kind='user'",
                        (int(parent),)).fetchone()
    check(source, "lost", 404)
    original = json.loads(source["meta"])
    turn = original.get("web_context_v1", {}).get("web_call")
    check(turn and call["last_request"] and call["last_request"] == original.get("client_request_id")
          and original.get("api_session") == sid and not voice.private(original) and original.get("channel") == "web"
          and original.get("source") == "relay", "lost", 404)
    direction = performance.direction(source["text"]) or (
        performance.Tone.LOW if turn["cue"] in ("soft", "whisper") else None)
    return pieces(row["text"], direction), direction


def claim(path, data):
    sid, mid, now = data["session_id"], data.get("mid"), int(time.time())
    with write(path) as db:
        rev = voice.revision(db)
        check(rev, "off", 403)
        profile = el.state(db)
        if data["action"] == "voicemail":
            record = db.execute("""SELECT * FROM web_call_invites WHERE mid=? AND sid=? AND state='missed'
                AND stamp<=? AND stamp>?""", (mid, sid, now-RING_SECONDS, now-7*86400)).fetchone()
            src = wake(db, sid, mid)
            check(record and src, "lost", 404)
            if record["clip"]:
                return profile, None, 0, record["clip"]
            check(not record["rev"], "claimed", 409)
            db.execute("UPDATE web_call_invites SET rev=? WHERE mid=?", (rev, mid))
            text = voice.spoken(src["text"])
            check(text and "[sticker:" not in text, "text_only", 422)
            return profile, spoken_part([text], 0, None), 0, None

        call = active(db, sid, data["key"], now)
        check(rev == call["rev"], "changed", 409)
        if data["action"] == "night_say":
            line = night.claim(db, sid, call, data, now)
            return profile, spoken_part([line], 0, performance.Tone.LOW), 0, None
        part = data["part"]
        check(call["part"] == part and call["answer"] in (0, mid), "claimed", 409)
        if mid == call["invite"] and not call["last_request"]:
            src = wake(db, sid, mid)
            check(src, "lost", 404)
            chunks, direction = pieces(src["text"]), None
        else:
            chunks, direction = answer(db, sid, call, mid)
        check(part < len(chunks), "invalid")
        # Commit before remote I/O. A time-out, double tap or interrupted call never retries.
        db.execute("UPDATE web_calls SET answer=?,part=? WHERE k=?", (mid, part+1, call["k"]))
        return profile, spoken_part(chunks, part, direction), len(chunks)-part-1, None


def credentials(path, row):
    vault = el.cipher(el.key_file(path))
    return vault, vault.decrypt(row["token"]).decode("ascii")


def confirm(path, data, rev, plan, vault, audio):
    with write(path) as db:
        check(voice.revision(db) == rev, "changed", 409)
        sid, mid = data["session_id"], data.get("mid")
        if data["action"] == "night_say":
            call = active(db, sid, data["key"], int(time.time()))
            col = "morning" if data["kind"] == "morning" else "comfort"
            check(db.execute(f"SELECT 1 FROM gt_nights WHERE k=? AND {col}>0 AND stop IS NULL",
                             (call["k"],)).fetchone(), "lost", 404)
            return
        if data["action"] == "voicemail":
            check(wake(db, sid, mid) and db.execute("""UPDATE web_call_invites SET clip=?
                WHERE mid=? AND sid=? AND rev=? AND state='missed'""",
                (vault.encrypt(audio), mid, sid, rev)).rowcount, "lost", 404)
        else:
            call = active(db, sid, data["key"], int(time.time()))
            check(call["answer"] == mid, "expired", 409)
            if mid == call["invite"]:
                check(wake(db, sid, mid), "lost", 404)
            else:
                chunks, direction = answer(db, sid, call, mid)
                check(len(chunks) > data["part"] and spoken_part(chunks, data["part"], direction) == plan,
                      "changed", 409)


async def speak(path, data):
    row, plan, left, cached = await asyncio.to_thread(claim, path, data)
    vault, key = await asyncio.to_thread(credentials, path, row)
    if cached:
        return vault.decrypt(cached), 0
    script, language = plan
    cfg = el.speaking_profile(json.loads(row["config"]), language)
    check(key not in script and key not in cfg["voice_id"])
    await asyncio.to_thread(el.current, path, row["revision"])
    audio = await asyncio.wait_for(el.synthesize(key, cfg, script), timeout=32)
    await asyncio.to_thread(confirm, path, data, row["revision"], plan, vault, audio)
    return audio, left


def transcription_grant(path, sid, key):
    now = int(time.time())
    with write(path) as db:
        call = active(db, sid, key, now)
        check(call["scribe"] and call["rev"] and call["rev"] == voice.revision(db), "off", 403)
        check(now-call["last_stt"] >= 1, "busy", 429)
        db.execute("UPDATE web_calls SET last_stt=? WHERE k=?", (now, call["k"]))
        return el.state(db)


async def transcribe(path, sid, token, raw):
    """Opt-in per call. Accept bounded mono PCM only and never put a recording on disk."""
    try:
        with wave.open(io.BytesIO(raw)) as wav:
            check((wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) == (1, 2, 16000))
            frames = wav.getnframes()
            check(2000 <= frames <= 16000*30 and len(raw) == 44+2*frames)
            check(len(wav.readframes(frames)) == frames*2)
    except (wave.Error, EOFError):
        raise el.VoiceError() from None
    row = await asyncio.to_thread(transcription_grant, path, sid, token)
    _, key = await asyncio.to_thread(credentials, path, row)
    async with httpx.AsyncClient(timeout=18, follow_redirects=False, trust_env=False) as client:
        resp = await client.post(el.ORIGIN + "/v1/speech-to-text", headers={"xi-api-key": key},
            files={"file": ("speech.wav", raw, "audio/wav")},
            data={"model_id": "scribe_v2", "tag_audio_events": "false", "timestamps_granularity": "none"})
    check(resp.status_code == 200 and len(resp.content) < 262144, "transcription", 502)
    result = resp.json()
    text = result.get("text") if isinstance(result, dict) else None
    check(isinstance(text, str) and len(text) <= 1200 and key not in text, "transcription", 502)
    await asyncio.to_thread(el.current, path, row["revision"])
    return {"ok": True, "text": text.strip()}


def install(relay):
    def authorize(request):
        if not request.headers.get("authorization", "").startswith("Bearer "):
            raise HTTPException(401, "unauthorized")
        relay.check_auth(request)
        check(not request.query_params)

    @relay.app.post("/app/calls")
    async def calls(request: Request):
        try:
            authorize(request)
            check(request.headers.get("content-type","").split(";")[0].strip() == "application/json")
            upload = request.url.path.endswith("/pickup")
            data = await body_of(request, limit=88000 if upload else 16384)
            check(isinstance(data, dict))
            sid = data.get("session_id")
            action = validate(sid, data)
            check((action == "night_clip") == upload)
            if action in ("start", "info", "incoming", "voicemail", "release", "night_on", "night_resume") or (
                    action in night.ACTIONS and "key" not in data and action != "night_cards"):
                sessions = await asyncio.to_thread(relay.loop_json, "/loop/sessions")
                check(any(s.get("id") == sid and s.get("provider") in ("api", "codex")
                          for s in sessions.get("sessions", [])), "lost", 404)
            if action in ("speak","voicemail","night_say"):
                audio, left = await speak(relay.DB_PATH, data)
                return Response(audio, media_type="audio/mpeg", headers={**el.HEADERS,
                    "X-GT-Remaining": str(left), "Access-Control-Expose-Headers": "X-GT-Remaining"})
            result = await asyncio.to_thread(manage, relay.DB_PATH, data)
            if action == "night_play":
                return Response(result, media_type="audio/wav", headers=el.HEADERS)
            return JSONResponse(result, headers=el.HEADERS)
        except el.VoiceError as exc:
            return el.error(exc.code, exc.status)
        except ContextError as exc:
            return el.error("invalid", exc.status)
        except (httpx.HTTPError, TimeoutError):
            return el.error("network", 502)
        except (sqlite3.Error, el.InvalidToken, el.SettingsError, OSError, ValueError, TypeError):
            return el.error("unavailable", 503)

    relay.app.post("/app/calls/pickup")(calls)

    @relay.app.post("/app/calls/transcribe")
    async def speech(request: Request):
        try:
            authorize(request)
            check(request.headers.get("content-type") == "multipart/form-data" or
                  request.headers.get("content-type", "").startswith("multipart/form-data;"))
            # Limit the entire request even if the client streams with no Content-Length.
            total = 0
            async def limited():
                nonlocal total
                async for piece in request.stream():
                    total += len(piece)
                    check(total <= 970000, "too_large", 413)
                    yield piece
            from starlette.formparsers import MultiPartParser, MultiPartException
            try:
                form = await MultiPartParser(request.headers, limited(), max_files=1, max_fields=2).parse()
            except MultiPartException:
                raise el.VoiceError() from None
            try:
                sid, token, audio = form.get("session_id"), form.get("key"), form.get("audio")
                check(safe_id(sid) and hasattr(audio, "read") and audio.content_type == "audio/wav")
                result = await asyncio.wait_for(transcribe(relay.DB_PATH, sid, token, await audio.read()), 21)
            finally:
                await form.close()
            return JSONResponse(result, headers=el.HEADERS)
        except el.VoiceError as exc:
            return el.error(exc.code, exc.status)
        except (httpx.HTTPError, TimeoutError, sqlite3.Error, el.InvalidToken,
                el.SettingsError, OSError, ValueError, TypeError):
            return el.error("transcription", 502)
