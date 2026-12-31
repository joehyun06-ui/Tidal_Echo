"""Native Codex conversation versions, with no inference during a fork.

The relay owns copies of visible messages; Codex owns model context. A durable
receipt prevents replaying an uncertain native RPC. Turn bindings for copied
messages live separately from usage/jobs, so copies cannot count as new work.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import uuid
from contextlib import closing

from . import codex_generation_store as store
from . import web_codex_voice as voice
from .codex_canary_ingress import CodexCanaryIngressError
from .codex_generation_images import MAX_IMAGES, load_history_images
from .codex_generation_protocol import CodexGenerationError
from .web_session_fork import ForkError, validate_resend_images


def _request(body):
    fields = {"request_id", "message_id", "mode"}
    if not isinstance(body, dict) or set(body) not in (fields, fields | {"image_draft"}, fields | {"voice_draft"}):
        raise ForkError("invalid_fork_request", 400)
    try:
        request_id = str(uuid.UUID(body["request_id"]))
    except (ValueError, TypeError, AttributeError):
        raise ForkError("invalid_fork_request", 400) from None
    if (type(body["message_id"]) is not int or body["message_id"] <= 0
            or body["mode"] not in {"branch", "edit", "regenerate"}):
        raise ForkError("invalid_fork_request", 400)
    if "image_draft" in body or "voice_draft" in body:
        draft = body.get("voice_draft", body.get("image_draft"))
        if (body["mode"] != "branch" or not isinstance(draft, dict) or set(draft) != {"text_sha256", "attachments"}
                or not isinstance(draft["text_sha256"], str) or len(draft["text_sha256"]) != 64
                or not isinstance(draft["attachments"], list) or not 1 <= len(draft["attachments"]) <= MAX_IMAGES):
            raise ForkError("invalid_fork_request", 400)
        audio = "voice_draft" in body
        if audio and len(draft["attachments"]) != 1:
            raise ForkError("invalid_fork_request", 400)
        if audio != any(isinstance(a, dict) and a.get("kind") == "audio" for a in draft["attachments"]):
            raise ForkError("invalid_fork_request", 400)
    return "codex-fork-" + request_id.replace("-", "")


def _tables(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS web_codex_forks (
        target TEXT PRIMARY KEY, fingerprint TEXT NOT NULL,
        phase TEXT NOT NULL, native TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS web_codex_fork_turns (
        message_id INTEGER PRIMARY KEY, turn_id TEXT NOT NULL)""")


def _source(authority, session_id, target):
    if authority.tombstone_for_session(target):
        raise ForkError("web_session_deleted", 410)
    source = authority.row_for_session(session_id)
    if not source:
        raise ForkError("web_session_not_found", 404)
    if source["provider"] != "codex":
        raise ForkError("fork_provider_mismatch")
    return source


def _pin(store_path, session_id):
    pin = store.get_session(store_path, session_id)
    if not pin or pin["status"] != "active":
        raise ForkError("codex_session_unavailable")
    with closing(store.connect(store_path)) as conn:
        if store.compaction_pending(conn, session_id) or store.message_cutover_pending(conn, session_id):
            raise ForkError("codex_generation_busy")
        busy = conn.execute(
            "SELECT 1 FROM codex_generation_jobs WHERE api_session=? "
            "AND status NOT IN ('completed','failed') LIMIT 1", (session_id,),
        ).fetchone()
    if busy:
        raise ForkError("codex_generation_busy")
    return pin


def branch_fingerprint(session_id, mid, manifest):
    identity = [session_id, mid, "branch", json.dumps(manifest, sort_keys=True)]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def _branch_draft(question, body):
    expected = body.get("voice_draft", body.get("image_draft"))
    if question is None or question["direction"] != "in":
        if expected is not None:
            raise ForkError("fork_draft_changed")
        return {}
    attachments = json.loads(question["meta"]).get("attachments") or []
    if expected is not None:
        digest = hashlib.sha256(question["text"].encode()).hexdigest()
        if expected["text_sha256"] != digest or expected["attachments"] != attachments:
            raise ForkError("fork_draft_changed")
        return {"draft_attachments": attachments}
    if attachments:
        # An older client can only restore the text portion of a draft.
        raise ForkError("fork_attachment_resend_unavailable")
    correction = json.loads(question["meta"]).get("web_correction")
    return {"draft": correction["text"] if correction else question["text"]}


