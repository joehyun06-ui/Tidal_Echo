"""Authenticated HTTP transport for the opt-in AE native model candidate."""

from dataclasses import dataclass
import hmac
import http.client
from urllib.parse import quote, urlsplit

from fastapi import HTTPException
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from . import codex_generation_store as store
from . import session_lifecycle_http_global_config as wire
from .codex_generation_protocol import CodexGenerationError
from .session_lifecycle_native_codex_model import (
    BASIS_SCHEMA, RECEIPT_SCHEMA, CodexSessionModelFixture, ModelCandidateError, ModelRequest,
)

PROTOCOL_HEADER = wire.PROTOCOL_HEADER
PROTOCOL = "private-codex-session-model-v1"
STATE_SHA_HEADER = "x-gm02-model-state-sha"
_STATE = "gm02_native_codex_model"
_BODY_LIMIT = 4096
_ERRORS = {
    "invalid_request": 400,
    "unauthorized": 401,
    "codex_model_invalid": 400,
    "codex_generation_busy": 409,
    "conflict": 409,
    "unavailable": 503,
    "uncertain_upstream": 502,
}


@dataclass(frozen=True)
class Envelope:
    phase: str
    request_id: str | None
    created_at: str | None
    source: str | None


def install(app, fixture):
    if type(fixture) is not CodexSessionModelFixture:
        raise TypeError("explicit CodexSessionModelFixture required")
    setattr(app.state, _STATE, fixture)


def candidate_internal_token(base):
    if type(base) is not str or len(base) < 32 or not wire._SAFE_TOKEN.fullmatch(base):
        raise wire.CandidateError("unavailable")
    return hmac.digest(base.encode("ascii"), b"gm02ae/internal-codex-session-model/v1", "sha256").hex()


def _read_envelope(request, session_id, credentials):
    headers = request.headers
    if wire._one(headers, PROTOCOL_HEADER) != PROTOCOL:
        raise wire.CandidateError("invalid_request")
    phase = wire._one(headers, wire.PHASE_HEADER)
    rid = wire._one(headers, wire.REQUEST_ID_HEADER, required=False)
    created = wire._one(headers, wire.CREATED_AT_HEADER, required=False)
    source = wire._one(headers, STATE_SHA_HEADER, required=False)
    if wire.PACKET_SHA_HEADER in headers:
        raise wire.CandidateError("invalid_request")
    store._safe_id(session_id, "invalid_request")
    if any(wire._contains_credential(value, credentials) for value in (session_id, rid)):
        raise wire.CandidateError("invalid_request")
    if request.method == "GET" and phase == "basis":
        if any(value is not None for value in (rid, created, source)):
            raise wire.CandidateError("invalid_request")
    elif request.method == "POST" and phase in ("prepare", "execute", "recover"):
        store._safe_id(rid, "invalid_request")
        if phase == "prepare":
            if created is None or source is None:
                raise wire.CandidateError("invalid_request")
        elif created is not None or source is not None:
            raise wire.CandidateError("invalid_request")
    else:
        raise wire.CandidateError("invalid_request")
    return Envelope(phase, rid, created, source)


def _model_request(raw, envelope, session_id, credentials):
    try:
        body = wire._decode_json(raw)
    except (ValueError, RecursionError):
        raise wire.CandidateError("invalid_request") from None
    request = ModelRequest.prepare(session_id, envelope.request_id, envelope.source, envelope.created_at, body)
    if any(wire._contains_credential(value, credentials) for value in (request.model, request.reasoning_effort)):
        raise wire.CandidateError("invalid_request")
    return request


def _receipt_projection(receipt, envelope, session_id):
    result = dict(ok=True, schema=RECEIPT_SCHEMA, phase=envelope.phase,
                  request_id=envelope.request_id, session_id=session_id,
                  state=receipt["state"] if receipt else "absent")
    if receipt and receipt["state"] == "committed":
        result.update(model=receipt["qualified_model"], reasoning_effort=receipt["qualified_reasoning_effort"],
                      target_state_sha=receipt["target_state_sha"], effective="next_message")
    return result


