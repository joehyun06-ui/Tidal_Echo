"""Owner-operated ElevenLabs settings, previews and explicitly requested voice replies."""

import asyncio
import json
import os
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import httpx
from cryptography.fernet import InvalidToken
from fastapi import Request
from fastapi.responses import JSONResponse, Response

from . import web_voice_performance as performance
from . import web_voice_reply as replies
from .web_mcp_credentials import cipher
from .web_mcp_settings import SettingsError
from .web_relationship_routes import body_of
from .web_session_context import ContextError

HEADERS = {"Cache-Control": "private, no-store, no-transform", "X-Content-Type-Options": "nosniff"}
ORIGIN = "https://api.elevenlabs.io"
VOICE_ID = re.compile(r"[A-Za-z0-9_-]{8,80}")
MODELS = ("eleven_multilingual_v2", "eleven_flash_v2_5", performance.MODEL)
MAX_MP3 = 3 * 1024 * 1024
DEFAULT = {"voice_id": "", "model_id": MODELS[0], "speed": 100, "stability": 50, "similarity": 75}


class VoiceError(Exception):
    def __init__(self, code="invalid", status=400):
        super().__init__(code)
        self.code, self.status = code, status


def require(condition, code="invalid", status=400):
    if not condition:
        raise VoiceError(code, status)


ROUTES = {"voice_en", "voice_zh"}


def valid_voice(value):
    return isinstance(value, str) and bool(VOICE_ID.fullmatch(value)) and not value.lower().startswith("sk_")


def profile(raw):
    require(isinstance(raw, dict) and raw.keys() in (DEFAULT.keys(), DEFAULT.keys() | ROUTES))
    require(valid_voice(raw["voice_id"]), "voice")
    for key in ROUTES:
        if key in raw:
            require(raw[key] == "" or valid_voice(raw[key]), "voice")
    require(raw["model_id"] in MODELS)
    for name, lo, hi in (("speed", 70, 120), ("stability", 0, 100), ("similarity", 0, 100)):
        require(type(raw[name]) is int and lo <= raw[name] <= hi)
    return raw


def language_defaults():
    # Private deployment defaults for an existing, single-voice profile. An explicit
    # empty slot means use the original voice, including after a subsequent upgrade.
    try:
        pairs = json.loads(os.environ.get("GUITING_SPEECH_VOICES", "{}"))
        if not isinstance(pairs, dict) or set(pairs) != ROUTES:
            return {}
        for slot in pairs.values():
            if (not isinstance(slot, dict) or not valid_voice(slot.get("id"))
                    or not isinstance(slot.get("label"), str) or not slot["label"].isprintable()
                    or not 1 <= len(slot["label"]) <= 60):
                return {}
        return pairs
    except (ValueError, TypeError):
        return {}


def saved_profile(raw):
    cfg = profile(raw)
    if ROUTES.isdisjoint(cfg):
        # An owner-configured deployment can migrate its single legacy profile
        # without mutating the audition voice or writing to the settings table.
        cfg = {**cfg, **{k: v["id"] for k, v in language_defaults().items()}}
    return cfg


def speaking_profile(raw, language):
    cfg = saved_profile(raw)
    chosen = cfg.get("voice_" + language) or cfg["voice_id"]
    return {**{k: cfg[k] for k in DEFAULT}, "voice_id": chosen, "model_id": performance.MODEL}


def database(path):
    db = sqlite3.connect(path, timeout=4)
    db.row_factory = sqlite3.Row
    return db


def state(db):
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='web_elevenlabs'").fetchone():
        row = db.execute("SELECT * FROM web_elevenlabs WHERE id=1").fetchone()
        if row:
            return dict(row)
    return {"revision": 0, "enabled": 0, "token": None, "verified": 0, "config": None}


def public(row):
    cfg = saved_profile(json.loads(row["config"])) if row["config"] else DEFAULT.copy()
    labels = {k: v["label"] for k, v in language_defaults().items()
              if row["token"] and cfg.get(k) == v["id"]}
    return {
        "ok": True,
        "contract_version": 1,
        "revision": row["revision"],
        "connected": bool(row["token"]),
        "enabled": bool(row["enabled"]),
        "chat_enabled": bool(row.get("chat_enabled", 0)),
        "chat_model_id": performance.MODEL,
        "verified": row["verified"],
        "language_voices": True,
        "voice_labels": labels,
        "profile": cfg,
    }


