"""Visible typo fixes. Preserve original input bytes and append a scoped note on the next Web turn."""
from contextlib import closing, nullcontext
import json
from pathlib import Path
import sqlite3

from . import api_web_generation, web_message_versions as versions
from .web_session_fork import ForkError

# Keep the text in the source row only. Recall scrubs it, and neither a retry
# nor a deleted carrier can leave an independent copy in a later message.
_ACTIVE = """direction='in' AND kind='user' AND json_extract(meta,'$.web_correction') IS NOT NULL
    AND json_extract(meta,'$.web_deleted') IS NULL AND json_extract(meta,'$.web_recalled') IS NULL"""


def parse(body):
    if (not isinstance(body, dict) or set(body) != {"text", "revision"}
            or type(body["revision"]) is not int or not 0 <= body["revision"] < 2**53-1
            or not isinstance(body["text"], str) or not 0 < len(body["text"].strip()) <= 12000
            or len(body["text"]) > 12000 or "\0" in body["text"]
            or any(0xd800 <= ord(c) <= 0xdfff for c in body["text"])):
        raise ForkError("message_delete_invalid", 400)
    return body["text"].strip(), body["revision"]


def correct(authority, path, sid, mid, body, provider, runtime=None):
    from .web_message_recall import _source
    text, rev = parse(body)
    if provider == "codex":
        from .web_codex_fork import _pin
        if runtime is None or not runtime.generation_enabled:
            raise ForkError("message_delete_unavailable", 503)
        _pin(runtime.config.store_path, sid)
    with closing(versions.connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        meta = _source(authority, db, sid, mid, {"confirm": True}, provider)
        row = db.execute("SELECT text,kind FROM messages WHERE id=?", (mid,)).fetchone()
        if (row["kind"] != "user" or not row["text"].strip() or meta.get("channel") != "web"
                or meta.get("source") != "relay" or (meta.get("web_context_v1") or {}).get("web_call")
                or any(meta.get(key) for key in ("web_recalled", "attachments", "voice", "transcribed",
                    "chat_batch", "keepsake_reference", "branch_origin", "version_copy"))):
            raise ForkError("message_delete_source_not_found", 404)
        previous = meta.get("web_correction") or {}
        result = dict(ok=True, api_session=sid, message_id=mid, text=text, revision=rev+1)
        if previous.get("revision") == rev+1 and previous.get("text") == text:
            return result
        if previous.get("revision", 0) != rev or previous.get("text", row["text"]) == text:
            raise ForkError("message_delete_changed")
        if provider == "api":
            try:
                api_web_generation.assert_idle(db, sid)
            except api_web_generation.ApiGenerationError:
                raise ForkError("message_delete_busy") from None
        db.execute(f"""CREATE INDEX IF NOT EXISTS web_corrections_by_session
                       ON messages(json_extract(meta,'$.api_session'),id) WHERE {_ACTIVE}""")
        last = db.execute("SELECT max(id) FROM messages").fetchone()[0]
        meta["web_correction"] = dict(text=text, revision=rev+1, after_id=last)
        db.execute("UPDATE messages SET meta=? WHERE id=?", (json.dumps(meta, ensure_ascii=False), mid))
        return result


def _rows(db, sid):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='web_corrections_by_session'").fetchone():
        return
    for mid, original, data in db.execute(f"""SELECT id,text,json_extract(meta,'$.web_correction')
            FROM messages WHERE {_ACTIVE} AND json_extract(meta,'$.api_session')=? ORDER BY id""", (sid,)):
        yield mid, original, json.loads(data)


def changes(db, sid, since):
    # Newer rows already contain their display text in app_payload.
    return [dict(message_id=mid, text=item["text"], revision=item["revision"])
            for mid, _, item in _rows(db, sid) if mid <= since]


def notes(path, sid, through):
    """Group by the first retained Web input after each edit, including API history."""
    grouped = {}
    existing = isinstance(path, sqlite3.Connection)
    source = nullcontext(path) if existing else closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro", uri=True))
    with source as db:
        if not existing:
            db.execute("BEGIN")
        for _, original, item in _rows(db, sid):
            if item["after_id"] >= through:
                continue
            carrier = db.execute("""SELECT id FROM messages WHERE id>? AND id<=? AND direction='in'
                AND kind='user' AND json_extract(meta,'$.api_session')=? AND json_extract(meta,'$.channel')='web'
                AND json_extract(meta,'$.source')='relay' AND json_extract(meta,'$.web_deleted') IS NULL
                AND json_extract(meta,'$.web_recalled') IS NULL ORDER BY id LIMIT 1""",
                (item["after_id"], through, sid)).fetchone()
            if carrier:
                excerpt = original if len(original) <= 48 else original[:45] + "…"
                grouped.setdefault(carrier[0], []).append({"原句": excerpt, "更正为": item["text"]})
    return {mid: "【用户更正先前消息，以更正后的文字为准，无需重新回答】\n" +
            json.dumps(lines, ensure_ascii=False, separators=(",", ":")) for mid, lines in grouped.items()}


def with_note(text, note):
    return note + "\n\n【当前用户消息】\n" + text if note else text
