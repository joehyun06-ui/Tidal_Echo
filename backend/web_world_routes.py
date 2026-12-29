"""Authenticated web API. The existing loop remains the only chat creator."""
import asyncio
import json
import sqlite3

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from . import web_worlds as worlds, web_world_archive as archive, web_elsewhere, web_au_draft
from .web_session_provider_authority import WebSessionProviderAuthorityError


def response(data, status=200):
    return JSONResponse({"ok": status == 200, "contract_version": 1, **data},
                        status_code=status, headers={"Cache-Control": "private, no-store"})


async def body_of(request, limit=390000):
    raw = bytearray()
    async for piece in request.stream():
        raw.extend(piece)
        worlds.check(len(raw) <= limit, "too_large", 413)
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        raise worlds.Error() from None
    worlds.check(isinstance(data, dict))
    return data


async def run(operation):
    try:
        return response(await operation())
    except worlds.Error as exc:
        return response({"error": exc.code}, exc.status)
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, WebSessionProviderAuthorityError):
        return response({"error": "storage"}, 503)


def install_loop(app, legacy, integration, *, runtime=None, api=None):
    gate = asyncio.Lock()

    @app.post("/loop/au/draft")
    async def draft(request: Request):
        legacy.check_internal_auth(request)

        async def operation():
            b = web_au_draft.validate(await body_of(request, 15000))
            return await web_au_draft.generate(b, legacy, integration, runtime, api)
        return await run(operation)

    @app.post("/loop/au/open")
    async def open_book(request: Request):
        legacy.check_internal_auth(request)

        async def operation():
            from .codex_canary_loop_integration import CodexCanaryLoopIntegrationError
            body = await body_of(request, 1024)
            worlds.keys(body, "id", "provider", "rev")
            wid, provider = worlds.ident(body["id"]), body["provider"]
            async with gate:
                with integration._session_lock:
                    sid, title = worlds.reserve(legacy.RELAY_DB, wid, provider, body["rev"])
                    row = integration.session_authority.row_for_session(sid)
                if not row:
                    try:
                        row = await integration.create_web_session(
                            provider=provider, title="AU · " + title, activate=False, session_id=sid)
                    except CodexCanaryLoopIntegrationError:
                        raise worlds.Error("session_unavailable", 409) from None
                with integration._session_lock:
                    current = integration.session_authority.row_for_session(sid)
                    worlds.check(current and row["id"] == sid and current["provider"] == provider, "changed", 409)
                    with worlds.db(legacy.RELAY_DB) as c:
                        worlds.check(worlds.bound(c, sid) == wid, "changed", 409)
                        worlds.expect_rev(worlds.read_book(c, wid), body)
                return {"sid": sid, "id": wid, "provider": provider}
        return await run(operation)


def install_relay(relay):
    @relay.app.api_route("/app/still-true", methods=["GET", "POST"])
    async def still_true_settings(request: Request):
        relay.check_auth(request)
        if request.query_params or not request.headers.get("authorization", "").startswith("Bearer "):
            raise HTTPException(401, detail="unauthorized")

        async def operation():
            from .still_true.store import manage
            changes = await body_of(request, 90000) if request.method == "POST" else None
            return await asyncio.to_thread(manage, relay.DB_PATH, changes)
        return await run(operation)

    @relay.app.api_route("/app/au/words", methods=["GET", "POST"])
    async def word_pools(request: Request):
        relay.check_auth(request)

        async def operation():
            from .web_au_play import words
            changes = await body_of(request, 144000) if request.method == "POST" else None
            return await asyncio.to_thread(words, relay.DB_PATH, changes)
        return await run(operation)

    @relay.app.api_route("/app/au", methods=["GET", "POST"])
    async def library(request: Request):
        relay.check_auth(request)

        async def operation():
            if request.method == "GET":
                return await asyncio.to_thread(worlds.shelf, relay.DB_PATH, request.query_params.get("sid", ""))
            return await asyncio.to_thread(worlds.save, relay.DB_PATH, await body_of(request, 80000))
        return await run(operation)

    @relay.app.post("/app/au/open")
    async def open_book(request: Request):
        relay.check_auth(request)

        async def operation():
            b = await body_of(request, 1024)
            worlds.keys(b, "id", "provider", "rev")
            worlds.ident(b["id"])
            worlds.number(b["rev"])
            worlds.check(b["provider"] in ("api", "codex"))
            try:
                result = await asyncio.to_thread(relay.loop_json, "/loop/au/open", method="POST", body=b)
            except HTTPException as exc:
                raise worlds.Error("open_failed", 409 if exc.status_code == 409 else 503) from None
            worlds.check(isinstance(result, dict) and result.get("ok") is True
                         and result.get("id") == b["id"] and result.get("provider") == b["provider"]
                         and isinstance(result.get("sid"), str) and worlds.SID.fullmatch(result["sid"]), "open_failed", 503)
            return {k: result[k] for k in ("sid", "provider", "id")}
        return await run(operation)

    @relay.app.post("/app/au/draft")
    async def draft(request: Request):
        relay.check_auth(request)

        async def operation():
            b = web_au_draft.validate(await body_of(request, 15000))
            try:
                result = await asyncio.to_thread(relay.loop_json, "/loop/au/draft", method="POST", body=b)
            except HTTPException as exc:
                if exc.status_code in (409, 422):
                    raise worlds.Error("busy" if exc.status_code == 409 else "draft_invalid", exc.status_code) from None
                raise worlds.Error("draft_unavailable", 503) from None
            worlds.check(isinstance(result, dict) and result.get("ok") is True
                         and isinstance(result.get("draft"), dict), "draft_unavailable", 503)
            return {"draft": result["draft"]}
        return await run(operation)

    @relay.app.get("/app/au/{wid}/scenes")
    async def scenes(wid: str, request: Request):
        relay.check_auth(request)

        async def operation():
            q = request.query_params
            cursor = q.get("before", str(2**53-1))
            worlds.check(len(cursor) <= 16 and cursor.isdecimal())
            return await asyncio.to_thread(web_elsewhere.timeline, relay.DB_PATH, wid,
                                           q.get("provider"), q.get("sid", ""), int(cursor))
        return await run(operation)

    @relay.app.post("/app/au/{wid}/branch")
    async def branch(wid: str, request: Request):
        relay.check_auth(request)

        async def operation():
            b = await body_of(request, 1024)
            return {"draft": await asyncio.to_thread(web_elsewhere.branch, relay.DB_PATH, wid, b)}
        return await run(operation)

    @relay.app.get("/app/au/{wid}")
    async def detail(wid: str, request: Request):
        relay.check_auth(request)

        async def operation():
            n = request.query_params.get("n")
            worlds.check(n is None or len(n) <= 4 and n.isdecimal())
            return await asyncio.to_thread(worlds.read, relay.DB_PATH, wid, None if n is None else int(n))
        return await run(operation)

    @relay.app.post("/app/au/{wid}/versions")
    async def version(wid: str, request: Request):
        relay.check_auth(request)

        async def operation():
            return await asyncio.to_thread(worlds.revise, relay.DB_PATH, wid, await body_of(request))
        return await run(operation)

    @relay.app.post("/app/au/{wid}/archive")
    async def send_archive(wid: str, request: Request):
        relay.check_auth(request)

        async def operation():
            return await asyncio.to_thread(archive.archive, relay.DB_PATH, wid, await body_of(request, 1024))
        return await run(operation)
