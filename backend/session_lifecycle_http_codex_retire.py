"""Authenticated AF candidate and its independently installed retirement fence."""

from dataclasses import dataclass
from datetime import datetime, timedelta
import hmac
import http.client
from urllib.parse import quote, urlsplit

from fastapi import HTTPException
from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from . import codex_generation_store as store
from . import session_lifecycle_http_global_config as wire
from .session_lifecycle_native_codex_retire import (
    BASIS_SCHEMA, RECEIPT_SCHEMA, CodexRetireCoordinator, HTTP_ORIGINS, Origin,
    canonical_stamp, public_request_id,
)

PROTOCOL = "private-codex-session-retire-v1"
PROTOCOL_HEADER = wire.PROTOCOL_HEADER
STATE_SHA_HEADER = "x-gm02-retire-state-sha"
ORIGIN_HEADER = "x-gm02-retire-origin"
LOOP_PATH = "/loop/provider/canary/{session_id}/retire"
_FENCE_STATE = "gm02_native_retire_ingress_fence"
_MAX_RESPONSE = 4096
_ERRORS = {
    "invalid_request": 400,
    "unauthorized": 401,
    "conflict": 409,
    "codex_generation_session_busy": 409,
    "codex_generation_session_not_found": 404,
    "unavailable": 503,
    "uncertain_upstream": 502,
}


@dataclass(frozen=True)
class NativeRetireIngressFence:
    enabled: bool = False

    def __post_init__(self):
        if type(self.enabled) is not bool:
            raise TypeError("explicit retirement fence required")


def install_fence(app, fence):
    if type(fence) is not NativeRetireIngressFence:
        raise TypeError("explicit NativeRetireIngressFence required")
    setattr(app.state, _FENCE_STATE, fence)


def fenced(request):
    fence = getattr(request.app.state, _FENCE_STATE, None)
    return fence is not None and fence.enabled


def rejection(request):
    if fenced(request):
        return response({"ok": False, "error": "gm02_candidate_required"}, status=409)


def install_coordinator(integration, coordinator):
    if type(coordinator) is not CodexRetireCoordinator or coordinator.integration is not integration:
        raise TypeError("explicit CodexRetireCoordinator for the installed integration required")
    integration.runtime.controller.retire_coordinator = coordinator


def install_loop(app, legacy, integration, legacy_retire):
    @app.get(LOOP_PATH)
    async def retire_basis(session_id: str, request: Request):
        return await inner(request, legacy, integration, session_id)

    @app.post(LOOP_PATH)
    async def retire(session_id: str, request: Request):
        if PROTOCOL_HEADER in request.headers:
            return await inner(request, legacy, integration, session_id)
        legacy.check_internal_auth(request)
        if (blocked := rejection(request)) is not None:
            return blocked
        return legacy_retire(session_id)


@dataclass(frozen=True)
class Envelope:
    phase: str
    request_id: str | None
    created_at: str | None
    source: str | None


def candidate_internal_token(base):
    if type(base) is not str or len(base) < 32 or not wire._SAFE_TOKEN.fullmatch(base):
        raise wire.CandidateError("unavailable")
    return hmac.digest(base.encode("ascii"), b"gm02af/internal-codex-session-retire/v1", "sha256").hex()


def _read_envelope(request, session_id, credentials):
    headers = request.headers
    if wire._one(headers, PROTOCOL_HEADER) != PROTOCOL or wire.PACKET_SHA_HEADER in headers:
        raise wire.CandidateError("invalid_request")
    phase = wire._one(headers, wire.PHASE_HEADER)
    rid = wire._one(headers, wire.REQUEST_ID_HEADER, required=False)
    created = wire._one(headers, wire.CREATED_AT_HEADER, required=False)
    source = wire._one(headers, STATE_SHA_HEADER, required=False)
    store._safe_id(session_id, "invalid_request")
    if any(wire._contains_credential(value, credentials) for value in (session_id, rid)):
        raise wire.CandidateError("invalid_request")
    if request.method == "GET" and phase == "basis":
        if any(value is not None for value in (rid, created, source)):
            raise wire.CandidateError("invalid_request")
    elif request.method == "POST" and phase in ("prepare", "execute", "recover"):
        public_request_id(rid)
        if phase == "prepare":
            store._safe_digest(source)
            canonical_stamp(created)
        elif created is not None or source is not None:
            raise wire.CandidateError("invalid_request")
    else:
        raise wire.CandidateError("invalid_request")
    return Envelope(phase, rid, created, source)


def _project(receipt, envelope, session_id):
    result = dict(ok=True, schema=RECEIPT_SCHEMA, phase=envelope.phase, session_id=session_id,
                  request_id=envelope.request_id, state=receipt["state"] if receipt else "absent")
    if receipt and receipt["state"] == "committed":
        result.update(status="retired", retired_at=receipt["retired_at"])
    return result


