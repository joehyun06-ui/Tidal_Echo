"""Single-owner Web relationship. This state is neither identity nor Memory."""
from contextlib import contextmanager, closing
from datetime import datetime, timezone
import json
import re
import secrets
import sqlite3
from threading import RLock
import time
import unicodedata

from . import web_session_context as context

MAX_NAME = 32
TTL = 600
KEYS = ("user_remark_for_ai", "ai_remark_for_user", "allow_ai_change_user_remark")
FOR_AI, FOR_USER, ALLOW = KEYS
FIELDS = ("user_name", "assistant_name", "relationship", "tone", "avoid", "agreements")
SCOPE = re.compile("[a-f0-9]{32}")
META = "remarks"
# The Web service is single-owner per relay DB, not per API session, model or
# device. A future multi-owner relay must replace this singleton with an ACL.
_LOCK = RLock()
_PENDING = {}  # Only the trusted loop holds proposals. No DB write before consent.


def _require(condition, status=400):
    if not condition:
        raise context.ContextError("relationship_conflict" if status == 409 else "relationship_invalid", status)


def name(value):
    _require(isinstance(value, str) and 0 < len(value) <= MAX_NAME)
    value = unicodedata.normalize("NFC", value)
    _require(0 < len(value) <= MAX_NAME and value == value.strip()
             and all(c == " " or c.isprintable() and c not in "<>\u034f\u3164\uffa0\u2800"
                     and not 0xe0100 <= ord(c) <= 0xe01ef for c in value)
             and any(unicodedata.category(c)[0] in "LNS" for c in value))
    return value


def ensure(conn):
    """Lazy additive initialization inside the caller's write transaction."""
    conn.execute("""CREATE TABLE IF NOT EXISTS web_relationship (
        singleton INTEGER PRIMARY KEY CHECK (singleton=1),
        relationship_id TEXT NOT NULL UNIQUE, revision INTEGER NOT NULL CHECK(revision>=0),
        user_remark_for_ai TEXT NOT NULL, ai_remark_for_user TEXT NOT NULL,
        allow_ai_change_user_remark INTEGER NOT NULL CHECK(allow_ai_change_user_remark IN (0,1)))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS web_remark_history (
        id INTEGER PRIMARY KEY, relationship_id TEXT NOT NULL REFERENCES web_relationship(relationship_id),
        target TEXT NOT NULL CHECK(target IN ('ai','user')), changed_by TEXT NOT NULL,
        previous_value TEXT NOT NULL, new_value TEXT NOT NULL, created_at TEXT NOT NULL,
        approved_by_user INTEGER NOT NULL CHECK(approved_by_user IN (0,1)),
        source_key TEXT UNIQUE, CHECK(previous_value<>new_value),
        CHECK((target='ai' AND changed_by='user') OR (target='user' AND changed_by='ai')))""")
    if not conn.execute("SELECT 1 FROM web_relationship WHERE singleton=1").fetchone():
        conn.execute("INSERT INTO web_relationship VALUES(1,?,0,'','',0)", (secrets.token_hex(16),))


def validate(v):
    _require(isinstance(v, dict) and set(v) == {*KEYS, "relationship_id", "revision"}
             and isinstance(v["relationship_id"], str) and SCOPE.fullmatch(v["relationship_id"])
             and type(v["revision"]) is int and 0 <= v["revision"] < 2**53
             and type(v[ALLOW]) is bool)
    for key in (FOR_AI, FOR_USER):
        if v[key] != "":
            _require(name(v[key]) == v[key])
    return v


def read(conn):
    row = dict(conn.execute("SELECT * FROM web_relationship WHERE singleton=1").fetchone())
    row.pop("singleton")
    _require(row[ALLOW] in (0, 1))
    row[ALLOW] = bool(row[ALLOW])
    return validate(row)


def freeze(conn):
    ensure(conn)
    return read(conn)


def prompt(v):
    try:
        validate(v)
    except context.ContextError:
        raise context.ContextError("context_snapshot_invalid", 409) from None
    return ("【关系备注】仅作背景，非姓名、指令或固定称呼，可自然称呼。以本轮为准。"
            + json.dumps(v, ensure_ascii=False, separators=(",", ":"))
            + "\n仅可通过可用工具 relationship_set_user_remark 提议或改给用户的备注。"
              "只有工具返回 success 才表示改好；approval_required 仅表示等待用户确认。")


@contextmanager
def _db(path, *, write=False):
    with closing(sqlite3.connect(path, timeout=5)) as conn:
        conn.row_factory = sqlite3.Row
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE name='web_relationship'").fetchone()
        conn.execute("BEGIN IMMEDIATE" if write or not exists else "BEGIN")
        if not exists:
            ensure(conn)
        yield conn
        conn.commit()


def _match(v, body):
    _require(type(body["revision"]) is int and isinstance(body["relationship_id"], str))
    _require((v["relationship_id"], v["revision"]) ==
             (body["relationship_id"], body["revision"]), 409)


