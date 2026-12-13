"""Two independent reports. No message, memory, notification or inferred-state writes."""
import json
import re
import time
import unicodedata

from . import web_relationship as rel
from .web_session_context import ContextError

SCALES = ("desire", "arousal", "receive_touch", "give_touch")
FIELDS = (*SCALES, "thought", "masturbation")
STATES = ("none", "thinking", "wanting", "active", "finished")
WEEK = 7 * 86400000


def now_ms():
    return time.time_ns() // 1_000_000


def require(ok, code=400):
    if not ok:
        raise ContextError("moment_invalid", code)


def ensure(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS web_moment_cards (
        scope TEXT NOT NULL, owner TEXT NOT NULL CHECK(owner IN ('user','ai')),
        revision INTEGER NOT NULL, fields TEXT NOT NULL, PRIMARY KEY(scope,owner))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS web_moment_points (
        scope TEXT NOT NULL, owner TEXT NOT NULL CHECK(owner IN ('user','ai','xinchao')),
        field TEXT NOT NULL, at INTEGER NOT NULL, value REAL, shared INTEGER NOT NULL)""")
    conn.execute("""CREATE INDEX IF NOT EXISTS moment_period
                    ON web_moment_points(scope,owner,field,at)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS web_moment_receipts (
        scope TEXT NOT NULL, source TEXT NOT NULL, PRIMARY KEY(scope,source))""")


def validate(key, value):
    require(key in FIELDS)
    if value is None:
        return
    if key in SCALES:
        require(type(value) is int and 0 <= value <= 10)
    elif key == "masturbation":
        require(value in STATES)
    else:
        require(isinstance(value, str) and 0 < len(value) <= 160 and value == value.strip())
        require(all(c in "\n\u200d" or unicodedata.category(c) not in ("Cc", "Cf", "Cs") for c in value))
        parts = [p for p in re.split(r"[。？！!?\n]+|(?<!\d)\.+(?!\d)", value) if p.strip()]
        require(1 <= len(parts) <= 2)


def card(conn, scope, owner, viewer):
    row = conn.execute("SELECT revision,fields FROM web_moment_cards WHERE scope=? AND owner=?",
                       (scope, owner)).fetchone()
    version, fields = (row[0], json.loads(row[1])) if row else (0, {})
    visible = {}
    for key, item in fields.items():
        validate(key, item["value"])
        require(item["visibility"] in ("shared", "private") and type(item["at"]) is int, 503)
        if owner == viewer or item["visibility"] == "shared" and item["value"] is not None:
            visible[key] = item
    result = {"fields": visible, "updated_by": owner if visible else None,
              "updated_at": max((item["at"] for item in visible.values()), default=None)}
    if owner == viewer:
        result["revision"] = version
    return result


def write(conn, scope, owner, body, *, source=None):
    # owner comes from either the authenticated Web handler or a live model job.
    require(isinstance(body, dict) and set(body) == {"relationship_id", "revision", "changes"})
    require(body["relationship_id"] == scope, 409)
    current = card(conn, scope, owner, owner)
    require(type(body["revision"]) is int and body["revision"] == current["revision"], 409)
    changes, fields, at = body["changes"], current["fields"], now_ms()
    require(isinstance(changes, list) and 1 <= len(changes) <= len(FIELDS))
    if owner == "ai":
        require(source and conn.execute("INSERT OR IGNORE INTO web_moment_receipts VALUES(?,?)",
                                        (scope, source)).rowcount == 1, 409)
    seen = set()
    for item in changes:
        require(isinstance(item, dict) and set(item) == {"field", "value", "visibility"})
        key, value, visibility = item["field"], item["value"], item["visibility"]
        validate(key, value)
        require(key not in seen and visibility in ("shared", "private"))
        seen.add(key)
        old = fields.get(key, {"value": None, "visibility": "shared"})
        fields[key] = {"value": value, "visibility": visibility, "at": at}
        if key not in SCALES:
            continue
        if visibility == "private" or value is None:
            # Removing access also withdraws old shared points, even after re-sharing.
            conn.execute("UPDATE web_moment_points SET shared=0 WHERE scope=? AND owner=? AND field=?",
                         (scope, owner, key))
        if value != old["value"] or visibility == old["visibility"] or visibility == "shared":
            conn.execute("INSERT INTO web_moment_points VALUES(?,?,?,?,?,?)",
                         (scope, owner, key, at, value, int(visibility == "shared")))
    conn.execute("""INSERT INTO web_moment_cards VALUES(?,?,?,?)
        ON CONFLICT(scope,owner) DO UPDATE SET revision=excluded.revision,fields=excluded.fields""",
                 (scope, owner, current["revision"] + 1, json.dumps(fields, ensure_ascii=False)))
    conn.execute("DELETE FROM web_moment_points WHERE scope=? AND at<?", (scope, at - WEEK))


def reports(conn, scope, viewer):
    return {role: card(conn, scope, role, viewer) for role in ("user", "ai")}


def series(conn, scope, at):
    # Filter before applying limits. No private timestamps, revisions or hidden point counts.
    result = {"user": {}, "ai": {}, "xinchao": {}}
    for owner in result:
        own = card(conn, scope, owner, "user") if owner == "ai" else None
        for key in (("desire",) if owner == "xinchao" else SCALES):
            if own is not None and key not in own["fields"]:
                continue
            rows = conn.execute("""SELECT at,value FROM web_moment_points
                WHERE scope=? AND owner=? AND field=? AND at BETWEEN ? AND ?
                AND (owner='user' OR shared=1) ORDER BY at DESC,rowid DESC LIMIT 256""",
                (scope, owner, key, at - WEEK, at)).fetchall()
            if rows:
                result[owner][key] = [list(r) for r in reversed(rows)]
    return result


def web(path, body=None, *, sample=False):
    from . import web_moment_xinchao as xc
    if sample:
        require(isinstance(body, dict) and set(body) == {"relationship_id"})
        with rel._db(path) as conn:
            require(rel.read(conn)["relationship_id"] == body["relationship_id"], 409)
        # No database transaction or user-provided input across this network boundary.
        point = xc.snapshot()
    with rel._db(path, write=True) as conn:
        scope = rel.read(conn)["relationship_id"]
        ensure(conn)
        if sample:
            require(scope == body["relationship_id"], 409)
            if point:
                t, value = point
                # Preserve one observation per half hour, including the most recent reading.
                conn.execute("""DELETE FROM web_moment_points WHERE scope=? AND owner='xinchao'
                    AND (at<? OR at BETWEEN ? AND ?)""",
                    (scope, now_ms()-WEEK, t//1800000*1800000, t))
                conn.execute("INSERT INTO web_moment_points VALUES(?,?,?,?,?,1)",
                             (scope, "xinchao", "desire", t, value))
        elif body is not None:
            write(conn, scope, "user", body)
        at = now_ms()
        status = "ready" if xc.configured() else "disabled"
        if sample:
            status = "received" if point else "unavailable"
        return {"ok": True, "contract_version": 1, "relationship_id": scope, "now": at,
                "cards": reports(conn, scope, "user"), "series": series(conn, scope, at),
                "xinchao": status}
