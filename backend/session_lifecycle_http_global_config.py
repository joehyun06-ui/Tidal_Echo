"""Default-off HTTP fixture boundary for the two fixed S prepare/execute seams."""

from dataclasses import dataclass
import hashlib
import hmac
import http.client
import json
import math
from pathlib import Path
import re
from urllib.parse import urlsplit

from fastapi import HTTPException
from fastapi.responses import JSONResponse

from . import provider_model_migration
from .session_lifecycle_codec import StorageError
from .session_lifecycle_command_bindings import ConfigAuthorizationError
from .session_lifecycle_commands import _id
from .session_lifecycle_config_writer import WriteReceipt
from .session_lifecycle_model_migration import ModelReceipt
from .session_lifecycle_private_global_config import (
    PrivateHistoryConfigUpdate,
    PrivateProviderModelMigration,
    _history_body,
    history_packet_access,
    migration_packet_access,
)
from .session_lifecycle_private_packets import (
    PacketAuthorizationError, PacketConflict, PacketReference, _created_at,
)

PROTOCOL_HEADER = 'x-gm02-protocol'
PROTOCOL = 'private-global-config-v1'
PHASE_HEADER = 'x-gm02-phase'
REQUEST_ID_HEADER = 'idempotency-key'
CREATED_AT_HEADER = 'x-gm02-created-at'
PACKET_SHA_HEADER = 'x-gm02-packet-sha'
INTERNAL_TOKEN_HEADER = 'x-api-loop-internal-token'
REFERENCE_SCHEMA = 'gm02-http-reference-v1'

HISTORY_MAX_BYTES = 4096
_RESPONSE_MAX_BYTES = 1024
_SHA = re.compile(r'[0-9a-f]{64}')
_SAFE_TOKEN = re.compile(r'[!-+\--~]{1,4096}')
_STATUS = {'invalid_request': 400, 'unauthorized': 401, 'conflict': 409,
           'uncertain_upstream': 502, 'unavailable': 503}
_CONFLICTS = {
    'stale config generation or identity', 'config authority changed outside the gate',
    'config authority changed during snapshot', 'unresolved config intent requires reconciliation',
    'original request packet unavailable', 'packet SHA mismatch', 'immutable packet request conflict',
    'packet scope or namespace mismatch', 'model CAS precondition failed', 'primary route identity changed',
    'request identity or digest conflict', 'invalid S packet contract or scope',
}
_INVALID = {'distinct model identifiers required', 'model identifier conflicts with private route data',
            'credential value forbidden', 'packet integer exceeds bounds'}
_STATES = {'committed', 'already_committed', 'absent'}


class CandidateError(Exception):
    pass


@dataclass(frozen=True)
class CandidateRequest:
    phase: str
    request_id: str
    created_at: str | None = None
    packet_sha: str | None = None


@dataclass(frozen=True)
class HistoryFixture:
    adapter: PrivateHistoryConfigUpdate
    principal: str
    auth_context: str

    def __post_init__(self):
        if type(self.adapter) is not PrivateHistoryConfigUpdate:
            raise TypeError('explicit private history adapter required')
        _id(self.principal)
        _id(self.auth_context)


@dataclass(frozen=True)
class MigrationFixture:
    adapter: PrivateProviderModelMigration
    principal: str
    auth_context: str

    def __post_init__(self):
        if type(self.adapter) is not PrivateProviderModelMigration:
            raise TypeError('explicit private migration adapter required')
        _id(self.principal)
        _id(self.auth_context)


def candidate_error(error):
    reason = error.args[0] if error.args and type(error.args[0]) is str else ''
    if type(error) is CandidateError:
        category = reason if reason in _STATUS else 'unavailable'
    elif isinstance(error, (ConfigAuthorizationError, PacketAuthorizationError)):
        category = 'unauthorized'
    elif isinstance(error, HTTPException):
        category = {400: 'invalid_request', 401: 'unauthorized', 403: 'unauthorized'}.get(
            error.status_code, 'unavailable')
    elif isinstance(error, PacketConflict) or (isinstance(error, StorageError) and reason in _CONFLICTS):
        category = 'conflict'
    elif isinstance(error, StorageError) and reason in _INVALID:
        category = 'invalid_request'
    elif isinstance(error, provider_model_migration.ProviderModelMigrationError):
        category = 'invalid_request' if error.category == provider_model_migration.INVALID_REQUEST else 'unavailable'
    else:
        category = 'unavailable'
    return JSONResponse({'ok': False, 'error': category}, status_code=_STATUS[category],
                        headers={'Cache-Control': 'no-store'})


def _one(headers, name, *, required=True):
    values = headers.getlist(name)
    if len(values) == 1:
        return values[0]
    if not values and not required:
        return None
    raise CandidateError('invalid_request')