def _prefix(conn, store_path, session_id, body, *, edit_version=False):
    from .web_message_deletion import retained_prompt
    retained = retained_prompt(conn, session_id, body["message_id"]) if body["mode"] == "regenerate" else None
    rows = conn.execute(
        "SELECT id,ts,direction,kind,text,meta FROM messages WHERE id<=? "
        "AND json_extract(meta,'$.api_session')=? "
        "AND json_extract(meta,'$.web_deleted') IS NULL AND kind IN ('user','voice','reply') ORDER BY id LIMIT 5001",
        (retained or body["message_id"], session_id),
    ).fetchall()
    if len(rows) > 5000 or sum(len(r["text"])+len(r["meta"]) for r in rows) > 8*1024*1024:
        raise ForkError("fork_history_too_large", 413)
    if not rows or rows[-1]["id"] != (retained or body["message_id"]):
        raise ForkError("fork_message_not_found", 404)
    selected, mode = rows[-1], body["mode"]
    if json.loads(selected["meta"]).get("web_recalled"):
        raise ForkError("fork_message_not_found", 404)
    if (mode == "edit" and selected["direction"] != "in"
            or mode == "regenerate" and retained is None and selected["direction"] != "out"):
        raise ForkError("fork_message_role_invalid")
    if mode == "regenerate":
        prompt = next((r for r in reversed(rows) if r["direction"] == "in"), None)
        if not prompt or json.loads(prompt["meta"]).get("web_recalled"):
            raise ForkError("fork_prompt_missing")
    else:
        prompt = selected
    # A native fork ends at a completed turn. Branching from a user message
    # therefore keeps that question as a draft instead of including its answer.
    if mode != "branch" or selected["direction"] == "in":
        kept = [r for r in rows if r["id"] < prompt["id"]]
    else:
        kept = rows
    bindings, voice_metadata = prefix_bindings(conn, store_path, session_id, rows, edit_version=edit_version)
    if mode == "regenerate" and bindings.get(selected["id"], "").startswith(("wake:", "replay:wake:")):
        raise ForkError("fork_prompt_missing")
    validate_prefix(rows if mode == "regenerate" and retained is None else kept, bindings)
    draft = _branch_draft(selected, body) if mode == "branch" else {}
    return kept, bindings, voice_metadata, draft, prompt if mode != "branch" or draft.get("draft_attachments") else None


def prefix_bindings(conn, store_path, session_id, rows, *, edit_version=False):
    bindings = {}
    voice_metadata = {}
    with closing(store.connect(store_path)) as jobs:
        columns = {r[1] for r in jobs.execute("PRAGMA table_info(codex_generation_jobs)")}
        attempt = "thread_attempt_id" if "thread_attempt_id" in columns else "NULL AS thread_attempt_id"
        for row in rows:
            copied = conn.execute(
                "SELECT turn_id FROM web_codex_fork_turns WHERE message_id=?", (row["id"],),
            ).fetchone()
            job = jobs.execute(
                "SELECT turn_id,status,input_digest,canonical_message_id,assistant_message_id," + attempt + " FROM codex_generation_jobs WHERE api_session=? "
                "AND (canonical_message_id=? OR assistant_message_id=?)",
                (session_id, row["id"], row["id"]),
            ).fetchone()
            if copied:
                bindings[row["id"]] = copied["turn_id"]
            elif job and job["status"] == "completed" and job["turn_id"]:
                # A combined answer ran on a temporary thread. Only its clean
                # exchange was injected into the parent, without a native ID.
                bindings[row["id"]] = ("rewrite:joint-" + str(job["canonical_message_id"])
                    if (job["thread_attempt_id"] or "").startswith("joint:") else job["turn_id"])
            elif edit_version and job and row["kind"] == "user" and row["direction"] == "in" and (
                    job["status"] == "failed" and job["assistant_message_id"] is None
                    and job["canonical_message_id"] == row["id"]):
                # A stopped turn with no reply is still a visible user message.
                bindings[row["id"]] = "prompt:" + str(row["id"])
            elif edit_version and job and job["status"] == "completed" and job["assistant_message_id"]:
                bindings[row["id"]] = "rewrite:stored-" + str(job["canonical_message_id"])
            meta = json.loads(row["meta"])
            if (not copied and not job and row["direction"] == "out" and meta.get("autonomous") is True
                    and meta.get("source") == "autonomous_wake" and meta.get("wake_provider") == "codex"):
                bindings[row["id"]] = "wake:" + str(row["id"])
            if voice.is_voice(row, meta):
                if job and job["status"] == "completed" and job["canonical_message_id"] == row["id"]:
                    voice_metadata[row["id"]] = voice.copy_metadata(meta, job["input_digest"])
                elif copied and meta.get("source") == "web_fork":
                    if meta.get(voice.DIGEST_KEY):
                        voice_metadata[row["id"]] = voice.copy_metadata(meta, meta[voice.DIGEST_KEY])
                    else:
                        voice_metadata[row["id"]] = voice.previous_copy_metadata(conn, jobs, row, meta, copied["turn_id"])
    return bindings, voice_metadata


