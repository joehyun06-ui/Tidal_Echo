"""Authenticated owner operations only. No HTTP endpoint can impersonate the model."""
import asyncio
import json
import sqlite3
from urllib.parse import quote

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from . import web_relationship as rel
from .web_session_context import ContextError
from .web_session_provider_authority import WebSessionProviderAuthorityError
from .web_mcp_chat_routes import HEADERS, ID


def _fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError
    return fields


async def body_of(request, *, limit=16384):
    # Six preference fields may include up to 2660 four-byte characters.
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > limit:
            raise ContextError("relationship_invalid", 413)
        raw.extend(chunk)
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_fields)
    except (ValueError, RecursionError):
        raise ContextError("relationship_invalid", 400) from None


def failure(code):
    return JSONResponse({"ok": False, "error": "relationship_conflict" if code == 409
                         else "relationship_unavailable" if code >= 500 else "relationship_invalid"},
                        status_code=code, headers=HEADERS)


def install_loop(app, legacy, integration):
    def operation(kind, sid, method, body, before):
        path = legacy.RELAY_DB
        if kind == "history":
            return rel.history(path, before)
        if kind == "decision":
            return rel.decide(path, body)
        if kind == "preferences":
            with integration._session_lock:
                if not ID.fullmatch(sid) or not integration.session_authority.row_for_session(sid):
                    raise ContextError("context_session_unavailable", 404)
                return rel.preferences(path, sid, body, write=method == "PATCH")
        return rel.get(path) if method == "GET" else rel.patch(path, body)

    async def handle(request, kind="state", sid=None):
        legacy.check_internal_auth(request)
        try:
            body = None if request.method == "GET" else await body_of(request)
            value = await asyncio.to_thread(operation, kind, sid, request.method, body,
                                            request.query_params.get("before"))
            return JSONResponse(value, headers=HEADERS)
        except ContextError as error:
            return failure(error.status)
        except WebSessionProviderAuthorityError:
            return failure(404)
        except (OSError, sqlite3.Error, TypeError, ValueError, KeyError):
            return failure(503)

    @app.api_route("/loop/relationship", methods=["GET", "PATCH"])
    async def state(request: Request):
        return await handle(request)

    @app.get("/loop/relationship/history")
    async def history(request: Request):
        return await handle(request, "history")

    @app.post("/loop/relationship/decision")
    async def decision(request: Request):
        return await handle(request, "decision")

    @app.api_route("/loop/sessions/{sid}/context/relationship", methods=["GET", "PATCH"])
    async def preferences(sid: str, request: Request):
        return await handle(request, "preferences", sid)


def install_relay(relay):
    async def handle(request, suffix, sid=None):
        relay.check_auth(request)
        try:
            if sid is not None and not ID.fullmatch(sid):
                return failure(400)
            body = None if request.method == "GET" else await body_of(request)
            value = await asyncio.to_thread(relay.loop_json, "/loop/" + suffix, method=request.method, body=body)
            if (not isinstance(value, dict) or value.get("ok") is not True
                    or value.get("contract_version") != 1
                    or sid is not None and value.get("api_session") != sid):
                return failure(502)
            return JSONResponse(value, headers=HEADERS)
        except ContextError as exc:
            return failure(exc.status)
        except HTTPException as exc:
            return failure(exc.status_code if exc.status_code in (400, 404, 409, 413, 503) else 502)
        except Exception:
            return failure(502)

    @relay.app.api_route("/app/relationship", methods=["GET", "PATCH"])
    async def state(request: Request):
        return await handle(request, "relationship")

    @relay.app.get("/app/relationship/history")
    async def history(request: Request):
        before = request.query_params.get("before")
        return await handle(request, "relationship/history" +
                            ("" if before is None else "?before=" + quote(before, safe="")))

    @relay.app.post("/app/relationship/decision")
    async def decision(request: Request):
        return await handle(request, "relationship/decision")

    @relay.app.api_route("/app/sessions/{sid}/context/relationship", methods=["GET", "PATCH"])
    async def preferences(sid: str, request: Request):
        return await handle(request, "sessions/" + quote(sid, safe="") + "/context/relationship", sid)
