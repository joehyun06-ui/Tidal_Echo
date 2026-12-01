"""Default-off GM-02Y relay and loop endpoints with a fixed secret resupply protocol."""

from dataclasses import dataclass
import hmac
import http.client
from urllib.parse import urlsplit

from fastapi import HTTPException
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from . import session_lifecycle_http_global_config as wire
from .session_lifecycle_codec import StorageError
from .session_lifecycle_commands import _id
from .session_lifecycle_config_writer import WriteReceipt
from .session_lifecycle_private_packets import PacketReference, _created_at
from .session_lifecycle_private_provider_config import (
    PrivateProviderApiConfig, ProviderConfigConflict, prepare_fields, provider_config_packet_access,
    replacement_material,
)


PROTOCOL_HEADER = wire.PROTOCOL_HEADER
PROTOCOL = 'private-provider-api-config-v1'
_PATH = '/loop/provider/api/config'
_BODY_LIMIT = 16384
_STATE_KEY = 'gm02_provider_api_config_http'


@dataclass(frozen=True)
class ProviderApiConfigHttpFixture:
    adapter: PrivateProviderApiConfig
    principal: str
    auth_context: str

    def __post_init__(self):
        if type(self.adapter) is not PrivateProviderApiConfig:
            raise TypeError('explicit private provider config adapter required')
        _id(self.principal)
        _id(self.auth_context)


def install(app, fixture):
    """Attach an explicitly authorized fixture to the serving loop application."""
    if type(fixture) is not ProviderApiConfigHttpFixture:
        raise TypeError('explicit Y HTTP fixture required')
    setattr(app.state, _STATE_KEY, fixture)


def candidate_internal_token(base):
    if type(base) is not str or len(base) < 32 or not wire._SAFE_TOKEN.fullmatch(base):
        raise wire.CandidateError('unavailable')
    return hmac.digest(base.encode('ascii'), b'gm02y/internal-provider-api-config/v1', 'sha256').hex()


def _envelope(request, credentials):
    headers = request.headers
    if wire._one(headers, PROTOCOL_HEADER) != PROTOCOL:
        raise wire.CandidateError('invalid_request')
    phase = wire._one(headers, wire.PHASE_HEADER)
    request_id = wire._one(headers, wire.REQUEST_ID_HEADER)
    created_at = wire._one(headers, wire.CREATED_AT_HEADER, required=False)
    packet_sha = wire._one(headers, wire.PACKET_SHA_HEADER, required=False)
    try:
        _id(request_id)
        if wire._contains_credential(request_id, credentials):
            raise wire.CandidateError('invalid_request')
        if phase == 'prepare':
            if packet_sha is not None:
                raise wire.CandidateError('invalid_request')
            _created_at(created_at)
        elif (phase not in ('execute', 'recover') or created_at is not None
              or packet_sha is None or not wire._SHA.fullmatch(packet_sha)):
            raise wire.CandidateError('invalid_request')
    except StorageError:
        raise wire.CandidateError('invalid_request') from None
    return wire.CandidateRequest(phase, request_id, created_at, packet_sha)


def _payload(envelope, raw, credentials):
    if not raw and envelope.phase != 'prepare':
        return None
    if envelope.phase == 'recover':
        raise wire.CandidateError('invalid_request')
    try:
        body = wire._decode_json(raw)
    except (ValueError, RecursionError):
        raise wire.CandidateError('invalid_request') from None
    if envelope.phase == 'prepare':
        url, model, _, material = prepare_fields(body)
        if any(wire._contains_credential(value, credentials) for value in (url, model, material)):
            raise wire.CandidateError('invalid_request')
        return body
    if type(body) is not dict or body.keys() != {'key'}:
        raise wire.CandidateError('invalid_request')
    material = replacement_material(body['key'])
    if wire._contains_credential(material, credentials):
        raise wire.CandidateError('invalid_request')
    return material


