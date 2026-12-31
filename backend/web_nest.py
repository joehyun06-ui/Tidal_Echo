"""Private household scrapbook for one authenticated relay. Never part of a prompt."""
import asyncio
import base64
import hashlib
import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import date
from urllib.parse import urlsplit

from fastapi import Request

from .web_session_context import _valid_text
from .web_world_routes import body_of, run
from .web_worlds import check, dump, ident, keys, now, number

TAGS = {
    "note": ("想说的话", "提醒", "小记录"),
    "timeline": ("日常", "项目", "电影", "共读", "AU", "修好的问题", "重要对话", "决定"),
    "media": ("电影", "书", "视频", "帖子", "论文", "图片", "链接", "音乐"),
    "material": ("文件", "AU 设定", "Prompt", "项目资料", "常用链接", "图片", "贴纸"),
    "diary": ("日记",),
}
FILTERS = {"timeline": "on_line=1", "star": "starred=1", "home": "pinned=1",
           **{k: f"kind='{k}'" for k in TAGS if k != "timeline"}}
MAX_FILE = 2 * 1024 * 1024
MAX_STORE = 128 * 1024 * 1024
PAGE = 24
FIELDS = "seq,id,kind,detail,rev,pinned,starred,on_line,created,filename,length(attachment) AS size"
PLACES = {"note": None, "timeline": "on_line", "star": "starred", "home": "pinned"}
# Keep the original row (especially a sealed letter and its source) intact.
# Existing records without a shelf override continue to use their original fields.
LISTING = f"""WITH listing AS (
    SELECT {FIELDS}, coalesce(s.display_day,n.day) AS day, s.fields, s.memo
      FROM web_nest n LEFT JOIN web_nest_shelves s ON s.entry_id=n.id AND s.shelf=?
     WHERE n.removed=0 AND coalesce(s.hidden_rev,0)=0
)"""


@contextmanager
def connect(path, write=False):
    c = sqlite3.connect(path, timeout=5)
    c.row_factory = sqlite3.Row
    try:
        if write:
            c.execute("BEGIN IMMEDIATE")
        c.execute("""CREATE TABLE IF NOT EXISTS web_nest(
            seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL, kind TEXT NOT NULL,
            day TEXT NOT NULL, detail TEXT NOT NULL, rev INTEGER NOT NULL, pinned INTEGER NOT NULL,
            starred INTEGER NOT NULL, on_line INTEGER NOT NULL, created TEXT NOT NULL, filename TEXT NOT NULL,
            attachment BLOB, initial TEXT NOT NULL, removed INTEGER NOT NULL DEFAULT 0)""")
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS web_nest_pin ON web_nest(pinned) WHERE pinned=1")
        c.execute("CREATE INDEX IF NOT EXISTS web_nest_dates ON web_nest(day,seq)")
        c.execute("""CREATE TABLE IF NOT EXISTS web_nest_shelves(
            entry_id TEXT NOT NULL, shelf TEXT NOT NULL CHECK(shelf IN ('note','timeline','star','home')),
            display_day TEXT, fields TEXT, memo TEXT NOT NULL DEFAULT '',
            hidden_rev INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(entry_id,shelf))""")
        c.execute("""CREATE TABLE IF NOT EXISTS web_nest_giving(
            singleton INTEGER PRIMARY KEY CHECK(singleton=1),
            enabled INTEGER NOT NULL CHECK(enabled IN (0,1)), rev INTEGER NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS web_nest_diary(
            singleton INTEGER PRIMARY KEY CHECK(singleton=1),
            enabled INTEGER NOT NULL CHECK(enabled IN (0,1)), rev INTEGER NOT NULL)""")
        yield c
        c.commit()
    finally:
        c.close()


def day_key(s):
    check(isinstance(s, str) and re.fullmatch("[0-9]{4}-[0-9]{2}-[0-9]{2}", s))
    try:
        return date.fromisoformat(s).isoformat()
    except ValueError:
        check(False)


def valid_url(s):
    if not s:
        return
    check(_valid_text(s, 2048) and not re.search(r"[\s\\\x7f]", s))
    try:
        url = urlsplit(s)
        check(url.scheme in ("http", "https") and url.hostname and url.username is None and url.port != 0)
    except ValueError:
        check(False)


