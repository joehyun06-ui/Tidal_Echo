"""Authenticated, default-off Z context candidate for the existing context routes."""

from dataclasses import dataclass
from datetime import datetime
import hmac
import http.client
from pathlib import Path
from urllib.parse import quote, urlsplit

from fastapi import HTTPException
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from . import session_lifecycle_http_global_config as wire
from . import web_session_context as context
from .session_lifecycle_codec import StorageError, integer, sha256
from .session_lifecycle_commands import _id
from .session_lifecycle_private_context import (
    BASIS_SCHEMA, ContextConflict, PrivateApiSessionContextSave, context_packet_access,
)
from .session_lifecycle_private_packets import PacketReference, _created_at
from .web_session_provider_authority import _safe_session_id, WebSessionProviderAuthorityError


PROTOCOL_HEADER = wire.PROTOCOL_HEADER
PROTOCOL = 'private-session-context-v1'
CONTEXT_SHA = 'x-gm02-context-sha'
_LIMIT = 32768
_STATE = 'gm02_session_context_http'


@dataclass(frozen=True)
class SessionContextHttpFixture:
    adapter: PrivateApiSessionContextSave
    principal: str
    auth_context: str

    def __post_init__(self):
        if type(self.adapter) is not PrivateApiSessionContextSave:
            raise TypeError('explicit context adapter required')
        _id(self.principal)
        _id(self.auth_context)


def install(app, fixture):
    if type(fixture) is not SessionContextHttpFixture:
        raise TypeError('explicit Z HTTP fixture required')
    setattr(app.state, _STATE, fixture)


def candidate_internal_token(base):
    if type(base) is not str or len(base) < 32 or not wire._SAFE_TOKEN.fullmatch(base):
        raise wire.CandidateError('unavailable')
    return hmac.digest(base.encode('ascii'), b'gm02z/internal-session-context/v1', 'sha256').hex()


def _envelope(request, session_id, credentials):
    headers = request.headers
    if wire._one(headers, PROTOCOL_HEADER) != PROTOCOL:
        raise wire.CandidateError('invalid_request')
    phase = wire._one(headers, wire.PHASE_HEADER)
    rid = wire._one(headers, wire.REQUEST_ID_HEADER, required=False)
    created = wire._one(headers, wire.CREATED_AT_HEADER, required=False)
    packet = wire._one(headers, wire.PACKET_SHA_HEADER, required=False)
    source = wire._one(headers, CONTEXT_SHA, required=False)
    try:
        _safe_session_id(session_id)
        if any(wire._contains_credential(value, credentials) for value in (session_id, rid)):
            raise wire.CandidateError('invalid_request')
        if request.method == 'GET' and phase == 'basis':
            if any(value is not None for value in (rid, created, packet, source)):
                raise wire.CandidateError('invalid_request')
        elif request.method == 'PATCH' and phase in ('prepare', 'execute', 'recover'):
            _id(rid)
            if phase == 'prepare' and packet is None:
                _created_at(created)
                sha256(source)
            elif phase in ('execute', 'recover') and source is None and created is None:
                sha256(packet)
            else:
                raise wire.CandidateError('invalid_request')
        else:
            raise wire.CandidateError('invalid_request')
    except (StorageError, WebSessionProviderAuthorityError):
        raise wire.CandidateError('invalid_request') from None
    return wire.CandidateRequest(phase, rid, created, packet), source


def _payload(raw, credentials):
    try:
        revision, config = context.validate_save(wire._decode_json(raw))
        integer(revision + 1, 1)
        if any(wire._contains_credential(value, credentials) for value in config.values()):
            raise wire.CandidateError('invalid_request')
        return dict(revision=revision, config=config)
    except (ValueError, RecursionError):
        raise wire.CandidateError('invalid_request') from None


def _run(fixture, legacy, integration, session_id, envelope, source, payload, credentials):
    if type(fixture) is not SessionContextHttpFixture:
        raise wire.CandidateError('unavailable')
    adapter = fixture.adapter
    if (adapter._authority is not integration.session_authority or adapter._lock is not integration._session_lock
            or adapter._db != Path(legacy.RELAY_DB)):
        raise wire.CandidateError('unavailable')
    ids = wire._identity(fixture, credentials)
    adapter._namespace()
    if envelope.phase == 'basis':
        result = adapter.basis(session_id)
        if any(wire._contains_credential(value, credentials) for value in result['config'].values()):
            raise wire.CandidateError('unavailable')
        return result
    access = context_packet_access(adapter._bindings, session_id, request_id=envelope.request_id, **ids)
    if envelope.phase == 'prepare':
        ref = adapter.prepare(session_id, payload, source, request_id=envelope.request_id,
                              created_at=envelope.created_at, access=access, **ids)
        return wire._prepare_result(envelope, ref)
    receipt = adapter.execute(session_id, PacketReference(envelope.request_id, envelope.packet_sha),
                              access=access, recover=envelope.phase == 'recover', **ids)
    return dict(ok=True, phase=envelope.phase, request_id=envelope.request_id, state=receipt.state,
                revision=receipt.revision, updated_at=receipt.updated_at)