def current(path, revision=None):
    with closing(database(path)) as db:
        row = state(db)
    if revision is not None:
        require(row["revision"] == revision, "changed", 409)
    return row


def key_file(path):
    # Never share keys with plugins, the private diary or other integrations.
    return Path(str(path) + ".elevenlabs")


def save(path, row, **changes):
    with closing(database(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        require(state(db)["revision"] == row["revision"], "changed", 409)
        db.execute("""CREATE TABLE IF NOT EXISTS web_elevenlabs (
            id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL, enabled INTEGER NOT NULL,
            token BLOB, verified INTEGER NOT NULL, config TEXT)""")
        if "chat_enabled" not in {column[1] for column in db.execute("PRAGMA table_info(web_elevenlabs)")}:
            db.execute("ALTER TABLE web_elevenlabs ADD COLUMN chat_enabled INTEGER NOT NULL DEFAULT 0")
        if "token" in changes:
            changes["chat_enabled"] = 0
            replies.clear(db)
            from . import web_dossier
            web_dossier.disconnect(db)
            from .web_calls import disconnect
            disconnect(db)
        db.execute(
            """INSERT OR REPLACE INTO web_elevenlabs (id, revision, enabled, token, verified, config, chat_enabled)
            VALUES(1, :revision, :enabled, :token, :verified, :config, :chat_enabled)""",
            {"chat_enabled": 0, **row, **changes, "revision": row["revision"] + 1},
        )
        return public(state(db))


def reserve(path, revision, once):
    """Claim a preview before network I/O. A lost response must not cost a second call."""
    now = int(time.time())
    with closing(database(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        live = state(db)
        require(live["revision"] == revision and live["enabled"], "changed", 409)
        db.execute("""CREATE TABLE IF NOT EXISTS web_elevenlabs_checks (
            attempt TEXT PRIMARY KEY, stamp INTEGER NOT NULL, active INTEGER NOT NULL)""")
        db.execute("DELETE FROM web_elevenlabs_checks WHERE stamp<?", (now - 86400,))
        require(
            not db.execute("SELECT 1 FROM web_elevenlabs_checks WHERE attempt=?", (once,)).fetchone(),
            "duplicate",
            409,
        )
        require(
            not db.execute(
                "SELECT 1 FROM web_elevenlabs_checks WHERE (active=1 AND stamp>?) OR stamp>?",
                (now - 60, now - 2),
            ).fetchone(),
            "busy",
            429,
        )
        db.execute("INSERT INTO web_elevenlabs_checks VALUES(?,?,1)", (once, now))


def finish(path, once):
    with closing(database(path)) as db, db:
        db.execute("UPDATE web_elevenlabs_checks SET active=0 WHERE attempt=?", (once,))


def provider_error(status, audio):
    if status in (401, 402, 403):
        return VoiceError("tts_denied" if audio else "access", 403)
    if status == 429:
        return VoiceError("limit", 429)
    if status in (400, 404, 422):
        return VoiceError("voice" if audio else "access", 422)
    return VoiceError("upstream", 502)


async def remote(key, endpoint, *, params=None, payload=None):
    audio = payload is not None
    headers = {"xi-api-key": key, "Accept": "audio/mpeg" if audio else "application/json"}
    # Never follow redirects or send auth to a returned URL. No implicit retries.
    async with (
        httpx.AsyncClient(
            timeout=httpx.Timeout(22, connect=6), follow_redirects=False, trust_env=False
        ) as client,
        client.stream(
            "POST" if audio else "GET", ORIGIN + endpoint, headers=headers, params=params, json=payload
        ) as response,
    ):
        if response.status_code != 200:
            raise provider_error(response.status_code, audio)
        mime = response.headers.get("content-type", "").split(";")[0].lower().strip()
        require(mime in (("audio/mpeg", "audio/mp3") if audio else ("application/json",)), "upstream", 502)
        buf = bytearray()
        async for chunk in response.aiter_bytes(65536):
            require(len(buf) + len(chunk) <= (MAX_MP3 if audio else 2 * 1024 * 1024), "upstream", 502)
            buf.extend(chunk)
    if audio:
        require(
            len(buf) > 16 and (buf.startswith(b"ID3") or buf[0] == 255 and buf[1] & 224 == 224),
            "upstream",
            502,
        )
        return bytes(buf)
    try:
        data = json.loads(buf)
    except (ValueError, RecursionError):
        raise VoiceError("upstream", 502) from None
    require(isinstance(data, dict), "upstream", 502)
    return data


async def verify(key):
    data = await remote(key, "/v1/user")
    require(any(isinstance(data.get(k), str) and data[k] for k in ("user_id", "workspace_id")), "access", 403)


def safe_cursor(value):
    return (
        isinstance(value, str)
        and len(value) <= 1024
        and (not value or value.isascii() and value.isprintable())
    )


async def voices(key, cursor):
    require(safe_cursor(cursor))
    params = {"page_size": 100, "include_total_count": "false"}
    if cursor:
        params["next_page_token"] = cursor
    result = await remote(key, "/v2/voices", params=params)
    rows = result.get("voices")
    require(isinstance(rows, list) and len(rows) <= 500, "upstream", 502)
    out = {}
    for item in rows:
        if not isinstance(item, dict):
            continue
        name, vid = item.get("name"), item.get("voice_id")
        if (
            isinstance(vid, str)
            and VOICE_ID.fullmatch(vid)
            and isinstance(name, str)
            and name.strip()
            and name.isprintable()
            and key not in name
            and key not in vid
        ):
            out[vid] = name.strip()[:90]
    nxt = result.get("next_page_token") if result.get("has_more") else ""
    require(safe_cursor(nxt) and key not in nxt and (not nxt or nxt != cursor), "upstream", 502)
    return {"ok": True, "voices": [{"id": k, "name": v} for k, v in out.items()], "cursor": nxt}


async def synthesize(key, cfg, text):
    settings = {
        "similarity_boost": cfg["similarity"] / 100,
        "stability": cfg["stability"] / 100,
    }
    # Eleven v4 uses the script's delivery cues and punctuation for pacing.
    if cfg["model_id"] != performance.MODEL:
        settings["speed"] = cfg["speed"] / 100
    return await remote(
        key,
        "/v1/text-to-speech/" + cfg["voice_id"],
        params={"output_format": "mp3_44100_128"},
        payload={
            "text": text.strip(),
            "model_id": cfg["model_id"],
            "voice_settings": settings,
        },
    )


async def operate(path, data):
    require(isinstance(data, dict) and isinstance(data.get("action"), str))
    action = data["action"]
    keys = {
        "connect": {"key"},
        "verify": set(),
        "disconnect": set(),
        "enable": {"enabled"},
        "enable_chat": {"enabled"},
        "voices": {"cursor"},
        "save": {"profile"},
        "preview": {"profile", "text", "attempt"},
    }
    require(action in keys and set(data) == {"action", "revision"} | keys[action])
    rev = data["revision"]
    require(type(rev) is int and 0 <= rev < 2**53)
    row = await asyncio.to_thread(current, path, rev)
    if action == "connect":
        require(not row["token"], "changed", 409)
        key = data["key"]
        require(isinstance(key, str) and re.fullmatch(r"[!-~]{16,512}", key), "key")
        await verify(key)
        vault = await asyncio.to_thread(cipher, key_file(path), create=True)
        return await asyncio.to_thread(
            save,
            path,
            row,
            token=vault.encrypt(key.encode()),
            verified=int(time.time()),
            enabled=0,
            config=None,
        )
    require(row["token"], "disconnected", 409)
    if action == "disconnect":
        return await asyncio.to_thread(save, path, row, token=None, verified=0, enabled=0, config=None)
    if action == "enable_chat":
        require(type(data["enabled"]) is bool)
        require(not data["enabled"] or bool(row["config"]), "voice_required", 409)
        return await asyncio.to_thread(save, path, row, chat_enabled=int(data["enabled"]))
    if action == "enable":
        require(type(data["enabled"]) is bool)
        return await asyncio.to_thread(save, path, row, enabled=int(data["enabled"]))
    if action == "save":
        cfg = profile(data["profile"])
        if row["config"] and ROUTES.isdisjoint(cfg):
            # An older client editing audition settings must not erase either slot.
            old = saved_profile(json.loads(row["config"]))
            cfg = {**cfg, **{k: old[k] for k in ROUTES if k in old}}
        return await asyncio.to_thread(save, path, row, config=json.dumps(cfg))
    if action == "preview":
        require(row["enabled"], "disabled", 403)
        cfg = profile(data["profile"])
        text, once = data["text"], data["attempt"]
        require(
            isinstance(text, str)
            and 1 <= len(text.strip()) <= len(text) <= 120
            and not re.search(r"[<>\x00-\x1f\x7f\ud800-\udfff]", text),
            "text",
        )
        require(isinstance(once, str) and re.fullmatch(r"[a-f0-9]{32}", once))
    vault = await asyncio.to_thread(cipher, key_file(path))
    key = vault.decrypt(row["token"]).decode("ascii")
    if action == "verify":
        await verify(key)
        return await asyncio.to_thread(save, path, row, verified=int(time.time()))
    if action == "voices":
        result = await voices(key, data["cursor"])
    else:
        require(key not in text and key not in cfg["voice_id"], "text")
        if cfg["model_id"] == performance.MODEL:
            text = performance.script(text.strip())
            require(key not in text, "text")
        await asyncio.to_thread(reserve, path, rev, once)
        try:
            result = await synthesize(key, cfg, text)
        finally:
            await asyncio.to_thread(finish, path, once)
    # A late result must not survive disconnection, suspension or account change.
    await asyncio.to_thread(current, path, rev)
    return result


def error(code, status):
    return JSONResponse({"ok": False, "error": code}, status_code=status, headers=HEADERS)


def install(relay):
    # Called by the production relay after both Web completion handlers are installed.
    # Keep generation off the delivery path. Replays and passive reads cannot schedule it.
    original = getattr(relay, "telegram_completion_for", None)
    if original:
        def completed(message):
            result = original(message)
            if result and not result.get("duplicate"):
                replies.schedule(relay.DB_PATH, result["message"])
            return result

        relay.telegram_completion_for = completed

    @relay.app.post("/app/elevenlabs/voice")
    async def voice(request: Request):
        if not request.headers.get("authorization", "").startswith("Bearer "):
            return error("unauthorized", 401)
        relay.check_auth(request)
        try:
            require(not request.query_params)
            require(request.headers.get("content-type", "").split(";")[0].strip().lower() == "application/json")
            result = await asyncio.to_thread(replies.read, relay.DB_PATH, await body_of(request))
            if isinstance(result, bytes):
                return Response(result, media_type="audio/mpeg", headers=HEADERS)
            return JSONResponse(result, headers=HEADERS)
        except VoiceError as exc:
            return error(exc.code, exc.status)
        except ContextError as exc:
            return error("invalid", exc.status)
        except (sqlite3.Error, InvalidToken, SettingsError, OSError, ValueError, TypeError):
            return error("unavailable", 503)

    @relay.app.api_route("/app/elevenlabs", methods=["GET", "POST"])
    async def handle(request: Request):
        if not request.headers.get("authorization", "").startswith("Bearer "):
            return error("unauthorized", 401)
        relay.check_auth(request)
        try:
            require(not request.query_params)
            if request.method == "GET":
                result = public(await asyncio.to_thread(current, relay.DB_PATH))
            else:
                require(
                    request.headers.get("content-type", "").split(";")[0].strip().lower()
                    == "application/json"
                )
                data = await body_of(request)
                result = await asyncio.wait_for(operate(relay.DB_PATH, data), timeout=32)
            if isinstance(result, bytes):
                return Response(result, media_type="audio/mpeg", headers=HEADERS)
            return JSONResponse(result, headers=HEADERS)
        except VoiceError as exc:
            return error(exc.code, exc.status)
        except ContextError as exc:
            return error("invalid", exc.status)
        except (httpx.HTTPError, TimeoutError):
            return error("network", 502)
        except (InvalidToken, SettingsError, OSError, sqlite3.Error, ValueError, TypeError):
            return error("storage", 503)
