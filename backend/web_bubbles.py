"""Private, user-selected conversation snapshots. No public links or memory export.

The authenticated reader owns whole bubbles. The in-turn writer only sees
individual explicitly shared requests, never this reader or the photo route.
"""
import asyncio
import hashlib
import json
import re
import secrets
import shutil
import time
import unicodedata
from pathlib import Path

from fastapi import Request
from fastapi.responses import JSONResponse, Response
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException

from . import web_circle as media, web_handoff as windows, web_private_room as room
from . import web_relationship as rel, web_session_context as context
from .web_mcp_credentials import cipher
from .web_worlds import Error, SID, check, ident, keys, number

MAX_LINES = 32
MAX_TEXT = 64000
MAX_PHOTOS = 6
CATEGORIES = ("日常", "心动", "想念", "约定", "玩笑", "纪念")
MARK = re.compile(r"(?:<|&lt;|＜)\s*/?\s*gt[-_ ]|[\"']gt_(?:box|tone|private|bubble|note|later|wake)[\"']\s*:", re.I)


def ensure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS gt_bubbles(
        id TEXT PRIMARY KEY, scope TEXT NOT NULL, sid TEXT NOT NULL,
        rev INTEGER NOT NULL, touched INTEGER NOT NULL, pending INTEGER NOT NULL,
        payload BLOB NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS gt_bubble_read ON gt_bubbles(scope,touched,id)")
    db.execute("CREATE INDEX IF NOT EXISTS gt_bubble_inbox ON gt_bubbles(scope,sid,pending)")
    db.execute("""CREATE TABLE IF NOT EXISTS gt_bubble_modes(
        scope TEXT NOT NULL,sid TEXT NOT NULL,enabled INTEGER NOT NULL,rev INTEGER NOT NULL,
        PRIMARY KEY(scope,sid))""")
    db.execute("""CREATE TABLE IF NOT EXISTS gt_bubble_images(
        bubble TEXT NOT NULL,id TEXT NOT NULL,image BLOB NOT NULL,thumb BLOB NOT NULL,
        PRIMARY KEY(bubble,id))""")
    db.execute("""CREATE TABLE IF NOT EXISTS gt_bubble_actions(
        scope TEXT NOT NULL,mid INTEGER NOT NULL,PRIMARY KEY(scope,mid))""")


def now():
    return time.time_ns() // 1_000_000


def secret(path, db):
    return cipher(str(path) + ".bubbles", create=not db.execute("SELECT 1 FROM gt_bubbles LIMIT 1").fetchone())


def clean(value, limit, blank=True):
    text = media.clean(value, limit, blank)
    check(not MARK.search(text))
    return text


def drawer_fields(data, q):
    # Missing fields on an older client must not erase newer annotations.
    if "category" in q:
        name = unicodedata.normalize("NFC", clean(q["category"], 20))
        check(not any(unicodedata.category(c) in ("Cc", "Zl", "Zp") or
                      unicodedata.bidirectional(c) in ("RLO", "LRO", "RLE", "LRE", "PDF", "RLI", "LRI", "FSI", "PDI")
                      for c in name))
        data["category"] = "" if name == "未分类" else name
    if "my_reason" in q:
        data["my_reason"] = clean(q["my_reason"], 600)


def annotated_keys(q, *required):
    keys(q, *required, *(k for k in ("category", "my_reason") if k in q))


def scope_id(sid):
    check(isinstance(sid, str) and SID.fullmatch(sid))
    return sid


def binding(db, sid):
    check(windows.selected(db, scope_id(sid)), "unavailable", 409)


def line(db, row, sid):
    if not row:
        return None
    try:
        m = json.loads(row["meta"])
        role = {"in": "user", "out": "ai"}[row["direction"]]
        text = row["text"]
        if (m.get("api_session") != sid or m.get("channel") != "web" or not windows.ordinary(m)
                or any(m.get(k) for k in ("handoff", "_gt_ticket", "branch_origin", "autonomous"))
                or any(m.get(k) is not None for k in ("private", "whisper", "ephemeral", "sensitive", "web_deleted"))
                or m.get("pending_eligible") is False or not isinstance(text, str) or not text.strip()
                or MARK.search(text) or len(text) > MAX_TEXT):
            return None
        if role == "user":
            if row["kind"] != "user" or m.get("source") != "relay":
                return None
        elif (row["kind"] != "reply" or m.get("source") not in ("api_generation", "codex_generation")
              or m.get("finish_reason") != "completed"):
            return None
        if role == "user":
            if windows.exists(db, "gt_bridge_note") and db.execute(
                    "SELECT 1 FROM gt_bridge_note WHERE lane='in' AND claim=?", (row["id"],)).fetchone():
                return None
            frozen = (m.get(context.META_KEY) or {}).get(rel.META)
            if frozen is not None and frozen.get("relationship_id") != rel.read(db)["relationship_id"]:
                return None
        else:
            # A reply to a restricted input is restricted too.
            parent = str(m.get("reply_to", ""))
            if not parent.isdigit() or not 0 < int(parent) < row["id"]:
                return None
            src = db.execute("SELECT id,direction,kind,text,meta FROM messages WHERE id=? AND direction='in'",
                             (int(parent),)).fetchone()
            if not line(db, src, sid):
                return None
        return dict(id=row["id"], role=role, text=text, hash=hashlib.sha256(text.encode()).hexdigest())
    except (TypeError, KeyError, ValueError, AttributeError):
        return None


def fetch_line(db, sid, mid):
    row = db.execute("SELECT id,direction,kind,text,meta FROM messages WHERE id=?", (number(mid),)).fetchone()
    item = line(db, row, sid)
    check(item, "source_changed", 409)
    return item


def neighbors(db, sid, edge, later=False, count=16):
    comp, order = (">", "ASC") if later else ("<", "DESC")
    rows = db.execute(f"""SELECT id,direction,kind,text,meta FROM messages
        WHERE id{comp}? AND json_extract(meta,'$.api_session')=?
        AND kind IN ('user','reply') AND json_extract(meta,'$.channel')='web'
        AND json_extract(meta,'$.web_deleted') IS NULL
        ORDER BY id {order} LIMIT 96""", (edge, sid))
    out = []
    for row in rows:
        item = line(db, row, sid)
        if item:
            out.append(item)
            if len(out) == count:
                break
    return out if later else out[::-1]


def selected(db, sid, picks, old=()):
    check(isinstance(picks, list) and 1 <= len(picks) <= MAX_LINES)
    # Extending a saved snippet never widens the original excerpt. Old
    # snapshots survive deletion of the messages on which they were based.
    saved = {x["id"]: x for x in old}
    result = dict(saved)
    for ref in picks:
        keys(ref, "id", "hash", "range")
        mid = number(ref["id"])
        check(mid not in result)
        item = fetch_line(db, sid, mid)
        check(item["hash"] == ref["hash"], "source_changed", 409)
        if ref["range"] is not None:
            span = ref["range"]
            keys(span, "start", "end")
            start, end = number(span["start"]), number(span["end"])
            raw = item["text"].encode("utf-16-le")
            check(start < end <= len(raw)//2)
            item["text"] = raw[start*2:end*2].decode("utf-16-le")
            check(item["text"].strip())
            item["excerpt"] = True
        result[mid] = item
    check(len(result) <= MAX_LINES and sum(len(x["text"]) for x in result.values()) <= MAX_TEXT,
          "too_large", 413)
    return [result[k] for k in sorted(result)]


def decode(key, row):
    data = json.loads(key.decrypt(row["payload"]))
    check([data[k] for k in ("id", "scope", "sid", "rev")] ==
          [row[k] for k in ("id", "scope", "sid", "rev")], "storage", 503)
    data["touched"] = row["touched"]
    # In v1 an automatic save used the second preface for its reason.
    # Interpret it in memory. Reading never rewrites the encrypted snapshot.
    if "ai_reason" not in data:
        data["ai_reason"] = data["theirs"] if data["author"] == "ai" else ""
        if data["author"] == "ai":
            data["theirs"] = ""
    data.setdefault("my_reason", "")
    data.setdefault("category", "")
    return data


def get(db, key, scope, bid):
    row = db.execute("SELECT * FROM gt_bubbles WHERE scope=? AND id=?", (scope, ident(bid))).fetchone()
    check(row, "missing", 404)
    return decode(key, row)


def save(db, key, b):
    from .wake_attention import reconcile
    reconcile(db, b)
    b["rev"] += 1
    pending = int(b["ask"] or any(c["pending"] for c in b["comments"]))
    payload = key.encrypt(json.dumps(b, ensure_ascii=False, separators=(",", ":")).encode())
    check(len(payload) < 1024*1024, "too_large", 413)
    if b["rev"] == 1:
        check(db.execute("SELECT count(*) FROM gt_bubbles WHERE scope=?", (b["scope"],)).fetchone()[0] < 2000,
              "full", 409)
        db.execute("INSERT INTO gt_bubbles VALUES (?,?,?,?,?,?,?)",
                   (b["id"], b["scope"], b["sid"], 1, b["touched"], pending, payload))
    else:
        changed = db.execute("""UPDATE gt_bubbles SET rev=?,touched=?,pending=?,payload=?
            WHERE id=? AND scope=? AND rev=?""",
            (b["rev"], b["touched"], pending, payload, b["id"], b["scope"], b["rev"]-1))
        check(changed.rowcount, "stale", 409)
    from . import scent_book
    scent_book.link(db,b)


def make(sid, scope, bid, author, title, lines):
    stamp = now()
    return dict(id=bid, scope=scope, sid=sid, author=author, title=clean(title, 80, False), lines=lines,
                rev=0, created=stamp, touched=stamp, mine="", theirs="", ask=False, photos=[], comments=[],
                my_reason="", ai_reason="", category="")


def comment(b, author, text, parent="", share=False):
    check(type(share) is bool and len(b["comments"]) < 120, "full", 409)
    check(parent == "" or any(c["id"] == ident(parent) for c in b["comments"]), "missing", 404)
    entry = dict(id=secrets.token_hex(16), author=author, text=clean(text, 1200, False),
                 parent=parent, shared=share, pending=share, at=now())
    b["comments"].append(entry)
    b["touched"] = entry["at"]


def public(b):
    # Preserve the original display field for devices still on the v1 shell.
    item = {k: v for k, v in b.items() if k != "scope"}
    item.update(ai_preface=b["theirs"], theirs=b["theirs"] or b["ai_reason"])
    return item


def summary(key, row):
    b = decode(key, row)
    return dict(id=b["id"], sid=b["sid"], title=b["title"], author=b["author"],
                category=b["category"], has_reason=bool(b["my_reason"] or b["ai_reason"]),
                touched=b["touched"], created=b["created"], lines=len(b["lines"]),
                excerpt=b["lines"][0]["text"][:54], comments=len(b["comments"]),
                photos=len(b["photos"]), pending=bool(row["pending"]))


def listing(db, key, scope, cursor):
    check(cursor == "" or ident(cursor))
    args = [scope]
    after = ""
    if cursor:
        last = db.execute("SELECT touched FROM gt_bubbles WHERE scope=? AND id=?", (scope, cursor)).fetchone()
        check(last, "stale", 409)
        after = " AND (touched,id)<(?,?)"
        args += [last[0], cursor]
    rows = db.execute("SELECT * FROM gt_bubbles WHERE scope=?" + after +
                      " ORDER BY touched DESC,id DESC LIMIT 61", args).fetchall()
    items = [summary(key, row) for row in rows[:60]]
    # Bring long-unvisited bubbles back into the pool even past the first
    # page. Keep the separate, newest-first catalogue cursor unchanged.
    oldest = []
    if not cursor and len(rows) > 60:
        oldest = [summary(key, row) for row in db.execute(
            "SELECT * FROM gt_bubbles WHERE scope=? ORDER BY touched,id LIMIT 3", (scope,))]
    return dict(items=items, oldest=oldest, cursor=items[-1]["id"] if len(rows)>60 else "", now=now())


def mode(db, scope, sid):
    row = db.execute("SELECT enabled,rev FROM gt_bubble_modes WHERE scope=? AND sid=?", (scope, sid)).fetchone()
    return dict(enabled=bool(row and row[0]), rev=row[1] if row else 0)


def image(db, key, b, photo, thumb):
    check(type(thumb) is bool and ident(photo) in b["photos"], "missing", 404)
    row = db.execute("SELECT image,thumb FROM gt_bubble_images WHERE bubble=? AND id=?",
                     (b["id"], photo)).fetchone()
    check(row, "missing", 404)
    prefix = (b["id"] + photo).encode()
    raw = key.decrypt(row[int(thumb)])
    check(raw.startswith(prefix), "storage", 503)
    return raw[len(prefix):]


def owner(path, q, files=()):
    check(isinstance(q, dict))
    op = q.get("op")
    check(not files or op in ("create", "attach"))
    if files:
        check(len(files) <= MAX_PHOTOS and shutil.disk_usage(Path(path).parent).free > 128*media.MB,
              "storage_full", 413)
        files = media.pictures(files)
    with room.transaction(path) as db:
        scope = rel.freeze(db)["relationship_id"]
        ensure(db)
        if op in ("scent_list","scent_read","scent_set"):
            from . import scent_book
            return scent_book.owner(db,scope,q)
        if op in ("mode", "toggle", "choose", "create"):
            sid = q.get("sid")
            binding(db, sid)
            if op == "mode":
                keys(q, "op", "sid")
                return mode(db, scope, sid)
            if op == "toggle":
                keys(q, "op", "sid", "enabled", "rev")
                check(type(q["enabled"]) is bool and mode(db, scope, sid)["rev"] == number(q["rev"]), "stale", 409)
                db.execute("""INSERT INTO gt_bubble_modes VALUES(?,?,?,1) ON CONFLICT(scope,sid)
                            DO UPDATE SET enabled=excluded.enabled,rev=rev+1""", (scope, sid, q["enabled"]))
                return mode(db, scope, sid)
            if op == "choose":
                keys(q, "op", "sid", "anchor")
                anchor = number(q["anchor"])
                if anchor:
                    center = fetch_line(db, sid, anchor)
                    lines = neighbors(db, sid, anchor) + [center] + neighbors(db, sid, anchor, True)
                else:
                    lines = neighbors(db, sid, 2**63-1, count=32)
                return dict(lines=lines)
        key = secret(path, db)
        if op == "list":
            keys(q, "op", "cursor")
            return listing(db, key, scope, q["cursor"])
        if op == "create":
            annotated_keys(q, "op", "sid", "id", "title", "picks", "mine", "ask")
            bid = ident(q["id"])
            check(not db.execute("SELECT 1 FROM gt_bubbles WHERE id=?", (bid,)).fetchone(), "duplicate", 409)
            b = make(sid, scope, bid, "user", q["title"], selected(db, sid, q["picks"]))
            b["mine"] = clean(q["mine"], 2000)
            drawer_fields(b, q)
            check(type(q["ask"]) is bool)
            b["ask"] = q["ask"]
        else:
            b = get(db, key, scope, q.get("id"))
            if op == "open":
                keys(q, "op", "id")
                b["touched"] = now()
                db.execute("UPDATE gt_bubbles SET touched=? WHERE id=?", (b["touched"], b["id"]))
                return dict(item=public(b))
            if op == "photo":
                keys(q, "op", "id", "photo", "thumb")
                return image(db, key, b, q["photo"], q["thumb"])
            check(number(q.get("rev")) == b["rev"], "stale", 409)
            base = ("op", "id", "rev")
            if op == "extend":
                keys(q, *base, "picks")
                binding(db, b["sid"])
                b["lines"] = selected(db, b["sid"], q["picks"], b["lines"])
                # Newly selected sentences have no inherited sharing permission.
                b["ask"] = False
                for c in b["comments"]:
                    if c["pending"]:
                        c.update(pending=False, shared=False)
            elif op == "edit":
                annotated_keys(q, *base, "title", "mine")
                b["title"] = clean(q["title"], 80, False)
                b["mine"] = clean(q["mine"], 2000)
                drawer_fields(b, q)
            elif op == "ask":
                keys(q, *base, "value")
                check(type(q["value"]) is bool)
                if q["value"]:
                    check(not b["theirs"], "stale", 409)
                    binding(db, b["sid"])
                b["ask"] = q["value"]
            elif op == "comment":
                keys(q, *base, "text", "parent", "share")
                if q["share"]:
                    binding(db, b["sid"])
                comment(b, "user", q["text"], q["parent"], q["share"])
            elif op == "withdraw":
                keys(q, *base, "comment")
                target = ident(q["comment"])
                source = next((x for x in b["comments"] if x["id"] == target), None)
                check(source and source["pending"] and source["author"] == "user", "stale", 409)
                source.update(shared=False, pending=False)
            elif op == "remove_comment":
                keys(q, *base, "comment")
                target = ident(q["comment"])
                check(any(c["id"] == target for c in b["comments"]), "missing", 404)
                b["comments"] = [c for c in b["comments"] if c["id"] != target]
                for c in b["comments"]:
                    if c["parent"] == target:
                        c["parent"] = ""
            elif op == "detach":
                keys(q, *base, "photo")
                photo = ident(q["photo"])
                check(photo in b["photos"], "missing", 404)
                b["photos"].remove(photo)
                db.execute("DELETE FROM gt_bubble_images WHERE bubble=? AND id=?", (b["id"], photo))
            elif op == "delete":
                keys(q, *base)
                db.execute("DELETE FROM gt_bubble_images WHERE bubble=?", (b["id"],))
                if windows.exists(db, "gt_wake_events"):
                    db.execute("DELETE FROM gt_wake_events WHERE bid=?", (b["id"],))
                db.execute("DELETE FROM gt_bubbles WHERE id=?", (b["id"],))
                return dict(removed=True)
            else:
                keys(q, *base)
                check(op == "attach" and files)
        if files:
            check(len(b["photos"])+len(files) <= MAX_PHOTOS, "too_large", 413)
            used = db.execute("SELECT coalesce(sum(length(image)+length(thumb)),0) FROM gt_bubble_images").fetchone()[0]
            for full, thumb in files:
                photo = secrets.token_hex(16)
                prefix = (b["id"]+photo).encode()
                a, t = key.encrypt(prefix+full), key.encrypt(prefix+thumb)
                used += len(a)+len(t)
                check(used <= 96*media.MB, "storage_full", 413)
                db.execute("INSERT INTO gt_bubble_images VALUES (?,?,?,?)", (b["id"], photo, a, t))
                b["photos"].append(photo)
        b["touched"] = now()
        save(db, key, b)
        if ((op == "create" and b["ask"]) or (op == "ask" and q["value"])
                or (op == "comment" and q["share"])):
            from .wake_attention import signal
            signal(db, b, b["comments"][-1]["id"] if op == "comment" else "")
        return dict(item=public(b))


def install(relay):
    @relay.app.post("/app/bubbles")
    async def bubbles(request: Request):
        def answer(payload, code=200):
            return JSONResponse({"ok": code == 200, **payload}, status_code=code, headers=media.HEADERS)
        try:
            check(request.headers.get("authorization", "").startswith("Bearer "), "unauthorized", 401)
            relay.check_auth(request)
            check(not request.query_params)
            kind = request.headers.get("content-type", "").split(";")[0].lower().strip()
            files = []
            if kind == "multipart/form-data":
                size = request.headers.get("content-length", "")
                check(size.isdigit() and len(size) <= 9 and 0 < int(size) <= media.MAX_UPLOAD+65536,
                      "too_large", 413)
                async with request.form(max_files=MAX_PHOTOS, max_fields=1, max_part_size=16384) as form:
                    check(set(form) == {"data", "photo"} and isinstance(form["data"], str))
                    data = json.loads(form["data"], object_pairs_hook=room.distinct)
                    for f in form.getlist("photo"):
                        check(isinstance(f, UploadFile))
                        files.append(await f.read(2*media.MB+1))
            else:
                from .web_relationship_routes import body_of
                check(kind == "application/json")
                data = await body_of(request)
            result = await asyncio.to_thread(owner, relay.DB_PATH, data, files)
            if isinstance(result, bytes):
                return Response(result, media_type="image/jpeg", headers=media.HEADERS)
            return answer(result)
        except Error as e:
            return answer({"error": e.code}, e.status)
        except HTTPException as exc:
            return answer({"error": "unauthorized" if exc.status_code == 401 else "invalid"}, exc.status_code)
        except (context.ContextError, ValueError, KeyError, TypeError, RecursionError):
            return answer({"error": "invalid"}, 400)
        except Exception:
            # No transcript, photograph, decryption failure or raw exception in responses or logs.
            return answer({"error": "storage"}, 503)