def history_units(rows, bindings):
    """Recognize complete native turns, injected pairs and retained questions."""
    offset = 0
    while offset < len(rows):
        question = rows[offset]
        bound = bindings.get(question["id"], "")
        if json.loads(question["meta"]).get("web_recalled"):
            offset += 1
            continue
        if bound.startswith("replay:"):
            # Individually injected items retain their role even without a pair.
            yield question, None, bound
            offset += 1
            continue
        if question["direction"] == "out" and bound.startswith("wake:"):
            # A standalone wake is a visible message, not a question/answer pair.
            offset += 1
            continue
        if question["direction"] != "in" or not bound:
            raise ForkError("codex_fork_history_unavailable")
        if bound.startswith("prompt:"):
            yield question, None, bound
            offset += 1
            continue
        if offset + 1 == len(rows):
            raise ForkError("codex_fork_history_unavailable")
        reply = rows[offset+1]
        if reply["direction"] != "out" or bound != bindings.get(reply["id"]):
            raise ForkError("codex_fork_history_unavailable")
        yield question, reply, bound
        offset += 2


def validate_prefix(rows, bindings):
    for _ in history_units(rows, bindings):
        pass


def _bind_target(store_path, target, source_pin, native):
    source_pin = native.get("contract", source_pin)
    pin = store.pin_session(
        store_path, api_session=target, model=source_pin["model"],
        model_provider=source_pin["model_provider"],
        reasoning_effort=source_pin["reasoning_effort"], persona_hash=source_pin["persona_hash"],
    )
    if not native.get("thread_id"):
        return
    if pin["thread_id"] not in (None, native["thread_id"]):
        raise ForkError("fork_request_conflict")
    with closing(store.connect(store_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "UPDATE codex_sessions SET thread_id=?,thread_attempt_id=?,cwd=?,updated_at=? "
                "WHERE api_session=? AND status='active'",
                (native["thread_id"], native.get("edit_attempt", target), native["cwd"], store.now_iso(), target),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise


async def _history_images(runtime, question):
    attachments = json.loads(question["meta"]).get("attachments")
    if not attachments:
        return []
    upload_dir = getattr(runtime, "upload_dir", None)
    if upload_dir is None:
        raise ForkError("fork_history_attachment_unavailable")
    try:
        return await asyncio.to_thread(load_history_images, attachments, upload_dir)
    except CodexCanaryIngressError:
        raise ForkError("fork_history_attachment_unavailable") from None


def _native_plan(rows, bindings, target, rewritten):
    native_rows = rows[:-2] if rewritten is not None else rows
    units = list(history_units(native_rows, bindings))
    if rewritten is not None:
        question, reply = rows[-2:]
        if question["direction"] != "in" or json.loads(question["meta"]).get("web_recalled"):
            raise ForkError("rewrite_source_unavailable")
        units.append((question, reply, "rewrite:" + target))
    boundary = next((i for i in range(len(units)-1, -1, -1)
                     if not units[i][2].startswith(("rewrite:", "prompt:", "replay:"))), -1)
    return units[boundary][2] if boundary >= 0 else None, units[boundary+1:]


async def prepare_voice_history(runtime, plan, voice_metadata):
    texts = {}
    for question, _, binding in plan[1]:
        meta = json.loads(question["meta"])
        if voice.is_voice(question, meta):
            evidence = voice_metadata.get(question["id"], {})
            original, transcript, _ = await asyncio.to_thread(voice.verified_recording, question, {**meta, **evidence},
                evidence.get(voice.DIGEST_KEY), getattr(runtime, "upload_dir", None), getattr(runtime, "relay_db", None))
            # Rebuilt chats restore visible speech, never old hidden context snapshots.
            texts[question["id"]] = transcript if binding.startswith("replay:") else original
    return texts


async def _copy_native_prefix(runtime, pin, target, persona, plan, rewritten, voice_texts, *, attempt_id=None,
                              rewritten_images=None, selection=None, ephemeral=False):
    """Fork at the last retained native turn, then replay preserved injected items."""
    generation = runtime.foundation.generation
    attempt = attempt_id or target
    boundary, suffix = plan
    if not boundary and not suffix and not ephemeral:
        return {}
    if not pin["thread_id"]:
        raise ForkError("codex_fork_history_unavailable")
    transient = {"ephemeral": True} if ephemeral else {}
    if boundary is not None:
        thread = await generation.fork_thread(
            thread_id=pin["thread_id"], last_turn_id=boundary,
            api_session=target, attempt_id=attempt, model=pin["model"], model_provider=pin["model_provider"],
            reasoning_effort=pin["reasoning_effort"], persona=persona, **transient)
    else:
        if selection is None:
            selection = await generation.qualify(pin["model"], pin["reasoning_effort"])
        thread = await generation.start_thread(api_session=target, attempt_id=attempt, persona=persona,
                                               selection=selection, **transient)
        if thread.model_provider != pin["model_provider"] or thread.thread_id == pin["thread_id"]:
            raise ForkError("fork_provider_mismatch")
    try:
        await _append_suffix(runtime, thread, suffix, rewritten, voice_texts, rewritten_images, ephemeral)
    except BaseException:
        if ephemeral or attempt.startswith("recall-"):
            from contextlib import suppress
            with suppress(Exception):
                await generation.unsubscribe(thread_id=thread.thread_id)
        raise
    return {"thread_id": thread.thread_id, "cwd": str(thread.cwd)}


def _exchange(row, reply, text):
    if row["direction"] == "out":
        return None, text
    return text, reply["text"] if reply is not None else None


async def _append_suffix(runtime, thread, suffix, rewritten, voice_texts, rewritten_images, ephemeral):
    generation = runtime.foundation.generation
    pending = []
    for i, (question, reply, binding) in enumerate(suffix):
        replaced = rewritten is not None and i == len(suffix)-1
        user_text = voice_texts.get(question["id"], question["text"])
        if (not replaced and (ephemeral or binding.startswith("replay:"))
                and (question["direction"] == "out" or question["id"] in voice_texts
                     or not json.loads(question["meta"]).get("attachments"))):
            pending.append(_exchange(question, reply, user_text))
            continue
        if pending:
            await generation.append_text_history(thread.thread_id, pending)
            pending = []
        if question["id"] in voice_texts:
            images = []
        elif replaced and rewritten_images is not None:
            images = rewritten_images
        else:
            images = await _history_images(runtime, question)
        media = {"image_content": images} if images else {}
        if reply is None:
            if not images and not user_text.strip():
                raise ForkError("message_delete_native_prompt_unavailable")
            await generation.append_user_message(thread.thread_id, user_text, **media)
        else:
            text = rewritten["text"] if replaced else reply["text"]
            await generation.append_exchange(thread.thread_id, user_text, text, **media)
        del images, media
    if pending:
        await generation.append_text_history(thread.thread_id, pending)


def _text_edit(rows):
    return all(row["kind"] in ("user", "reply") and not json.loads(row["meta"]).get("attachments")
               and not voice.is_voice(row, json.loads(row["meta"])) for row in rows)


async def _restore_text_edit(runtime, pin, target, persona, rows, bindings, selection):
    """Restore a text version without relying on obsolete native turn IDs.

    Only replay validated messages strictly before the selected question. Never
    copy internal tool events, generated traces, or any of the discarded tail.
    """
    if not rows:
        return {}
    units = list(history_units(rows, bindings))
    generation = runtime.foundation.generation
    attempt = "edit-" + uuid.uuid4().hex
    thread = await generation.start_thread(api_session=target, attempt_id=attempt,
                                           persona=persona, selection=selection)
    if thread.model_provider != pin["model_provider"] or thread.thread_id == pin["thread_id"]:
        raise ForkError("fork_provider_mismatch")
    await generation.append_text_history(thread.thread_id, (
        _exchange(q, a, q["text"]) for q, a, _ in units))
    return {"thread_id": thread.thread_id, "cwd": str(thread.cwd), "edit_attempt": attempt}


def _edit_digest(rows, prompt):
    # Recheck the exact visible cut before publishing or resuming a ready copy.
    digest = hashlib.sha256()
    for row in (*rows, prompt):
        digest.update(json.dumps(list(row), ensure_ascii=False).encode())
    return digest.hexdigest()


def _restored_bindings(rows, bindings, target):
    # Injected exchanges have no turn IDs of their own. A later branch must
    # replay them rather than searching the new thread for the source IDs.
    for question, reply, _ in list(history_units(rows, bindings)):
        if reply is not None:
            key = "rewrite:" + target + ":" + str(question["id"])
            bindings[question["id"]] = bindings[reply["id"]] = key


async def fork_codex_conversation(authority, session_id, body, *, relay_db, runtime, lock, rewritten=None, message_version=False):
    if not runtime.generation_enabled:
        raise ForkError("codex_generation_disabled", 503)
    target = _request(body)
    # Only the /versions route has reserved a version edge. A regular
    # /fork must never acquire the extra privileges of a bound version.
    message_version = message_version and body["mode"] in {"edit", "regenerate"} and rewritten is None
    edit_version = message_version and body["mode"] == "edit"
    manifest = body.get("image_draft", body.get("voice_draft"))
    if manifest is not None and rewritten is None:
        fingerprint = branch_fingerprint(session_id, body["message_id"], manifest)
    else:
        identity = [session_id, body["message_id"], body["mode"]]
        if rewritten is not None:
            identity.append(rewritten)
        fingerprint = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    try:
        async with runtime.foundation.activity_gate.control():
            with lock:
                source = _source(authority, session_id, target)
                pin = _pin(runtime.config.store_path, session_id)
                persona = runtime.persona_loader()
                if (not isinstance(persona, str) or not persona.strip()
                        or hashlib.sha256(persona.encode()).hexdigest() != pin["persona_hash"]):
                    raise ForkError("codex_generation_persona_changed")
                with closing(sqlite3.connect(relay_db, timeout=20)) as conn:
                    conn.row_factory = sqlite3.Row
                    _tables(conn)
                    from . import web_elsewhere, web_worlds
                    if web_worlds.bound(conn, session_id):
                        persona = web_elsewhere.PERSONA
                    receipt = conn.execute("SELECT * FROM web_codex_forks WHERE target=?", (target,)).fetchone()
                    if receipt and receipt["fingerprint"] != fingerprint:
                        raise ForkError("fork_request_conflict")
                    existing = authority.row_for_session(target)
                    if existing:
                        if not receipt or receipt["phase"] != "copied" or existing["provider"] != "codex":
                            raise ForkError("fork_request_conflict")
                        result = {"ok": True, "created": existing, "duplicate": True}
                        if body["mode"] == "branch":
                            question = conn.execute("SELECT direction,text,meta FROM messages WHERE id=? AND direction='in' AND json_extract(meta,'$.api_session')=? AND json_extract(meta,'$.web_deleted') IS NULL", (body["message_id"], session_id)).fetchone()
                            result.update(_branch_draft(question, body))
                        return result
                    # A V98 native fork may have lost its result before any target
                    # was bound or published. Never repeat that RPC. Only an
                    # explicit edit of the same point may reserve one new rebuild.
                    rebuild = bool(receipt and receipt["phase"] in ("dispatching", "prepare_failed") and edit_version
                                  and receipt["native"] == "{}" and not store.get_session(runtime.config.store_path, target))
                    if receipt and receipt["phase"] in ("dispatching", "prepare_failed", "restoring") and not rebuild:
                        raise ForkError("codex_fork_result_unknown")
                    rows, bindings, voice_metadata, draft, resend_prompt = _prefix(
                        conn, runtime.config.store_path, session_id, body, edit_version=message_version)
                    restore = message_version and _text_edit(rows)
                    if rebuild and not restore:
                        raise ForkError("codex_fork_result_unknown")
                    if rewritten is not None:
                        if body["mode"] != "branch" or len(rows) < 2 or rows[-1]["text"] != rewritten["source"]:
                            raise ForkError("rewrite_source_changed")
                    native = json.loads(receipt["native"]) if receipt else None
            recording = None
            if resend_prompt is not None:
                upload_dir = getattr(runtime, "upload_dir", None)
                if voice.is_voice(resend_prompt, json.loads(resend_prompt["meta"])):
                    recording = await asyncio.to_thread(voice.recording_for_resend, resend_prompt,
                        voice_metadata.get(resend_prompt["id"], {}), upload_dir, body["mode"], relay_db)
                    if receipt and not rebuild and native.get("recording") != recording:
                        raise ForkError("fork_draft_changed")
                elif not receipt or rebuild or draft.get("draft_attachments"):
                    await asyncio.to_thread(validate_resend_images, resend_prompt, upload_dir)
            plan = _native_plan(rows, bindings, target, rewritten)
            voice_texts = await prepare_voice_history(runtime, plan, voice_metadata)
            if not receipt or rebuild:
                rewritten_images = None
                if rewritten is not None and rows[-2]["id"] not in voice_texts:
                    rewritten_images = await _history_images(runtime, rows[-2])
                selection = await runtime.foundation.generation.qualify(
                    pin["model"], pin["reasoning_effort"],
                    pinned_provider=pin["model_provider"] if message_version and pin["thread_id"] else None)
                # Persist before crossing the process boundary; no RPC retry on
                # timeout/restart, even if the upstream created an orphan thread.
                with sqlite3.connect(relay_db, timeout=20) as conn:
                    if rebuild:
                        reserved = conn.execute("""UPDATE web_codex_forks SET phase='restoring'
                            WHERE target=? AND fingerprint=? AND phase=? AND native='{}'""",
                            (target, fingerprint, receipt["phase"]))
                        if reserved.rowcount != 1:
                            raise ForkError("codex_fork_result_unknown")
                    else:
                        conn.execute("INSERT INTO web_codex_forks VALUES (?,?,?,?)",
                                     (target, fingerprint, "restoring" if restore else "dispatching",
                                      '{"native_edit":true}' if edit_version and not restore else "{}"))
                native = {"contract": {key: pin[key] for key in ("model", "model_provider", "reasoning_effort", "persona_hash")}}
                if recording:
                    native["recording"] = recording
                if restore:
                    native["edit_digest"] = _edit_digest(rows, resend_prompt)
                    try:
                        native.update(await _restore_text_edit(runtime, pin, target, persona, rows, bindings, selection))
                    except CodexGenerationError:
                        # No turn was requested and no target was bound. Only a
                        # later explicit save can prepare a different empty thread.
                        with sqlite3.connect(relay_db, timeout=20) as conn:
                            conn.execute("UPDATE web_codex_forks SET phase='prepare_failed' "
                                         "WHERE target=? AND phase='restoring'", (target,))
                        raise
                else:
                    native.update(await _copy_native_prefix(runtime, pin, target, persona, plan, rewritten, voice_texts,
                                                            rewritten_images=rewritten_images, selection=selection))
                with sqlite3.connect(relay_db, timeout=20) as conn:
                    conn.execute("UPDATE web_codex_forks SET phase='ready',native=? WHERE target=?", (json.dumps(native), target))
            with lock:
                source = _source(authority, session_id, target)
                current = store.get_session(runtime.config.store_path, session_id)
                if not current or current["status"] != "active" or current["thread_id"] != pin["thread_id"]:
                    raise ForkError("codex_session_unavailable")
                if message_version and any(current[key] != value for key, value in native.get("contract", {}).items()):
                    raise ForkError("fork_draft_changed")
                if rewritten is not None:
                    with sqlite3.connect(relay_db) as db:
                        original = db.execute("SELECT text FROM messages WHERE id=? AND json_extract(meta,'$.api_session')=?",
                                              (body["message_id"], session_id)).fetchone()
                    if not original or original[0] != rewritten["source"]:
                        raise ForkError("rewrite_source_changed")
                if "edit_digest" in native:
                    _pin(runtime.config.store_path, session_id)
                    with closing(sqlite3.connect(relay_db, timeout=20)) as db:
                        db.row_factory = sqlite3.Row
                        latest, _, _, _, prompt = _prefix(db, runtime.config.store_path, session_id, body, edit_version=True)
                    if _edit_digest(latest, prompt) != native["edit_digest"]:
                        raise ForkError("fork_draft_changed")
                    _restored_bindings(rows, bindings, target)
                _bind_target(runtime.config.store_path, target, pin, native)
                suffix = {"branch": " · 分支", "edit": " · 编辑", "regenerate": " · 新回答"}[body["mode"]]
                new = authority.new_row(title=source["title"][:120-len(suffix)]+suffix, provider="codex", session_id=target)
                with sqlite3.connect(relay_db, timeout=20) as conn:
                    phase = conn.execute("SELECT phase FROM web_codex_forks WHERE target=?", (target,)).fetchone()[0]
                    if phase != "copied":
                        # Context and message copies commit before authority publication.
                        conn.row_factory = sqlite3.Row
                        from .web_session_context import copy_in_transaction
                        copy_in_transaction(conn, session_id, target)
                        if body["mode"] == "branch" and rewritten is None:
                            from .web_branch_map import record
                            record(conn, target, session_id, body["message_id"], fingerprint)
                        if draft.get("draft_attachments"):
                            from .web_session_delete import retain_branch_uploads
                            retain_branch_uploads(conn, target, draft["draft_attachments"])
                        from .web_message_quote import copy_id
                        copied_ids = {}
                        for row in rows:
                            meta = {"api_session": target, "source": "web_fork", "provider": "codex",
                                    "branch_origin": {"session_id": session_id, "message_id": row["id"]}}
                            text, binding = row["text"], bindings[row["id"]]
                            if binding.startswith(("wake:", "replay:wake:")):
                                meta.update(autonomous=True,wake_provider="codex")
                            source_meta = json.loads(row["meta"])
                            if source_meta.get("web_correction"):
                                # A fork may end before its first corrected turn. The
                                # new branch carries a local copy with no parent ID.
                                meta["web_correction"] = {**source_meta["web_correction"], "after_id": 0}
                            if source_meta.get("web_recalled") is True:
                                meta["web_recalled"] = True
                            if voice.is_voice(row, source_meta):
                                meta.update(voice_metadata.get(row["id"]) or voice.copy_metadata(source_meta, None))
                            attachments = source_meta.get("attachments")
                            if attachments:
                                meta["attachments"] = attachments
                            if rewritten is not None and row["id"] in (rows[-2]["id"], rows[-1]["id"]):
                                binding = "rewrite:" + target
                                if row["id"] == rows[-1]["id"]:
                                    text = rewritten["text"]
                                    meta = {"api_session": target, "provider": "codex", "source": "web_rewrite",
                                            "version_key": rewritten["version_key"], "version_usage": None}
                            copy_id(copied_ids, source_meta, meta)
                            copied = conn.execute("INSERT INTO messages (ts,direction,kind,text,meta) VALUES (?,?,?,?,?)",
                                (row["ts"], row["direction"], row["kind"], text, json.dumps(meta, ensure_ascii=False)))
                            copied_ids[row["id"]] = copied.lastrowid
                            if source_meta.get("interactive_cards"):
                                from .inline_cards import copy_cards
                                copy_cards(conn, row["id"], copied.lastrowid, source_meta, meta, rows[-1]["id"])
                            conn.execute("INSERT INTO web_codex_fork_turns VALUES (?,?)", (copied.lastrowid, binding))
                        conn.execute("UPDATE web_codex_forks SET phase='copied' WHERE target=?", (target,))
                authority.publish_row(new, activate=False)
            return {"ok": True, "created": new, "duplicate": bool(receipt), **draft}
    except CodexGenerationError as error:
        if message_version:
            import logging
            logging.getLogger(__name__).warning("codex_%s_preparation_failed category=%s", body["mode"], error.category)
        category = "codex_generation_busy" if error.category == "codex_generation_busy" else "codex_fork_unavailable"
        raise ForkError(category, 409 if category == "codex_generation_busy" else 503) from None
    except store.CodexGenerationStoreError:
        raise ForkError("codex_fork_storage_unavailable", 503) from None
