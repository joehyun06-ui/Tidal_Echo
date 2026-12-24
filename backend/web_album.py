"""Album-only overrides for the single-household relay.

The keys are opaque hashes of canonical upload paths. No chat ids, file paths,
image bytes or original message text are needed here.
"""
import asyncio
import re
import sqlite3
from contextlib import closing

from fastapi import HTTPException, Request

from .web_world_routes import body_of, run
from .web_worlds import check, keys, number

MAX_BATCH = 128
ID = re.compile("[a-f0-9]{64}")
SCHEMA = """CREATE TABLE IF NOT EXISTS web_album_entries (
    photo_id TEXT PRIMARY KEY NOT NULL,
    rev INTEGER NOT NULL CHECK (rev > 0),
    removed INTEGER NOT NULL CHECK (removed IN (0, 1)),
    title TEXT NOT NULL, note TEXT NOT NULL,
    CHECK (removed = 0 OR (title = '' AND note = ''))
)"""


def photo_id(value):
    check(isinstance(value, str) and ID.fullmatch(value))
    return value


def label(value, limit, multiline=False):
    check(isinstance(value, str) and len(value) <= limit)
    try:
        units = len(value.encode("utf-16-le")) // 2
    except UnicodeError:
        check(False)
    check(units <= limit and all(ord(c) >= 32 or (multiline and c == "\n") for c in value))
    return value.strip()


def entry(row):
    return {"id": row[0], "rev": row[1], "removed": bool(row[2]), "title": row[3], "note": row[4]}


def process(path, body):
    op = body.get("op")
    if op == "lookup":
        keys(body, "op", "ids")
        ids = body["ids"]
        check(isinstance(ids, list) and 1 <= len(ids) <= MAX_BATCH)
        check(len({photo_id(k) for k in ids}) == len(ids))
        with closing(sqlite3.connect(path, timeout=5)) as db:
            db.execute(SCHEMA)
            marks = ",".join("?" for _ in ids)
            rows = db.execute("SELECT photo_id,rev,removed,title,note FROM web_album_entries "
                              f"WHERE photo_id IN ({marks})", ids)
            return {"items": [entry(row) for row in rows]}

    check(op in ("edit", "remove", "restore"))
    if op == "remove":
        keys(body, "op", "id", "rev")
        title = note = ""
    else:
        keys(body, "op", "id", "rev", "title", "note")
        title, note = label(body["title"], 64), label(body["note"], 600, True)
    key, revision = photo_id(body["id"]), number(body["rev"])
    check(revision < 2**53 - 1)
    # Only this table is written. A removed photo retains just an opaque key
    # and a version marker so a later history sync cannot recreate its entry.
    with closing(sqlite3.connect(path, timeout=5)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(SCHEMA)
        stored = db.execute("SELECT rev,removed FROM web_album_entries WHERE photo_id=?", (key,)).fetchone()
        previous, removed = stored or (0, 0)
        check(previous == revision and bool(removed) == (op == "restore"), "conflict", 409)
        row = (key, revision + 1, int(op == "remove"), title, note)
        db.execute("""INSERT INTO web_album_entries (photo_id,rev,removed,title,note) VALUES(?,?,?,?,?)
                      ON CONFLICT(photo_id) DO UPDATE SET rev=excluded.rev,removed=excluded.removed,
                      title=excluded.title,note=excluded.note""", row)
    return {"item": entry(row)}


def install_relay(relay):
    @relay.app.post("/app/album")
    async def album(request: Request):
        if not request.headers.get("authorization", "").startswith("Bearer "):
            raise HTTPException(401)
        relay.check_auth(request)

        async def handle():
            data = await body_of(request, 16384)
            return await asyncio.to_thread(process, relay.DB_PATH, data)

        return await run(handle)
