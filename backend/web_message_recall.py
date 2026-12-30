"""Recall exactly one incoming message. No branch truncation or native thread mutation."""
from contextlib import closing
import json

from . import api_web_generation, web_message_versions as versions
from .web_session_fork import ForkError

NOTICE = "你撤回了一条消息"


def ids(db, sid):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_message_recalls'").fetchone():
        return []
    return [r[0] for r in db.execute("SELECT message_id FROM web_message_recalls WHERE session_id=?", (sid,))]


def recall(authority, path, sid, mid, body, *, store_path=None):
    if (not isinstance(body, dict) or set(body) != {"confirm"} or body["confirm"] is not True
            or type(mid) is not int or not 0 < mid < 2**53):
        raise ForkError("message_delete_invalid", 400)
    if sid == "__legacy__":
        raise ForkError("web_session_not_found", 404)
    session = authority.row_for_session(sid)
    if not session or session["provider"] not in ("api", "codex"):
        raise ForkError("web_session_not_found", 404)
    with closing(versions.connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("""SELECT meta FROM messages WHERE id=? AND direction='in' AND kind IN ('user','voice')
            AND json_extract(meta,'$.api_session')=? AND json_extract(meta,'$.web_deleted') IS NULL""",
                         (mid, sid)).fetchone()
        if not row:
            raise ForkError("message_delete_source_not_found", 404)
        meta = json.loads(row["meta"])
        result = dict(ok=True, api_session=sid, message_id=mid, recalled=True)
        if meta.get("web_recalled") is True:
            return result
        if session["provider"] == "codex":
            from . import codex_generation_store as store, web_codex_message_cutover as cutover
            if not store_path:
                raise ForkError("message_delete_unavailable", 503)
            with closing(store.connect(store_path, timeout_seconds=4)) as native:
                if cutover._busy(native, sid):
                    raise ForkError("message_delete_busy")
        else:
            try:
                api_web_generation.assert_idle(db, sid)
            except api_web_generation.ApiGenerationError:
                raise ForkError("message_delete_busy") from None
        # Keep only routing/version markers. A rich message may carry a second copy
        # of the user's text in its transcript, batch, attachment or context.
        marker = {k: meta[k] for k in ("api_session", "client_request_id", "provider", "channel",
                  "version_copy", "version_key", "api_generation_id", "generation_id") if k in meta}
        if isinstance(meta.get("branch_origin"), dict):
            marker["branch_origin"] = {k: meta["branch_origin"][k] for k in ("session_id", "message_id")
                                       if k in meta["branch_origin"]}
        marker["web_recalled"] = True
        from .web_session_delete import _attachment_names
        files = sorted(_attachment_names(row["meta"]))
        db.execute("""CREATE TABLE IF NOT EXISTS web_message_recalls(
            session_id TEXT NOT NULL, message_id INTEGER NOT NULL, uploads TEXT NOT NULL,
            PRIMARY KEY(session_id,message_id))""")
        db.execute("INSERT INTO web_message_recalls VALUES (?,?,?)", (sid, mid, json.dumps(files)))
        db.execute("UPDATE messages SET text=?, kind='user', meta=? WHERE id=?",
                   (NOTICE, json.dumps(marker, ensure_ascii=False), mid))
        return result
