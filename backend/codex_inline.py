"""Generate optional heart and diary content on an isolated Codex thread.

Only the ephemeral thread may see the framing instruction or the card. Keep
the durable session subscribed until the public exchange has been accepted.
History operations never start inference. Do not retry an ambiguous turn.
"""
from __future__ import annotations

import asyncio
from contextlib import closing, suppress
from dataclasses import replace
import json

from . import codex_generation_store as store, web_codex_fork as history
from .codex_generation_images import ImageMessageInput
from .codex_generation_protocol import MAX_USER_TEXT_CHARS, ModelSelection
from .codex_generation_worker import _maybe_await
from .thought_store import connect
from .trace_inline import split
from .private_inline import Joint, project


def _checkpoint(path, job, parent):
    """Avoid replaying a compacted conversation or scanning earlier native turns."""
    sid = job["api_session"]
    with closing(store.connect(path)) as db:
        anchor = db.execute("""SELECT canonical_message_id,created_at FROM codex_generation_jobs
            WHERE api_session=? AND thread_id=? AND id<? AND status='completed'
            AND turn_id IS NOT NULL AND assistant_message_id IS NOT NULL ORDER BY id DESC LIMIT 1""",
            (sid, parent, job["id"])).fetchone()
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='web_codex_compactions'").fetchone():
            compact = db.execute("""SELECT turn_id,created_at FROM web_codex_compactions
                WHERE session_id=? AND thread_id=? AND status='completed' ORDER BY rowid DESC LIMIT 1""",
                (sid, parent)).fetchone()
            if compact and (not anchor or compact["created_at"] > anchor["created_at"]):
                if not compact["turn_id"]:
                    raise ValueError("compaction_unavailable")
                # The compactor and generation worker are mutually exclusive.
                floor = db.execute("""SELECT min(canonical_message_id) FROM codex_generation_jobs
                    WHERE api_session=? AND created_at>? AND id<=?""",
                    (sid, compact["created_at"], job["id"])).fetchone()[0]
                if not floor:
                    raise ValueError("compaction_unavailable")
                return floor, compact["turn_id"]
        return (anchor["canonical_message_id"] if anchor else 0), None


def _prefix(path, jobs, job, parent):
    """Use the same ownership, media and injected-turn rules as chat branches."""
    sid, mid = job["api_session"], job["canonical_message_id"]
    floor, compact = _checkpoint(jobs, job, parent)
    with connect(path) as db:
        history._tables(db)
        db.execute("BEGIN")
        rows = db.execute("""SELECT id,ts,direction,kind,text,meta FROM messages
            WHERE id BETWEEN ? AND ? AND json_extract(meta,'$.api_session')=?
            AND json_extract(meta,'$.web_deleted') IS NULL
            AND coalesce(json_extract(meta,'$.autonomous'),0)=0
            AND kind IN ('user','voice','reply') ORDER BY id LIMIT 5002""", (floor, mid, sid)).fetchall()
        if (not rows or len(rows) > 5001 or rows[-1]["id"] != mid or rows[-1]["direction"] != "in"
                or sum(len(r["text"])+len(r["meta"]) for r in rows) > 8*1024*1024):
            raise ValueError("history_unavailable")
        question = rows.pop()
        meta = json.loads(question["meta"])
        if meta.get("channel") != "web" or meta.get("source") != "relay":
            raise ValueError("question_unavailable")
        bindings, evidence = history.prefix_bindings(db, jobs, sid, rows, edit_version=True)
        plan = history._native_plan(rows, bindings, sid, None)
        if compact:
            if plan[0]:
                raise ValueError("compaction_mismatch")
            plan = (compact, plan[1])
        elif floor and (not rows or rows[0]["id"] != floor or not plan[0]):
            raise ValueError("anchor_unavailable")
        for unit in [*plan[1], (question, None, None)]:
            for row in unit[:2]:
                if row is None:
                    continue
                metadata = json.loads(row["meta"])
                if (metadata.get("channel") != "web" and metadata.get("source") != "web_fork"
                        or any(metadata.get(k) is not None for k in ("private", "whisper", "sensitive", "ephemeral"))):
                    raise ValueError("history_unavailable")
        return plan, evidence, question


