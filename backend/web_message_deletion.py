"""Soft delete a confirmed suffix of a concrete Web conversation branch."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import uuid

from . import web_message_versions as versions
from .api_web_generation import ApiGenerationError, assert_idle
from .web_session_fork import ForkError

VISIBLE = "json_extract(meta,'$.web_deleted') IS NULL"


def initialize(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS web_message_delete_changes (
        revision INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL,
        previous_revision INTEGER NOT NULL, after_id INTEGER NOT NULL, through_id INTEGER NOT NULL,
        prompt_id INTEGER, reply_id INTEGER, reply_key INTEGER)""")
    conn.execute("""CREATE INDEX IF NOT EXISTS web_message_delete_changes_session
                    ON web_message_delete_changes(session_id, revision)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS web_message_delete_receipts (
        request_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, message_id INTEGER NOT NULL,
        plan TEXT NOT NULL, result TEXT NOT NULL)""")


def state(conn, sid):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='web_message_delete_changes' AND type='table'").fetchone():
        return None
    change = conn.execute("""SELECT * FROM web_message_delete_changes
                            WHERE session_id=? ORDER BY revision DESC LIMIT 1""", (sid,)).fetchone()
    if not change:
        return None
    result = public_change(change)
    if change["prompt_id"]:
        latest = conn.execute(f"""SELECT id FROM messages WHERE kind IN ('reply','user','voice')
                               AND json_extract(meta,'$.api_session')=? AND {VISIBLE}
                               ORDER BY id DESC LIMIT 1""", (sid,)).fetchone()
        if latest and latest[0] == change["prompt_id"]:
            result["regenerate"] = {"prompt_id": change["prompt_id"], "reply_id": change["reply_id"]}
    return result


def public_change(change):
    result = {"api_session": change["session_id"], **{key: change[key] for key in
              ("revision", "previous_revision", "after_id", "through_id")}}
    if change["reply_key"]:
        result["reply_key"] = change["reply_key"]
    return result


def retained_prompt(conn, sid, reply_id):
    """A deleted answer may be retried only while its question is the branch tip."""
    current = state(conn, sid)
    source = (current or {}).get("regenerate")
    return source["prompt_id"] if source and source["reply_id"] == reply_id else None


def read_rows(conn, sid):
    rows = versions.messages(conn, sid, visible_only=True)
    if len(rows) > 5000:
        raise ForkError("message_delete_history_too_large", 413)
    return rows


def _cut(conn, sid, rows, index):
    row = rows[index]
    previous = rows[index - 1] if index else None
    # A reasoning trace for the removed answer often precedes the answer row.
    # Keep the prior chat row; hide everything after it on this branch.
    boundary = previous["id"] if previous else 0
    newest = conn.execute("""SELECT max(id) FROM messages WHERE json_extract(meta,'$.api_session')=?""",
                          (sid,)).fetchone()[0]
    prompt = previous["id"] if previous and previous["direction"] == "in" and row["kind"] == "reply" else None
    fingerprint = hashlib.sha256(json.dumps([entry["id"] for entry in rows]).encode())
    return {"sid": sid, "after": boundary, "through": newest, "count": len(rows)-index,
            "prompt": prompt, "reply": row["id"] if prompt else None,
            "reply_key": versions.message_key(conn, sid, row) if row["kind"] == "reply" else None,
            "digest": fingerprint.hexdigest()}


def plan(conn, authority, sid, mid):
    source = authority.row_for_session(sid)
    if not source or source["provider"] not in {"api", "codex"} or sid == "__legacy__":
        raise ForkError("web_session_not_found", 404)
    rows = read_rows(conn, sid)
    index = next((i for i, r in enumerate(rows) if r["id"] == mid), None)
    if index is None:
        raise ForkError("message_delete_source_not_found", 404)
    target = rows[index]
    cuts = [_cut(conn, sid, rows, index)]
    if index == len(rows)-1 and target["direction"] == "out" and target["kind"] == "reply":
        # Within one answer slot, retire alternatives that end at that answer.
        # A sibling that continued talking is an independent history.
        parent = conn.execute("SELECT root_id FROM web_message_versions WHERE version_id=?", (sid,)).fetchone()
        root = parent["root_id"] if parent else sid
        key = versions.message_key(conn, sid, target)
        family = conn.execute("""SELECT parent_id,version_id FROM web_message_versions
                               WHERE root_id=? AND mode='regenerate' AND point_key=?""", (root, key))
        alternatives = sorted({other for edge in family for other in edge} - {sid})
        for other in alternatives:
            row = authority.row_for_session(other)
            if not row or row["provider"] != source["provider"]:
                continue
            other_rows = read_rows(conn, other)
            if other_rows and other_rows[-1]["kind"] == "reply" and versions.message_key(conn, other, other_rows[-1]) == key:
                cuts.append(_cut(conn, other, other_rows, len(other_rows)-1))
    if len(cuts) > 64:
        raise ForkError("message_delete_history_too_large", 413)
    if source["provider"] == "api":
        for cut in cuts:
            try:
                assert_idle(conn, cut["sid"])
            except ApiGenerationError:
                raise ForkError("message_delete_busy") from None
    elif any(cut["after"] and _native_prompt_unavailable(conn, cut["after"]) for cut in cuts):
        raise ForkError("message_delete_native_prompt_unavailable")
    digest = hashlib.sha256(json.dumps([sid, mid, source["provider"], cuts], sort_keys=True).encode()).hexdigest()
    return {"ok": True, "api_session": sid, "message_id": mid, "following": cuts[0]["count"]-1,
            "answer_alternatives": len(cuts)-1, "plan": digest}, source["provider"], cuts


