"""Withdraw one visible prompt. Codex publishes only a fully restored conversation."""
import asyncio
from contextlib import closing
import hashlib
import json
import uuid

from . import api_web_generation, web_message_versions as versions
from .web_session_fork import ForkError

NOTICE = "你撤回了一条消息"


def ids(db, sid):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_message_recalls'").fetchone():
        return []
    return [r[0] for r in db.execute("SELECT message_id FROM web_message_recalls WHERE session_id=?", (sid,))]


def _source(authority, db, sid, mid, body, provider):
    if (not isinstance(body, dict) or set(body) != {"confirm"} or body["confirm"] is not True
            or type(mid) is not int or not 0 < mid < 2**53):
        raise ForkError("message_delete_invalid", 400)
    if sid == "__legacy__":
        raise ForkError("web_session_not_found", 404)
    session = authority.row_for_session(sid)
    if not session or session["provider"] != provider:
        raise ForkError("web_session_not_found", 404)
    row = db.execute("""SELECT meta FROM messages WHERE id=? AND direction='in' AND kind IN ('user','voice')
        AND json_extract(meta,'$.api_session')=? AND json_extract(meta,'$.web_deleted') IS NULL""",
                     (mid, sid)).fetchone()
    if not row:
        raise ForkError("message_delete_source_not_found", 404)
    return json.loads(row["meta"])


def _mark(db, sid, mid, meta, rid=None):
    # Keep only routing/version markers. A rich message may carry a second copy
    # of the user's text in its transcript, batch, attachment or context.
    marker = {k: meta[k] for k in ("api_session", "client_request_id", "provider", "channel",
              "version_copy", "version_key", "api_generation_id", "generation_id") if k in meta}
    if isinstance(meta.get("branch_origin"), dict):
        marker["branch_origin"] = {k: meta["branch_origin"][k] for k in ("session_id", "message_id")
                                   if k in meta["branch_origin"]}
    marker["web_recalled"] = True
    from .web_session_delete import _attachment_names
    files = sorted(_attachment_names(json.dumps(meta)))
    db.execute("""CREATE TABLE IF NOT EXISTS web_message_recalls(
        session_id TEXT NOT NULL, message_id INTEGER NOT NULL, uploads TEXT NOT NULL, native_request TEXT,
        PRIMARY KEY(session_id,message_id))""")
    if not any(c[1] == "native_request" for c in db.execute("PRAGMA table_info(web_message_recalls)")):
        db.execute("ALTER TABLE web_message_recalls ADD COLUMN native_request TEXT")
    db.execute("""INSERT INTO web_message_recalls(session_id,message_id,uploads,native_request)
                  VALUES (?,?,?,?)""", (sid, mid, json.dumps(files), rid))
    db.execute("UPDATE messages SET text=?, kind='user', meta=? WHERE id=?",
               (NOTICE, json.dumps(marker, ensure_ascii=False), mid))