def candidate_internal_token(internal_token):
    # A pre-T loop rejects the derived credential before it can reach its legacy writer.
    if type(internal_token) is not str or len(internal_token) < 32 or not _SAFE_TOKEN.fullmatch(internal_token):
        raise CandidateError('unavailable')
    return hmac.digest(internal_token.encode('ascii'), b'gm02t/internal-history/v1', hashlib.sha256).hex()


def authenticate_outer(request, check_auth):
    try:
        check_auth(request)
    except (HTTPException, TypeError):
        raise CandidateError('unauthorized') from None
    values = request.headers.getlist('authorization')
    if (len(values) != 1 or 'token' in request.query_params or not values[0].startswith('Bearer ')
            or not _SAFE_TOKEN.fullmatch(values[0][7:])):
        raise CandidateError('unauthorized')


def check_internal_shape(request):
    values = request.headers.getlist(INTERNAL_TOKEN_HEADER)
    if (len(values) != 1 or not _SHA.fullmatch(values[0])
            or 'authorization' in request.headers or 'token' in request.query_params):
        raise CandidateError('unauthorized')


def _contains_credential(value, credentials):
    return type(value) is str and any(secret and secret in value for secret in credentials)


def candidate_request(request, *, credentials):
    headers = request.headers
    if _one(headers, PROTOCOL_HEADER) != PROTOCOL:
        raise CandidateError('invalid_request')
    phase = _one(headers, PHASE_HEADER)
    if phase not in ('prepare', 'execute', 'recover'):
        raise CandidateError('invalid_request')
    request_id = _one(headers, REQUEST_ID_HEADER)
    created_at = _one(headers, CREATED_AT_HEADER, required=False)
    packet_sha = _one(headers, PACKET_SHA_HEADER, required=False)
    try:
        _id(request_id)
        if _contains_credential(request_id, credentials):
            raise CandidateError('invalid_request')
        if phase == 'prepare':
            if packet_sha is not None:
                raise CandidateError('invalid_request')
            _created_at(created_at)
        elif created_at is not None or packet_sha is None or not _SHA.fullmatch(packet_sha):
            raise CandidateError('invalid_request')
    except StorageError:
        raise CandidateError('invalid_request') from None
    return CandidateRequest(phase, request_id, created_at, packet_sha)


async def candidate_body(request, limit):
    headers = request.headers
    if _one(headers, 'content-encoding', required=False) not in (None, '', 'identity'):
        raise CandidateError('invalid_request')
    declared = _one(headers, 'content-length', required=False)
    if declared is not None and (len(declared) > 10 or not re.fullmatch(r'[0-9]+', declared)
                                 or int(declared) > limit or 'transfer-encoding' in headers):
        raise CandidateError('invalid_request')
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > limit:
            raise CandidateError('invalid_request')
        raw.extend(chunk)
    if declared is not None and len(raw) != int(declared):
        raise CandidateError('invalid_request')
    return bytes(raw)


def _reject_constant(_):
    raise ValueError('non-finite JSON number')


