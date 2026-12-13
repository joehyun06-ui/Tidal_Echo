"""The Web surface is always the human. AI reports have no writable HTTP route."""
import asyncio
import sqlite3

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from . import web_moment as moment
from .web_mcp_chat_routes import HEADERS
from .web_relationship_routes import body_of
from .web_session_context import ContextError


def failure(status):
    return JSONResponse({"ok": False, "error": "moment_conflict" if status == 409 else "moment_unavailable"},
                        status_code=status, headers=HEADERS)


async def handle(request, operation, sample=False):
    try:
        body = None
        if request.method != "GET":
            body = await body_of(request)
            moment.require(isinstance(body, dict))
        value = await asyncio.to_thread(operation, request.method, body, sample)
        if not isinstance(value, dict) or value.get("ok") is not True or value.get("contract_version") != 1:
            return failure(502)
        return JSONResponse(value, headers=HEADERS)
    except ContextError as exc:
        return failure(exc.status)
    except HTTPException as exc:
        return failure(exc.status_code if exc.status_code in (400, 409, 413, 503) else 502)
    except (sqlite3.Error, OSError, TypeError, ValueError, KeyError, OverflowError):
        return failure(503)


def install_loop(app, legacy):
    def operation(method, body, sample):
        return moment.web(legacy.RELAY_DB, body, sample=sample)

    @app.api_route("/loop/moment", methods=["GET", "PATCH"])
    async def state(request: Request):
        legacy.check_internal_auth(request)
        return await handle(request, operation)

    @app.post("/loop/moment/xinchao")
    async def sample(request: Request):
        legacy.check_internal_auth(request)
        return await handle(request, operation, True)


def install_relay(relay):
    def operation(method, body, sample):
        return relay.loop_json("/loop/moment" + ("/xinchao" if sample else ""), method=method, body=body)

    @relay.app.api_route("/app/moment", methods=["GET", "PATCH"])
    async def state(request: Request):
        relay.check_auth(request)
        return await handle(request, operation)

    @relay.app.post("/app/moment/xinchao")
    async def sample(request: Request):
        relay.check_auth(request)
        return await handle(request, operation, True)
