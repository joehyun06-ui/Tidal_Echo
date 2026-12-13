"""Scoped branch lineage and reviewed, append-only transfers into session state.

A fork is not a message version. A user-question Codex fork can have an empty
prefix. Its actual point must be recorded alongside the copy/receipt.
"""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing
import hashlib
import json
import sqlite3

from . import web_session_context as context
from .web_session_context import ContextError

MAX_NODES = 256
NOTES = ("recent", "agreements", "project")
MAX_ID = 2**53 - 1


def record(conn, target, parent, mid, fingerprint):
    conn.execute("""CREATE TABLE IF NOT EXISTS web_branch_points (
        target TEXT PRIMARY KEY, parent TEXT NOT NULL, point INTEGER NOT NULL,
        fingerprint TEXT NOT NULL)""")
    conn.execute("INSERT INTO web_branch_points VALUES (?,?,?,?)", (target, parent, mid, fingerprint))


def _exists(conn, table):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()


def forget(conn, sid):
    if _exists(conn, "web_branch_points"):
        conn.execute("DELETE FROM web_branch_points WHERE target=? OR parent=?", (sid, sid))


def _legacy(conn, pending, provider):
    # Only the last copied message is a candidate. Require the exact original
    # branch receipt, never a matching title, text, timestamp or session prefix.
    if not pending:
        return
    rows = conn.execute("""WITH tail AS (
        SELECT json_extract(meta,'$.api_session') AS target, max(id) AS last_id
        FROM messages WHERE json_extract(meta,'$.source')='web_fork'
        AND json_extract(meta,'$.branch_origin.message_id') IS NOT NULL
        GROUP BY json_extract(meta,'$.api_session'))
        SELECT t.target, json_extract(m.meta,'$.branch_origin.session_id'),
               json_extract(m.meta,'$.branch_origin.message_id')
        FROM tail t JOIN messages m ON m.id=t.last_id""")
    for target, parent, mid in rows:
        if target not in pending or not isinstance(parent, str) or type(mid) is not int or not 0 < mid <= MAX_ID:
            continue
        candidates = [mid]
        if provider == "codex":
            # A text question moved into the draft is not part of the copy.
            # Its actual ID need not immediately follow the previous reply.
            row = conn.execute("""SELECT id FROM messages WHERE id>? AND direction='in'
                AND kind IN ('user','voice') AND json_extract(meta,'$.api_session')=?
                AND json_extract(meta,'$.web_deleted') IS NULL ORDER BY id LIMIT 1""", (mid, parent)).fetchone()
            if row:
                candidates.append(row[0])
        for point in candidates:
            digest = hashlib.sha256(json.dumps([parent, point, "branch"]).encode()).hexdigest()
            if digest == pending[target]:
                yield target, parent, point
                break


def _point(conn, parent, mid):
    if type(mid) is not int or not 0 < mid <= MAX_ID:
        return None
    row = conn.execute("""SELECT direction FROM messages WHERE id=?
        AND json_extract(meta,'$.api_session')=? AND json_extract(meta,'$.web_deleted') IS NULL
        AND kind IN ('user','voice','reply')""", (mid, parent)).fetchone()
    if not row or row[0] not in ("in", "out"):
        return None
    return {"message_id": mid, "role": "user" if row[0] == "in" else "assistant"}


def _family(conn, rows, sid):
    if sid not in rows:
        raise ContextError("branch_missing", 404)
    provider = rows[sid]["provider"]
    ids = {key for key, row in rows.items() if row["provider"] == provider}
    versions = {}
    if _exists(conn, "web_message_versions"):
        versions = {row["version_id"]: row for row in conn.execute(
            "SELECT version_id,root_id,parent_id,mode,message_id FROM web_message_versions ORDER BY rowid")
            if row["version_id"] in ids}
    roots = {key: versions[key]["root_id"] if key in versions else key for key in ids}
    links = {}
    for key, row in versions.items():
        parent, root = row["parent_id"], row["root_id"]
        if (root in ids and root not in versions and roots.get(parent) == root
                and row["mode"] in ("edit", "regenerate")):
            links[key] = (parent, row["message_id"], row["mode"])
    table = "web_session_forks" if provider == "api" else "web_codex_forks"
    receipts = {}
    if _exists(conn, table):
        sql = ("SELECT target,fingerprint FROM web_session_forks" if provider == "api" else
               "SELECT target,fingerprint FROM web_codex_forks WHERE phase='copied'")
        receipts = {key: digest for key, digest in conn.execute(sql)
                    if key in ids and key not in versions}
    pending = receipts.copy()
    if _exists(conn, "web_branch_points"):
        for target, parent, mid, digest in conn.execute("SELECT target,parent,point,fingerprint FROM web_branch_points"):
            known = pending.pop(target, None)
            if known and known == digest and parent in ids:
                links[target] = (parent, mid, "branch")
    for target, parent, mid in _legacy(conn, pending, provider):
        if parent in ids:
            links[target] = (parent, mid, "branch")

    # Validate the selected ancestry first. Build only this connected component.
    top = sid
    path = set()
    while top in links:
        if top in path or len(path) >= MAX_NODES - 1:
            raise ContextError("branch_path_invalid", 409)
        path.add(top)
        top = links[top][0]
    if top in versions:
        raise ContextError("branch_path_invalid", 409)
    children = defaultdict(list)
    for child, (parent, _, _) in links.items():
        children[parent].append(child)
    nodes = []
    stack = [top]
    while stack and len(nodes) < MAX_NODES:
        key = stack.pop()
        parent, mid, kind = links.get(key, (None, None, "unknown" if key in receipts else "main"))
        nodes.append({"id": key, "root_id": roots[key], "title": rows[key]["title"],
                      "kind": kind, "parent_id": parent, "point": _point(conn, parent, mid) if parent else None})
        # Keep the selected path even when the number of siblings exceeds the limit.
        stack.extend(sorted(children[key], key=lambda child: (child not in path, child), reverse=True))
    return {"ok": True, "contract_version": 1, "api_session": sid, "provider": provider,
            "nodes": nodes, "partial": bool(stack)}