def source(s):
    # A bookmark supplied by the client, never authority to read or modify a chat.
    if s is None:
        return
    keys(s, "conversationId", "sessionId", "messageId", "textHash", "title", "imageHash", "imageCount", "role")
    for k in ("conversationId", "sessionId"):
        check(isinstance(s[k], str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", s[k]))
    check(number(s["messageId"]) > 0 and s["role"] in ("human", "ai"))
    check(_valid_text(s["title"], 240))
    check(number(s["imageCount"]) <= 4)
    for k in ("textHash", "imageHash"):
        if k == "imageHash" and not s["imageCount"]:
            check(s[k] == "")
        else:
            check(isinstance(s[k], str) and re.fullmatch("[0-9a-f]{64}", s[k]))


def validate(kind, b):
    check(isinstance(kind, str) and kind in TAGS and b["tag"] in TAGS[kind])
    day_key(b["day"])
    check(_valid_text(b["title"], 100) and "\n" not in b["title"])
    check(_valid_text(b["text"], 500 if kind == "note" else 12000))
    check(isinstance(b["url"], str))
    valid_url(b["url"])
    check(b["text"].strip() if kind in ("note", "diary") else
          (b["title"].strip() or b["text"].strip() or b["url"] or b.get("file")))


def get_row(c, key):
    row = c.execute(f"SELECT {FIELDS},day FROM web_nest WHERE id=? AND removed=0", (ident(key),)).fetchone()
    check(row, "missing", 404)
    return unpack(row)


def unpack(row):
    d = dict(row)
    d.update(json.loads(d.pop("detail")))
    fields, memo = d.pop("fields", None), d.pop("memo", None)
    if d["kind"] == "note" and d.get("creator") == "ai":
        if not d["viewed"]:
            # A refresh returns only the envelope, including after undo.
            d.update(title="", text="", url="")
        elif memo:
            d["memo"] = memo
    elif fields:
        d.update(json.loads(fields))
    return d


def at(c, key, shelf):
    check(isinstance(shelf, str) and shelf in PLACES)
    row = c.execute(LISTING + f"SELECT * FROM listing WHERE id=? AND {FILTERS[shelf]}",
                    (shelf, key)).fetchone()
    check(row, "missing", 404)
    return unpack(row)


def giving(c):
    row = c.execute("SELECT enabled,rev FROM web_nest_giving WHERE singleton=1").fetchone()
    return {"enabled": bool(row and row[0]), "rev": row[1] if row else 0}


def diary_setting(c):
    # Separate from the sealed inbox and the private room. Older nests have
    # no preference row until the first change. No entry needs rewriting.
    row = c.execute("SELECT enabled,rev FROM web_nest_diary WHERE singleton=1").fetchone()
    return {"enabled": bool(row[0]) if row else True, "rev": row[1] if row else 0}


def read(path, tab, cursor):
    # A shell is a filtered view of one inbox letter. Reuse the inbox's
    # read receipt, placement and tombstone, including on older pages.
    shelf = "note" if tab == "shells" else tab
    check(shelf in FILTERS)
    where = FILTERS[shelf]
    if tab == "shells":
        where += """ AND json_extract(detail,'$.creator')='ai'
                     AND json_extract(detail,'$.proactive')=1
                     AND json_extract(detail,'$.tag')='贝壳'"""
    args = ()
    if cursor:
        check(re.fullmatch(r"[0-9-]{10}:[0-9]{1,15}", cursor))
        day, seq = cursor.split(":")
        where += " AND (day,seq)<(?,?)"
        args = (day_key(day), int(seq))
    with connect(path) as c:
        # Apply the shelf's date and visibility before pagination.
        rows = c.execute(LISTING + f"SELECT * FROM listing WHERE {where} ORDER BY day DESC,seq DESC LIMIT ?",
                         (shelf, *args, PAGE + 1)).fetchall()
        result = [unpack(r) for r in rows[:PAGE]]
        more = f"{result[-1]['day']}:{result[-1]['seq']}" if len(rows) > PAGE else ""
        out = {"items": result, "next": more}
        if tab == "shells":
            # Neither the inbox memo nor the chat fingerprint belongs in this space.
            fields = ("id", "rev", "kind", "tag", "creator", "proactive", "created", "viewed", "title", "text", "url")
            out["items"] = [
                {**{k: item[k] for k in fields},
                 "source": {k: item["source"][k] for k in ("sessionId", "conversationId")}}
                for item in result
            ]
            out["giving"] = giving(c)
            return out
        if tab in ("home", "note"):
            out["giving"] = giving(c)
        if tab == "diary" and not cursor:
            out["diary"] = diary_setting(c)
        if tab == "note" and not cursor:
            # A home pin is independent. Never reinsert a hidden inbox entry via the pin.
            pinned = c.execute(LISTING + "SELECT * FROM listing WHERE pinned=1 AND kind='note'", (tab,)).fetchone()
            out["pinned_note"] = unpack(pinned) if pinned else None
        if tab in ("home", "note") and not cursor and out["giving"]["enabled"]:
            # An invitation is independent of the user's pinned note. No read on fetch.
            row = c.execute(LISTING + """SELECT * FROM listing
                WHERE kind='note' AND json_extract(detail,'$.creator')='ai'
                AND json_extract(detail,'$.viewed')=0 ORDER BY seq DESC LIMIT 1""", ("note",)).fetchone()
            if row:
                item = unpack(row)
                out["left"] = ({k: item[k] for k in ("id", "tag", "day", "source")}
                               if tab == "home" else item)
        return out


def get_file(path, key):
    with connect(path) as c:
        row = c.execute("SELECT attachment FROM web_nest WHERE id=? AND removed=0", (ident(key),)).fetchone()
        check(row and row[0], "missing", 404)
        return {"data": base64.b64encode(row[0]).decode("ascii")}


def pin(c, expected):
    # A stale device must never replace an unseen note.
    row = c.execute("SELECT id FROM web_nest WHERE pinned=1").fetchone()
    check(expected == (row[0] if row else ""), "changed", 409)
    if row:
        c.execute("UPDATE web_nest SET pinned=0,rev=rev+1 WHERE pinned=1")


def attachment(f, kind):
    if f is None:
        return "", None
    keys(f, "name", "data")
    check(kind in ("media", "material"))
    check(_valid_text(f["name"], 160) and f["name"].strip() and not re.search(r"[/\\\n\t]", f["name"]))
    check(isinstance(f["data"], str))
    try:
        raw = base64.b64decode(f["data"], validate=True)
    except ValueError:
        check(False)
    check(0 < len(raw) <= MAX_FILE, "too_large", 413)
    return f["name"], raw


def create(c, b, key):
    keys(b, "op", "id", "kind", "tag", "title", "text", "day", "url", "source", "file", "pin")
    kind = b["kind"]
    validate(kind, b)
    source(b["source"])
    check(isinstance(b["pin"], str) and (kind == "note" or b["pin"] == ""))
    name, raw = attachment(b["file"], kind)
    fingerprint = hashlib.sha256(json.dumps(b, sort_keys=True).encode()).hexdigest()
    prior = c.execute("SELECT removed,initial FROM web_nest WHERE id=?", (key,)).fetchone()
    if prior:
        check(not prior[0] and prior[1] == fingerprint, "changed", 409)
        check(not c.execute("SELECT 1 FROM web_nest_shelves WHERE entry_id=? AND shelf=? AND hidden_rev>0",
                            (key, kind)).fetchone(), "changed", 409)
        return
    if raw:
        used = c.execute("SELECT coalesce(sum(length(attachment)),0) FROM web_nest").fetchone()[0]
        check(used + len(raw) <= MAX_STORE, "full", 413)
    if kind == "note":
        pin(c, b["pin"])
    detail = dump({k: b[k] for k in ("tag", "title", "text", "url", "source")})
    c.execute("""INSERT INTO web_nest(id,kind,day,detail,rev,pinned,starred,on_line,created,filename,attachment,initial)
                 VALUES(?,?,?,?,1,?,0,?,?,?,?,?)""",
              (key, kind, b["day"], detail, kind == "note", kind == "timeline", now(), name, raw, fingerprint))


def set_copy(c, key, shelf, values):
    # Copy only editable fields on explicit placement. Never copy a private memo,
    # chat reference or generated letter body between shelves.
    if values.get("creator") == "ai":
        c.execute("DELETE FROM web_nest_shelves WHERE entry_id=? AND shelf=?", (key, shelf))
        return
    fields = dump({k: values[k] for k in ("tag", "title", "text", "url")})
    c.execute("""INSERT INTO web_nest_shelves(entry_id,shelf,display_day,fields)
                 VALUES(?,?,?,?) ON CONFLICT(entry_id,shelf) DO UPDATE SET
                 display_day=excluded.display_day,fields=excluded.fields,hidden_rev=0,memo=''""",
              (key, shelf, values["day"], fields))


def remove(c, row, shelf):
    key = row["id"]
    check(shelf in ("note", "star", "timeline"))
    at(c, key, shelf)
    revision = row["rev"] + 1
    c.execute("""INSERT INTO web_nest_shelves(entry_id,shelf,hidden_rev) VALUES(?,?,?)
                 ON CONFLICT(entry_id,shelf) DO UPDATE SET hidden_rev=excluded.hidden_rev""",
              (key, shelf, revision))
    flag = PLACES[shelf]
    if flag:
        c.execute(f"UPDATE web_nest SET {flag}=0 WHERE id=?", (key,))
    if shelf == "star":
        from .web_room_choices import unpin
        unpin(c, key)
    c.execute("UPDATE web_nest SET rev=rev+1 WHERE id=?", (key,))
    return {"deleted": key, "shelf": shelf, "rev": revision}


def restore(c, key, b):
    keys(b, "op", "id", "shelf", "rev")
    shelf = b["shelf"]
    check(shelf in ("note", "timeline", "star"))
    # Only the deletion of this very placement can be undone. A later re-add
    # invalidates it, but a change on a different shelf is harmless.
    rev = number(b["rev"])
    check(rev > 0)
    updated = c.execute("""UPDATE web_nest_shelves SET hidden_rev=0
                           WHERE entry_id=? AND shelf=? AND hidden_rev=?""", (key, shelf, rev))
    check(updated.rowcount == 1, "changed", 409)
    flag = PLACES[shelf]
    if flag:
        c.execute(f"UPDATE web_nest SET {flag}=1 WHERE id=?", (key,))
    c.execute("UPDATE web_nest SET rev=rev+1 WHERE id=?", (key,))
    return {"item": at(c, key, shelf)}


def scoped(c, row, b):
    key, op = row["id"], b["op"]
    # Older clients do not identify their active screen. An ambiguous operation
    # must not wipe a different copy, even before the PWA has been updated.
    if "shelf" not in b:
        check(op in ("edit", "delete") and not row["starred"] and
              (row["kind"] == "timeline" or not row["on_line"]), "changed", 409)
        b = dict(b, shelf=row["kind"])
    shelf = b["shelf"]
    check(shelf in ("note", "timeline", "star"))
    if op == "delete":
        keys(b, "op", "id", "rev", "shelf")
        return remove(c, row, shelf)
    current = at(c, key, shelf)
    if op == "memo":
        keys(b, "op", "id", "rev", "shelf", "memo")
        check(current.get("creator") == "ai" and current["viewed"], "original", 409)
        check(_valid_text(b["memo"], 600) and len(b["memo"].encode("utf-16-le")) <= 1200)
        c.execute("""INSERT INTO web_nest_shelves(entry_id,shelf,memo) VALUES(?,?,?)
                     ON CONFLICT(entry_id,shelf) DO UPDATE SET memo=excluded.memo""", (key, shelf, b["memo"].strip()))
    else:
        keys(b, "op", "id", "rev", "shelf", "tag", "title", "text", "day", "url")
        check(current.get("creator") != "ai", "original", 409)
        validate(current["kind"], b)
        set_copy(c, key, shelf, b)
    c.execute("UPDATE web_nest SET rev=rev+1 WHERE id=?", (key,))
    return {"item": at(c, key, shelf)}


def place(c, row, b):
    key, op = row["id"], b["op"]
    check(row["kind"] == "note" and row.get("viewed", True))
    check(op in ("star", "timeline", "pin") and type(b.get("value")) is bool)
    if "from" not in b:
        b = dict(b, **{"from": "note"})
    keys(b, "op", "id", "rev", "value", "pin", "from")
    origin = at(c, key, b["from"])
    shelf = "home" if op == "pin" else op
    flag = PLACES[shelf]
    check(bool(row[flag]) != b["value"], "changed", 409)
    if op == "pin" and b["value"]:
        pin(c, b["pin"])
    else:
        check(b["pin"] == "")
    if b["value"]:
        set_copy(c, key, shelf, origin)
    elif op != "pin":
        return remove(c, row, shelf)
    c.execute(f"UPDATE web_nest SET {flag}=?,rev=rev+1 WHERE id=?", (b["value"], key))
    if b["value"]:
        return {"item": at(c, key, shelf)}
    # The inbox copy may have been removed while the independent pin was kept.
    return {"item": dict(origin, pinned=0, rev=row["rev"] + 1)}


def save(path, b):
    op = b.get("op")
    with connect(path, True) as c:
        if op == "diary":
            keys(b, "op", "rev", "value")
            check(type(b["value"]) is bool)
            check(number(b["rev"]) == diary_setting(c)["rev"], "changed", 409)
            c.execute("INSERT OR REPLACE INTO web_nest_diary VALUES(1,?,?)", (b["value"], b["rev"]+1))
            return {"diary": diary_setting(c)}
        if op == "giving":
            keys(b, "op", "rev", "value")
            check(type(b["value"]) is bool)
            check(number(b["rev"]) == giving(c)["rev"], "changed", 409)
            c.execute("INSERT OR REPLACE INTO web_nest_giving VALUES(1,?,?)", (b["value"], b["rev"]+1))
            return {"giving": giving(c)}
        key = ident(b.get("id"))
        if op == "create":
            create(c, b, key)
            if b["kind"] in ("note", "timeline"):
                return {"item": at(c, key, b["kind"])}
            return {"item": get_row(c, key)}
        row = get_row(c, key)
        if op == "restore":
            return restore(c, key, b)
        check(number(b.get("rev")) == row["rev"], "changed", 409)
        if op == "view":
            keys(b, "op", "id", "rev")
            check(row["kind"] == "note" and row.get("creator") == "ai")
            at(c, key, "note")
            # Monotonic receipt. It never invalidates a concurrent star or pin.
            c.execute("UPDATE web_nest SET detail=json_set(detail,'$.viewed',json('true')) WHERE id=?", (key,))
            return {"item": at(c, key, "note")}
        if op in ("star", "timeline", "pin"):
            return place(c, row, b)
        check(op in ("edit", "delete", "memo"))
        if row["kind"] in ("note", "timeline"):
            return scoped(c, row, b)
        if op == "delete":
            keys(b, "op", "id", "rev")
            c.execute("""UPDATE web_nest SET removed=1,pinned=0,starred=0,on_line=0,detail='{}',
                         day='',created='',filename='',attachment=NULL,initial='',kind='' WHERE id=?""", (key,))
            return {"deleted": key}
        check(op == "edit" and row.get("creator") != "ai", "original", 409)
        keys(b, "op", "id", "rev", "tag", "title", "text", "day", "url")
        validate(row["kind"], b)
        detail = dump({k: b[k] for k in ("tag", "title", "text", "url")} | {"source": row["source"]})
        c.execute("UPDATE web_nest SET detail=?,day=?,rev=rev+1 WHERE id=?", (detail, b["day"], key))
        return {"item": get_row(c, key)}


def install_relay(relay):
    from . import pending_thoughts
    pending_thoughts.install_relay(relay)

    @relay.app.api_route("/app/nest", methods=["GET", "POST"])
    async def nest(request: Request):
        relay.check_auth(request)

        async def operation():
            if request.method == "GET":
                q = request.query_params
                return await asyncio.to_thread(read, relay.DB_PATH, q.get("tab", "home"), q.get("before", ""))
            return await asyncio.to_thread(save, relay.DB_PATH, await body_of(request, 3000000))
        return await run(operation)

    @relay.app.get("/app/nest/{key}/file")
    async def download(request: Request, key: str):
        relay.check_auth(request)

        async def operation():
            return await asyncio.to_thread(get_file, relay.DB_PATH, key)
        return await run(operation)
