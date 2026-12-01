"""Fixture-only V ingress for plain API deletion and ordinary API branching."""

from dataclasses import dataclass
import hmac
import http.client
from pathlib import Path
from urllib.parse import quote, urlsplit
from uuid import UUID

from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from . import session_lifecycle_http_global_config as wire
from . import session_lifecycle_http_sessions as session_wire
from .session_lifecycle_codec import StorageError, integer
from .session_lifecycle_command_bindings import check_lock_order
from .session_lifecycle_commands import _id
from .session_lifecycle_config_writer import WriteReceipt
from .session_lifecycle_private_create_delete import PrivateApiSessionDelete, delete_packet_access
from .session_lifecycle_private_fork_selection import PrivateApiFork, branch_packet_access
from .session_lifecycle_private_packets import PacketIngressBinding, PacketReference, _created_at
from .web_session_provider_authority import WebSessionProviderAuthority

PROTOCOL_HEADER = wire.PROTOCOL_HEADER
PROTOCOL = 'private-session-structural-v1'
NEXT_ACTIVE = 'x-gm02-next-active'
_METHODS = {'delete': 'DELETE', 'fork': 'POST'}
_STATES = {'committed', 'already_committed', 'absent'}
_CONFLICTS = {
    'plain API deletion request required', 'plain API target evidence required', 'plain API target missing from snapshot',
    'last API session cannot be deleted', 'explicit next_active API session required',
    'next_active requires raw stored active target', 'stale deletion generation or identity',
    'stale deletion config metadata', 'deletion canonical snapshot changed', 'external attachment cleanup required',
    'unsupported target cleanup dependency', 'unsupported continuation relationship',
    'unsupported cross-session message relationship', 'unsupported canonical fork receipt',
    'canonical session ID conflict or ambiguous reference', 'ordinary API branch source required',
    'branch source has version or selection relationships', 'branch source has internal version metadata',
    'branch message boundary missing', 'branch source prefix or context changed', 'branch namespace changed',
    'stale branch title snapshot', 'branch target equals source',
}


@dataclass(frozen=True)
class StructuralRequest:
    phase: str
    request_id: str
    target: str
    source: str | None
    created_at: str | None
    packet_sha: str | None
    next_active: str | None


@dataclass(frozen=True)
class StructuralSessionFixture:
    delete: PrivateApiSessionDelete
    fork: PrivateApiFork
    principal: str
    auth_context: str

    def __post_init__(self):
        if type(self.delete) is not PrivateApiSessionDelete or type(self.fork) is not PrivateApiFork:
            raise TypeError('explicit Q delete and P branch adapters required')
        if (self.delete._bindings is not self.fork._bindings or self.delete._lock is not self.fork._lock
                or self.delete._store is not self.fork._store or self.delete._authority is not self.fork._authority
                or type(self.delete._authority) is not WebSessionProviderAuthority
                or self.delete._authority._historical_provider is not None
                or self.delete._db is None or self.fork._db is None
                or Path(self.delete._db) != Path(self.fork._db)):
            raise TypeError('shared non-native structural fixture resources required')
        _id(self.principal)
        _id(self.auth_context)


def candidate_internal_token(token):
    if type(token) is not str or len(token) < 32 or not wire._SAFE_TOKEN.fullmatch(token):
        raise wire.CandidateError('unavailable')
    return hmac.digest(token.encode('ascii'), b'gm02v/internal-session-structural/v1', 'sha256').hex()


def candidate_error(error):
    if isinstance(error, StorageError) and error.args and type(error.args[0]) is str and error.args[0] in _CONFLICTS:
        error = wire.CandidateError('conflict')
    return session_wire.candidate_error(error)


def parse(request, operation, path_id, credentials):
    headers = request.headers
    if (request.method != _METHODS[operation] or wire._one(headers, PROTOCOL_HEADER) != PROTOCOL
            or any(name in headers for name in
                   (session_wire.TARGET, session_wire.GENERATION, session_wire.SNAPSHOT_SHA, session_wire.METADATA_DIGEST))):
        raise wire.CandidateError('invalid_request')
    phase = wire._one(headers, wire.PHASE_HEADER)
    rid = wire._one(headers, wire.REQUEST_ID_HEADER)
    created = wire._one(headers, wire.CREATED_AT_HEADER, required=False)
    sha = wire._one(headers, wire.PACKET_SHA_HEADER, required=False)
    next_active = wire._one(headers, NEXT_ACTIVE, required=False)
    try:
        _id(rid)
        _id(path_id)
        if wire._contains_credential(rid, credentials) or wire._contains_credential(path_id, credentials):
            raise wire.CandidateError('invalid_request')
        if operation == 'fork':
            value = UUID(rid)
            if str(value) != rid:
                raise wire.CandidateError('invalid_request')
            source, target = path_id, 'api-fork-' + value.hex
        else:
            source, target = None, path_id
        if next_active is not None:
            if (operation != 'delete' or phase != 'prepare' or
                    wire._contains_credential(next_active, credentials)):
                raise wire.CandidateError('invalid_request')
            _id(next_active)
        if phase == 'prepare':
            if sha is not None:
                raise wire.CandidateError('invalid_request')
            _created_at(created)
        elif phase not in ('execute', 'recover') or created is not None or sha is None or not wire._SHA.fullmatch(sha):
            raise wire.CandidateError('invalid_request')
        return StructuralRequest(phase, rid, target, source, created, sha, next_active)
    except ValueError:
        raise wire.CandidateError('invalid_request') from None