def _run(fixture, envelope, payload, *, credentials, legacy):
    if type(fixture) is not ProviderApiConfigHttpFixture or fixture.adapter._legacy is not legacy:
        raise wire.CandidateError('unavailable')
    adapter = fixture.adapter
    ids = wire._identity(fixture, credentials)
    # Report unavailable for an absent or disabled fixture before constructing access.
    adapter._namespace()
    access = provider_config_packet_access(adapter._bindings, request_id=envelope.request_id, **ids)
    if envelope.phase == 'prepare':
        ref = adapter.prepare(payload, request_id=envelope.request_id, access=access,
                              created_at=envelope.created_at, **ids)
        return wire._prepare_result(envelope, ref)
    receipt = adapter.execute(PacketReference(envelope.request_id, envelope.packet_sha), access=access,
                             material=payload, recover=envelope.phase == 'recover', **ids)
    if type(receipt) is not WriteReceipt:
        raise wire.CandidateError('unavailable')
    return wire._command_result(envelope, receipt, history=False)


def _error(error):
    if isinstance(error, HTTPException) and error.detail == 'provider_key_required':
        return JSONResponse({'ok': False, 'error': 'provider_key_required'}, status_code=400,
                            headers={'Cache-Control': 'no-store'})
    if isinstance(error, ProviderConfigConflict) or (isinstance(error, StorageError) and error.args in (
            ('packet ingress scope mismatch',), ('invalid Y packet contract',), ('invalid original Y ingress binding',))):
        error = wire.CandidateError('conflict')
    return wire.candidate_error(error)


def _relay(origin_url, token, envelope, raw):
    """One authenticated local POST with no redirect, retry, or body logging."""
    origin = urlsplit(origin_url)
    if (origin.scheme != 'http' or origin.hostname != '127.0.0.1' or origin.username is not None
            or origin.path or origin.query or origin.fragment or origin.port is None):
        raise wire.CandidateError('unavailable')
    headers = {wire.INTERNAL_TOKEN_HEADER: token, PROTOCOL_HEADER: PROTOCOL, wire.PHASE_HEADER: envelope.phase,
               wire.REQUEST_ID_HEADER: envelope.request_id}
    if envelope.phase == 'prepare':
        headers[wire.CREATED_AT_HEADER] = envelope.created_at
    else:
        headers[wire.PACKET_SHA_HEADER] = envelope.packet_sha
    connection = http.client.HTTPConnection('127.0.0.1', origin.port, timeout=35)
    try:
        connection.request('POST', _PATH, body=raw, headers=headers)
        response = connection.getresponse()
        payload = response.read(wire._RESPONSE_MAX_BYTES + 1)
        if len(payload) > wire._RESPONSE_MAX_BYTES:
            raise wire.CandidateError('uncertain_upstream')
        result = wire._decode_json(payload)
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        raise wire.CandidateError('uncertain_upstream') from None
    finally:
        connection.close()
    if response.status == 400 and result == {'ok': False, 'error': 'provider_key_required'}:
        raise HTTPException(status_code=400, detail='provider_key_required')
    return wire._relay_response(response.status, result, envelope)


async def outer(request, relay):
    try:
        wire.authenticate_outer(request, relay.check_auth)
        base = relay.API_LOOP_INTERNAL_TOKEN
        token = candidate_internal_token(base)
        credentials = (relay.SECRET, base, token)
        envelope = _envelope(request, credentials)
        raw = await wire.candidate_body(request, 0 if envelope.phase == 'recover' else _BODY_LIMIT)
        _payload(envelope, raw, credentials)
        result = await run_in_threadpool(_relay, relay.loop_base_url(), token, envelope, raw)
        return JSONResponse(result, headers={'Cache-Control': 'no-store'})
    except Exception as error:
        return _error(error)


async def inner(request, legacy):
    try:
        base = legacy.API_LOOP_INTERNAL_TOKEN
        token = candidate_internal_token(base)
        try:
            legacy.check_internal_auth(request, expected_token=token)
        except TypeError:
            raise wire.CandidateError('unauthorized') from None
        wire.check_internal_shape(request)
        credentials = (getattr(legacy, 'RELAY_SECRET', ''), base, token)
        envelope = _envelope(request, credentials)
        fixture = getattr(request.app.state, _STATE_KEY, None)
        if fixture is None:
            raise wire.CandidateError('unavailable')
        raw = await wire.candidate_body(request, 0 if envelope.phase == 'recover' else _BODY_LIMIT)
        payload = _payload(envelope, raw, credentials)
        result = await run_in_threadpool(_run, fixture, envelope, payload, credentials=credentials, legacy=legacy)
        return JSONResponse(result, headers={'Cache-Control': 'no-store'})
    except Exception as error:
        return _error(error)