def _response(status, result, envelope, session_id):
    if status != 200 or envelope.phase == 'prepare':
        return wire._relay_response(status, result, envelope)
    try:
        if type(result) is not dict or result.get('ok') is not True:
            raise ValueError
        if envelope.phase == 'basis':
            if (result.keys() != {'ok', 'schema', 'session_id', 'root_id', 'revision', 'updated_at', 'config', 'state_sha'}
                    or result['schema'] != BASIS_SCHEMA or result['session_id'] != session_id):
                raise ValueError
            _safe_session_id(result['root_id'])
            integer(result['revision'])
            sha256(result['state_sha'])
            if context.validate(result['config']) != result['config']:
                raise ValueError
        else:
            if (result.keys() != {'ok', 'phase', 'request_id', 'state', 'revision', 'updated_at'}
                    or result['phase'] != envelope.phase or result['request_id'] != envelope.request_id
                    or result['state'] not in wire._STATES):
                raise ValueError
            if result['state'] == 'absent':
                if result['revision'] is not None or result['updated_at'] is not None:
                    raise ValueError
            else:
                integer(result['revision'], 1)
                if datetime.fromisoformat(result['updated_at']).utcoffset().total_seconds() != 0:
                    raise ValueError
        if result['updated_at'] is not None and type(result['updated_at']) is not str:
            raise ValueError
    except (ValueError, TypeError, AttributeError, WebSessionProviderAuthorityError):
        raise wire.CandidateError('uncertain_upstream') from None
    return result


def _relay(origin_url, token, session_id, envelope, source, raw):
    origin = urlsplit(origin_url)
    if (origin.scheme != 'http' or origin.hostname != '127.0.0.1' or origin.username is not None
            or origin.path or origin.query or origin.fragment or origin.port is None):
        raise wire.CandidateError('unavailable')
    headers = {wire.INTERNAL_TOKEN_HEADER: token, PROTOCOL_HEADER: PROTOCOL, wire.PHASE_HEADER: envelope.phase}
    if envelope.phase != 'basis':
        headers[wire.REQUEST_ID_HEADER] = envelope.request_id
        if envelope.phase == 'prepare':
            headers[wire.CREATED_AT_HEADER] = envelope.created_at
            headers[CONTEXT_SHA] = source
        else:
            headers[wire.PACKET_SHA_HEADER] = envelope.packet_sha
    connection = http.client.HTTPConnection('127.0.0.1', origin.port, timeout=35)
    try:
        connection.request('GET' if envelope.phase == 'basis' else 'PATCH',
                           '/loop/sessions/' + quote(session_id, safe='') + '/context', body=raw, headers=headers)
        response = connection.getresponse()
        data = response.read(_LIMIT + 1)
        if len(data) > _LIMIT:
            raise wire.CandidateError('uncertain_upstream')
        result = wire._decode_json(data)
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        raise wire.CandidateError('uncertain_upstream') from None
    finally:
        connection.close()
    return _response(response.status, result, envelope, session_id)


def _error(error):
    if isinstance(error, ContextConflict) or (isinstance(error, StorageError)
                                            and error.args == ('packet ingress scope mismatch',)):
        error = wire.CandidateError('conflict')
    return wire.candidate_error(error)


async def outer(request, relay, session_id):
    try:
        wire.authenticate_outer(request, relay.check_auth)
        base = relay.API_LOOP_INTERNAL_TOKEN
        token = candidate_internal_token(base)
        credentials = (relay.SECRET, base, token)
        envelope, source = _envelope(request, session_id, credentials)
        raw = await wire.candidate_body(request, _LIMIT if envelope.phase == 'prepare' else 0)
        if envelope.phase == 'prepare':
            _payload(raw, credentials)
        result = await run_in_threadpool(_relay, relay.loop_base_url(), token, session_id, envelope, source, raw)
        return JSONResponse(result, headers={'Cache-Control': 'no-store'})
    except Exception as error:
        return _error(error)


async def inner(request, legacy, integration, session_id):
    try:
        base = legacy.API_LOOP_INTERNAL_TOKEN
        token = candidate_internal_token(base)
        try:
            legacy.check_internal_auth(request, expected_token=token)
        except TypeError:
            raise wire.CandidateError('unauthorized') from None
        wire.check_internal_shape(request)
        credentials = (getattr(legacy, 'RELAY_SECRET', ''), base, token)
        envelope, source = _envelope(request, session_id, credentials)
        fixture = getattr(request.app.state, _STATE, None)
        if fixture is None:
            raise wire.CandidateError('unavailable')
        raw = await wire.candidate_body(request, _LIMIT if envelope.phase == 'prepare' else 0)
        payload = _payload(raw, credentials) if envelope.phase == 'prepare' else None
        result = await run_in_threadpool(_run, fixture, legacy, integration, session_id, envelope,
                                         source, payload, credentials)
        return JSONResponse(result, headers={'Cache-Control': 'no-store'})
    except Exception as error:
        return _error(error)