async def read_body(request, operation, envelope):
    if 'transfer-encoding' in request.headers:
        raise wire.CandidateError('invalid_request')
    fork_prepare = operation == 'fork' and envelope.phase == 'prepare'
    raw = await wire.candidate_body(request, 1024 if fork_prepare else 0)
    if not fork_prepare:
        return raw, None
    try:
        body = wire._decode_json(raw)
        if type(body) is not dict or body.keys() != {'message_id'}:
            raise ValueError('invalid structural request')
        return raw, integer(body['message_id'], 1)
    except (ValueError, RecursionError):
        raise wire.CandidateError('invalid_request') from None


def _prepare(fixture, operation, envelope, message_id, access, scope, ids):
    common = dict(access=access, **ids)
    bindings = fixture.delete._bindings
    if operation == 'delete':
        adapter = fixture.delete
        request = [envelope.request_id, envelope.target, envelope.created_at, envelope.next_active]
        ingress = PacketIngressBinding(scope, bindings.context_digest(['gm02v-delete-prepare-v1', scope, request]))

        def retry():
            return adapter._retry_ingress_prepare(envelope.target, deleted_at=envelope.created_at,
                                                 ingress=ingress, **common)

        def prepare():
            return adapter.prepare(request_id=envelope.request_id, target=envelope.target, deleted_at=envelope.created_at,
                                   next_active=envelope.next_active, ingress=ingress, **common)
    else:
        adapter = fixture.fork
        request = [envelope.request_id, envelope.source, envelope.target, envelope.created_at, message_id, 'branch']
        ingress = PacketIngressBinding(scope, bindings.context_digest(['gm02v-fork-prepare-v1', scope, request]))

        def retry():
            return adapter._retry_ingress_prepare(envelope.source, envelope.target, created_at=envelope.created_at,
                                                 ingress=ingress, **common)

        def prepare():
            snapshot = adapter._read_source_metadata(**ids)
            row = next((row for row in snapshot.rows if row.id == envelope.source), None)
            if row is None or row.provider != 'api':
                raise wire.CandidateError('conflict')
            suffix = ' · 分支'
            title = row.title[:120 - len(suffix)] + suffix
            return adapter.prepare(source=envelope.source, target=envelope.target, request_id=envelope.request_id,
                                   message_id=message_id, title=title, created_at=envelope.created_at,
                                   expected_snapshot_sha=snapshot.seal, ingress=ingress, **common)

    check_lock_order()
    with fixture.delete._lock:
        original = retry()
        if original is not None:
            return original
        try:
            return prepare()
        except StorageError:
            # A concurrent matching prepare may have published before the stale read or link.
            original = retry()
            if original is not None:
                return original
            raise


def _scope_view(envelope):
    fields = {'request_id': envelope.request_id, 'target': envelope.target}
    if envelope.source is not None:
        fields['source'] = envelope.source
    return fields


def run(fixture, operation, envelope, message_id, *, credentials, config_path, relay_db):
    if type(fixture) is not StructuralSessionFixture:
        raise wire.CandidateError('unavailable')
    ids = wire._identity(fixture, credentials)
    bindings = fixture.delete._bindings
    if (Path(config_path).absolute() != bindings.writer.path or Path(relay_db).absolute() != bindings.writer.canonical):
        raise wire.CandidateError('unavailable')
    access_for = delete_packet_access if operation == 'delete' else branch_packet_access
    access = access_for(bindings, target=envelope.target, request_id=envelope.request_id, **ids)
    scope = bindings.context_digest(['gm02v-structural-ingress-v1', fixture.delete._store._namespace.binding,
                                     operation, envelope.source, envelope.target, ids])
    fields = _scope_view(envelope)
    if envelope.phase == 'prepare':
        ref = _prepare(fixture, operation, envelope, message_id, access, scope, ids)
        if type(ref) is not PacketReference or ref.request_id != envelope.request_id:
            raise wire.CandidateError('unavailable')
        return {'ok': True, 'schema': wire.REFERENCE_SCHEMA, 'phase': 'prepared', **fields,
                'packet_sha': ref.packet_sha}
    ref = PacketReference(envelope.request_id, envelope.packet_sha)
    options = dict(access=access, recover=envelope.phase == 'recover', ingress_scope=scope, **ids)
    if operation == 'delete':
        receipt = fixture.delete.execute(envelope.target, ref, upload_dir=None, codex_store=None, usage_ledger=None,
                                         **options)
    else:
        receipt = fixture.fork.execute(envelope.source, envelope.target, ref, **options)
    if type(receipt) is not WriteReceipt or receipt.request_id != envelope.request_id:
        raise wire.CandidateError('unavailable')
    if receipt.state in ('pending', 'rejected', 'reconcile_required'):
        raise wire.CandidateError('conflict')
    if receipt.state not in _STATES:
        raise wire.CandidateError('unavailable')
    return {'ok': True, 'phase': envelope.phase, **fields, 'state': receipt.state}