def recall(authority, path, sid, mid, body):
    with closing(versions.connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        meta = _source(authority, db, sid, mid, body, "api")
        if not meta.get("web_recalled"):
            try:
                api_web_generation.assert_idle(db, sid)
            except api_web_generation.ApiGenerationError:
                raise ForkError("message_delete_busy") from None
            _mark(db, sid, mid, meta)
    return dict(ok=True, api_session=sid, message_id=mid, recalled=True)


def _snapshot(db, sid):
    rows = versions.messages(db, sid, visible_only=True)
    # Fail before dispatch instead of publishing a truncated context.
    if len(rows) > 5000 or sum(len(r["text"]) + len(r["meta"]) for r in rows) > 8*1024*1024:
        raise ForkError("message_delete_history_too_large", 413)
    return rows


def _replay(rows, mid):
    bindings, units = {}, []
    for row in rows:
        meta = json.loads(row["meta"])
        wake = row["direction"] == "out" and meta.get("autonomous") is True
        binding = ("replay:wake:" if wake else "replay:item:") + str(row["id"])
        bindings[row["id"]] = binding
        if row["id"] == mid or meta.get("web_recalled"):
            continue
        if row["direction"] not in ("in", "out"):
            raise ForkError("codex_fork_history_unavailable")
        if meta.get("web_correction"):
            row = {**row, "text": meta["web_correction"]["text"]}
        units.append((row, None, binding))
    return bindings, (None, units)


async def recall_codex(authority, path, sid, mid, body, *, runtime, lock):
    """Never fork the old thread. A retained reply may have no user message."""
    from . import web_codex_fork as history, web_codex_message_cutover as cutover
    from . import web_elsewhere, web_context_budget, web_codex_voice
    from .codex_generation_protocol import ModelSelection

    if runtime is None or not runtime.generation_enabled:
        raise ForkError("message_delete_unavailable", 503)
    store = runtime.config.store_path
    result = dict(ok=True, api_session=sid, message_id=mid, recalled=True)
    rid = "recall-" + uuid.uuid4().hex
    async with runtime.foundation.activity_gate.control():
        with lock, closing(versions.connect(path)) as db:
            db.execute("BEGIN")
            meta = _source(authority, db, sid, mid, body, "codex")
            if meta.get("web_recalled"):
                # A previous request may have committed its relay receipt immediately
                # before a local failure. Complete only that exact pending switch.
                if any(c[1] == "native_request" for c in db.execute("PRAGMA table_info(web_message_recalls)")):
                    receipt = db.execute("SELECT native_request FROM web_message_recalls WHERE session_id=? AND message_id=?",
                                         (sid, mid)).fetchone()
                    if receipt and receipt[0]:
                        cutover.recover(path, store, receipt[0])
                return result
            pin = history._pin(store, sid)
            persona = runtime.persona_loader()
            if not isinstance(persona, str) or hashlib.sha256(persona.encode()).hexdigest() != pin["persona_hash"]:
                raise ForkError("codex_generation_persona_changed")
            if web_elsewhere.in_world(path, sid):
                persona = web_elsewhere.PERSONA
            rows = _snapshot(db, sid)
            bindings, plan = _replay(rows, mid)
            # Only retained recordings require evidence from a job or an older fork.
            voices = [row for row, _, _ in plan[1] if web_codex_voice.is_voice(row, json.loads(row["meta"]))]
            history._tables(db)
            _, evidence = history.prefix_bindings(db, store, sid, voices)
        selection = ModelSelection(pin["model"], pin["reasoning_effort"], pin["model_provider"])
        async with asyncio.timeout(28):
            texts = await history.prepare_voice_history(runtime, plan, evidence)
            new = await history._copy_native_prefix(runtime, pin, sid, persona, plan, None, texts,
                                                    attempt_id=rid, selection=selection)
        if plan[1] and not new.get("thread_id"):
            raise ForkError("message_delete_native_unavailable")
        with lock:
            if history._pin(store, sid) != pin:
                raise ForkError("message_delete_changed")
            cutover.fence(store, rid, [(sid, pin["thread_id"], new.get("thread_id"), new.get("cwd"), None)])
            try:
                with closing(versions.connect(path)) as db, db:
                    db.execute("BEGIN IMMEDIATE")
                    _source(authority, db, sid, mid, body, "codex")
                    if _snapshot(db, sid) != rows:
                        raise ForkError("message_delete_changed")
                    _mark(db, sid, mid, meta, rid)
                    history._tables(db)
                    db.executemany("""INSERT INTO web_codex_fork_turns(message_id,turn_id) VALUES(?,?)
                        ON CONFLICT(message_id) DO UPDATE SET turn_id=excluded.turn_id""", bindings.items())
                    web_context_budget.delete(db, sid)
            finally:
                # Admission remains fenced if the process exits between these two stores.
                cutover.recover(path, store, rid)
    return result