def _validate_response(status, result, envelope, session_id):
    if type(result) is not dict:
        raise wire.CandidateError("uncertain_upstream")
    if status != 200:
        category = result.get("error")
        if (result.keys() == {"ok", "error"} and result["ok"] is False
                and type(category) is str and _ERRORS.get(category) == status):
            raise wire.CandidateError(category)
        raise wire.CandidateError("uncertain_upstream")
    keys = {"ok", "schema", "session_id"}
    try:
        if result["ok"] is not True or result["session_id"] != session_id:
            raise ValueError
        if envelope.phase == "basis":
            if result["schema"] != BASIS_SCHEMA or result["status"] != "active":
                raise ValueError
            keys |= {"status", "state_sha"}
            store._safe_digest(result["state_sha"])
        else:
            keys |= {"phase", "request_id", "state"}
            permitted = ("prepared", "committed") if envelope.phase == "prepare" else ("absent", "committed")
            if (result["schema"] != RECEIPT_SCHEMA or result["request_id"] != envelope.request_id
                    or result["phase"] != envelope.phase or result["state"] not in permitted):
                raise ValueError
            if result["state"] == "committed":
                keys |= {"status", "retired_at"}
                stamp = datetime.fromisoformat(result["retired_at"])
                if (result["status"] != "retired" or stamp.utcoffset() != timedelta(0)
                        or stamp.isoformat() != result["retired_at"]):
                    raise ValueError
        if result.keys() != keys:
            raise ValueError
    except (KeyError, TypeError, ValueError, store.CodexGenerationStoreError):
        raise wire.CandidateError("uncertain_upstream") from None
    return result


def _forward(origin_url, token, session_id, envelope, origin):
    url = urlsplit(origin_url)
    if (url.scheme != "http" or url.hostname != "127.0.0.1" or url.username is not None
            or url.path or url.query or url.fragment or url.port is None):
        raise wire.CandidateError("unavailable")
    headers = {wire.INTERNAL_TOKEN_HEADER: token, PROTOCOL_HEADER: PROTOCOL,
               wire.PHASE_HEADER: envelope.phase, ORIGIN_HEADER: origin}
    if envelope.request_id is not None:
        headers[wire.REQUEST_ID_HEADER] = envelope.request_id
    if envelope.phase == "prepare":
        headers.update({wire.CREATED_AT_HEADER: envelope.created_at, STATE_SHA_HEADER: envelope.source})
    path = LOOP_PATH.format(session_id=quote(session_id, safe=""))
    connection = http.client.HTTPConnection("127.0.0.1", url.port, timeout=35)
    try:
        connection.request("GET" if envelope.phase == "basis" else "POST", path, body=b"", headers=headers)
        upstream = connection.getresponse()
        body = upstream.read(_MAX_RESPONSE + 1)
        if len(body) > _MAX_RESPONSE:
            raise wire.CandidateError("uncertain_upstream")
        data = wire._decode_json(body)
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        raise wire.CandidateError("uncertain_upstream") from None
    finally:
        connection.close()
    return _validate_response(upstream.status, data, envelope, session_id)


def response(body, *, status=200):
    return JSONResponse(body, status_code=status, headers={"Cache-Control": "no-store"})


def _error(error):
    category = "unavailable"
    if isinstance(error, (wire.CandidateError, store.CodexGenerationStoreError)):
        category = error.args[0] if error.args else category
        if category == "codex_generation_input_digest_invalid":
            category = "invalid_request"
    elif isinstance(error, HTTPException) and error.status_code in (401, 403):
        category = "unauthorized"
    if category not in _ERRORS:
        category = "unavailable"
    return response({"ok": False, "error": category}, status=_ERRORS[category])


async def outer(request, relay, session_id, origin):
    try:
        wire.authenticate_outer(request, relay.check_auth)
        if ORIGIN_HEADER in request.headers:
            raise wire.CandidateError("invalid_request")
        base = relay.API_LOOP_INTERNAL_TOKEN
        token = candidate_internal_token(base)
        envelope = _read_envelope(request, session_id, (relay.SECRET, base, token))
        await wire.candidate_body(request, 0)
        result = await run_in_threadpool(_forward, relay.loop_base_url(), token, session_id, envelope, origin)
        return response(result)
    except Exception as error:
        return _error(error)


async def inner(request, legacy, integration, session_id):
    try:
        base = legacy.API_LOOP_INTERNAL_TOKEN
        token = candidate_internal_token(base)
        wire.check_internal_shape(request)
        try:
            legacy.check_internal_auth(request, expected_token=token)
        except TypeError:
            raise wire.CandidateError("unauthorized") from None
        credentials = (getattr(legacy, "RELAY_SECRET", ""), base, token)
        envelope = _read_envelope(request, session_id, credentials)
        origin = wire._one(request.headers, ORIGIN_HEADER, required=False)
        origin = Origin.ADMIN if origin is None else origin
        if origin not in HTTP_ORIGINS:
            raise wire.CandidateError("invalid_request")
        await wire.candidate_body(request, 0)
        coordinator = getattr(integration.runtime.controller, "retire_coordinator", None)
        if type(coordinator) is not CodexRetireCoordinator or coordinator.integration is not integration:
            raise wire.CandidateError("unavailable")
        if envelope.phase == "basis":
            result = await run_in_threadpool(coordinator.basis, session_id)
        else:
            if envelope.phase == "prepare":
                receipt = await run_in_threadpool(coordinator.prepare, session_id, envelope.request_id, origin,
                                                  envelope.source, envelope.created_at)
            else:
                receipt = await run_in_threadpool(coordinator.execute, session_id, envelope.request_id, origin,
                                                  recover=envelope.phase == "recover")
            result = _project(receipt, envelope, session_id)
        return response(result)
    except Exception as error:
        return _error(error)
