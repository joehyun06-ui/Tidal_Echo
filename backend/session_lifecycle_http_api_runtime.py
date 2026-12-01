"""Explicit HTTP admission for canonical API Web sends."""
import asyncio
import sqlite3
from pathlib import Path

from fastapi import HTTPException
from fastapi.responses import JSONResponse

from . import session_lifecycle_http_global_config as wire, web_session_context as context
from .api_web_generation import ApiGenerationError, MAX_TEXT, Store
from .api_web_generation_admission import Admission, MAX_BODY_BYTES, VERSION

PROTOCOL_HEADER = wire.PROTOCOL_HEADER
PROTOCOL = "private-api-runtime-admission-v1"
_STATE_ATTR = "gm02aa_api_runtime_admission"


def install(relay):
    """Enable AA explicitly on a relay paired with the API Web generation loop."""
    if not getattr(relay, "_API_GENERATION_CONTROLS_INSTALLED", False):
        raise ValueError("API Web generation controls must be installed")
    setattr(relay.app.state, _STATE_ATTR, Store(relay.DB_PATH))


def _admit(relay, store, command):
    if store.path != str(Path(relay.DB_PATH).absolute()) or relay.brain_target() != "loop":
        raise wire.CandidateError("unavailable")
    state = relay.loop_json("/loop/sessions", read_only=True)
    if (type(state) is not dict or type(state.get("sessions")) is not list
            or type(state.get("api_runtime_admission")) is not int or state["api_runtime_admission"] != VERSION):
        raise wire.CandidateError("unavailable")
    matches = [row for row in state["sessions"] if type(row) is dict and row.get("id") == command.session_id]
    if len(matches) != 1 or matches[0].get("provider") != "api":
        raise wire.CandidateError("unavailable")

    def snapshot():
        value = context.snapshot(store.path, command.session_id, command.correlation.get("client_timezone"))
        return {context.META_KEY: value}

    store.initialize()
    return store.accept_idempotent(command, context_metadata=snapshot)


async def send(request, relay):
    try:
        wire.authenticate_outer(request, relay.check_auth)
        if wire._one(request.headers, PROTOCOL_HEADER) != PROTOCOL:
            raise wire.CandidateError("invalid_request")
        request_id = wire._one(request.headers, wire.REQUEST_ID_HEADER)
        if any(secret and secret in request_id for secret in (
                request.headers["authorization"][7:], relay.API_LOOP_INTERNAL_TOKEN)):
            raise wire.CandidateError("invalid_request")
        raw = await wire.candidate_body(request, MAX_BODY_BYTES)
        try:
            command = Admission.from_body(request_id, wire._decode_json(raw), max_text=MAX_TEXT)
        except (ValueError, TypeError, RecursionError, HTTPException):
            raise wire.CandidateError("invalid_request") from None
        store = getattr(request.app.state, _STATE_ATTR, None)
        if store is None:
            raise wire.CandidateError("unavailable")
        message = await asyncio.to_thread(_admit, relay, store, command)
        await relay.dispatch_human_message(
            message["text"], attachments=message["meta"]["attachments"], api_session=command.session_id,
            existing_message=message, extra_meta=message["meta"],
        )
        return {"id": message["id"]}
    except ApiGenerationError as error:
        category = "conflict" if error.category == "admission_conflict" else error.category
        allowed = {"conflict": 409, "generation_busy": 409, "generation_not_found": 404,
                   "generation_unavailable": 503}
        if category in allowed:
            return JSONResponse({"ok": False, "error": category}, status_code=allowed[category],
                                headers={"Cache-Control": "no-store"})
        return wire.candidate_error(wire.CandidateError("unavailable"))
    except wire.CandidateError as error:
        return wire.candidate_error(error)
    except (HTTPException, sqlite3.Error, OSError, context.ContextError, ValueError, TypeError):
        return wire.candidate_error(wire.CandidateError("unavailable"))
