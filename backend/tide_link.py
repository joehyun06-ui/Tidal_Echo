"""One outbound, revocable reader per private relay. No general proxy or shared browser key.

The wake worker and both chat providers may run in separate processes. A single
short-lived slot hands a request to an authenticated long poll exactly once.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager, suppress
from pathlib import Path

from fastapi import Request
from fastapi.responses import Response

from . import tide_images, tide_interactions
from . import tide_reader as bridge
from .web_world_routes import body_of, run
from .web_worlds import check

# Keep previous readers paired across a rolling relay upgrade.
VERSIONS = {
    0: "text",
    2: "photos",
    3: "x_media",
    4: "social_v4",
    5: "reader_v5",
    6: "reader_v6",
    7: "reader_v7",
    8: "reader_v8",
    9: "reader_v9",
}


def _digest(key):
    return hashlib.sha256(key.encode("ascii")).hexdigest()


def _file(folder):
    return folder / "browser.sqlite3"


@contextmanager
def _db(folder, *, setup=False):
    if setup:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not setup and not _file(folder).is_file():
        raise FileNotFoundError()
    with closing(sqlite3.connect(_file(folder), timeout=1)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        if setup:
            db.execute("""CREATE TABLE IF NOT EXISTS browser(
                id INTEGER PRIMARY KEY CHECK(id=1), device TEXT DEFAULT '', seen INTEGER DEFAULT 0,
                code TEXT DEFAULT '', until INTEGER DEFAULT 0)""")
            db.execute("INSERT OR IGNORE INTO browser(id) VALUES(1)")
            db.execute("""CREATE TABLE IF NOT EXISTS pending(
                id INTEGER PRIMARY KEY CHECK(id=1), ticket TEXT, deadline REAL, action TEXT,
                choice TEXT, taken INTEGER DEFAULT 0, result TEXT)""")
        yield db, db.execute("SELECT * FROM browser WHERE id=1").fetchone()


def status(folder):
    if _file(folder).is_file():
        try:
            with closing(sqlite3.connect(_file(folder), timeout=0.5)) as db:
                db.row_factory = sqlite3.Row
                row = db.execute("SELECT * FROM browser WHERE id=1").fetchone()
                version = dict(row).get("visual") or 0
                online = bool(row["device"] and row["seen"] > time.time() - (75 if version >= 5 else 48))
                result = {"paired": bool(row["device"]), "online": online}
                if online and version in VERSIONS:
                    result.update(
                        {
                            "visual" if v == 2 else mode: True
                            for v, mode in VERSIONS.items()
                            if 2 <= v <= version
                        }
                    )
                return result
        except (TypeError, IndexError, sqlite3.Error):
            pass
    return {"paired": False, "online": False}


def configure(folder, data):
    check(set(data) == {"op"} and data["op"] in ("code", "disconnect"))
    with _db(folder, setup=True) as (db, _row):
        if data["op"] == "code":
            code = secrets.token_urlsafe(18)
            db.execute("UPDATE browser SET code=?,until=?", (_digest(code), time.time() + 600))
            return {"code": code}
        tide_interactions.forget(db)
        db.execute("DELETE FROM pending")
        db.execute("UPDATE browser SET code='',until=0,device='',seen=0")
        return {}


def _authorized(row, token):
    check(row["device"] and secrets.compare_digest(row["device"], token), "offline", 401)


def _claim(folder, token, data):
    now = time.time()
    with _db(folder) as (db, row):
        if data.get("op") == "pair":
            check(
                set(data) == {"op", "device"}
                and isinstance(data["device"], str)
                and re.fullmatch(r"[A-Za-z0-9_-]{43}", data["device"])
            )
            check(
                row["until"] > now and secrets.compare_digest(row["code"], token),
                "expired",
                401,
            )
            tide_interactions.forget(db)
            db.execute("DELETE FROM pending")
            db.execute(
                "UPDATE browser SET code='',until=0,device=?,seen=0",
                (_digest(data["device"]),),
            )
            if "visual" in dict(row):
                db.execute("UPDATE browser SET visual=0")
            return {}
        _authorized(row, token)
        db.execute("DELETE FROM pending WHERE deadline<=?", (now,))
        db.execute("UPDATE browser SET seen=?", (now,))
        if data.get("op") == "wait":
            check(
                set(data) <= {"op", "visual"}
                and type(data.get("visual", 0)) is int
                and data.get("visual", 0) in VERSIONS
            )
            version = data.get("visual", 0)
            if version in bridge.SOCIAL_VERSIONS:
                tide_interactions.setup(db)
            old_version = dict(row).get("visual")
            if old_version is None and version:
                db.execute("ALTER TABLE browser ADD COLUMN visual INTEGER DEFAULT 0")
            if version != (old_version or 0):
                db.execute("UPDATE browser SET visual=? WHERE id=1", (version,))
            return None
        if data.get("op") in ("begin", "receipt"):
            check(dict(row).get("visual") in bridge.SOCIAL_VERSIONS, "offline", 409)
            return tide_interactions.exchange(db, data, now)
        check(data.get("op") == "finish" and set(data) == {"op", "id", "rows"})
        check(isinstance(data["id"], str) and isinstance(data["rows"], list) and len(data["rows"]) <= 24)
        job = db.execute(
            "SELECT * FROM pending WHERE ticket=? AND taken=1 AND result IS NULL",
            (data["id"],),
        ).fetchone()
        check(job, "expired", 409)
        platform, op = job["action"].split("_", 1)
        detail = job["action"] in bridge.DETAILS
        target = job["choice"].split("#", 1)[0]
        directory = platform == "xhs" and (op == "users" or (op == "following" and not target))
        version = dict(row).get("visual", 0)
        directory_pages = directory and version in bridge.SOCIAL_VERSIONS and version >= 7
        allow_names = directory_pages and (op == "following" or version >= 8)
        rows = []
        for raw in data["rows"]:
            if (
                isinstance(raw, dict)
                and len(data["rows"]) == 1
                and isinstance(raw.get("read_status"), str)
                and raw["read_status"] in bridge.READ_ERRORS
            ):
                rows.append({"read_status": raw["read_status"]})
                break
            if allow_names and isinstance(raw, dict) and raw.get("kind") == "visible_name":
                # A display name cannot authorize opening a profile or proposing a follow.
                if name := bridge.prose(raw.get("title"), 96):
                    rows.append({"kind": "visible_name", "title": name})
                continue
            if (
                op in ("users", "following", "profile")
                and isinstance(raw, dict)
                and raw.get("kind") == "user"
            ):
                person = bridge.person(platform, raw)
                short = platform == "xhs" and bridge.short_profile(target) == target and bool(target)
                if person and (op != "profile" or person["url"] == target or short):
                    if op == "users" and raw.get("source") == "visible_author":
                        person["source"] = "visible_author"
                    rows.append(person)
                continue
            if op in ("users", "following"):
                continue
            item = bridge.project(platform, raw, detail)
            if item and (not detail or item["url"] == target):
                rows.append(item)
                if detail:
                    if op == "more":
                        # Offset is part of the authenticated request, not a
                        # suggestion from untrusted external page content.
                        item["image_offset"] = int(job["choice"].rsplit("#", 1)[1])
                    tide_images.stage(job["ticket"], raw.get("images"))
                    if raw.get("images"):
                        item["_sent"] = len(raw["images"]) if isinstance(raw["images"], list) else 0
                    else:
                        item.setdefault("image_status", "unreported")
                    break
        if directory_pages and rows and not rows[0].get("read_status"):
            first = data["rows"][0]
            if isinstance(first, dict) and type(first.get("next_page_possible")) is bool:
                rows[0]["next_page_possible"] = first["next_page_possible"]
        db.execute("UPDATE pending SET result=?", (json.dumps(rows, ensure_ascii=False),))
        return {}


def _take(folder, token):
    with closing(sqlite3.connect(_file(folder), timeout=1)) as db:
        db.row_factory = sqlite3.Row
        row = db.execute("SELECT * FROM browser").fetchone()
        check(row and secrets.compare_digest(row["device"], token), "offline", 401)
        can_act = (
            dict(row).get("visual") in bridge.SOCIAL_VERSIONS
            and db.execute(
                "SELECT 1 FROM social_approvals WHERE state='approved' AND deadline>?", (time.time(),)
            ).fetchone()
        )
        if (
            not can_act
            and not db.execute(
                "SELECT 1 FROM pending WHERE taken=0 AND deadline>?", (time.time(),)
            ).fetchone()
        ):
            return None
    with _db(folder) as (db, row):
        _authorized(row, token)
        if dict(row).get("visual") in bridge.SOCIAL_VERSIONS:
            reserved = tide_interactions.reserve(db, time.time())
            if reserved:
                return reserved
        task = db.execute("SELECT * FROM pending WHERE taken=0 AND deadline>?", (time.time(),)).fetchone()
        if task:
            db.execute("UPDATE pending SET taken=1")
            if task["action"] == "xhs_more" and task["choice"].endswith("#0"):
                return {"id": task["ticket"], "action": "xhs_read", "choice": task["choice"][:-2]}
            return {
                "id": task["ticket"],
                "action": task["action"],
                "choice": task["choice"],
            }


def _seconds(action):
    return 68 if action in bridge.DETAILS or action in bridge.DIRECTORY else 41


def _submit(folder, ticket, action, choice):
    with _db(folder) as (db, row):
        if not row["device"] or row["seen"] <= time.time() - (
            75 if (dict(row).get("visual") or 0) >= 5 else 48
        ):
            return False
        db.execute("DELETE FROM pending WHERE deadline<=?", (time.time(),))
        return (
            db.execute(
                "INSERT OR IGNORE INTO pending(id,ticket,deadline,action,choice) VALUES(1,?,?,?,?)",
                (ticket, time.time() + _seconds(action), action, choice),
            ).rowcount
            == 1
        )


def _result(folder, ticket):
    with closing(sqlite3.connect(_file(folder), timeout=1)) as db:
        item = db.execute(
            "SELECT result FROM pending WHERE ticket=? AND deadline>?",
            (ticket, time.time()),
        ).fetchone()
        if item is None:
            return []
    if item[0] is None:
        return None
    rows = json.loads(item[0])
    if rows and "_sent" in rows[0]:
        count = rows[0].pop("_sent")
        images = tide_images.collect(ticket)
        if images:
            rows[0]["_previews"] = images
            if len(images) < count:
                rows[0].setdefault("image_status", "partial")
        else:
            rows[0]["image_status"] = (
                "decode_failed" if (tide_images._location(ticket) / "images").is_file() else "transfer_failed"
            )
    return rows


def _clear(folder, ticket):
    with _db(folder) as (db, _):
        db.execute("DELETE FROM pending WHERE ticket=?", (ticket,))


async def browse(folder, action, choice, active):
    if action not in bridge.ACTIONS or not await active():
        return []
    ticket = secrets.token_hex(16)
    with tide_images.slot(ticket, action in bridge.DETAILS):
        try:
            if not await asyncio.to_thread(_submit, folder, ticket, action, choice):
                return [{"read_status": "browser_busy"}]
            async with asyncio.timeout(_seconds(action)):
                while True:
                    await asyncio.sleep(0.25)
                    if not await active():
                        return []
                    rows = await asyncio.to_thread(_result, folder, ticket)
                    if rows is not None:
                        return rows
        except TimeoutError:
            return [{"read_status": "timeout"}]
        finally:
            with suppress(OSError, sqlite3.Error):
                await asyncio.to_thread(_clear, folder, ticket)


def _verify_device(folder, token):
    with closing(sqlite3.connect(_file(folder), timeout=1)) as db:
        db.row_factory = sqlite3.Row
        _authorized(db.execute("SELECT device FROM browser WHERE id=1").fetchone(), token)


def _check_xhs(folder, token, data):
    # Allow only fixed diagnostic labels and counts. Never accept a URL,
    # profile identity, log text, follower list or serialized browser state.
    check(set(data) == {"op", "step", "state", "images", "offset", "total"})
    step, state, images = data["step"], data["state"], data["images"]
    check(step in ("users", "users_next", "own_list", "profile_list", "profile", "images"))
    check(
        isinstance(state, str)
        and state
        in bridge.READ_ERRORS
        | bridge.IMAGE_STATES
        | {"ready", "duplicate", "names_only", "mixed", "author_only", "skipped"}
    )
    check(isinstance(images, list) and len(images) <= 4 and (step == "images" or not images))
    check(all(type(data[k]) is int and 0 <= data[k] <= 10000 for k in ("offset", "total")))
    count = 0
    if images:
        ticket = secrets.token_hex(16)
        with tide_images.slot(ticket, True):
            tide_images.stage(ticket, images)
            count = len(tide_images.collect(ticket))
    _verify_device(folder, token)
    print(
        f"engawa_mcp xhs_check step={step} state={state} offset={data['offset']} total={data['total']} received={len(images)} decoded={count}",
        flush=True,
    )
    return {"count": count}


def _check_photos(folder, token, data):
    # Only the optional local check uses this branch. No URL or account metadata.
    check(
        set(data) == {"op", "images"} and isinstance(data["images"], list) and 1 <= len(data["images"]) <= 4
    )
    ticket = secrets.token_hex(16)
    with tide_images.slot(ticket, True):
        tide_images.stage(ticket, data["images"])
        count = len(tide_images.collect(ticket))
    _verify_device(folder, token)
    print(f"engawa_mcp x_check decoded={count} received={len(data['images'])}", flush=True)
    return {"count": count}


def install(relay):
    folder = Path(relay.DB_PATH).resolve().parent / "engawa"
    last_poll = None

    @relay.app.post("/app/engawa/interaction")
    async def interaction(request: Request):
        async def change():
            check(
                not request.query_params and request.headers.get("authorization", "").startswith("Bearer "),
                "login",
                401,
            )
            relay.check_auth(request)
            return await asyncio.to_thread(tide_interactions.decide, folder, await body_of(request, 512))

        return await run(change)

    @relay.app.post("/app/engawa/connection")
    async def connection(request: Request):
        async def change():
            check(
                not request.query_params and request.headers.get("authorization", "").startswith("Bearer "),
                "login",
                401,
            )
            relay.check_auth(request)
            return await asyncio.to_thread(configure, folder, await body_of(request, 512))

        return await run(change)

    @relay.app.get("/app/engawa/reader.py")
    async def script():
        # Public, fixed installation file. Never render configuration or credentials.
        return Response(
            Path(bridge.__file__).read_bytes(),
            media_type="text/plain",
            headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"},
        )

    @relay.app.post("/app/engawa/browser")
    async def exchange(request: Request):
        async def serve():
            nonlocal last_poll
            h = request.headers.get("authorization", "")
            check(
                not request.query_params
                and re.fullmatch(r"Bearer [a-zA-Z0-9_-]{24,43}", h)
                and _file(folder).is_file(),
                "offline",
                401,
            )
            token = _digest(h[7:])
            if len(h[7:]) == 43:
                await asyncio.to_thread(_verify_device, folder, token)
                data = await body_of(request, tide_images.MAX_REQUEST)
                if data.get("op") == "check_xhs":
                    return await asyncio.to_thread(_check_xhs, folder, token, data)
                if data.get("op") == "check_x":
                    return await asyncio.to_thread(_check_photos, folder, token, data)
            else:
                data = await body_of(request, 512)
            answer = await asyncio.to_thread(_claim, folder, token, data)
            if answer is not None:
                if data.get("op") == "pair":
                    last_poll = None
                return answer
            # Only an authenticated wait reaches here. Report a connection once
            # per startup/reconnect, without device, content or job metadata.
            now = time.monotonic()
            mode = VERSIONS[data.get("visual", 0)]
            if last_poll is None or now - last_poll[0] >= 48 or mode != last_poll[1]:
                print(f"engawa_mcp browser=online mode={mode}", flush=True)
            last_poll = (now, mode)
            limit = now + 17
            while time.monotonic() < limit and not await request.is_disconnected():
                job = await asyncio.to_thread(_take, folder, token)
                if job:
                    return {"job": job}
                await asyncio.sleep(0.55)
            return {"job": None}

        return await run(serve)
