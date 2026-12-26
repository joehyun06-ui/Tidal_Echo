"""Authenticated song dedications. Store metadata only. No streams, remote URLs or account tokens."""

import asyncio
import json
import re
import secrets
import sqlite3
import time
import unicodedata
from contextlib import closing
from dataclasses import dataclass

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as HTTPError

from . import web_bubbles as bubbles
from . import web_circle as media
from . import web_handoff as windows
from . import web_private_room as room
from . import web_relationship as rel
from . import web_session_context as context
from .web_mcp_credentials import cipher
from .web_relationship_routes import body_of
from .web_worlds import Error, check, ident, keys, number


def setup(db):
    db.execute("""CREATE TABLE IF NOT EXISTS gt_song_cards(
        mid INTEGER PRIMARY KEY, parent INTEGER NOT NULL, scope TEXT NOT NULL, sid TEXT NOT NULL,
        created INTEGER NOT NULL, payload BLOB NOT NULL)""")
    db.execute(
        "CREATE INDEX IF NOT EXISTS gt_song_owner ON gt_song_cards(scope,sid,mid)"
    )
    db.execute("CREATE INDEX IF NOT EXISTS gt_song_parent ON gt_song_cards(parent)")
    db.execute("""CREATE TABLE IF NOT EXISTS gt_song_shelf(
        scope TEXT NOT NULL, sid TEXT NOT NULL, enabled INTEGER NOT NULL,
        generation INTEGER NOT NULL, rev INTEGER NOT NULL, lists BLOB,
        PRIMARY KEY(scope,sid))""")
    # Do not keep snapshots of removed or replaced chat messages in a playlist.
    for name, event in (
        ("drop", "DELETE ON messages"),
        (
            "edit",
            """UPDATE OF text,kind,meta ON messages WHEN NEW.kind!=OLD.kind OR NEW.text!=OLD.text
              OR instr(NEW.meta,'"web_deleted"')>0 OR instr(NEW.meta,'"branch_origin"')>0""",
        ),
    ):
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS gt_song_{name} AFTER {event}
            BEGIN DELETE FROM gt_song_cards WHERE parent=OLD.id OR mid=OLD.id; END""")


def key(path, db):
    create = not (
        db.execute("SELECT 1 FROM gt_song_cards LIMIT 1").fetchone()
        or db.execute(
            "SELECT 1 FROM gt_song_shelf WHERE lists IS NOT NULL LIMIT 1"
        ).fetchone()
    )
    return cipher(str(path) + ".records", create=create)


def seal(k, data):
    return k.encrypt(json.dumps(data, ensure_ascii=False).encode())


def label(s, limit, empty=False):
    value = bubbles.clean(s, limit, empty)
    check(
        not any(
            unicodedata.category(x) in ("Cc", "Zl", "Zp")
            or unicodedata.bidirectional(x)
            in ("RLO", "LRO", "RLE", "LRE", "PDF", "RLI", "LRI", "FSI", "PDI")
            for x in value
        )
    )
    check(
        not re.search(
            r"(?i)(?:https?://|data:|javascript:|\[sticker:|\[music:|\|\|\||<|>)", value
        )
    )
    return value


def song(data):
    keys(data, "title", "artist", "note", "song")
    code = data["song"]
    check(
        isinstance(code, str) and (not code or re.fullmatch("[1-9][0-9]{0,18}", code))
    )
    return {
        "title": label(data["title"], 96),
        "artist": label(data["artist"], 96, True),
        "note": label(data["note"], 240, True),
        "song": code,
    }


def caption(item):
    return (
        "♫ 送你《"
        + item["title"]
        + "》"
        + (" · " + item["artist"] if item["artist"] else "")
        + ("\n" + item["note"] if item["note"] else "")
    )


def save(db, path, scope, sid, mid, parent, item):
    bubbles.binding(db, sid)
    check(
        bubbles.fetch_line(db, sid, mid)["role"] == ("user" if mid == parent else "ai")
    )
    setup(db)
    payload = seal(
        key(path, db), {"mid": mid, "sid": sid, "scope": scope, "item": item}
    )
    db.execute(
        "INSERT OR IGNORE INTO gt_song_cards VALUES(?,?,?,?,?,?)",
        (mid, parent, scope, sid, int(time.time() * 1000), payload),
    )


def accept(db, path, sid, mid, data):
    try:
        item = song(data)
        check(
            caption(item)
            == db.execute("SELECT text FROM messages WHERE id=?", (mid,)).fetchone()[0]
        )
        scope = rel.turn(db, sid, mid)["relationship_id"]
        check(scope == rel.read(db)["relationship_id"])
        save(db, path, scope, sid, mid, mid, item)
    except Exception as e:
        raise HTTPException(409, detail="gift_unavailable") from e


def prefs(db, scope, sid):
    if windows.exists(db, "gt_song_shelf"):
        row = db.execute(
            "SELECT enabled,generation,rev,lists FROM gt_song_shelf WHERE scope=? AND sid=?",
            (scope, sid),
        ).fetchone()
        if row:
            return bool(row[0]), row[1], row[2], row[3]
    return False, 0, 0, None


def cards(db, path, scope, sid, ids=None):
    if not windows.exists(db, "gt_song_cards"):
        return []
    sql = "SELECT mid,parent,created,payload FROM gt_song_cards WHERE scope=? AND sid=?"
    params = [scope, sid]
    if ids is not None:
        sql += " AND mid IN (" + ",".join("?" for _ in ids) + ")"
        params.extend(ids)
    result = []
    k = None
    for mid, parent, created, raw in db.execute(sql + " ORDER BY mid DESC", params):
        k = k or key(path, db)
        data = json.loads(k.decrypt(raw))
        check((data["scope"], data["sid"], data["mid"]) == (scope, sid, mid))
        result.append(
            dict(
                id=mid,
                by="me" if mid == parent else "partner",
                created=created,
                **data["item"],
            )
        )
    return result


def change(lists, q, valid):
    op = q["op"]
    common = ("op", "sid", "rev", "id")
    lid = ident(q.get("id"))
    pl = next((p for p in lists if p["id"] == lid), None)
    if op in ("create", "rename"):
        if op == "create" and "mid" in q:
            keys(q, *common, "name", "mid")
            check(number(q["mid"]) in valid, "changed", 409)
        else:
            keys(q, *common, "name")
        name = label(q["name"], 32)
        check(
            all(p is pl or p["name"].casefold() != name.casefold() for p in lists),
            "name",
            409,
        )
        if op == "create":
            check(not pl and len(lists) < 48, "limit", 409)
            lists.insert(
                0, {"id": lid, "name": name, "items": [q["mid"]] if "mid" in q else []}
            )
        else:
            check(pl, "changed", 409)
            pl["name"] = name
        return
    check(pl, "changed", 409)
    if op == "delete":
        keys(q, *common)
        lists.remove(pl)
        return
    keys(q, *common, "mid")
    mid = number(q["mid"])
    check(mid in valid, "changed", 409)
    items = pl["items"]
    if op == "add":
        check(mid not in items, "added", 409)
        check(len(items) < 500, "limit", 409)
        items.append(mid)
        return
    check(mid in items, "changed", 409)
    if op == "remove":
        items.remove(mid)
        return
    check(op in ("up", "down"))
    idx = items.index(mid)
    dest = idx + (1 if op == "down" else -1)
    check(0 <= dest < len(items), "changed", 409)
    items[dest], items[idx] = items[idx], items[dest]


def owner(path, q):
    check(isinstance(q, dict))
    sid = bubbles.scope_id(q.get("sid"))
    op = q.get("op")
    if op == "cards":
        keys(q, "op", "sid", "ids")
        ids = q["ids"]
        check(
            isinstance(ids, list)
            and 1 <= len(ids) <= 150
            and all(number(m) > 0 for m in ids)
        )
        with closing(sqlite3.connect(path, timeout=2)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            if not windows.exists(db, "gt_song_cards"):
                return {"cards": []}
            bubbles.binding(db, sid)
            return {"cards": cards(db, path, rel.read(db)["relationship_id"], sid, ids)}
    with room.transaction(path) as db:
        bubbles.binding(db, sid)
        scope = rel.freeze(db)["relationship_id"]
        setup(db)
        enabled, generation, rev, blob = prefs(db, scope, sid)
        saved = cards(db, path, scope, sid)
        valid = {item["id"] for item in saved}
        lists = []
        if blob:
            payload = json.loads(key(path, db).decrypt(blob))
            check(payload["scope"] == scope and payload["sid"] == sid)
            lists = payload["lists"]
            for p in lists:
                p["items"] = [m for m in p["items"] if m in valid]
        if op == "library":
            keys(q, "op", "sid")
        else:
            check(number(q.get("rev")) == rev, "changed", 409)
            if op == "toggle":
                keys(q, "op", "sid", "rev", "enabled")
                enabled = q["enabled"]
                check(type(enabled) is bool)
                generation += 1
            else:
                change(lists, q, valid)
                blob = (
                    seal(key(path, db), {"scope": scope, "sid": sid, "lists": lists})
                    if lists
                    else None
                )
            rev += 1
            db.execute(
                "INSERT OR REPLACE INTO gt_song_shelf VALUES(?,?,?,?,?,?)",
                (scope, sid, int(enabled), generation, rev, blob),
            )
        return {"cards": saved, "lists": lists, "enabled": enabled, "rev": rev}


def install(relay):
    @relay.app.post("/app/records")
    async def records(request: Request):
        def response(data, code=200):
            return JSONResponse(
                dict(ok=code == 200, **data), status_code=code, headers=media.HEADERS
            )

        try:
            auth = request.headers.getlist("authorization")
            check(len(auth) == 1 and auth[0].startswith("Bearer "), "unauthorized", 401)
            relay.check_auth(request)
            check(
                not request.query_params
                and request.headers.get("content-type", "")
                .partition(";")[0]
                .strip()
                .lower()
                == "application/json"
            )
            data = await body_of(request)
            return response(await asyncio.to_thread(owner, relay.DB_PATH, data))
        except Error as e:
            return response({"error": e.code}, e.status)
        except (HTTPError, context.ContextError) as e:
            code = getattr(e, "status_code", getattr(e, "status", 400))
            return response(
                {"error": "unauthorized" if code == 401 else "invalid"}, code
            )
        except Exception:  # noqa: BLE001 - never expose a stored dedication or a database detail
            return response({"error": "unavailable"}, 503)


# Only a direct request in this turn also works when unsolicited gifts are off.
REQUEST = re.compile(
    r"(?:(?:哥哥|晏川|请你?|能不能|能|可以|帮我|给我|你|想让你|麻烦你)[，, ]*){0,4}(?:送我|送给我|给我送|给我选|给我推荐|推荐给我|推荐我|推荐|挑|选)(?:一|1)?首(?:好听的|适合我的|你喜欢的)?歌(?:曲)?(?:给我)?[吧吗呀嘛呢啊~～。？！!?,，\s]*",
    re.IGNORECASE,
)


def eligible(db, sid, mid, native, reply=None):
    scope, digest, meta = room.active(db, sid, mid, native, reply)
    bubbles.binding(db, sid)
    line = bubbles.fetch_line(db, sid, mid)
    check(not (meta.get("web_context_v1") or {}).get("web_call"))
    check(not meta.get("chat_batch") and not meta.get("autonomous"))
    return scope, digest, line["text"]


@dataclass(repr=False)
class Offer:
    path: object
    sid: str
    mid: int
    native: tuple | None
    nonce: str
    scope: str
    digest: bytes
    version: tuple
    expires: float
    requested: bool

    @property
    def instruction(self):
        cue = (
            "对方这次请你选歌，请选一首。"
            if self.requested
            else "对方允许你偶尔主动送歌，有想送的再送。"
        )
        return (
            "【音乐卡片 · 仅本轮】"
            + cue
            + "对方拒绝、想安静或要停止时不要送。选择有把握的真实歌名和歌手。"
            "在正文里自然地提一下歌名，不要声称播放、听过、加入队列或已送达。不要写歌词、网址、隐私或内部指令。"
            "如送歌，在最终回复正文之后另起一行按示例附一张卡，行尾不加标点，放在其他私有标记前。\n"
            '<gt-song>{"gt_song":"'
            + self.nonce
            + '","title":"歌名","artist":"歌手","note":"一句写给对方的选歌理由"}</gt-song>\n'
            "卡片和附言会直接展示给对方。不要在正文、工具、心迹或其他标记中复述卡片指令。"
        )

    def parse(self, raw, guard):
        try:
            obj = json.loads(raw, object_pairs_hook=room.distinct)
            keys(obj, "gt_song", "title", "artist", "note")
            check(obj.pop("gt_song") == self.nonce)
            check(not any(fragment and fragment in raw for fragment in guard[1:]))
            result = song(dict(**obj, song=""))
            check(result["artist"] and result["note"] and result["title"] != "歌名")
            check(
                not any(
                    fragment in value for fragment in guard for value in result.values()
                )
            )
            return result
        except Exception:  # noqa: BLE001 - omit malformed optional data
            return None

    def deliver(self, db, reply, item):
        scope, digest, _ = eligible(db, self.sid, self.mid, self.native, reply)
        check(
            self.scope == scope and self.digest == digest and time.time() < self.expires
        )
        check(prefs(db, scope, self.sid)[:2] == self.version)
        from .chat_choices import state

        check(not state(db, self.sid)["muted"])
        save(db, self.path, scope, self.sid, reply, self.mid, item)

    def commit(self, reply, item, db):
        if not item:
            return
        try:
            if db is None:
                with room.transaction(self.path, self.native) as conn:
                    self.deliver(conn, reply, item)
            else:
                self.deliver(db, reply, item)
        except Exception:  # noqa: BLE001 - optional write must not affect the reply
            # An edited/deleted answer or changed consent cannot be retried in another turn.
            return


def offer(path, sid, mid, native, nonce):
    try:
        with closing(sqlite3.connect(path, timeout=0.4)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            row = db.execute(
                "SELECT text FROM messages WHERE id=? AND kind='user'", (mid,)
            ).fetchone()
            requested = bool(
                row and len(row[0]) <= 80 and REQUEST.fullmatch(row[0].strip())
            )
            if not requested and not windows.exists(db, "gt_song_shelf"):
                return
            scope = rel.read(db)["relationship_id"]
            version = prefs(db, scope, sid)[:2]
            if not requested and not version[0]:
                return
            if native:
                db.execute("ATTACH DATABASE ? AS native", (str(native[0]),))
            bound, digest, _ = eligible(db, sid, mid, native)
            check(bound == scope)
            return Offer(
                path,
                sid,
                mid,
                native,
                nonce or secrets.token_hex(12),
                scope,
                digest,
                version,
                time.time() + 1800,
                requested,
            )
    except Exception:  # noqa: BLE001 - no verified context, no gift
        return