async def _prepare(worker, job, session, persona):
    runtime = worker.runtime
    plan, evidence, q = await asyncio.to_thread(
        _prefix, runtime.relay_db, worker.store_path, job, session["thread_id"])
    if not plan[0] and worker.chat_mcp.unregistered:
        # Do not add dynamic tools to a legacy session via a fresh start.
        raise ValueError("unregistered")
    texts = await history.prepare_voice_history(runtime, plan, evidence)
    meta = json.loads(q["meta"])
    if history.voice.is_voice(q, meta):
        text = await asyncio.to_thread(history.voice.history_text, q, meta, job["input_digest"],
                                       getattr(runtime, "upload_dir", None), runtime.relay_db)
        images = []
    else:
        text = q["text"]
        images = await history._history_images(runtime, q)
    selected = ModelSelection(session["model"], session.get("reasoning_effort"), session["model_provider"])
    child = await history._copy_native_prefix(
        runtime, session, job["api_session"], persona, plan, None, texts,
        attempt_id="joint", selection=selected, ephemeral=True)
    return child, text, images


def _receipt(path, job):
    """Only an exact relay receipt proves delivery after a lost callback ACK."""
    with connect(path) as db:
        rows = db.execute("""SELECT id FROM messages WHERE kind='reply' AND direction='out'
            AND json_extract(meta,'$.web_deleted') IS NULL AND json_extract(meta,'$.channel')='web'
            AND json_extract(meta,'$.source')='codex_generation'
            AND json_extract(meta,'$.api_session')=? AND json_extract(meta,'$.generation_id')=?
            AND json_extract(meta,'$.codex_callback_identity')=? AND json_extract(meta,'$.client_message_id')=?
            AND CAST(json_extract(meta,'$.reply_to') AS TEXT)=? LIMIT 2""",
            (job["api_session"], job["generation_id"], job["callback_identity"],
             job["client_message_id"], str(job["canonical_message_id"]))).fetchall()
        if len(rows) == 1:
            return rows[0]["id"]


async def recover(worker, job):
    # A temporary thread cannot be resumed after a restart. Never resume the
    # parent to look for its turn or replay an uncertain injection/inference.
    if job["status"] == "callback_pending":
        receipt = await asyncio.to_thread(_receipt, worker.runtime.relay_db, job)
        if receipt:
            store.mark_completed(worker.store_path, job_id=job["id"], assistant_message_id=receipt)
            return
    store.mark_failed(worker.store_path, job_id=job["id"], category="codex_generation_reconcile_unresolved")


async def _terminal(worker, job, session, inline, question, images):
    turn, thread = job["turn_id"], job["thread_id"]
    try:
        event, usage = await worker.event_inbox.wait_terminal(turn, timeout_seconds=worker.turn_timeout_seconds)
    except TimeoutError:
        with suppress(Exception):
            await worker.protocol.interrupt(thread_id=thread, turn_id=turn)
        raise
    finally:
        await worker.event_inbox.discard(turn)
    status = getattr(event, "turn_status", None)
    if (event.method != "turn/completed" or event.thread_id != thread or event.turn_id != turn
            or status not in ("completed", "interrupted", "failed")):
        raise ValueError("terminal_mismatch")
    raw = getattr(event, "final_answer", None)
    if not raw and status in ("completed", "interrupted"):
        item = worker.runtime.progress.turns.get((thread, turn))
        if item and not item.get("truncated") and (item["done"] or status == "interrupted"):
            raw = item["text"]
    answer = ""
    if raw and status == "completed":
        answer = await asyncio.to_thread(inline.finish, raw)
    elif raw and status == "interrupted":
        safe = inline.public(project(raw, live=True)[0], live=True) if isinstance(inline, Joint) else raw
        answer = split(safe, live=True)[0]
    if status == "completed" and not answer.strip():
        status = "failed"
    updated = store.record_reconciled_turn(worker.store_path, job_id=job["id"], turn_id=turn,
        status=status, deliver_partial=status == "interrupted" and bool(answer.strip()))
    if updated["status"] != "callback_pending":
        # A fresh empty thread has no rollout to resume after a restart.
        # Preserve only the verified question, as for a retained prompt on edit.
        if session.get("thread_attempt_id") == f"attempt-{job['id']}-{job['attempt_count']}":
            await worker.protocol.append_user_message(session["thread_id"], question, image_content=images)
        return
    if status == "completed" and isinstance(inline, Joint) and inline.quote_id:
        updated = {**updated, "web_quote_id": inline.quote_id}
    try:
        receipt = await _maybe_await(worker.completion_callback(
            {**updated, "model": session.get("model")}, answer, usage))
    except Exception:
        receipt = None
    if type(receipt) is not int or receipt < 1:
        receipt = await asyncio.to_thread(_receipt, worker.runtime.relay_db, updated)
        if receipt is None:
            return
    if isinstance(inline, Joint) and inline.chat and inline.chat.split and "|||" in answer:
        from .chat_rhythm import paragraphs
        answer = "\n\n".join(paragraphs(answer))
    await worker.protocol.append_exchange(session["thread_id"], question, answer, image_content=images)
    store.mark_completed(worker.store_path, job_id=job["id"], assistant_message_id=receipt)
    if status == "completed" and isinstance(inline, Joint) and not worker.chat_mcp.stopping:
        outcome = await asyncio.to_thread(inline.commit, receipt)
        if outcome:
            from .web_private_room import deliver_receipt
            from .web_codex_rewrite import generate

            async def confirm(instruction, notice):
                # Use a fresh tool-free thread. Neither the original draft nor
                # the acknowledgement may enter the durable parent thread.
                return await generate(worker.runtime, inline.sid, f"ack-{inline.mid}",
                                      instruction, notice, owned_session=session, receipt=True)

            await deliver_receipt(inline.plan, outcome, confirm)


