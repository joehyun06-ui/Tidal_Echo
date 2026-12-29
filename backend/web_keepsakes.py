"""Single-user placements and user-selected citations. No automatic retrieval."""
import asyncio
from contextlib import contextmanager
from datetime import datetime
import hashlib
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
    elif src.get("kind") == "project":
        keys(src, "kind", "id", "project", "file", "name", "updated", "hash")
        string(src["name"], 90, True)
        string(item["text"], 60000, True)
        for field in ("project", "file"):
            check(isinstance(src[field], str) and re.fullmatch("[0-9a-f]{32}", src[field]))
        check(number(src["updated"]) > 0)
        digest(src["hash"])
        check(key == dump([src["project"], src["file"], src["updated"], src["hash"]])
              and item["source_id"] == key and ids == [key]
              and hashlib.sha256(item["text"].encode()).hexdigest() == src["hash"])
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


def resolve(path, data):
    """Read-only, owner-initiated citation. No model tool and no automatic recall."""
    with database(path) as db:
        db.row_factory = sqlite3.Row
        return _resolve(db, data)


def _resolve(db, data):
    from .project_capabilities import restricted
    from . import web_worlds as worlds, web_session_context, workspace_chat
    keys(data, "id", "revision", "sid", "mode")
    sid, mode = data["sid"], data["mode"]
    check(isinstance(sid, str) and SID.fullmatch(sid) and mode in ("source", "quote"))
    identity(data["id"])
    identity(data["revision"])
    row = db.execute("SELECT entry FROM web_keepsakes WHERE id=?", (data["id"],)).fetchone()
    check(row and row[0], "missing", 404)
    item = json.loads(row[0])
    check(item["revision"] == data["revision"], "changed", 409)
    src = item["source"]
    kind = src["kind"]
    if mode == "quote":
        check(item["level"] in (None, "core") and not worlds.bound(db, sid), "unavailable", 403)
    exists = lambda name: db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (name,)).fetchone()
    if kind == "project":
        check(exists("desk_files") and exists("web_relationship"), "missing", 404)
        f = db.execute("""SELECT f.name,f.body,f.updated,p.scope FROM desk_files f
            JOIN desk_projects p ON f.project=p.id JOIN web_relationship r ON r.relationship_id=p.scope
            WHERE f.project=? AND f.id=?""", (src["project"], src["file"])).fetchone()
        check(f and f["name"] == src["name"] and f["updated"] == src["updated"] and
              hashlib.sha256(f["body"]).hexdigest() == src["hash"], "changed", 409)
        if mode == "quote":
            link = db.execute("SELECT token FROM desk_access WHERE scope=? AND session_id=? AND project=?",
                              (f["scope"], sid, src["project"])).fetchone()
            check(link, "unavailable", 403)
            grant = workspace_chat.selected(db, link[0]) if exists("desk_chat_scope") else None
            check(grant is None or src["file"] in grant["files"], "unavailable", 403)
        return dict(text=item["text"], label=f["name"]+" · "+src["hash"][:10])
    if kind == "manual":
        return dict(text=item["text"], label=item["title"])
    check(kind == "favorite" and src["reference"]["version"] == 1 and exists("messages"), "missing", 404)
    ref = src["reference"]
    origin = ref["source"]
    original = origin["sessionId"]
    message = db.execute("SELECT text,meta FROM messages WHERE id=?", (origin["messageId"],)).fetchone()
    check(message and isinstance(message[0], str), "missing", 404)
    meta = json.loads(message[1] or "{}")
    check(not restricted(meta, original) and meta.get("api_session") == original and
          web_session_context.root_id(db, original) == origin["conversationId"] and
          all(meta.get(k) is None for k in ("web_deleted", "whisper", "private", "private_room"))
          and (mode == "source" or not (worlds.bound(db, original) or (meta.get(web_session_context.META_KEY) or {}).get("world"))), "unavailable", 403)
    text = message[0]
    check(hashlib.sha256(text.encode()).hexdigest() == origin["textHash"], "changed", 409)
    part = origin["range"]
    if part:
        text = text.encode("utf-16-le")[2*part["start"]:2*part["end"]].decode("utf-16-le", "replace")
    check(text == ref["text"], "changed", 409)
    return dict(text=text, label=ref["title"]+" · 消息 "+str(origin["messageId"]))


def admit(db, sid, text, meta):
    """Re-check under the message insert lock, including revocations since preview."""
    from .project_capabilities import restricted
    from .web_session_context import META_KEY
    try:
        handle = meta["_keepsake"]
        keys(handle, "id", "revision", "space")
        check(db.in_transaction and not restricted(meta, sid) and not meta.get("attachments")
              and meta.get("api_session") == sid and meta.get("source") == "relay" and meta.get("channel") == "web"
              and not (meta.get(META_KEY) or {}).get("world") and meta.get("client_request_id"))
        item = _resolve(db, dict(id=handle["id"], revision=handle["revision"], mode="quote", sid=sid))
        space = db.execute("SELECT json_extract(entry,'$.space') FROM web_keepsakes WHERE id=?",
                           (handle["id"],)).fetchone()[0]
        check(space == handle["space"])
        name = {"deep": "深度收藏", "chapel": "礼拜堂"}[space]
        title = re.sub(r"[\r\n]", " ", item["label"])
        quote = "\n\n【引用 · " + name + " · " + title + "】\n" + "\n".join(
            "> " + line for line in item["text"].split("\n"))
        check(text.endswith(quote.rstrip()) and text[:-len(quote.rstrip())].strip())
        string(text, 12000, True)
    except (KeyError, ValueError, TypeError, AttributeError, sqlite3.Error, IndexError):
        raise HTTPException(409, detail="citation_unavailable") from None
    result = dict(meta)
    del result["_keepsake"]
    result["keepsake_reference"] = {"id": handle["id"], "revision": handle["revision"]}
    return result


def install_relay(relay):
    @relay.app.post("/app/keepsakes/reference")
    async def reference(request: Request):
        if not request.headers.get("authorization", "").startswith("Bearer "):
            raise HTTPException(401)
        relay.check_auth(request)

        async def operation():
            body = await body_of(request, 4096)
            return await asyncio.to_thread(resolve, relay.DB_PATH, body)

        return await run(operation)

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
