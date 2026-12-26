"""Authenticated, read-only projections of public character prose + on-demand translation."""
import asyncio
import json
import re
import sqlite3
from weakref import WeakValueDictionary

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from . import thought_store as store
from .thought_translation import DeepSeekTranslator, TranslationError, Translator


def original(conn, sid, tid):
    row = store.read(conn, sid, tid)
    if not row:
        raise HTTPException(404, "thought_unavailable")
    return row


class TranslationService:
    def __init__(self, translator: Translator):
        self.translator = translator
        self.locks = WeakValueDictionary()

    def lookup(self, path, sid, tid, target):
        with store.connect(path) as conn:
            conn.execute("BEGIN")
            row = original(conn, sid, tid)
            if not row["content"]:
                raise HTTPException(404, "thought_unavailable")
            if row["source_language"] == target:
                return row, None, None
            key = store.cache_key(row, target, self.translator)
            hit = conn.execute("""SELECT translated_content FROM thought_translations
                WHERE thought_id=? AND target_language=? AND provider=? AND model=? AND source_hash=?""", key).fetchone()
            return row, key, hit[0] if hit else None

    def save(self, path, sid, tid, target, key, value):
        with store.connect(path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            if store.cache_key(original(conn, sid, tid), target, self.translator) != key:
                raise HTTPException(409, "thought_changed")
            conn.execute("""INSERT OR IGNORE INTO thought_translations
                (thought_id,target_language,provider,model,source_hash,translated_content) VALUES (?,?,?,?,?,?)""",
                (*key, value))

    async def translate(self, path, sid, tid, target):
        lock = self.locks.setdefault(tid, asyncio.Lock())
        async with lock:
            row, key, value = await asyncio.to_thread(self.lookup, path, sid, tid, target)
            cached = value is not None
            if row["source_language"] == target:
                # Older clients may still show a translation action for a Chinese original.
                value = row["content"]
            elif not cached:
                value = await self.translator.translate_text(row["content"], row["source_language"], target)
                await asyncio.to_thread(self.save, path, sid, tid, target, key, value)
            return {"thought_id": tid, "source_language": row["source_language"],
                    "target_language": target, "translation": value, "cached": cached}


def install(relay, translator=None):
    service = TranslationService(translator or DeepSeekTranslator())

    def validate(request, tid):
        relay.check_auth(request)
        sid = request.query_params.get("session_id", "")
        if not 0 < len(sid) <= 160 or not re.fullmatch("[0-9a-f]{32}", tid):
            raise HTTPException(404, "thought_unavailable")
        return sid

    @relay.app.get("/api/thoughts/{thought_id}")
    def show(request: Request, thought_id: str):
        sid = validate(request, thought_id)
        with store.connect(relay.DB_PATH) as conn:
            from . import scent_book
            conn.execute("BEGIN")
            row = original(conn, sid, thought_id)
            preview = request.query_params.get("preview") == "1"
            payload = {"thought_id": thought_id, "message_id": row["message_id"],
                       **scent_book.presentation(conn,row,preview)}
            if not payload.get("locked"):
                payload.update(summary=payload.get("scent") or store.preview(row),source_language=row["source_language"])
                if not preview:
                    payload["content"] = row["content"]
        return JSONResponse(payload, headers={"Cache-Control": "private, no-store"})

    @relay.app.post("/api/thoughts/{thought_id}/translate")
    async def translate(request: Request, thought_id: str):
        sid = validate(request, thought_id)
        try:
            raw = bytearray()
            async for chunk in request.stream():
                if len(raw) + len(chunk) > 128:
                    raise HTTPException(413, "translation_request_too_large")
                raw.extend(chunk)
            if json.loads(raw) != {"target_language": "zh-CN"}:
                raise ValueError()
        except ValueError:
            raise HTTPException(400, "translation_request_invalid") from None
        try:
            async with asyncio.timeout(16):
                result = await service.translate(relay.DB_PATH, sid, thought_id, "zh-CN")
        except TranslationError as exc:
            raise HTTPException(exc.status, "translation_unavailable") from None
        except TimeoutError:
            raise HTTPException(504, "translation_timeout") from None
        except sqlite3.Error:
            raise HTTPException(503, "translation_unavailable") from None
        return JSONResponse(result, headers={"Cache-Control": "private, no-store"})