def preview(authority, relay_db, sid, mid):
    with closing(versions.connect(relay_db)) as conn:
        conn.execute("BEGIN")
        return plan(conn, authority, sid, mid)[0]


def _native_prompt_unavailable(conn, mid):
    row = conn.execute("SELECT direction,text,meta FROM messages WHERE id=?", (mid,)).fetchone()
    return row["direction"] == "in" and (not row["text"].strip() or bool(json.loads(row["meta"]).get("attachments")))


def parse(body):
    if not isinstance(body, dict) or set(body) != {"request_id", "plan"}:
        raise ForkError("message_delete_invalid", 400)
    rid, digest = body["request_id"], body["plan"]
    try:
        if (str(uuid.UUID(rid)) != rid or not isinstance(digest, str) or len(digest) != 64
                or any(c not in "0123456789abcdef" for c in digest)):
            raise ValueError()
    except (AttributeError, TypeError, ValueError):
        raise ForkError("message_delete_invalid", 400) from None
    return rid, digest


def receipt(conn, rid, sid, mid, digest):
    row = conn.execute("SELECT * FROM web_message_delete_receipts WHERE request_id=?", (rid,)).fetchone()
    if not row:
        return None
    if (row["session_id"], row["message_id"], row["plan"]) != (sid, mid, digest):
        raise ForkError("message_delete_request_conflict")
    return json.loads(row["result"])


def commit(authority, relay_db, sid, mid, rid, digest, *, native=()):
    with closing(versions.connect(relay_db)) as conn, conn:
        initialize(conn)
        conn.execute("BEGIN IMMEDIATE")
        previous = receipt(conn, rid, sid, mid, digest)
        if previous:
            return previous
        current, _, cuts = plan(conn, authority, sid, mid)
        if current["plan"] != digest:
            raise ForkError("message_delete_changed")
        for branch, _old, _new, _cwd, prompt in native:
            if prompt:
                conn.execute("INSERT OR REPLACE INTO web_codex_fork_turns VALUES (?,?)", (prompt, "prompt:" + rid))
        changes = []
        for cut in cuts:
            branch, through = cut["sid"], cut["through"]
            previous = conn.execute("SELECT coalesce(max(revision),0) FROM web_message_delete_changes WHERE session_id=?",
                                    (branch,)).fetchone()[0]
            conn.execute(f"""UPDATE messages SET meta=json_set(meta,'$.web_deleted',?)
                         WHERE id>? AND id<=? AND json_extract(meta,'$.api_session')=? AND {VISIBLE}""",
                         (rid, cut["after"], through, branch))
            change = {"session_id": branch, "previous_revision": previous, "after_id": cut["after"],
                      "through_id": through, "prompt_id": cut["prompt"], "reply_id": cut["reply"], "reply_key": cut["reply_key"]}
            cursor = conn.execute("""INSERT INTO web_message_delete_changes(session_id,previous_revision,after_id,through_id,prompt_id,reply_id,reply_key)
                                    VALUES (:session_id,:previous_revision,:after_id,:through_id,:prompt_id,:reply_id,:reply_key)""", change)
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='web_context_observations'").fetchone():
                conn.execute("DELETE FROM web_context_observations WHERE session_id=?", (branch,))
            changes.append(public_change({**change, "revision": cursor.lastrowid}))
        result = {"ok": True, "api_session": sid, "message_id": mid, "request_id": rid, "changes": changes}
        conn.execute("INSERT INTO web_message_delete_receipts VALUES (?,?,?,?,?)", (rid, sid, mid, digest, json.dumps(result)))
        return result


def generation_visible(conn, sid, generation):
    if not generation:
        return True
    ids = (generation.get("canonical_message_id"), generation.get("assistant_message_id"))
    return conn.execute("""SELECT 1 FROM messages WHERE id IN (?,?) AND json_extract(meta,'$.api_session')=?
                           AND json_extract(meta,'$.web_deleted') IS NOT NULL""", (*ids, sid)).fetchone() is None


def check_replay(relay_db, sid, mid, rid, digest):
    with closing(versions.connect(relay_db)) as conn:
        initialize(conn)
        return receipt(conn, rid, sid, mid, digest)
