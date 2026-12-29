"""Personal vocabulary notebook for the single-household authenticated relay.

Only annotations, schedules and progress live in the DB. Public dictionaries
never travel through the relay. Model calls and exports need explicit actions.
"""
import asyncio
import base64
from contextlib import closing
from datetime import date, timedelta
import io
import json
import re
import sqlite3

from fastapi import HTTPException, Request
from . import web_worlds as w
from .web_world_routes import body_of, run

DEFAULTS = {"goal": 15, "cap": 60, "accent": "uk", "deck": "ielts", "media": False}
LIMIT = 12 * 1024 * 1024
PHOTO_LIMIT = 16 * 1024 * 1024
WORD = re.compile(r"[a-zA-ZÀ-ÖØ-öø-ÿĀ-žẞ][a-zA-ZÀ-ÖØ-öø-ÿĀ-žẞ./ '’\-]{0,79}")
STORY = re.compile(r"(it|de):[0-9]{3}")


def schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS web_marginalia (
        id TEXT PRIMARY KEY, rev INTEGER NOT NULL, request TEXT NOT NULL,
        item TEXT NOT NULL, photo BLOB)""")
    db.execute("""CREATE TABLE IF NOT EXISTS web_marginalia_days (
        day TEXT PRIMARY KEY, fresh INTEGER NOT NULL, reviews INTEGER NOT NULL,
        good INTEGER NOT NULL, hard INTEGER NOT NULL, again INTEGER NOT NULL)""")


def word(value):
    w.check(isinstance(value, str) and WORD.fullmatch(value) and value.strip() == value)
    return value


def key_of(key):
    w.check(isinstance(key, str))
    if key == "prefs" or STORY.fullmatch(key):
        return key
    w.check(key.startswith("en:") and (key == key.lower() or key == "en:God"))
    word(key[3:])
    return key


def day(d):
    w.check(isinstance(d, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", d))
    try:
        stamp = date.fromisoformat(d)
    except ValueError:
        raise w.Error() from None
    w.check(1900 <= stamp.year <= 9000)
    return stamp


def snapshot(path):
    with closing(sqlite3.connect(path, timeout=5)) as db, db:
        db.execute("BEGIN")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='web_marginalia' AND type='table'").fetchone():
            return {"items": [], "days": []}
        items = [[key, rev, json.loads(value), bool(pic)] for key, rev, value, pic in
                 db.execute("SELECT id,rev,item,photo IS NOT NULL FROM web_marginalia")]
        days = db.execute("SELECT * FROM web_marginalia_days ORDER BY day").fetchall()
        return {"items": items, "days": days}


def photo_bytes(value):
    # Re-encode, discard metadata and never serve client bytes verbatim.
    from PIL import Image
    w.check(isinstance(value, str) and 0 < len(value) <= 192000)
    try:
        with Image.open(io.BytesIO(base64.b64decode(value, validate=True)), formats=["JPEG"]) as im:
            w.check(max(im.size) <= 900)
            out = io.BytesIO()
            im.convert("RGB").save(out, "JPEG", quality=80)
            return out.getvalue()
    except (ValueError, OSError, Image.DecompressionBombError):
        raise w.Error("invalid_photo") from None


def read_photo(path, b):
    w.keys(b, "op", "id", "rev")
    k, rev = key_of(b["id"]), w.number(b["rev"])
    with closing(sqlite3.connect(path, timeout=5)) as db:
        row = db.execute("SELECT photo FROM web_marginalia WHERE id=? AND rev=?", (k, rev)).fetchone()
        w.check(row and row[0], "changed", 409)
        return {"photo": base64.b64encode(row[0]).decode("ascii")}


def source(src):
    if src is None:
        return
    w.check(isinstance(src, dict))
    if src.get("kind") == "chat":
        w.keys(src, "kind", "conversationId", "sessionId", "messageId")
        for field in ("sessionId", "conversationId"):
            w.check(isinstance(src[field], str) and w.SID.fullmatch(src[field]))
        w.check(w.number(src["messageId"]) > 0)
    else:
        w.keys(src, "kind", "book", "page", "top", "title", "quote")
        w.check(src["kind"] == "book" and isinstance(src["book"], str)
                and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", src["book"]))
        w.check(0 < w.number(src["page"]) <= 1000000 and w.number(src["top"]) <= 100000000)
        w.check(w.context._valid_text(src["title"], 160) and w.context._valid_text(src["quote"], 600))


def schedule(old, rating, today):
    """Adapted from Marginalia SM2.swift (MIT, replica882); due at local day boundary."""
    ease, gap, reps, lapses = (old.get(k, v) for k, v in
                               (("ease", 2.5), ("gap", 0), ("reps", 0), ("lapses", 0)))
    if rating == "good":
        gap = 1 if reps == 0 else 3 if reps == 1 else gap * ease
        reps += 1
    elif rating == "hard":
        gap, ease, reps = max(1, gap * 1.2), max(1.3, ease - .15), reps + 1
    else:
        w.check(rating == "again")
        gap, ease, reps, lapses = 1, max(1.3, ease - .2), 0, lapses + 1
    gap = min(3650, round(gap, 3))
    return dict(ease=round(ease, 2), gap=gap, reps=reps, lapses=lapses, last=today.isoformat(),
                due=(today + timedelta(days=int(gap + .5))).isoformat(), rating=rating)


def stats(db, d):
    return db.execute("SELECT * FROM web_marginalia_days WHERE day=?", (d,)).fetchone()


def apply_change(db, k, item, data):
    if k == "prefs":
        w.keys(data, *DEFAULTS)
        w.check(1 <= w.number(data["goal"]) <= 200 and data["goal"] <= w.number(data["cap"]) <= 500
                and data["deck"] in ("ielts", "stars", "atlas") and type(data["media"]) is bool
                and data["accent"] in ("uk", "us"))
        return data
    if STORY.fullmatch(k):
        w.keys(data, "line", "done")
        w.check(w.number(data["line"]) < 200 and type(data["done"]) is bool)
        return {"line": data["line"], "done": data["done"] or item.get("done", False)}
    if "rating" in data:
        w.keys(data, "rating", "date")
        d, rating = data["date"], data["rating"]
        today = day(d)
        w.check(item.get("due", d) <= d, "not_due", 409)
        daily = stats(db, d) or (d, 0, 0, 0, 0, 0)
        row = db.execute("SELECT item FROM web_marginalia WHERE id='prefs'").fetchone()
        prefs = json.loads(row[0]) if row else DEFAULTS
        fresh = int("due" not in item)
        w.check(daily[1]+daily[2] < prefs["cap"] and (not fresh or daily[1] < prefs["goal"]),
                "limit", 409)
        item.update(schedule(item, rating, today))
        db.execute("INSERT OR REPLACE INTO web_marginalia_days VALUES(?,?,?,?,?,?)",
                   (d, daily[1]+fresh, daily[2]+1-fresh,
                    *(daily[i+3]+int(rating == v) for i, v in enumerate(("good", "hard", "again")))))
    elif "star" in data:
        w.keys(data, "star")
        w.check(type(data["star"]) is bool)
        item.update(data)
    else:
        w.keys(data, "note", "tags", "source", "gloss", "saved")
        w.check(w.context._valid_text(data["note"], 3000) and w.context._valid_text(data["gloss"], 500))
        w.check(isinstance(data["tags"], list) and len(data["tags"]) <= 10 and
                all(w.context._valid_text(tag, 24) and tag.strip() for tag in data["tags"]))
        source(data["source"])
        day(data["saved"])
        item.update(data, star=True)
    return item


def save(path, b):
    w.keys(b, "op", "id", "rev", "request", "data", "photo")
    k, rev, rid = key_of(b["id"]), w.number(b["rev"]), w.ident(b["request"])
    data, pic = b["data"], b["photo"]
    w.check(isinstance(data, dict))
    if pic is not None:
        w.check(k.startswith("en:") and "note" in data)
        pic = photo_bytes(pic) if pic != "" else b""
    with closing(sqlite3.connect(path, timeout=5)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        schema(db)
        row = db.execute("SELECT rev,request,item,photo FROM web_marginalia WHERE id=?", (k,)).fetchone()
        item = json.loads(row[2]) if row else {}
        if row and row[:2] == (rev + 1, rid):
            return {"row": [k, rev+1, item, bool(row[3])], "day": stats(db, item.get("last"))}
        w.check(rev == (row[0] if row else 0), "changed", 409)
        item = apply_change(db, k, item, data)
        value = w.dump(item)
        size = db.execute("SELECT coalesce(sum(length(CAST(item AS BLOB))+length(id)),0) "
                          "FROM web_marginalia WHERE id<>?", (k,)).fetchone()[0]
        w.check(size+len(value.encode())+len(k) <= LIMIT, "full", 413)
        if pic is None:
            pic = row[3] if row else None
        elif pic:
            used = db.execute("SELECT coalesce(sum(length(photo)),0) FROM web_marginalia WHERE id<>?", (k,)).fetchone()[0]
            w.check(used+len(pic) <= PHOTO_LIMIT, "photos_full", 413)
        db.execute("INSERT OR REPLACE INTO web_marginalia VALUES (?,?,?,?,?)", (k, rev+1, rid, value, pic or None))
        return {"row": [k, rev+1, item, bool(pic)], "day": stats(db, item.get("last"))}


def install(relay):
    @relay.app.api_route("/app/marginalia", methods=["GET", "POST"])
    async def notebook(request: Request):
        relay.check_auth(request)

        async def operation():
            if request.method == "GET":
                return await asyncio.to_thread(snapshot, relay.DB_PATH)
            b = await body_of(request, 220000)
            op = b.get("op")
            if op == "coach":
                from .marginalia_coach import validate
                validate(b)
                try:
                    out = await asyncio.to_thread(relay.loop_json, "/loop/marginalia/coach", method="POST", body=b)
                except HTTPException as e:
                    raise w.Error("busy" if e.status_code == 409 else "coach_unavailable", 409 if e.status_code == 409 else 503) from None
                w.check(isinstance(out, dict) and out.get("ok") is True and
                        w.context._valid_text(out.get("text"), 6000), "coach_unavailable", 503)
                return {"text": out["text"]}
            if op in ("targets", "export"):
                from .marginalia_mcp import transfer
                return await asyncio.to_thread(transfer, relay.DB_PATH, b)
            w.check(op in ("save", "photo"))
            return await asyncio.to_thread(save if op == "save" else read_photo, relay.DB_PATH, b)
        return await run(operation)