def _relay_response(status, value, envelope):
    if type(value) is dict and status == 200 and value.get('ok') is True:
        fields = _scope_view(envelope)
        if all(value.get(key) == field for key, field in fields.items()):
            base = fields.keys() | {'ok', 'phase'}
            if envelope.phase == 'prepare':
                sha = value.get('packet_sha')
                if (value.keys() == base | {'schema', 'packet_sha'} and value['schema'] == wire.REFERENCE_SCHEMA
                        and value['phase'] == 'prepared' and type(sha) is str and wire._SHA.fullmatch(sha)):
                    return value
            elif (value.keys() == base | {'state'} and value['phase'] == envelope.phase
                  and type(value['state']) is str and value['state'] in _STATES):
                return value
    elif type(value) is dict and value.keys() == {'ok', 'error'} and value['ok'] is False:
        category = value['error']
        if type(category) is str and wire._STATUS.get(category) == status:
            raise wire.CandidateError(category)
    raise wire.CandidateError('uncertain_upstream')


def relay_structural(loop_origin, token, operation, envelope, raw):
    origin = urlsplit(loop_origin)
    if (origin.scheme != 'http' or origin.hostname != '127.0.0.1' or origin.username is not None
            or origin.path or origin.query or origin.fragment or origin.port is None):
        raise wire.CandidateError('unavailable')
    headers = {wire.INTERNAL_TOKEN_HEADER: token, PROTOCOL_HEADER: PROTOCOL, wire.PHASE_HEADER: envelope.phase,
               wire.REQUEST_ID_HEADER: envelope.request_id}
    if envelope.phase == 'prepare':
        headers[wire.CREATED_AT_HEADER] = envelope.created_at
        if envelope.next_active is not None:
            headers[NEXT_ACTIVE] = envelope.next_active
    else:
        headers[wire.PACKET_SHA_HEADER] = envelope.packet_sha
    path = '/loop/sessions/' + quote(envelope.source or envelope.target, safe='')
    if operation == 'fork':
        path += '/fork'
    connection = http.client.HTTPConnection('127.0.0.1', origin.port, timeout=35)
    try:
        connection.request(_METHODS[operation], path, body=raw, headers=headers)
        response = connection.getresponse()
        payload = response.read(wire._RESPONSE_MAX_BYTES + 1)
        if len(payload) > wire._RESPONSE_MAX_BYTES:
            raise wire.CandidateError('uncertain_upstream')
        return _relay_response(response.status, wire._decode_json(payload), envelope)
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        raise wire.CandidateError('uncertain_upstream') from None
    finally:
        connection.close()


def _credentials(relay_secret, internal_token, token):
    return (relay_secret, internal_token, token, wire.candidate_internal_token(internal_token),
            session_wire.candidate_internal_token(internal_token))


async def outer(request, operation, path_id, *, relay):
    try:
        wire.authenticate_outer(request, relay.check_auth)
        token = candidate_internal_token(relay.API_LOOP_INTERNAL_TOKEN)
        credentials = _credentials(relay.SECRET, relay.API_LOOP_INTERNAL_TOKEN, token)
        envelope = parse(request, operation, path_id, credentials)
        raw, _ = await read_body(request, operation, envelope)
        result = await run_in_threadpool(relay_structural, relay.loop_base_url(), token, operation, envelope, raw)
        return JSONResponse(result, headers={'Cache-Control': 'no-store'})
    except Exception as error:
        return candidate_error(error)


async def inner(request, operation, path_id, *, legacy, get_fixture=None):
    try:
        token = candidate_internal_token(legacy.API_LOOP_INTERNAL_TOKEN)
        try:
            legacy.check_internal_auth(request, expected_token=token)
        except TypeError:
            raise wire.CandidateError('unauthorized') from None
        wire.check_internal_shape(request)
        credentials = _credentials(legacy.RELAY_SECRET, legacy.API_LOOP_INTERNAL_TOKEN, token)
        envelope = parse(request, operation, path_id, credentials)
        _, message_id = await read_body(request, operation, envelope)
        fixture = get_fixture() if get_fixture is not None else None
        result = await run_in_threadpool(run, fixture, operation, envelope, message_id, credentials=credentials,
                                         config_path=legacy.LOOP_CONFIG, relay_db=legacy.RELAY_DB)
        return JSONResponse(result, headers={'Cache-Control': 'no-store'})
    except Exception as error:
        return candidate_error(error)
