"""Public, turn-local evidence. No prompts, reasoning, tool payloads or results."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import re
import sqlite3

from .web_context_budget import counter
from .web_session_context import META_KEY, CURRENT_VERSION

_TOOL_STATES = frozenset(("pending", "approved", "executing", "completed", "failed",
                          "denied", "cancelled", "expired", "unknown"))
_TRACE_RESULTS = frozenset(("skip", "empty", "timeout", "invalid", "valid"))


def trace_outcomes(conn, sid, rows):
    """Decorate freshly decoded Web replies, never the stored message or model input.

    One read for a history page or a single completion. Only a bound thought_id
    creates a card. A successful writer can still fail to attach its result.
    """
    pending = {}
    for row in rows:
        meta = row.get("meta")
        if row.get("direction") != "out" or row.get("kind") != "reply" or not isinstance(meta, dict):
            continue
        facts = meta.get("public_process")
        if not isinstance(facts, dict):
            continue
        facts.pop("trace_writing", None)
        facts.pop("trace_info", None)
        provider = meta.get("provider")
        mid = counter(facts.get("question_id"))
        if (not mid or provider not in ("api", "codex") or facts.get("version") != 1
                or facts.get("provider") != provider or meta.get("api_session") != sid
                or meta.get("source") != provider + "_generation" or meta.get("channel") != "web"
                or meta.get("generation_id") != f"{provider}-gen-{mid}" or meta.get("reply_to") != str(mid)
                or meta.get("finish_reason") != "completed"
                or meta.get("web_deleted") is not None or meta.get("branch_origin") or meta.get("version_copy")):
            continue
        pending[mid] = (facts, bool(meta.get("thought_id")))
    if not pending:
        return
    try:
        slots = ",".join("?" for _ in pending)
        results = conn.execute(f"""SELECT j.mid, j.writing, j.snapshot FROM trace_observations j
            JOIN messages p ON p.id=j.mid WHERE j.sid=? AND j.mid IN ({slots})
            AND p.direction='in' AND p.kind='user' AND json_extract(p.meta,'$.api_session')=j.sid
            AND json_extract(p.meta,'$.channel')='web' AND json_extract(p.meta,'$.source')='relay'
            AND json_extract(p.meta,'$.web_deleted') IS NULL""", (sid, *pending)).fetchall()
    except sqlite3.Error:
        return  # A missing journal must not affect delivery or history.
    for mid, writing, snapshot_text in results:
        if mid not in pending or writing not in _TRACE_RESULTS:
            continue
        facts, attached = pending[mid]
        if not attached:
            facts["trace_writing"] = writing
        # Project only closed categories, never the raw state, scores, or a phrase.
        try:
            data = json.loads(snapshot_text)
        except (ValueError, TypeError, RecursionError):
            continue
        if (not isinstance(data, dict) or data.get("cadence") not in ("natural", "companion")
                or type(data.get("prepared")) is not bool):
            continue
        info = {"mode": data["cadence"], "prepared": data["prepared"]}
        if data.get("sensing") in ("ok", "timeout", "error", "rules", "combined", "excluded"):
            info["sensing"] = data["sensing"]
        if writing == "skip" and data.get("reason") in ("repeat", "pause", "excluded", "rest", "closed", "stop", "none"):
            info["reason"] = data["reason"]
        facts["trace_info"] = info


def _model(model):
    if (isinstance(model, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}", model)
            and "://" not in model and not model.lower().startswith(("sk-", "ghp_", "bearer"))):
        return {"model": model}
    return {}


def timing(model, start, end=None):
    """Codex elapsed time is admission to observation, including the queue."""
    fields = _model(model)
    try:
        begin = datetime.fromisoformat(start)
        stop = datetime.now(timezone.utc) if end is None else datetime.fromisoformat(end)
        ms = round((stop - begin).total_seconds() * 1000)
        if counter(ms) is not None:
            fields["elapsed_ms"] = ms
    except (TypeError, ValueError, OverflowError):
        pass
    return fields


def _tools(conn, provider, sid, mid):
    table = "web_mcp_actions" if provider == "api" else "web_mcp_codex_actions"
    # Only project statuses. Tool names, arguments, URLs and outputs can all
    # contain private data. A missing ledger is different from an empty one.
    try:
        rows = conn.execute(f"""SELECT status FROM {table} WHERE session_id=? AND message_id=?
                                ORDER BY created_at,rowid LIMIT 25""", (sid, mid)).fetchall()
    except sqlite3.Error:
        return {}
    return {"tools": [r[0] if r[0] in _TOOL_STATES else "unknown" for r in rows[:24]],
            "tools_truncated": len(rows) > 24}


def snapshot(conn, provider, sid, mid, source, *, details=None, final=False, completed=False):
    """Derive a closed set of facts from the canonical question and its own turn."""
    if (provider not in ("api", "codex") or not counter(mid) or not isinstance(source, dict)
            or source.get("api_session") != sid or
            source.get("channel") != "web" or source.get("source") != "relay" or
            source.get("web_deleted") is not None or source.get("provider", provider) != provider):
        return None
    info = {"version": 1, "provider": provider, "question_id": mid}
    attachments = source.get("attachments") or []
    if isinstance(attachments, list):
        info["images"] = sum(isinstance(a, dict) and a.get("kind") == "image" for a in attachments)
    if source.get("transcribed") is True:
        info["transcript"] = True
    context = source.get(META_KEY)
    if isinstance(context, dict) and context.get("version") in (1, CURRENT_VERSION):
        info["context"] = [k for k in ("state", "relationship", "time") if context.get(k)]
    info.update(_tools(conn, provider, sid, mid))
    details = details if isinstance(details, dict) else {}
    from .web_turn_sources import receipt
    inputs = receipt(conn, provider, sid, mid, source, details, final=final, completed=completed)
    if inputs:
        info["materials"] = inputs
    if provider == "api":
        for key in ("history_messages", "history_images", "omitted_groups", "history_excerpted", "corrections"):
            if counter(details.get(key)) is not None:
                info[key] = details[key]
    else:
        info.update(timing(details.get("model"), details.get("created_at"), details.get("updated_at"))
                    if details.get("updated_at") else _model(details.get("model")))
        # The budget table is latest-only. Never assign a later observation to
        # an earlier answer. Freeze the verified values with the answer here.
        try:
            row = conn.execute("SELECT payload FROM web_context_observations WHERE session_id=?", (sid,)).fetchone()
            data = json.loads(row[0]) if row else {}
            if isinstance(data, dict) and counter(data.get("canonical_message_id")) == mid:
                for key in ("context_tokens", "context_window"):
                    if counter(data.get(key)) is not None:
                        info[key] = data[key]
                if "model" not in info:
                    info.update(_model(data.get("model")))
        except (sqlite3.Error, ValueError, TypeError):
            pass
    return info


def add_live_facts(conn, provider, sid, generation):
    """A turn stopped before its first word has no answer to carry its facts."""
    mid = generation.get("canonical_message_id")
    no_reply = (generation.get("terminal") is True and generation.get("assistant_message_id") is None
                and generation.get("status") in ("interrupted", "failed"))
    if not counter(mid) or (generation.get("terminal") is not False and not no_reply):
        return
    try:
        row = conn.execute("SELECT meta FROM messages WHERE id=? AND direction='in' AND kind='user'",
                           (mid,)).fetchone()
        facts = snapshot(conn, provider, sid, mid, json.loads(row[0])) if row else None
    except (sqlite3.Error, ValueError, TypeError):
        return  # Optional evidence must not disable stop/recovery.
    if facts:
        generation["public_process"] = facts
