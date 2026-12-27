"""Private screenshot decorations. There is no message, screenshot or placement API."""
import asyncio
import io
import json
import secrets
import sqlite3
import unicodedata
from contextlib import closing

from fastapi import Request
from fastapi.responses import JSONResponse, Response
from PIL import Image, ImageOps
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException

from . import web_relationship as relationship, web_session_context as context
from .web_world_routes import body_of
from .web_worlds import Error, check, keys, number, ident

HEADERS = {"Cache-Control": "private, no-store, no-transform", "X-Content-Type-Options": "nosniff",
           "Referrer-Policy": "no-referrer"}
MB = 1024 * 1024
MAX_FILE = 4 * MB
MAX_ITEMS = 240
BUILTINS = {"tape-pink": "胶带", "tape-blue": "胶带", "star-pink": "星星", "star-blue": "星星"}
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS masks.catalogs(
       scope TEXT PRIMARY KEY, rev INTEGER NOT NULL, content TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS masks.archive(
       scope TEXT, rev INTEGER, content TEXT NOT NULL, PRIMARY KEY(scope,rev))""",
    """CREATE TABLE IF NOT EXISTS masks.pictures(
       scope TEXT, id TEXT, full BLOB NOT NULL, thumb BLOB NOT NULL, removed INTEGER,
       PRIMARY KEY(scope,id))""",
)


def initial():
    return {"items": [dict(src=name, cat=cat) for name, cat in BUILTINS.items()],
            "cats": list(dict.fromkeys(BUILTINS.values()))}


def encode(image, size):
    image.thumbnail((size, size), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    image.save(out, "WEBP", quality=85, alpha_quality=90, method=5)
    return out.getvalue()


def convert(data):
    # Decode outside the database transaction. Re-encode pixels only, never the file name or EXIF.
    check(0 < len(data) <= MAX_FILE, "too_large", 413)
    try:
        with Image.open(io.BytesIO(data), formats=("PNG", "JPEG", "WEBP", "GIF")) as original:
            w, h = original.size
            check(w * h <= 16_000_000 and max(w, h) <= 16384, "too_large", 413)
            original.draft("RGB", (1600, 1600))
            ImageOps.exif_transpose(original, in_place=True)
            im = original.convert("RGBA")
        im.info.clear()
        alpha = im.getchannel("A")
        box = alpha.point(lambda v: 255 if v >= 10 else 0).getbbox()
        check(box, "empty_image", 422)
        if box != (0, 0, *im.size):
            im = im.crop(box)
        return encode(im, 800), encode(im, 144)
    except Error:
        raise
    except (OSError, ValueError, SyntaxError, EOFError, TypeError, OverflowError,
            Image.DecompressionBombError, IndexError):
        raise Error("image", 422) from None


def category(name):
    check(isinstance(name, str))
    value = unicodedata.normalize("NFC", name.strip())
    check(value and len(value) <= 20 and value.isprintable() and value != "全部", "category")
    return value


def mutate(db, scope, rev, state, b, image):
    cats, items = state["cats"], state["items"]
    op = b["op"]
    if op == "cats":
        field = "add" if "add" in b else "remove"
        keys(b, "op", "rev", field)
        name = category(b[field])
        if field == "add":
            check(name not in cats, "exists", 409)
            check(len(cats) < 48, "full", 409)
            cats.append(name)
        else:
            check(name in cats, "missing", 404)
            cats.remove(name)
            for item in items:
                if item.get("cat") == name:
                    item.pop("cat")
        return
    if op == "upload":
        keys(b, "op", "rev", "cat")
        check(image and (b["cat"] == "" or b["cat"] in cats))
        check(len(items) < MAX_ITEMS, "full", 409)
        size = db.execute("""SELECT coalesce(sum(length(full)+length(thumb)),0)
                          FROM masks.pictures WHERE scope=? AND removed IS NULL""", (scope,)).fetchone()[0]
        check(size + sum(map(len, image)) <= 96 * MB, "full", 409)
        key = secrets.token_hex(16)
        db.execute("INSERT INTO masks.pictures VALUES(?,?,?,?,NULL)", (scope, key, *image))
        items.append(dict(src=key, cat=b["cat"]))
        return
    check(op in ("update", "delete"))
    ids = b.get("ids")
    check(isinstance(ids, list) and 0 < len(ids) <= MAX_ITEMS and all(isinstance(i, str) for i in ids))
    chosen = set(ids)
    targets = [i for i in items if i["src"] in chosen]
    check(len(targets) == len(ids), "missing", 404)
    if op == "delete":
        keys(b, "op", "rev", "ids")
        state["items"] = [i for i in items if i["src"] not in chosen]
        db.executemany("UPDATE masks.pictures SET removed=? WHERE scope=? AND id=?",
                       [(rev+1, scope, i) for i in ids])
        # Bound the private recycle bin independently of the active collection.
        db.execute("""DELETE FROM masks.pictures WHERE scope=? AND id IN (
                      SELECT id FROM masks.pictures WHERE scope=? AND removed IS NOT NULL
                      ORDER BY removed DESC, rowid DESC LIMIT -1 OFFSET 40)""", (scope, scope))
    elif "hidden" in b:
        keys(b, "op", "rev", "ids", "hidden")
        check(type(b["hidden"]) is bool)
        for item in targets:
            item["hidden"] = b["hidden"]
    else:
        keys(b, "op", "rev", "ids", "cat")
        check(b["cat"] == "" or b["cat"] in cats)
        for item in targets:
            item["cat"] = b["cat"]


def handle(path, b, image=None):
    with closing(sqlite3.connect(path, timeout=6)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("ATTACH DATABASE ? AS masks", (str(path) + ".masks.sqlite3",))
        db.execute("BEGIN IMMEDIATE")
        scope = relationship.freeze(db)["relationship_id"]
        for statement in SCHEMA:
            db.execute(statement)
        op = b.get("op")
        if op == "image":
            keys(b, "op", "src", "thumb")
            check(type(b["thumb"]) is bool)
            column = "thumb" if b["thumb"] else "full"
            row = db.execute(f"SELECT {column} FROM masks.pictures WHERE scope=? AND id=? AND removed IS NULL",
                             (scope, ident(b["src"]))).fetchone()
            check(row, "missing", 404)
            return bytes(row[0])
        row = db.execute("SELECT * FROM masks.catalogs WHERE scope=?", (scope,)).fetchone()
        rev = row["rev"] if row else 0
        state = json.loads(row["content"]) if row else initial()
        if op == "list":
            keys(b, "op")
        else:
            check(number(b.get("rev")) == rev, "changed", 409)
            previous = json.dumps(state, ensure_ascii=False)
            mutate(db, scope, rev, state, b, image)
            db.execute("INSERT INTO masks.archive VALUES(?,?,?)", (scope, rev, previous))
            db.execute("DELETE FROM masks.archive WHERE scope=? AND rev<=?", (scope, rev - 100))
            rev += 1
            db.execute("INSERT OR REPLACE INTO masks.catalogs VALUES(?,?,?)",
                       (scope, rev, json.dumps(state, ensure_ascii=False)))
        return dict(state, rev=rev)


def install(relay):
    gate = asyncio.Semaphore(1)

    @relay.app.post("/app/sticker-mask")
    async def route(request: Request):
        def reply(data, status=200):
            return JSONResponse(dict(data, ok=status == 200, contract_version=1), status_code=status, headers=HEADERS)

        try:
            check(request.headers.get("authorization", "").startswith("Bearer "), "unauthorized", 401)
            relay.check_auth(request)
            check(not request.query_params)
            kind = request.headers.get("content-type", "").split(";")[0]
            image = None
            if kind == "multipart/form-data":
                # The client splits a multi-selection into individual bounded transfers.
                size = request.headers.get("content-length", "")
                check(size.isdigit() and len(size) <= 9 and 0 < int(size) <= MAX_FILE+16384, "too_large", 413)
                async with gate:
                    async with request.form(max_files=1, max_fields=2, max_part_size=256) as fields:
                        check(set(fields) == {"file", "rev", "cat"} and isinstance(fields["file"], UploadFile))
                        check(isinstance(fields["rev"], str) and fields["rev"].isdigit())
                        b = dict(op="upload", rev=int(fields["rev"]), cat=fields["cat"])
                        image = await asyncio.to_thread(convert, await fields["file"].read(MAX_FILE+1))
            else:
                check(kind == "application/json")
                b = await body_of(request, 16384)
                check(b.get("op") != "upload")
            result = await asyncio.to_thread(handle, relay.DB_PATH, b, image)
            if isinstance(result, bytes):
                return Response(result, media_type="image/webp", headers=HEADERS)
            return reply(result)
        except Error as exc:
            return reply({"error": exc.code}, exc.status)
        except HTTPException as exc:
            return reply({"error": "unauthorized" if exc.status_code == 401 else "invalid"}, exc.status_code)
        except (ValueError, KeyError, TypeError, OverflowError, RecursionError, context.ContextError):
            return reply({"error": "invalid"}, 400)
        except (OSError, sqlite3.Error):
            return reply({"error": "storage"}, 503)
