"""Explicit placements owned by this single-user relay. No prompt or projection hooks."""
import asyncio
from contextlib import contextmanager
from datetime import datetime
import json
import re
import sqlite3
import uuid

from fastapi import HTTPException, Request

from .web_world_routes import body_of, run
from .web_worlds import SID, check, dump, keys, now, number

LEVELS = ("core", "protected", "sealed")
MAX_REQUEST = 4 * 1024 * 1024
PAGE_BYTES = 1024 * 1024
MAX_BYTES = 128 * 1024 * 1024
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")


def string(s, limit, required=False):
    # The browser counts UTF-16 code units, including for excerpt offsets.
    check(isinstance(s, str) and len(s) <= limit and (not required or s.strip()))
    try:
        units = len(s.encode("utf-16-le")) // 2
    except UnicodeError:
        check(False)
    check(units <= limit)
    return units


def identity(s):
    check(isinstance(s, str) and UUID.fullmatch(s))
    return s


def timestamp(s):
    string(s, 40, True)
    try:
        check(datetime.fromisoformat(s.replace("Z", "+00:00")).tzinfo is not None)
    except ValueError:
        check(False)


def digest(s):
    check(isinstance(s, str) and re.fullmatch("[0-9a-f]{64}", s))


def favorite(ref, key):
    check(isinstance(ref, dict) and type(ref.get("version")) is int)
    v, source = ref["version"], ref.get("source")
    common = ("id", "version", "savedAt", "source", "title")
    check(ref.get("id") == key and isinstance(source, dict))
    timestamp(ref.get("savedAt"))
    string(ref.get("title"), 240, v == 3)
    digest(source.get("textHash"))
    if v == 3:
        keys(ref, *common, "chapter")
        fields = ["bookId", "n", "textHash"]
        if "sessionId" in source:
            for k in ("sessionId", "conversationId"):
                check(isinstance(source.get(k), str) and SID.fullmatch(source[k]))
                fields.append(k)
        keys(source, *fields)
        string(ref["chapter"], 240, True)
        book = source["bookId"]
        check(isinstance(book, str) and re.fullmatch("[0-9a-f]{32}", book))
        check(1 <= number(source["n"]) <= 500 and key == f'au:{book}:{source["n"]}')
        return
    check(v in (1, 2))
    fields = ["sessionId", "conversationId", "messageId", "textHash", "range"]
    keys(source, *(fields + (["imageCount", "imageHash"] if v == 2 else [])))
    keys(ref, *common, "role", "messageAt", "hasAttachments", "text")
    check(ref["role"] in ("human", "ai") and type(ref["hasAttachments"]) is bool)
    string(ref["messageAt"], 80)
    for k in ("sessionId", "conversationId"):
        string(source[k], 512, True)
    check(number(source["messageId"]) > 0)
    part = source["range"]
    start = end = None
    if v == 2:
        check(ref["role"] == "human" and ref["hasAttachments"] and ref["text"] == "" and part is None)
        check(1 <= number(source["imageCount"]) <= 4)
        digest(source["imageHash"])
    else:
        length = string(ref["text"], 1048576, True)
        if part is not None:
            keys(part, "start", "end")
            start, end = number(part["start"]), number(part["end"])
            check(end <= 1048576 and end - start == length)
    parts = [source["sessionId"], source["messageId"], source["textHash"], start, end]
    if v == 2:
        parts.append(source["imageHash"])
    check(key == dump(parts))


def validate(item):
    keys(item, "schema", "id", "revision", "space", "level", "title", "text", "note",
         "createdAt", "updatedAt", "source", "source_id", "source_ids")
    check(number(item["schema"]) == 1)
    identity(item["id"])
    identity(item["revision"])
    timestamp(item["createdAt"])
    timestamp(item["updatedAt"])
    check((item["space"] == "deep" and item["level"] is None) or
          (item["space"] == "chapel" and item["level"] in LEVELS))
    string(item["title"], 240, True)
    string(item["note"], 2000)
    ids, src = item["source_ids"], item["source"]
    check(isinstance(ids, list) and 1 <= len(ids) <= 64 and isinstance(src, dict))
    for value in [item["source_id"], *ids]:
        string(value, 4096, True)
    key = src.get("id")
    string(key, 32768, True)
    if src.get("kind") == "manual":
        keys(src, "kind", "id")
        check(key == item["source_id"] and ids == [key] and key.startswith("local:"))
        identity(key[6:])
        string(item["text"], 12000, True)
    elif src.get("kind") == "favorite":
        keys(src, "kind", "id", "reference")
        check(item["text"] == "")
        favorite(src["reference"], key)
    else:
        keys(src, "kind", "id", "sessionId", "conversationId", "asOf")
        check(src["kind"] == "memory" and ids[0] == item["source_id"])
        string(item["text"], 4000, True)
        string(src["asOf"], 10)
        for k in ("sessionId", "conversationId"):
            string(src[k], 4096, True)
        try:
            parts = json.loads(key)
        except (ValueError, RecursionError):
            check(False)
        check(isinstance(parts, list) and len(parts) == 3 and parts[0] == src["sessionId"] and parts[2] == ids)
        string(parts[1], 160, True)
        check(dump(parts) == key)