def _validate_response(status, result, envelope, session_id, credentials):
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
            if result["schema"] != BASIS_SCHEMA:
                raise ValueError
            keys |= {"model", "reasoning_effort", "state_sha", "effective"}
            store._safe_digest(result["state_sha"])
        else:
            if (result["schema"] != RECEIPT_SCHEMA or result["request_id"] != envelope.request_id
                    or result["phase"] != envelope.phase):
                raise ValueError
            keys |= {"phase", "request_id", "state"}
            permitted = ("prepared", "committed") if envelope.phase == "prepare" else ("absent", "committed")
            if result["state"] not in permitted:
                raise ValueError
            if result["state"] == "committed":
                keys |= {"model", "reasoning_effort", "target_state_sha", "effective"}
                store._safe_digest(result["target_state_sha"])
        if result.keys() != keys:
            raise ValueError
        if "model" in keys:
            store._safe_model(result["model"], "unavailable")
            store._safe_reasoning_effort(result["reasoning_effort"])
            if (result["effective"] != "next_message"
                    or any(wire._contains_credential(result[key], credentials)
                           for key in ("model", "reasoning_effort"))):
                raise ValueError
    except (KeyError, ValueError, store.CodexGenerationStoreError):
        raise wire.CandidateError("uncertain_upstream") from None
    return result


def _forward(origin_url, token, session_id, envelope, raw, credentials):
    origin = urlsplit(origin_url)
    if (origin.scheme != "http" or origin.hostname != "127.0.0.1" or origin.username is not None
            or origin.path or origin.query or origin.fragment or origin.port is None):
        raise wire.CandidateError("unavailable")
    headers = {wire.INTERNAL_TOKEN_HEADER: token, PROTOCOL_HEADER: PROTOCOL, wire.PHASE_HEADER: envelope.phase}
    if envelope.request_id is not None:
        headers[wire.REQUEST_ID_HEADER] = envelope.request_id
    if envelope.phase == "prepare":
        headers.update({wire.CREATED_AT_HEADER: envelope.created_at, STATE_SHA_HEADER: envelope.source,
                        "Content-Type": "application/json"})
    path = "/loop/sessions/" + quote(session_id, safe="") + "/model"
    connection = http.client.HTTPConnection("127.0.0.1", origin.port, timeout=35)
    try:
        connection.request("GET" if envelope.phase == "basis" else "POST", path, body=raw, headers=headers)
        response = connection.getresponse()
        body = response.read(_BODY_LIMIT + 1)
        if len(body) > _BODY_LIMIT:
            raise wire.CandidateError("uncertain_upstream")
        data = wire._decode_json(body)
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        raise wire.CandidateError("uncertain_upstream") from None
    finally:
        connection.close()
    return _validate_response(response.status, data, envelope, session_id, credentials)


def _error(error):
    category = "unavailable"
    if isinstance(error, (wire.CandidateError, ModelCandidateError, store.CodexGenerationStoreError)):
        category = error.args[0] if error.args else category
    elif isinstance(error, CodexGenerationError):
        if error.category == "codex_generation_busy":
            category = error.category
        elif error.category in {"codex_generation_model_unavailable", "codex_generation_effort_invalid"}:
            category = "codex_model_invalid"
    elif isinstance(error, HTTPException):
        if error.status_code in (401, 403):
            category = "unauthorized"
        elif error.detail == "codex_generation_busy":
            category = "codex_generation_busy"
    if category not in _ERRORS:
        category = "unavailable"
    return JSONResponse({"ok": False, "error": category}, status_code=_ERRORS[category],
                        headers={"Cache-Control": "no-store"})


async def outer(request, relay, session_id):
    try:
        wire.authenticate_outer(request, relay.check_auth)
        base = relay.API_LOOP_INTERNAL_TOKEN
        token = candidate_internal_token(base)
        credentials = (relay.SECRET, base, token)
        envelope = _read_envelope(request, session_id, credentials)
        raw = await wire.candidate_body(request, _BODY_LIMIT if envelope.phase == "prepare" else 0)
        if envelope.phase == "prepare":
            _model_request(raw, envelope, session_id, credentials)
        result = await run_in_threadpool(_forward, relay.loop_base_url(), token, session_id, envelope, raw, credentials)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})
    except Exception as error:
        return _error(error)


async def inner(request, legacy, runtime, integration, session_id):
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
        raw = await wire.candidate_body(request, _BODY_LIMIT if envelope.phase == "prepare" else 0)
        fixture = getattr(request.app.state, _STATE, None)
        if (type(fixture) is not CodexSessionModelFixture or fixture.runtime is not runtime
                or fixture.integration is not integration):
            raise wire.CandidateError("unavailable")
        if envelope.phase == "basis":
            result = await run_in_threadpool(fixture.basis, session_id)
        else:
            if envelope.phase == "prepare":
                prepared = _model_request(raw, envelope, session_id, credentials)
                receipt = await run_in_threadpool(fixture.prepare, prepared)
            else:
                receipt = await fixture.execute(session_id, envelope.request_id, recover=envelope.phase == "recover")
            result = _receipt_projection(receipt, envelope, session_id)
        _validate_response(200, result, envelope, session_id, credentials)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})
    except Exception as error:
        return _error(error)
