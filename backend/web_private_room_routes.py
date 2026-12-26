"""Closed Web protocol. No client-supplied AI roles, content or decisions."""
import asyncio
from datetime import date
import re

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from . import web_private_room as room
from . import web_room_choices as choices
from .web_relationship_routes import body_of
from .web_session_context import ContextError

HEADERS = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}


def is_id(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{32}", value)


def validate_response(result, data, *, include_choices=False):
    # Both boundaries fail closed on unexpected fields, even after an internal schema change.
    base = {"ok", "contract_version", "relationship_id", "revision"}
    room.require(result["ok"] is True and type(result["contract_version"]) is int
                 and result["contract_version"] == 1 and is_id(result["relationship_id"])
                 and type(result["revision"]) is int and 0 <= result["revision"] < 2**53, 502)
    action = data.get("action") if data else None
    if data:
        room.require(result["relationship_id"] == data.get("relationship_id"), 502)
        if action != "browse":
            room.require(result["revision"] == data["revision"] + int(action != "older"), 502)
    if action in ("knock", "cancel", "open"):
        room.require(is_id(result["id"]) and result["id"] == data.get("id"), 502)
        if action != "open":
            room.require(set(result) == base | {"id", "state"} and
                         result["state"] == ("pending" if action == "knock" else "closed"), 502)
            return
        room.require(set(result) == base | {"id", "owner", "access", "paragraphs"}
                     and result["owner"] == "ai" and result["access"] in ("full", "excerpt")
                     and isinstance(result["paragraphs"], list) and 1 <= len(result["paragraphs"]) <= 12
                     and all(isinstance(p, str) and p.strip() and len(p) <= 1600 for p in result["paragraphs"])
                     and sum(map(len, result["paragraphs"])) <= 4000, 502)
        return
    view = (data or {}).get("view", "all")
    if include_choices and result.get("enabled") is True:
        room.require(choices.valid(result.get("choices")), 502)
        base.add("choices")
        if action in choices.ACTIONS:
            choice = result["choices"]
            room.require(choice["rev"] == data["choices_revision"] + 1
                         and choice["enabled"] == (action == "choices_on")
                         and (action != "choices_clear" or not choice["saved"]), 502)
    room.require(set(result) == base | {"revision", "enabled", "entries", "more", "view"}
                 and result["view"] == view and view in room.VIEWS
                 and type(result["enabled"]) is bool and type(result["more"]) is bool
                 and isinstance(result["entries"], list) and len(result["entries"]) <= 20
                 and (not result["more"] or len(result["entries"]) == 20)
                 and (result["enabled"] or not result["entries"]), 502)
    seen = set()
    for row in result["entries"]:
        room.require(set(row) <= {"id","owner","day","title","preview","state","access","offered"}
                     and row["owner"] == "ai" and type(row["offered"]) is bool
                     and is_id(row["id"]) and row["id"] not in seen
                     and row["state"] in ("closed","pending","declined","available","read")
                     and (view == "all" or row["state"] == view), 502)
        seen.add(row["id"])
        if row["state"] == "available":
            room.require(row.get("access") in ("full", "excerpt"), 502)
        else:
            room.require(not row["offered"] and "access" not in row, 502)
        if "day" in row:
            room.require(date.fromisoformat(row["day"]).isoformat() == row["day"], 502)
        for name, limit in (("title",40), ("preview",100)):
            if name in row:
                room.require(isinstance(row[name], str) and row[name].strip() and len(row[name]) <= limit, 502)


async def handle(request, operation):
    try:
        data = None
        if request.method == "POST":
            if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
                raise ContextError("invalid", 400)
            data = await body_of(request)
            room.require(isinstance(data, dict))
        display = request.query_params.get("choices") == "1"
        result = await asyncio.to_thread(operation, data, display)
        validate_response(result, data, include_choices=display)
        return JSONResponse(result, headers=HEADERS)
    except ContextError as exc:
        status = exc.status
    except HTTPException as exc:
        status = exc.status_code if exc.status_code in (400, 409, 413, 503) else 502
    except Exception:
        status = 503
    return JSONResponse({"ok": False, "error": "private_room_unavailable"}, status_code=status, headers=HEADERS)


def install_loop(app, legacy):
    @app.api_route("/loop/private-room", methods=["GET", "POST"])
    async def private_room(request: Request):
        legacy.check_internal_auth(request)
        return await handle(request, lambda data, display: room.web(legacy.RELAY_DB, data, include_choices=display))


def install_relay(relay):
    from . import daybook
    daybook.install(relay)

    @relay.app.api_route("/app/private-room", methods=["GET", "POST"])
    async def private_room(request: Request):
        if not request.headers.get("authorization", "").startswith("Bearer "):
            raise HTTPException(401)
        relay.check_auth(request)
        return await handle(request, lambda data, display: relay.loop_json(
            "/loop/private-room" + ("?choices=1" if display else ""), method=request.method, body=data))