def _visible_notes(config):
    if not context.enabled(config, "state"):
        return None
    return {k: config[k] for k in NOTES}


def _excerpts(conn, source):
    rows = conn.execute("""SELECT id,direction,substr(text,1,601) FROM messages
        WHERE json_extract(meta,'$.api_session')=? AND json_extract(meta,'$.web_deleted') IS NULL
        AND ((kind='user' AND direction='in') OR (kind='reply' AND direction='out'))
        AND coalesce(json_extract(meta,'$.source'),'')!='web_fork'
        AND NOT coalesce(json_extract(meta,'$.version_copy'),0)
        AND json_extract(meta,'$.whisper') IS NULL AND json_extract(meta,'$.private') IS NULL
        AND json_extract(meta,'$.voice') IS NULL AND json_extract(meta,'$.transcribed') IS NULL
        AND (json_type(meta,'$.attachments') IS NULL OR
             (json_type(meta,'$.attachments')='array' AND json_array_length(meta,'$.attachments')=0))
        AND typeof(text)='text' AND trim(text)!='' ORDER BY id DESC LIMIT 12""", (source,))
    return [{"message_id": mid, "role": "user" if direction == "in" else "assistant",
             "text": value[:600], "truncated": len(value) > 600}
            for mid, direction, value in rows if 0 < mid <= MAX_ID and value[:600].strip()]


def _review(conn, family, target, source):
    nodes = {row["id"]: row for row in family["nodes"]}
    if source == target or source not in nodes:
        raise ContextError("branch_unrelated", 409)
    def state(sid):
        if _exists(conn, "web_session_context"):
            return context._get(conn, sid)
        return {"root_id": context.root_id(conn, sid), "revision": 0, "config": context.defaults()}

    current, origin = state(target), state(source)
    if current["root_id"] != nodes[target]["root_id"] or origin["root_id"] != nodes[source]["root_id"]:
        raise ContextError("branch_path_invalid", 409)
    shared = current["root_id"] == origin["root_id"]
    result = {"ok": True, "contract_version": 1, "provider": family["provider"],
              "target": nodes[target], "source": nodes[source],
              "target_revision": current["revision"], "source_revision": origin["revision"],
              "current": _visible_notes(current["config"]),
              "suggestions": None if shared else _visible_notes(origin["config"]),
              "excerpts": _excerpts(conn, source)}
    # Optimistic concurrency includes selected versions, both revisions, visible
    # excerpts and titles. Never silently apply after deletion or a lost reply.
    result["proof"] = hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()
    return result, current


def _append(conn, review, current, body):
    if not isinstance(body, dict) or set(body) != {"proof", "entries"}:
        raise ContextError("branch_invalid")
    if review["proof"] != body["proof"] or review["current"] is None:
        raise ContextError("branch_review_changed", 409)
    entries = body["entries"]
    if not isinstance(entries, dict) or not entries or set(entries) - set(NOTES):
        raise ContextError("branch_invalid")
    config = current["config"].copy()
    for key, value in entries.items():
        if not context._valid_text(value, context.TEXT_LIMITS[key]) or not value.strip():
            raise ContextError("branch_invalid")
        value = value.strip()
        if "\n" + value + "\n" in "\n" + config[key] + "\n":
            raise ContextError("branch_duplicate", 409)
        config[key] = "\n".join(filter(None, (config[key], value)))
    saved = context.write_in_transaction(conn, current, context.validate(config))
    return {"ok": True, "contract_version": 1, "target_id": review["target"]["id"],
            "source_id": review["source"]["id"], "root_id": saved["root_id"],
            "revision": saved["revision"], "proof": review["proof"], "applied": sorted(entries)}


def read(path, authority, sid, source=None):
    rows = {row["id"]: row for row in authority.session_rows()}
    with closing(sqlite3.connect(path, timeout=5)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        family = _family(conn, rows, sid)
        if source is None:
            return family
        return _review(conn, family, sid, source)[0]


def merge(path, authority, sid, source, body):
    rows = {row["id"]: row for row in authority.session_rows()}
    with context.database(path) as conn:
        family = _family(conn, rows, sid)
        review, current = _review(conn, family, sid, source)
        return _append(conn, review, current, body)
