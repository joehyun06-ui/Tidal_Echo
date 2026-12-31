"""Re-use verified, recent settings on a resumed native Web thread only."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3

from .web_context_budget import counter
from .web_core_settings import has_resident
from .web_session_context import META_KEY, prompt_parts


MAX_REFERENCES = 3
BOUNDARY = "\n\n【当前用户消息】\n"


def _read(path):
    conn = sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True, timeout=.05)
    conn.row_factory = sqlite3.Row
    return conn


def _snapshot(conn, sid, mid):
    row = conn.execute("""SELECT text,meta FROM messages WHERE id=? AND direction='in'
        AND kind='user' AND json_extract(meta,'$.api_session')=?
        AND json_extract(meta,'$.web_deleted') IS NULL""", (mid, sid)).fetchone()
    if not row:
        raise ValueError
    meta = json.loads(row["meta"])
    if (meta.get("channel") != "web" or meta.get("source") != "relay" or meta.get("voice")
            or meta.get("attachments") or meta.get("transcribed") or meta.get("codex_recording")):
        raise ValueError
    fixed, tail = prompt_parts(meta, conn)
    value = meta[META_KEY]
    resident = has_resident(conn, value.get("core_refs"))
    if not fixed or not (value["state"] or value["relationship"] or resident):
        raise ValueError
    reference = f"【本轮上下文】沿用上方设置#{value['revision']}。"
    if resident:
        reference += "沿用常驻核心设定，按需资料仅以本轮提供的为准。"
    from .web_message_correction import notes
    notice = notes(conn, sid, mid).get(mid)
    if notice:
        tail = (tail + "\n" + notice).strip()
    return fixed, tail + BOUNDARY + row["text"], reference


def _eligible(conn, sid, previous, size):
    row = conn.execute("SELECT payload FROM web_context_observations WHERE session_id=?", (sid,)).fetchone()
    if not row:
        return False
    budget = json.loads(row[0])
    used, window = counter(budget.get("context_tokens")), counter(budget.get("context_window"))
    compact = budget.get("compaction")
    if compact and (compact.get("status") != "completed" or
                    compact.get("observed_at", "") >= previous[-1]["created_at"]):
        return False
    return (budget.get("canonical_message_id") == previous[0]["canonical_message_id"]
            and used and window and (used + size) * 4 < window * 3)


def _native_text(turn, prior):
    if (prior["status"] != "completed" or not prior["turn_id"] or turn.get("id") != prior["turn_id"]
            or turn.get("status") != "completed" or turn.get("error")
            or any(item.get("type") == "contextCompaction" for item in turn["items"])):
        raise ValueError
    user, = (item for item in turn["items"] if item.get("type") == "userMessage")
    part, = user["content"]
    if user.get("clientId") != prior["client_message_id"] or part.get("type") != "text":
        raise ValueError
    return part["text"]


def resumed_input(relay_db, store_path, job, session, text, page):
    """Render a reference only if the same full block is still in recent turns.

    Never infer a match from a revision number or user-entered delimiter. The
    entire body must match the frozen message, including this turn's clock.
    """
    if (not isinstance(text, str) or not text.startswith("【本轮上下文#")
            or not text.partition("】")[2].startswith(("用户设置", "无本窗设置，旧设置停用。"))):
        return text
    try:
        sid = job["api_session"]
        if (session["api_session"] != sid or job["thread_id"] != session["thread_id"]
                or not session["thread_id"]):
            return text
        with closing(_read(relay_db)) as relay:
            relay.execute("BEGIN")
            fixed, suffix, reference = _snapshot(relay, sid, job["canonical_message_id"])
            if text != fixed + "\n" + suffix:
                return text
            with closing(_read(store_path)) as jobs:
                previous = jobs.execute("""SELECT status,thread_id,turn_id,client_message_id,created_at,
                    canonical_message_id FROM codex_generation_jobs
                    WHERE api_session=? AND id<? ORDER BY id DESC LIMIT ?""",
                    (sid, job["id"], MAX_REFERENCES)).fetchall()
            if not previous or not _eligible(relay, sid, previous, len(text.encode())):
                return text
            for prior, turn in zip(previous, page["data"]):
                if prior["thread_id"] != session["thread_id"]:
                    break
                body = _native_text(turn, prior)
                prefix, ending, _ = _snapshot(relay, sid, prior["canonical_message_id"])
                if prefix != fixed:
                    break
                # A trace cue may precede the canonical input. It cannot
                # supply the anchor or change the matched suffix.
                full = fixed + "\n" + ending
                if body == full or body.endswith(BOUNDARY + full):
                    return reference + "\n" + suffix
                short = reference + "\n" + ending
                if body != short and not body.endswith(BOUNDARY + short):
                    break
    except (sqlite3.Error, OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        pass  # Optional optimization. Unknown, busy or malformed -> full snapshot.
    return text
