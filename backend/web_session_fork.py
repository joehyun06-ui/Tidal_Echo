"""Immutable API conversation versions; copying history never runs inference.

Use the same session-authority lock as create/rename/delete. A durable request
receipt prevents transport replays from copying a second history. The route sends
Codex sources to web_codex_fork instead of copying them into an API session.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path

from .codex_canary_ingress import CodexCanaryIngressError
from .codex_generation_images import validate_image_uploads
from .web_session_provider_authority import WebSessionProviderAuthorityError


class ForkError(Exception):
    def __init__(self, category: str, status: int = 409):
        self.category, self.status = category, status


def interrupted_prompt(conn, sid, mid):
    """An API stop before the first token has no reply ID. Verify the exact
    terminal job and the visible tip before allowing its prompt as a retry ID.
    """
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='api_web_generations'").fetchone():
        return False
    job = conn.execute("""SELECT message_id,status,reply_id FROM api_web_generations
                          WHERE session_id=? ORDER BY message_id DESC LIMIT 1""", (sid,)).fetchone()
    if not job or tuple(job) != (mid, "interrupted", None):
        return False
    tip = conn.execute("""SELECT id,direction,kind FROM messages
                          WHERE json_extract(meta,'$.api_session')=? AND json_extract(meta,'$.web_deleted') IS NULL
                          AND kind IN ('user','voice','reply') ORDER BY id DESC LIMIT 1""", (sid,)).fetchone()
    return bool(tip and tuple(tip) == (mid, "in", "user"))


def validate_resend_images(prompt, upload_dir: Path | None) -> None:
    attachments = json.loads(prompt["meta"]).get("attachments")
    if not attachments:
        return
    if (upload_dir is None or prompt["kind"] != "user" or not isinstance(attachments, list)
            or any(not isinstance(item, dict) or item.get("kind") != "image" for item in attachments)):
        raise ForkError("fork_attachment_resend_unavailable")
    try:
        validate_image_uploads(attachments, upload_dir)
    except CodexCanaryIngressError:
        raise ForkError("fork_history_attachment_unavailable") from None


def fork_conversation(authority, session_id: str, body: object, *, relay_db: str,
                      rewritten_reply: dict | None = None, upload_dir: Path | None = None,
                      coordinated=None, session_lock=None, title=None, created_at=None, access=None,
                      expected_generation=None, expected_snapshot_sha=None,
                      expected_source_sha=None, expected_copy_sha=None, recover=False) -> dict:
    if coordinated is not None:
        if rewritten_reply is not None or upload_dir is not None:
            raise ForkError("fork_coordination_required")
        coordinated.assert_session_lock(session_lock)
        coordinated.assert_config_path(getattr(authority.legacy, 'LOOP_CONFIG', None))
        coordinated.assert_database_path(relay_db)
        return coordinated.fork_conversation(session_id, body, title=title, created_at=created_at,
            access=access, expected_generation=expected_generation, expected_snapshot_sha=expected_snapshot_sha,
            expected_source_sha=expected_source_sha, expected_copy_sha=expected_copy_sha, recover=recover)
    if (session_lock is not None or title is not None or created_at is not None or access is not None or expected_generation is not None
            or expected_snapshot_sha is not None or expected_source_sha is not None
            or expected_copy_sha is not None or recover is not False):
        raise ForkError('fork_coordination_required')
    if not isinstance(body, dict) or set(body) != {"request_id", "message_id", "mode"}:
        raise ForkError("invalid_fork_request", 400)
    try:
        request_id = str(uuid.UUID(body["request_id"]))
    except (ValueError, TypeError, AttributeError):
        raise ForkError("invalid_fork_request", 400) from None
    message_id, mode = body["message_id"], body["mode"]
    if type(message_id) is not int or message_id <= 0 or mode not in {"branch", "edit", "regenerate"}:
        raise ForkError("invalid_fork_request", 400)
    source = next((s for s in authority.session_rows() if s["id"] == session_id), None)
    if source is None:
        raise ForkError("web_session_not_found", 404)
    if source["provider"] != "api":
        raise ForkError("codex_message_fork_unavailable")
    target = "api-fork-" + request_id.replace("-", "")
    if authority.tombstone_for_session(target):
        raise ForkError("web_session_deleted", 410)
    identity = [session_id, message_id, mode]
    if rewritten_reply is not None:
        identity.append(rewritten_reply)
    fingerprint = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    with closing(sqlite3.connect(relay_db, timeout=20)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("CREATE TABLE IF NOT EXISTS web_session_forks (target TEXT PRIMARY KEY, fingerprint TEXT NOT NULL)")
        if rewritten_reply is not None:
            conn.execute("BEGIN IMMEDIATE")
            from .api_web_generation import ApiGenerationError, assert_idle
            try:
                assert_idle(conn, session_id)
            except ApiGenerationError as error:
                raise ForkError(error.category, error.status_code) from None
        receipt = conn.execute("SELECT fingerprint FROM web_session_forks WHERE target=?", (target,)).fetchone()
        existing = next((s for s in authority.session_rows() if s["id"] == target), None)
        suffix = {"branch": " · 分支", "edit": " · 编辑", "regenerate": " · 新回答"}[mode]
        new = authority.new_row(title=source["title"][:120-len(suffix)]+suffix, provider="api", session_id=target)
        if receipt or existing:
            if not receipt or receipt[0] != fingerprint:
                raise ForkError("fork_request_conflict")
            if not existing:
                # Recover a process exit after SQLite commit but before config
                # publication. The receipt and all copied rows committed together.
                authority.publish_row(new, activate=False)
                existing = new
            return {"ok": True, "created": existing, "duplicate": True}
        from .web_message_deletion import retained_prompt
        retained = retained_prompt(conn, session_id, message_id) if mode == "regenerate" else None
        if mode == "regenerate" and retained is None and interrupted_prompt(conn, session_id, message_id):
            retained = message_id
        rows = conn.execute(
            "SELECT id,ts,direction,kind,text,meta FROM messages "
            "WHERE id <= ? AND json_extract(meta,'$.api_session')=? "
            "AND json_extract(meta,'$.web_deleted') IS NULL AND kind IN ('user','voice','reply') ORDER BY id LIMIT 5001",
            (retained or message_id, session_id),
        ).fetchall()
        if len(rows) > 5000:
            raise ForkError("fork_history_too_large", 413)
        if not rows or rows[-1]["id"] != (retained or message_id):
            raise ForkError("fork_message_not_found", 404)
        selected = rows[-1]
        if rewritten_reply is not None and (
            mode != "branch" or selected["direction"] != "out" or selected["kind"] != "reply"
            or selected["text"] != rewritten_reply["source"]
        ):
            raise ForkError("rewrite_source_changed")
        if mode == "edit" and selected["direction"] != "in":
            raise ForkError("fork_message_role_invalid")
        if mode == "regenerate" and retained is None:
            if selected["direction"] != "out":
                raise ForkError("fork_message_role_invalid")
            selected = next((r for r in reversed(rows) if r["direction"] == "in"), None)
            if selected is None:
                raise ForkError("fork_prompt_missing")
        if mode != "branch":
            validate_resend_images(selected, upload_dir)
            rows = [r for r in rows if r["id"] < selected["id"]]
        if sum(len(r["text"])+len(r["meta"]) for r in rows) > 8*1024*1024:
            raise ForkError("fork_history_too_large", 413)
        with conn:
            conn.execute("INSERT INTO web_session_forks VALUES (?,?)", (target, fingerprint))
            from .web_session_context import copy_in_transaction
            copy_in_transaction(conn, session_id, target)
            for row in rows:
                original = json.loads(row["meta"])
                meta = {"api_session": target, "source": "web_fork", "branch_origin": {"session_id": session_id, "message_id": row["id"]}}
                text, ts = row["text"], row["ts"]
                if rewritten_reply is not None and row["id"] == message_id:
                    text, ts = rewritten_reply["text"], new["created_at"]
                    meta = {"api_session": target, "source": "web_rewrite",
                            "version_key": rewritten_reply["version_key"], "version_usage": None}
                if isinstance(original.get("attachments"), list):
                    meta["attachments"] = original["attachments"]
                conn.execute("INSERT INTO messages (ts,direction,kind,text,meta) VALUES (?,?,?,?,?)",
                    (ts, row["direction"], row["kind"], text, json.dumps(meta, ensure_ascii=False)))
        try:
            authority.publish_row(new, activate=False)
        except Exception:
            # No visible session points at this copy if publication fails.
            with conn:
                conn.execute("DELETE FROM messages WHERE json_extract(meta,'$.api_session')=?", (target,))
                conn.execute("DELETE FROM web_session_forks WHERE target=?", (target,))
                conn.execute("DELETE FROM web_session_context WHERE root_id=?", (target,))
            raise
    return {"ok": True, "created": new, "duplicate": False}