@contextmanager
def database(path, write=False):
    db = sqlite3.connect(path, timeout=5)
    try:
        if write:
            db.execute("BEGIN IMMEDIATE")
        # Only new tables. A removed placement keeps just an opaque ID and sequence
        # so retrying a delayed import can never bring its private content back.
        db.execute("""CREATE TABLE IF NOT EXISTS web_keepsakes(
            seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,
            address TEXT UNIQUE, entry TEXT, size INTEGER NOT NULL)""")
        if not write:
            db.execute("BEGIN")
        yield db
        db.commit()
    finally:
        db.close()


def version(db):
    return db.execute("SELECT coalesce(max(seq),0) FROM web_keepsakes").fetchone()[0]


def read(path, cursor=""):
    with database(path) as db:
        current, start = version(db), 0
        if cursor:
            check(re.fullmatch(r"[0-9]{1,16}:[0-9]{1,16}", cursor))
            rev, start = map(int, cursor.split(":"))
            check(rev == current, "changed", 409)
        items, size, last = [], 0, start
        for seq, entry, n in db.execute("""SELECT seq,entry,size FROM web_keepsakes
                WHERE seq>? AND entry IS NOT NULL ORDER BY seq""", (start,)):
            if items and (size + n > PAGE_BYTES or len(items) >= 100):
                return dict(items=items, cursor=f"{current}:{last}", version=current)
            items.append(json.loads(entry))
            last, size = seq, size + n
        return dict(items=items, cursor="", version=current)


def change(item, body):
    op, level = body["op"], item["level"]
    free = level in (None, "core")
    if op == "remove":
        keys(body, "op", "id", "revision")
        check(free, "restricted", 409)
        return None
    if op == "level":
        keys(body, "op", "id", "revision", "level")
        target = body["level"]
        check(item["space"] == "chapel" and target in LEVELS and target != level and
              (level != "sealed" or target == "protected"), "restricted", 409)
        item["level"] = target
    else:
        check(op == "edit")
        keys(body, "op", "id", "revision", "fields")
        fields = body["fields"]
        allowed = {"note"}
        if free:
            allowed.add("title")
            if item["source"]["kind"] == "manual":
                allowed.add("text")
        check(level != "sealed" and isinstance(fields, dict) and fields and
              fields.keys() <= allowed, "restricted", 409)
        item.update(fields)
    item.update(revision=str(uuid.uuid4()), updatedAt=now().replace("+00:00", "Z"))
    validate(item)
    return item


def save(path, body):
    op = body.get("op")
    if op == "create":
        keys(body, "op", "item")
        item = body["item"]
        validate(item)
        key = item["id"]
    else:
        check(op in ("edit", "level", "remove"))
        key = identity(body.get("id"))
        identity(body.get("revision"))
    with database(path, True) as db:
        previous = version(db)
        row = db.execute("SELECT entry,size FROM web_keepsakes WHERE id=?", (key,)).fetchone()
        existing = json.loads(row[0]) if row and row[0] else None
        if op == "create":
            if existing == item:
                return dict(item=item, previous=previous, version=previous)
            check(row is None, "changed", 409)
        else:
            check(existing and existing["revision"] == body["revision"], "changed", 409)
            item = change(existing, body)
        address = entry = None
        size = 0
        if item:
            address = dump([item["space"], item["source"]["kind"], item["source"]["id"]])
            entry = dump(item)
            size = len(entry.encode())
            total = db.execute("SELECT coalesce(sum(size),0) FROM web_keepsakes").fetchone()[0]
            check(total - (row[1] if row else 0) + size <= MAX_BYTES, "full", 413)
        if row:
            db.execute("DELETE FROM web_keepsakes WHERE id=?", (key,))
        try:
            db.execute("INSERT INTO web_keepsakes(id,address,entry,size) VALUES(?,?,?,?)",
                       (key, address, entry, size))
        except sqlite3.IntegrityError:
            check(False, "changed", 409)
        return dict(item=item, previous=previous, version=version(db))


def install_relay(relay):
    @relay.app.api_route("/app/keepsakes", methods=["GET", "POST"])
    async def keepsakes(request: Request):
        if not request.headers.get("authorization", "").startswith("Bearer "):
            raise HTTPException(401)
        relay.check_auth(request)

        async def operation():
            if request.method == "GET":
                return await asyncio.to_thread(read, relay.DB_PATH, request.query_params.get("cursor", ""))
            body = await body_of(request, MAX_REQUEST)
            return await asyncio.to_thread(save, relay.DB_PATH, body)

        return await run(operation)
