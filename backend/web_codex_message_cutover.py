"""Stage a retained native prefix before making a message deletion visible.

The source thread is retained for audit. A durable admission fence protects
the gap between the relay tombstone commit and the native pointer update.
"""
from contextlib import closing
import hashlib
from pathlib import Path

from . import codex_generation_store as store
from . import web_message_versions as versions
from .web_codex_fork import _copy_native_prefix, _native_plan, _pin, _tables, prefix_bindings, prepare_voice_history
from .web_session_fork import ForkError


def _busy(conn, sid):
    return (store.compaction_pending(conn, sid) or store.message_cutover_pending(conn, sid)
            or conn.execute("""SELECT 1 FROM codex_generation_jobs WHERE api_session=?
                              AND status NOT IN ('completed','failed') LIMIT 1""", (sid,)).fetchone())


async def prepare(runtime, relay_db, cuts, rid):
    persona = runtime.persona_loader()
    cutovers = []
    with closing(versions.connect(relay_db)) as conn:
        _tables(conn)
        for cut in cuts:
            sid = cut["sid"]
            pin = _pin(runtime.config.store_path, sid)
            if not isinstance(persona, str) or hashlib.sha256(persona.encode()).hexdigest() != pin["persona_hash"]:
                raise ForkError("codex_generation_persona_changed")
            rows = [r for r in versions.messages(conn, sid, visible_only=True) if r["id"] <= cut["after"]]
            bindings, voice_metadata = prefix_bindings(conn, runtime.config.store_path, sid, rows)
            prompt = rows[-1]["id"] if rows and rows[-1]["direction"] == "in" else None
            if prompt:
                bindings[prompt] = "prompt:" + rid
            plan = _native_plan(rows, bindings, sid, None)
            cutovers.append((sid, pin, plan, voice_metadata, prompt))
    prepared = []
    for sid, pin, plan, voice_metadata, prompt in cutovers:
        try:
            voice_texts = await prepare_voice_history(runtime, plan, voice_metadata)
            from . import web_elsewhere
            scoped = web_elsewhere.PERSONA if web_elsewhere.in_world(relay_db, sid) else persona
            new = await _copy_native_prefix(runtime, pin, sid, scoped, plan, None, voice_texts, attempt_id=rid)
        except ForkError as error:
            if error.category in {"fork_history_attachment_unavailable", "rewrite_voice_recording_unavailable",
                                  "rewrite_voice_transcript_unavailable"}:
                raise ForkError("message_delete_attachment_unavailable") from None
            raise
        prepared.append((sid, pin["thread_id"], new.get("thread_id"), new.get("cwd"), prompt))
    return prepared


def fence(path, rid, prepared):
    with closing(store.connect(path, timeout_seconds=2)) as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS codex_message_cutovers (
                        session_id TEXT PRIMARY KEY, request_id TEXT NOT NULL, old_thread TEXT,
                        new_thread TEXT, new_cwd TEXT)""")
        conn.execute("BEGIN IMMEDIATE")
        for sid, old, new, cwd, _ in prepared:
            pin = conn.execute("SELECT status,thread_id FROM codex_sessions WHERE api_session=?", (sid,)).fetchone()
            if not pin or pin["status"] != "active" or pin["thread_id"] != old or _busy(conn, sid):
                raise ForkError("message_delete_busy")
            conn.execute("INSERT INTO codex_message_cutovers VALUES (?,?,?,?,?)", (sid, rid, old, new, cwd))
        conn.commit()


def recover(relay_db, path, only_request=None):
    """Resolve local fences only. Start or replay no native request on recovery."""
    if not Path(path).exists():
        return
    with closing(store.connect(path, timeout_seconds=2)) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='codex_message_cutovers' AND type='table'").fetchone():
            return
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute("SELECT * FROM codex_message_cutovers WHERE (? IS NULL OR request_id=?)",
                            (only_request, only_request)).fetchall()
        if not rows:
            conn.commit()
            return
        with closing(versions.connect(relay_db)) as relay:
            for row in rows:
                rid, sid = row["request_id"], row["session_id"]
                if rid.startswith("recall-"):
                    # Older deployments have no column until the first recall commits.
                    receipts = any(c[1] == "native_request" for c in relay.execute("PRAGMA table_info(web_message_recalls)"))
                    committed = receipts and relay.execute(
                        "SELECT 1 FROM web_message_recalls WHERE session_id=? AND native_request=?", (sid, rid)).fetchone()
                else:
                    receipts = relay.execute("SELECT 1 FROM sqlite_master WHERE name='web_message_delete_receipts'").fetchone()
                    committed = receipts and relay.execute(
                        "SELECT 1 FROM web_message_delete_receipts WHERE request_id=?", (rid,)).fetchone()
                if committed:
                    changed = conn.execute("""UPDATE codex_sessions SET thread_id=?,cwd=?,thread_attempt_id=?,updated_at=?
                        WHERE api_session=? AND status='active' AND thread_id IS ?""",
                        (row["new_thread"], row["new_cwd"], rid if row["new_thread"] else None,
                         store.now_iso(), sid, row["old_thread"]))
                    if changed.rowcount != 1:
                        raise ForkError("message_delete_native_recovery")
                conn.execute("DELETE FROM codex_message_cutovers WHERE session_id=?", (sid,))
        conn.commit()
