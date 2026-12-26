"""Night Ferry, adapted from miya-tonya/night-ferry (MIT, see night_ferry.LICENSE).
One household library shared by the authenticated PWA, API and Codex.
"""
import asyncio
import json
import re
import secrets
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import Request
from fastapi.responses import JSONResponse, Response
from starlette.exceptions import HTTPException

from . import web_relationship as rel, web_session_context as ctx, web_worlds as worlds
from .web_world_routes import body_of
from .web_worlds import check, keys, ident, number, dump, Error

NAME = "night_ferry"
TZ = timezone(timedelta(hours=8))
HEADERS = {"Cache-Control": "private, no-store, no-transform", "X-Content-Type-Options": "nosniff",
           "Referrer-Policy": "no-referrer"}
MARKER = re.compile(r"^[【\[]图[:：]\s*(.+?)\s*[】\]]$")
BACKGROUNDS = ("海浪", "星空", "日式", "自然", "历史")
VISIBLE = ("ready", "partial")
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS nf.prefs(scope TEXT PRIMARY KEY, theme TEXT DEFAULT '',
       auto INTEGER DEFAULT 0, provider TEXT DEFAULT '', sid TEXT DEFAULT '', rev INTEGER DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS nf.wishes(scope TEXT,id TEXT PRIMARY KEY,name TEXT,ts TEXT,done_at TEXT)""",
    """CREATE TABLE IF NOT EXISTS nf.issues(scope TEXT, night TEXT,id TEXT UNIQUE, request TEXT UNIQUE,
       origin TEXT,sid TEXT,provider TEXT,state TEXT,ts TEXT,updated REAL,draft TEXT,error TEXT,published INTEGER DEFAULT 0,
       PRIMARY KEY(scope,night))""",
    """CREATE TABLE IF NOT EXISTS nf.photos(issue TEXT,n INTEGER,meta TEXT,data BLOB,PRIMARY KEY(issue,n))""",
    """CREATE TABLE IF NOT EXISTS nf.notes(issue TEXT,id TEXT PRIMARY KEY,who TEXT,text TEXT,ts TEXT,
       seen INTEGER DEFAULT 0,receipt TEXT UNIQUE)""",
    "CREATE INDEX IF NOT EXISTS nf.notes_by_issue ON notes(issue,ts)",
)


def now():
    return datetime.now(TZ)


def tonight(at=None):
    return str(((at or now()) - timedelta(hours=6)).date())


def stamp():
    return now().isoformat(timespec="milliseconds")


def uid():
    return secrets.token_hex(16)


def path_for(path):
    return Path(str(path) + ".ferry.sqlite3")


@contextmanager
def session(path, binding=None, job=None):
    with closing(sqlite3.connect(path, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        db.execute("ATTACH DATABASE ? AS nf", (str(path_for(path)),))
        native = binding and hasattr(binding.store, "generation_path")
        if native:
            db.execute("ATTACH DATABASE ? AS codex", (str(binding.store.generation_path),))
        db.execute("BEGIN IMMEDIATE")
        if binding:
            from .web_journal import current_input
            turn = current_input(db, binding.sid, binding.mid)
            cur = binding.store.current(db, binding.sid, binding.mid)
            check(turn and turn[0] == binding.frozen and cur, "stale", 409)
            if native:
                check(job and all(cur[k] and cur[k] == job[k] for k in
                                  ("generation_id", "thread_id", "turn_id")), "stale", 409)
            else:
                check(job is None, "stale", 409)
            scope = binding.frozen["relationship_id"]
        else:
            scope = rel.freeze(db)["relationship_id"]
        for statement in SCHEMA:
            db.execute(statement)
        db.execute("INSERT OR IGNORE INTO nf.prefs(scope) VALUES(?)", (scope,))
        yield db, scope
        db.commit()


def clean(value, limit, required=True):
    check(ctx._valid_text(value, limit) and (not required or value.strip()))
    return value.strip()


def target(db, sid, provider):
    check(isinstance(sid, str) and worlds.SID.fullmatch(sid) and provider in ("api", "codex"))
    check(not worlds.bound(db, sid), "session", 409)


def prefs(db, scope):
    return db.execute("SELECT * FROM nf.prefs WHERE scope=?", (scope,)).fetchone()


def status(db, scope):
    p = prefs(db, scope)
    night = tonight()
    row = db.execute("SELECT state,provider,error,id FROM nf.issues WHERE scope=? AND night=?",
                     (scope, night)).fetchone()
    return {"tonight": night, "auto": bool(p["auto"]), "rev": p["rev"],
            "auto_provider": p["provider"], "job": dict(row) if row else None}


def markers(body):
    return [m.group(1)[:160] for line in body.splitlines() if (m := MARKER.fullmatch(line.strip()))][:4]


def article(data):
    check(isinstance(data, dict), "draft", 422)
    body = clean(data.get("body"), 3000)
    check(80 <= len(body) and data.get("background") in BACKGROUNDS, "draft", 422)
    check(markers(body), "draft", 422)
    out = {"title": clean(data.get("title"), 40), "body": body, "background": data["background"]}
    for k, n in (("topic", 20), ("weather", 20), ("place", 20), ("coords", 40), ("note", 80), ("wish_id", 40)):
        out[k] = clean(data.get(k) or "", n, False)
    return out


def issue(db, scope, key):
    row = db.execute("SELECT * FROM nf.issues WHERE scope=? AND id=? AND published=1",
                     (scope, ident(key))).fetchone()
    check(row, "missing", 404)
    return row


def entry(db, row):
    data = json.loads(row["draft"])
    photos = {r["n"]: json.loads(r["meta"]) for r in db.execute(
        "SELECT n,meta FROM nf.photos WHERE issue=?", (row["id"],))}
    images = [dict(n=n, **photos.get(n, {})) for n in range(1, len(markers(data["body"])) + 1)]
    notes = [dict(r) for r in db.execute(
        "SELECT id,ts,who,text FROM nf.notes WHERE issue=? ORDER BY ts,rowid", (row["id"],))]
    return {**data, "id": row["id"], "night": row["night"], "ts": row["ts"],
            "images": images, "log": notes, "image_status": row["state"]}


def wishes(db, scope):
    return [dict(r) for r in db.execute("""SELECT id,name,ts,done_at FROM nf.wishes WHERE scope=?
        ORDER BY done_at IS NOT NULL, CASE WHEN done_at IS NULL THEN ts END, done_at DESC LIMIT 200""", (scope,))]


def add_log(db, scope, key, who, text, receipt=None):
    issue(db, scope, key)
    check(db.execute("SELECT count(*) FROM nf.notes WHERE issue=?", (key,)).fetchone()[0] < 200, "full", 409)
    note = dict(id=uid(), ts=stamp(), who=who, text=clean(text, 300))
    check(db.execute("""INSERT OR IGNORE INTO nf.notes(issue,id,ts,who,text,receipt)
            VALUES(?,?,?,?,?,?)""", (key, note["id"], note["ts"], who, note["text"], receipt)).rowcount,
          "already", 409)
    return note


def enqueue(db, scope, sid, provider, night, request, origin, draft=None, retry=False):
    target(db, sid, provider)
    check(night == tonight(), "changed", 409)
    prior = db.execute("SELECT * FROM nf.issues WHERE scope=? AND night=?", (scope, night)).fetchone()
    if prior and prior["request"] == request:
        return
    if prior:
        check(origin == "manual" and (prior["state"] == "partial" if retry else
              prior["state"] in ("failed", "cancelled")), "already", 409)
        # Never generate another article when only a photo is missing.
        db.execute("""UPDATE nf.issues SET request=?,origin=?,sid=?,provider=?,state='queued',
                      updated=?,error='' WHERE id=?""",
                   (request, origin, sid, provider, now().timestamp(), prior["id"]))
    else:
        check(not retry, "missing", 404)
        db.execute("""INSERT INTO nf.issues VALUES(?,?,?,?,?,?,?,'queued',?,?,?,'',0)""",
                   (scope, night, uid(), request, origin, sid, provider, stamp(), now().timestamp(),
                    dump(article(draft)) if draft is not None else None))


def owner(path, b):
    op = b.get("op")
    with session(path) as (db, scope):
        if op == "status":
            keys(b, "op")
            return status(db, scope)
        if op == "list":
            keys(b, "op", "before", "limit")
            check(1 <= number(b["limit"]) <= 60)
            before = clean(b["before"], 10, False)
            check(not before or re.fullmatch(r"\d{4}-\d\d-\d\d", before))
            rows = db.execute("""SELECT * FROM nf.issues WHERE scope=? AND published=1
                AND night<? ORDER BY night DESC LIMIT ?""", (scope, before or "9999", b["limit"] + 1)).fetchall()
            return {**status(db, scope), "theme": prefs(db, scope)["theme"], "wishes": wishes(db, scope),
                    "entries": [entry(db, r) for r in rows[:b["limit"]]], "has_more": len(rows) > b["limit"]}
        if op == "image":
            keys(b, "op", "id", "n")
            issue(db, scope, b["id"])
            row = db.execute("SELECT data FROM nf.photos WHERE issue=? AND n=?", (b["id"], number(b["n"]))).fetchone()
            check(row, "missing", 404)
            return bytes(row[0])
        if op == "auto":
            keys(b, "op", "enabled", "provider", "sid", "rev")
            check(type(b["enabled"]) is bool)
            enabled = b["enabled"]
            if enabled:
                target(db, b["sid"], b["provider"])
            check(db.execute("""UPDATE nf.prefs SET auto=?,provider=?,sid=?,rev=rev+1
                WHERE scope=? AND rev=?""", (enabled, b["provider"] if enabled else "",
                b["sid"] if enabled else "", scope, number(b["rev"]))).rowcount, "changed", 409)
            # A manual request later tonight can reuse the issue id with a different draft.
            db.execute("""DELETE FROM nf.photos WHERE issue IN (SELECT id FROM nf.issues
                WHERE scope=? AND origin='auto' AND state IN ('queued','writing','pictures'))""", (scope,))
            db.execute("""UPDATE nf.issues SET state='cancelled',draft=NULL WHERE scope=? AND origin='auto'
                AND state IN ('queued','writing','pictures')""", (scope,))
            return status(db, scope)
        if op in ("write", "retry"):
            keys(b, "op", "sid", "provider", "night", "request")
            enqueue(db, scope, b["sid"], b["provider"], b["night"], ident(b["request"]), "manual",
                    retry=op == "retry")
            return status(db, scope)
        if op == "theme":
            keys(b, "op", "text")
            text = clean(b["text"], 60, False)
            db.execute("UPDATE nf.prefs SET theme=? WHERE scope=?", (text, scope))
            return {"theme": text}
        if op == "wish":
            keys(b, "op", "name")
            check(db.execute("SELECT COUNT(*) FROM nf.wishes WHERE scope=? AND done_at IS NULL",
                             (scope,)).fetchone()[0] < 100, "full", 409)
            item = dict(id=uid(), name=clean(b["name"], 40), ts=stamp())
            db.execute("INSERT INTO nf.wishes(scope,id,name,ts) VALUES(?,?,?,?)",
                       (scope, item["id"], item["name"], item["ts"]))
            return {"entry": item}
        if op == "remove_wish":
            keys(b, "op", "id")
            db.execute("DELETE FROM nf.wishes WHERE scope=? AND id=?", (scope, ident(b["id"])))
            return {}
        if op == "log":
            keys(b, "op", "entry_id", "text")
            return {"log": add_log(db, scope, b["entry_id"], "reader", b["text"])}
        if op == "remove_log":
            keys(b, "op", "id")
            check(db.execute("""DELETE FROM nf.notes WHERE id=? AND who='reader' AND issue IN
                (SELECT id FROM nf.issues WHERE scope=?)""", (ident(b["id"]), scope)).rowcount, "missing", 404)
            return {}
        raise Error()


def install_relay(relay):
    @relay.app.post("/app/night-ferry")
    async def route(request: Request):
        def reply(data, code=200):
            return JSONResponse({"ok": code == 200, "contract_version": 1, **data}, status_code=code, headers=HEADERS)
        try:
            check(request.headers.get("authorization", "").startswith("Bearer "), "unauthorized", 401)
            relay.check_auth(request)
            check(not request.query_params and request.headers.get("content-type", "").split(";")[0] == "application/json")
            data = await asyncio.to_thread(owner, relay.DB_PATH, await body_of(request, 4096))
            if isinstance(data, bytes):
                return Response(data, media_type="image/jpeg", headers=HEADERS)
            return reply(data)
        except Error as exc:
            return reply({"error": exc.code}, exc.status)
        except HTTPException as exc:
            return reply({"error": "unauthorized"}, exc.status_code)
        except (ValueError, KeyError, TypeError, OverflowError, ctx.ContextError):
            return reply({"error": "invalid"}, 400)
        except (OSError, sqlite3.Error):
            return reply({"error": "storage"}, 503)
