"""Opt-in tool registration for an existing pre-bridge Web conversation.

The pinned App Server only accepts dynamic tools on thread/start. Restore a
private native thread without inference, then switch the existing session only
after verifying its exact original binding and visible messages again.
"""
import asyncio
import hashlib
import json
import uuid

from . import codex_generation_store as jobs
from . import web_codex_fork as fork
from . import web_context_budget, web_message_versions as versions
from .codex_generation_protocol import ModelSelection
from .web_mcp_settings import SettingsError


def check(value):
    if not value:
        raise SettingsError("codex_tools_conflict", 409)


def revision(pin):
    data = [pin["api_session"], pin["thread_id"], pin["updated_at"]]
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()


def offer(runtime, sid):
    pin = jobs.get_session(runtime.config.store_path, sid)
    if pin and pin["status"] == "active" and pin["thread_id"]:
        return revision(pin)
    return None


def _capture(integration, runtime, sid, body, *, publish=None):
    """Stage a verified snapshot or compare it before switching the binding."""
    manager = runtime.chat_mcp
    with integration._session_lock:
        owner = integration.session_authority.row_for_session(sid)
        check(owner and owner["provider"] == "codex")
        with manager.store.db() as db:
            pin = fork._pin(runtime.config.store_path, sid)
            check(pin["thread_id"] and body == {"enable_tools": revision(pin)})
            check(not db.execute("SELECT 1 FROM web_mcp_codex_threads WHERE thread_id=?",
                                 (pin["thread_id"],)).fetchone())
            check(not json.loads(manager.store.selection(db, sid)["plugins"]))
            persona = runtime.persona_loader()
            check(hashlib.sha256(persona.encode()).hexdigest() == pin["persona_hash"])
            from . import web_worlds
            check(not web_worlds.bound(db, sid))
            fork._tables(db)
            rows = versions.messages(db, sid, visible_only=True)
            check(0 < len(rows) <= 5000 and sum(len(r["text"])+len(r["meta"]) for r in rows) <= 8*1024*1024)
            if publish is None:
                bindings, voices = fork.prefix_bindings(db, runtime.config.store_path, sid, rows, edit_version=True)
                fork._restored_bindings(rows, bindings, sid)
                return pin, persona, rows, bindings, voices

            previous, original, bindings, native, attempt = publish
            check(pin == previous and rows == original)
            check(native["thread_id"] != pin["thread_id"] and db.execute(
                "SELECT 1 FROM web_mcp_codex_threads WHERE thread_id=?", (native["thread_id"],)).fetchone())
            # Restored pairs are injected items, not native turns on the new
            # thread. Later branches and deletions must replay that prefix.
            db.executemany("""INSERT INTO web_codex_fork_turns(message_id,turn_id) VALUES(?,?)
                ON CONFLICT(message_id) DO UPDATE SET turn_id=excluded.turn_id""", bindings.items())
            web_context_budget.delete(db, sid)
            changed = db.execute("""UPDATE codex.codex_sessions SET thread_id=?,thread_attempt_id=?,cwd=?,updated_at=?
                WHERE api_session=? AND thread_id=? AND status='active'""",
                (native["thread_id"], attempt, native["cwd"], jobs.now_iso(), sid, pin["thread_id"]))
            check(changed.rowcount == 1)


async def enable(integration, runtime, sid, body):
    manager = runtime.chat_mcp
    check(not manager.upgrading and not manager.active)
    manager.upgrading = True
    try:
        async with runtime.foundation.activity_gate.control():
            pin, persona, rows, bindings, voices = await asyncio.to_thread(
                _capture, integration, runtime, sid, body)
            selection = ModelSelection(pin["model"], pin["reasoning_effort"], pin["model_provider"])
            if fork._text_edit(rows):
                native = await fork._restore_text_edit(runtime, pin, sid, persona, rows, bindings, selection)
                attempt = native["edit_attempt"]
            else:
                plan = fork._native_plan(rows, bindings, sid, None)
                check(plan[0] is None)
                voice_text = await fork.prepare_voice_history(runtime, plan, voices)
                attempt = "tools-" + uuid.uuid4().hex
                native = await fork._copy_native_prefix(runtime, pin, sid, persona, plan, None, voice_text,
                                                       attempt_id=attempt, selection=selection)
            await asyncio.to_thread(_capture, integration, runtime, sid, body,
                                    publish=(pin, rows, bindings, native, attempt))
            return {"ok": True, "contract_version": 1, "api_session": sid, "supported": True}
    finally:
        manager.upgrading = False