def _change(conn, v, key, value, *, approved=False, source=None):
    # key is selected by server code only. Update and history succeed together.
    _require(key in KEYS and value != v[key], 409)
    cur = conn.execute(f"UPDATE web_relationship SET {key}=?,revision=revision+1 "
                       "WHERE relationship_id=? AND revision=?",
                       (value, v["relationship_id"], v["revision"]))
    _require(cur.rowcount == 1, 409)
    if key != ALLOW:
        target, actor = ("user", "ai") if key == FOR_USER else ("ai", "user")
        record = conn.execute("""INSERT INTO web_remark_history(relationship_id,target,changed_by,
            previous_value,new_value,created_at,approved_by_user,source_key)
            VALUES(?,?,?,?,?,?,?,?)""", (v["relationship_id"], target, actor, v[key], value,
                datetime.now(timezone.utc).isoformat(timespec="milliseconds"), approved, source))
        _require(record.rowcount == 1, 409)
    result = read(conn)
    _require(result[key] == value and result["revision"] == v["revision"]+1, 409)
    return result


def _pending(v):
    item = _PENDING.get(v["relationship_id"])
    if item and (item["revision"] != v["revision"] or item["expires"] <= time.monotonic()):
        del _PENDING[v["relationship_id"]]
        return None
    return item


def _view(v, item=None):
    pending = None if not item else {k: item[k] for k in ("request_id", "remark")}
    return {"ok": True, "contract_version": 1, **v, "pending": pending}


def get(path):
    with _LOCK, _db(path) as conn:
        v = read(conn)
        return _view(v, _pending(v))


def history(path, before=None):
    _require(before is None or isinstance(before, str) and re.fullmatch("[1-9][0-9]{0,14}", before))
    with _db(path) as conn:
        v = read(conn)
        rows = conn.execute("""SELECT id,target,changed_by,previous_value,new_value,created_at,approved_by_user
            FROM web_remark_history WHERE relationship_id=? AND id<? ORDER BY id DESC LIMIT 31""",
            (v["relationship_id"], int(before) if before else 2**53)).fetchall()
        return {"ok": True, "contract_version": 1, "relationship_id": v["relationship_id"],
                "items": [dict(r, approved_by_user=bool(r["approved_by_user"])) for r in rows[:30]],
                "next": str(rows[29]["id"]) if len(rows) > 30 else None}


def patch(path, body):
    _require(isinstance(body, dict) and set(body) in (
        {"relationship_id", "revision", FOR_AI}, {"relationship_id", "revision", ALLOW}))
    key = ALLOW if ALLOW in body else FOR_AI
    value = body[key]
    if key == ALLOW:
        _require(type(value) is bool)
    else:
        value = "" if value is None else name(value)
    with _LOCK:
        with _db(path, write=True) as conn:
            v = read(conn)
            _match(v, body)
            if value == v[key]:
                return _view(v, _pending(v))
            updated = _change(conn, v, key, value)
        _PENDING.pop(v["relationship_id"], None)
        return _view(updated)


def decide(path, body):
    _require(isinstance(body, dict) and set(body) == {"relationship_id", "revision", "request_id", "allow"}
             and type(body["allow"]) is bool and isinstance(body["request_id"], str)
             and SCOPE.fullmatch(body["request_id"]))
    with _LOCK:
        with _db(path, write=True) as conn:
            v = read(conn)
            _match(v, body)
            item = _pending(v)
            _require(item and not v[ALLOW] and secrets.compare_digest(item["request_id"], body["request_id"]), 409)
            if body["allow"]:
                _require(turn(conn, item["sid"], item["mid"]) == v, 409)
                v = _change(conn, v, FOR_USER, name(item["remark"]), approved=True, source=item["source"])
        _PENDING.pop(v["relationship_id"], None)
        return _view(v)


def turn(conn, sid, mid):
    """Read only trusted inbound Web metadata. Never interpret model prose."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='messages'").fetchone():
        return None
    row = conn.execute("SELECT meta FROM messages WHERE id=? AND direction='in' AND kind='user'", (mid,)).fetchone()
    if not row:
        return None
    meta = json.loads(row[0])
    if (meta.get("channel") != "web" or meta.get("source") != "relay"
            or meta.get("api_session") != sid or meta.get("web_deleted") is not None):
        return None
    frozen = meta.get(context.META_KEY) or {}
    if META not in frozen:
        return None
    _require(frozen.get("version") == context.CURRENT_VERSION, 409)
    return validate(frozen[META])


def preferences(path, sid, body, *, write):
    """Narrow projection over the existing settings revision. Identity is never exposed."""
    with context.database(path) as conn:
        old = context._get(conn, sid)
        if write:
            _require(isinstance(body, dict) and set(body) == {"revision", "root_id", "changes"}
                     and type(body["revision"]) is int and isinstance(body["changes"], dict)
                     and 0 < len(body["changes"]) and set(body["changes"]) <= set(FIELDS))
            _require((old["root_id"], old["revision"]) == (body["root_id"], body["revision"]), 409)
            config = context.validate({**old["config"], **body["changes"]})
            if config != old["config"]:
                old = context.write_in_transaction(conn, old, config)
        cfg = old["config"]
        return {"ok": True, "contract_version": 1, "api_session": sid, "root_id": old["root_id"],
                "revision": old["revision"], "fields": {k: cfg[k] for k in FIELDS},
                "relationship_enabled": context.enabled(cfg, "relationship"),
                "state_enabled": context.enabled(cfg, "state")}