def _finite_float(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError('non-finite JSON number')
    return value


def _unique_object(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError('duplicate JSON key')
        result[name] = value
    return result


def _decode_json(raw):
    return json.loads(raw.decode('utf-8'), parse_constant=_reject_constant, parse_float=_finite_float,
                      object_pairs_hook=_unique_object)


def history_payload(raw, *, credentials):
    try:
        body = _history_body(_decode_json(raw))
        value = body['history_n']
        if _contains_credential(value if type(value) is str else str(value), credentials):
            raise CandidateError('invalid_request')
        return body
    except (ValueError, RecursionError):
        raise CandidateError('invalid_request') from None


def _model_payload(raw, credentials):
    try:
        model = provider_model_migration.validate_model_request(_decode_json(raw))
        if _contains_credential(model, credentials):
            raise CandidateError('invalid_request')
        return model
    except (ValueError, RecursionError, provider_model_migration.ProviderModelMigrationError):
        raise CandidateError('invalid_request') from None


def _identity(fixture, credentials):
    if fixture.principal in credentials or fixture.auth_context in credentials:
        raise CandidateError('unavailable')
    return {'principal': fixture.principal, 'auth_context': fixture.auth_context}


def _prepare_result(envelope, ref):
    if type(ref) is not PacketReference or ref.request_id != envelope.request_id:
        raise CandidateError('unavailable')
    return {'ok': True, 'schema': REFERENCE_SCHEMA, 'phase': 'prepared',
            'request_id': ref.request_id, 'packet_sha': ref.packet_sha}


def _command_result(envelope, result, *, history):
    if type(result) is WriteReceipt and result.request_id == envelope.request_id:
        state = result.state
        if state in ('reconcile_required', 'rejected', 'pending'):
            raise CandidateError('conflict')
    elif ((history and type(result) is dict)
          or (not history and type(result) is ModelReceipt and result.request_id == envelope.request_id)):
        state = 'committed'
    else:
        raise CandidateError('unavailable')
    if state not in _STATES:
        raise CandidateError('unavailable')
    return {'ok': True, 'phase': envelope.phase, 'request_id': envelope.request_id, 'state': state}


def run_history(fixture, envelope, raw, *, credentials):
    if type(fixture) is not HistoryFixture:
        raise CandidateError('unavailable')
    ids = _identity(fixture, credentials)
    adapter = fixture.adapter
    access = history_packet_access(adapter._bindings, request_id=envelope.request_id, **ids)
    if envelope.phase == 'prepare':
        ref = adapter.prepare(history_payload(raw, credentials=credentials), request_id=envelope.request_id,
                              created_at=envelope.created_at, access=access, retry=True, **ids)
        return _prepare_result(envelope, ref)
    ref = PacketReference(envelope.request_id, envelope.packet_sha)
    result = adapter.execute(ref, access=access, recover=envelope.phase == 'recover', **ids)
    return _command_result(envelope, result, history=True)


def run_migration(fixture, envelope, raw, *, credentials, config_path):
    if type(fixture) is not MigrationFixture:
        raise CandidateError('unavailable')
    ids = _identity(fixture, credentials)
    adapter = fixture.adapter
    if Path(config_path).absolute() != adapter._bindings.writer.path:
        raise CandidateError('unavailable')
    access = migration_packet_access(adapter._bindings, request_id=envelope.request_id, **ids)
    if envelope.phase == 'prepare':
        ref = adapter.prepare_current(request_id=envelope.request_id, model=_model_payload(raw, credentials),
                                      created_at=envelope.created_at, access=access, **ids)
        return _prepare_result(envelope, ref)
    ref = PacketReference(envelope.request_id, envelope.packet_sha)
    result = adapter.execute(ref, access=access, recover=envelope.phase == 'recover', **ids)
    return _command_result(envelope, result, history=False)


def _relay_response(status, result, envelope):
    if type(result) is not dict:
        raise CandidateError('uncertain_upstream')
    if status != 200:
        category = result.get('error')
        if (result.keys() == {'ok', 'error'} and result['ok'] is False
                and type(category) is str and _STATUS.get(category) == status):
            raise CandidateError(category)
        raise CandidateError('uncertain_upstream')
    if result.get('ok') is not True or result.get('request_id') != envelope.request_id:
        raise CandidateError('uncertain_upstream')
    if envelope.phase == 'prepare':
        value = result.get('packet_sha')
        if (result.keys() == {'ok', 'schema', 'phase', 'request_id', 'packet_sha'}
                and result['schema'] == REFERENCE_SCHEMA and result['phase'] == 'prepared'
                and type(value) is str and _SHA.fullmatch(value)):
            return result
    elif (result.keys() == {'ok', 'phase', 'request_id', 'state'} and result['phase'] == envelope.phase
          and type(result['state']) is str and result['state'] in _STATES):
        return result
    raise CandidateError('uncertain_upstream')


def relay_history(loop_origin, internal_token, envelope, raw):
    """One fixed loopback POST with only server-selected and validated protocol headers."""
    origin = urlsplit(loop_origin)
    if (origin.scheme != 'http' or origin.hostname != '127.0.0.1' or origin.username is not None
            or origin.path or origin.query or origin.fragment or origin.port is None):
        raise CandidateError('unavailable')
    headers = {INTERNAL_TOKEN_HEADER: candidate_internal_token(internal_token), PROTOCOL_HEADER: PROTOCOL,
               PHASE_HEADER: envelope.phase, REQUEST_ID_HEADER: envelope.request_id}
    if envelope.phase == 'prepare':
        headers[CREATED_AT_HEADER] = envelope.created_at
    else:
        headers[PACKET_SHA_HEADER] = envelope.packet_sha
    connection = http.client.HTTPConnection('127.0.0.1', origin.port, timeout=35)
    try:
        connection.request('POST', '/loop/config', body=raw, headers=headers)
        response = connection.getresponse()
        payload = response.read(_RESPONSE_MAX_BYTES + 1)
        if len(payload) > _RESPONSE_MAX_BYTES:
            raise CandidateError('uncertain_upstream')
        result = _decode_json(payload)
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        raise CandidateError('uncertain_upstream') from None
    finally:
        connection.close()
    return _relay_response(response.status, result, envelope)