async def dispatch(worker, job_id, session, text, persona, inline):
    """Return False only *before* dispatch, allowing a single plain reply."""
    body = text.text if isinstance(text, ImageMessageInput) else text
    augmented = inline.instruction + "\n\n【当前用户消息】\n" + body
    if len(augmented) > MAX_USER_TEXT_CHARS:
        return False
    if isinstance(text, ImageMessageInput):
        augmented = replace(text, text=augmented)
    try:
        job = store.get_job(worker.store_path, job_id)
        if (job["api_session"] != inline.sid or job["canonical_message_id"] != inline.mid
                or session["api_session"] != inline.sid or job["status"] != "processing"):
            raise ValueError("job_mismatch")
        child, question, images = await _prepare(worker, job, session, persona)
    except Exception:
        return False
    progress = getattr(worker.runtime, "progress", None)
    if isinstance(inline, Joint):
        worker.chat_mcp.private_nonce = inline.tool_guard
        if progress is not None:
            progress.private_threads.add(child["thread_id"])
            if ((inline.chat and (inline.chat.split or inline.muted or inline.chat.prefs["allow"]))
                    or inline.record or inline.scene or (inline.book and inline.book.writing)):
                progress.held_threads.add(child["thread_id"])
            if (inline.story or inline.box or inline.bubble or inline.chat or inline.wake or inline.book or inline.scene or inline.record or inline.clock or inline.living) and hasattr(progress, "mood_guards"):
                progress.mood_guards[child["thread_id"]] = inline.guard
    try:
        from .web_handoff import codex_input
        augmented = await asyncio.to_thread(codex_input, worker.runtime.relay_db, inline.sid, inline.mid, augmented)
        job = store.begin_turn_dispatch(worker.store_path, job_id=job_id,
            companion=(session["thread_id"], child["thread_id"], child["cwd"]))
        started = await worker.protocol.start_turn(thread_id=child["thread_id"],
            client_message_id=job["client_message_id"], text=augmented,
            model=session["model"], reasoning_effort=session.get("reasoning_effort"))
        job = store.record_turn_started(worker.store_path, job_id=job_id, turn_id=started.turn_id)
        await _terminal(worker, job, session, inline, question, images)
    except Exception:
        current = store.get_job(worker.store_path, job_id)
        if current["status"] not in ("completed", "failed", "callback_pending"):
            store.mark_failed(worker.store_path, job_id=job_id, category="codex_generation_reconcile_unresolved")
    finally:
        try:
            await worker._unsubscribe(child)
            await worker._unsubscribe(session)
        finally:
            if isinstance(inline, Joint):
                worker.chat_mcp.private_nonce = None
                if progress is not None:
                    for key in tuple(progress.turns):
                        if key[0] == child["thread_id"]:
                            progress.turns.pop(key, None)
                    progress.private_threads.discard(child["thread_id"])
                    getattr(progress, "held_threads", set()).discard(child["thread_id"])
                    getattr(progress, "mood_guards", {}).pop(child["thread_id"], None)
    return True
