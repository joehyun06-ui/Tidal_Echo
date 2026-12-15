"""Single-owner, server-side cadence shared by the Web API and Codex workers."""
import asyncio
import json
import sqlite3

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from .thought_store import connect


def current(db):
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='trace_preferences'").fetchone():
        row = db.execute("SELECT mode,revision FROM trace_preferences WHERE id=1").fetchone()
        if row:
            return dict(mode=row[0], revision=row[1])
    return dict(mode="natural", revision=0)


def preference(path, change=None):
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE" if change is not None else "BEGIN")
        before = current(db)
        if change is None:
            return before
        if change["revision"] != before["revision"]:
            raise HTTPException(409, "trace_mode_changed")
        if change["mode"] == before["mode"]:
            return before
        db.execute("""CREATE TABLE IF NOT EXISTS trace_preferences(
            id INTEGER PRIMARY KEY CHECK(id=1),
            mode TEXT NOT NULL CHECK(mode IN ('natural','companion')),
            revision INTEGER NOT NULL)""")
        db.execute("INSERT OR REPLACE INTO trace_preferences VALUES(1,?,?)",
                   (change["mode"], before["revision"] + 1))
        return current(db)


def install(relay):
    @relay.app.api_route("/api/thoughts/settings/mode", methods=["GET", "POST"])
    async def trace_mode(request: Request):
        relay.check_auth(request)
        change = None
        if request.method == "POST":
            raw = bytearray()
            async for chunk in request.stream():
                if len(raw) + len(chunk) > 256:
                    raise HTTPException(413, "trace_mode_too_large")
                raw.extend(chunk)
            try:
                change = json.loads(raw)
                if (not isinstance(change, dict) or set(change) != {"mode", "revision"}
                        or change["mode"] not in ("natural", "companion")
                        or type(change["revision"]) is not int or not 0 <= change["revision"] < 2**53 - 1):
                    raise ValueError()
            except ValueError:
                raise HTTPException(400, "trace_mode_invalid") from None
        try:
            result = await asyncio.to_thread(preference, relay.DB_PATH, change)
        except sqlite3.Error:
            raise HTTPException(503, "trace_mode_unavailable") from None
        return JSONResponse(result, headers={"Cache-Control": "private, no-store"})
