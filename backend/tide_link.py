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

from . import tide_reader as bridge
from .web_world_routes import body_of, run
from .web_worlds import check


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
                paired, seen = db.execute("SELECT device!='',seen FROM browser WHERE id=1").fetchone()
                return {
                    "paired": bool(paired),
                    "online": bool(paired and seen > time.time() - 48),
                }
        except (TypeError, sqlite3.Error):
            pass
    return {"paired": False, "online": False}


def configure(folder, data):
    check(set(data) == {"op"} and data["op"] in ("code", "disconnect"))
    with _db(folder, setup=True) as (db, _row):
        if data["op"] == "code":
            code = secrets.token_urlsafe(18)
            db.execute("UPDATE browser SET code=?,until=?", (_digest(code), time.time() + 600))
            return {"code": code}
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
            db.execute("DELETE FROM pending")
            db.execute(
                "UPDATE browser SET code='',until=0,device=?,seen=0",
                (_digest(data["device"]),),
            )
            return {}
        _authorized(row, token)
        db.execute("DELETE FROM pending WHERE deadline<=?", (now,))
        db.execute("UPDATE browser SET seen=?", (now,))
        if data.get("op") == "wait":
            check(set(data) == {"op"})
            return None
        check(data.get("op") == "finish" and set(data) == {"op", "id", "rows"})
        check(isinstance(data["id"], str) and isinstance(data["rows"], list) and len(data["rows"]) <= 4)
        job = db.execute(
            "SELECT * FROM pending WHERE ticket=? AND taken=1 AND result IS NULL",
            (data["id"],),
        ).fetchone()
        check(job, "expired", 409)
        platform, op = job["action"].split("_")
        rows = []
        for raw in data["rows"]:
            item = bridge.project(platform, raw, op == "read")
            if item and (op != "read" or item["url"] == job["choice"]):
                rows.append(item)
        db.execute("UPDATE pending SET result=?", (json.dumps(rows, ensure_ascii=False),))
        return {}


def _take(folder, token):
    with closing(sqlite3.connect(_file(folder), timeout=1)) as db:
        row = db.execute("SELECT device FROM browser").fetchone()
        check(row and secrets.compare_digest(row[0], token), "offline", 401)
        if not db.execute("SELECT 1 FROM pending WHERE taken=0 AND deadline>?", (time.time(),)).fetchone():
            return None
    with _db(folder) as (db, row):
        _authorized(row, token)
        task = db.execute("SELECT * FROM pending WHERE taken=0 AND deadline>?", (time.time(),)).fetchone()
        if task:
            db.execute("UPDATE pending SET taken=1")
            return {
                "id": task["ticket"],
                "action": task["action"],
                "choice": task["choice"],
            }


def _submit(folder, ticket, action, choice):
    with _db(folder) as (db, row):
        if not row["device"] or row["seen"] <= time.time() - 48:
            return False
        db.execute("DELETE FROM pending WHERE deadline<=?", (time.time(),))
        return (
            db.execute(
                "INSERT OR IGNORE INTO pending(id,ticket,deadline,action,choice) VALUES(1,?,?,?,?)",
                (ticket, time.time() + 20, action, choice),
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
        return json.loads(item[0]) if item[0] is not None else None


def _clear(folder, ticket):
    with _db(folder) as (db, _):
        db.execute("DELETE FROM pending WHERE ticket=?", (ticket,))


async def browse(folder, action, choice, active):
    if action not in bridge.ACTIONS or not await active():
        return []
    ticket = secrets.token_hex(16)
    try:
        if not await asyncio.to_thread(_submit, folder, ticket, action, choice):
            return []
        async with asyncio.timeout(20):
            while True:
                await asyncio.sleep(0.25)
                if not await active():
                    return []
                rows = await asyncio.to_thread(_result, folder, ticket)
                if rows is not None:
                    return rows
    finally:
        with suppress(OSError, sqlite3.Error):
            await asyncio.to_thread(_clear, folder, ticket)


def install(relay):
    folder = Path(relay.DB_PATH).resolve().parent / "engawa"
    last_poll = None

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
            data = await body_of(request, 43000)
            answer = await asyncio.to_thread(_claim, folder, token, data)
            if answer is not None:
                if data.get("op") == "pair":
                    last_poll = None
                return answer
            # Only an authenticated wait reaches here. Report a connection once
            # per startup/reconnect, without device, content or job metadata.
            now = time.monotonic()
            if last_poll is None or now - last_poll >= 48:
                print("engawa_mcp browser=online", flush=True)
            last_poll = now
            limit = now + 17
            while time.monotonic() < limit and not await request.is_disconnected():
                job = await asyncio.to_thread(_take, folder, token)
                if job:
                    return {"job": job}
                await asyncio.sleep(0.55)
            return {"job": None}

        return await run(serve)
