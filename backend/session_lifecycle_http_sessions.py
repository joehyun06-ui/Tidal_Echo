"""Explicit fixture-only HTTP ingress for Q fresh creation and R metadata drafts."""

from dataclasses import asdict, dataclass
import hmac
import http.client
from pathlib import Path
import re
from urllib.parse import quote, urlsplit

from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from . import session_lifecycle_http_global_config as wire
from .session_lifecycle_codec import StorageError, integer
from .session_lifecycle_command_bindings import check_lock_order
from .session_lifecycle_commands import _id
from .session_lifecycle_config_writer import WriteReceipt
from .session_lifecycle_private_create_delete import PrivateApiSessionCreate, create_packet_access
from .session_lifecycle_private_packets import PacketIngressBinding, PacketReference, _created_at
from .session_lifecycle_private_publish_metadata import (
    PrivateSessionMetadataSave, _check_fence, metadata_packet_access,
)
from .session_lifecycle_session_snapshot import MAX_SESSIONS
from .web_session_provider_authority import (
    WebSessionProviderAuthority, WebSessionProviderAuthorityError, _safe_session_id, _safe_title,
)

PROTOCOL = 'private-session-metadata-v1'
TARGET = 'x-gm02-target'
GENERATION = 'x-gm02-expected-generation'
SNAPSHOT_SHA = 'x-gm02-snapshot-sha'
METADATA_DIGEST = 'x-gm02-metadata-digest'
BASIS_SCHEMA = 'gm02-session-metadata-basis-v1'
REFERENCE_SCHEMA = wire.REFERENCE_SCHEMA
_METHODS = {'basis': 'GET', 'create': 'POST', 'patch': 'PATCH'}
_BODY_LIMIT = 4096
_BASIS_LIMIT = 512 * 1024
_STATES = {'committed', 'already_committed', 'absent'}
_CONFLICTS = {
    'packet ingress scope mismatch', 'stale metadata draft fence', 'stale creation generation or file identity',
    'stale creation metadata digest', 'stale session metadata generation or file identity',
    'stale session metadata digest', 'session topology or immutable metadata changed',
    'config session ID conflict', 'canonical session ID conflict', 'canonical namespace evidence changed',
    'native session ID conflict',
}


@dataclass(frozen=True)
class Fence:
    generation: int
    snapshot_sha: str
    metadata_digest: str | None


@dataclass(frozen=True)
class SessionRequest:
    phase: str
    target: str | None = None
    request_id: str | None = None
    created_at: str | None = None
    packet_sha: str | None = None
    fence: Fence | None = None


@dataclass(frozen=True)
class SessionFixture:
    create: PrivateApiSessionCreate
    metadata: PrivateSessionMetadataSave
    principal: str
    auth_context: str

    def __post_init__(self):
        if (type(self.create) is not PrivateApiSessionCreate or type(self.metadata) is not PrivateSessionMetadataSave
                or self.create._bindings is not self.metadata._bindings or self.create._lock is not self.metadata._lock
                or self.create._store is not self.metadata._store):
            raise TypeError('explicit Q and R fixtures with shared coordinator, lock and packet store required')
        _id(self.principal)
        _id(self.auth_context)


def candidate_internal_token(token):
    if type(token) is not str or len(token) < 32 or not wire._SAFE_TOKEN.fullmatch(token):
        raise wire.CandidateError('unavailable')
    return hmac.digest(token.encode('ascii'), b'gm02u/internal-session-metadata/v1', 'sha256').hex()


def candidate_error(error):
    if isinstance(error, StorageError) and error.args and type(error.args[0]) is str and error.args[0] in _CONFLICTS:
        error = wire.CandidateError('conflict')
    return wire.candidate_error(error)


def _target(value, credentials=()):
    _safe_session_id(value)
    _id(value)  # Q and PacketAccess use the tighter ConfigCommand ID bound.
    if wire._contains_credential(value, credentials):
        raise wire.CandidateError('invalid_request')
    return value


def _header_fence(generation, snapshot, digest):
    if (generation is None or not re.fullmatch(r'0|[1-9][0-9]{0,18}', generation)
            or snapshot is None or not wire._SHA.fullmatch(snapshot)
            or digest is not None and not wire._SHA.fullmatch(digest)):
        raise wire.CandidateError('invalid_request')
    return Fence(integer(int(generation)), snapshot, digest)


def parse(request, operation, path_target, credentials):
    headers = request.headers
    if request.method != _METHODS[operation] or wire._one(headers, wire.PROTOCOL_HEADER) != PROTOCOL:
        raise wire.CandidateError('invalid_request')
    phase = wire._one(headers, wire.PHASE_HEADER)
    target_header, rid, created, sha, gen, snapshot, digest = (
        wire._one(headers, name, required=False) for name in (
            TARGET, wire.REQUEST_ID_HEADER, wire.CREATED_AT_HEADER, wire.PACKET_SHA_HEADER,
            GENERATION, SNAPSHOT_SHA, METADATA_DIGEST,
        )
    )
    if operation == 'basis':
        if phase != 'basis' or any(value is not None for value in (target_header, rid, created, sha, gen, snapshot, digest)):
            raise wire.CandidateError('invalid_request')
        return SessionRequest(phase)
    try:
        if operation == 'patch' and target_header is not None:
            raise wire.CandidateError('invalid_request')
        target = _target(path_target if operation == 'patch' else target_header, credentials)
        _id(rid)
        if wire._contains_credential(rid, credentials):
            raise wire.CandidateError('invalid_request')
        fence = None
        if operation == 'patch' and phase == 'prepare':
            fence = _header_fence(gen, snapshot, digest)
        elif any(value is not None for value in (gen, snapshot, digest)):
            raise wire.CandidateError('invalid_request')
        if phase == 'prepare':
            if sha is not None:
                raise wire.CandidateError('invalid_request')
            _created_at(created)
        elif phase not in ('execute', 'recover') or created is not None or sha is None or not wire._SHA.fullmatch(sha):
            raise wire.CandidateError('invalid_request')
        return SessionRequest(phase, target, rid, created, sha, fence)
    except (StorageError, WebSessionProviderAuthorityError):
        raise wire.CandidateError('invalid_request') from None


def _payload(raw, operation, credentials):
    try:
        body = wire._decode_json(raw)
        if type(body) is not dict:
            raise wire.CandidateError('invalid_request')
        if operation == 'create' and body.keys() != {'title', 'activate'}:
            raise wire.CandidateError('invalid_request')
        if operation == 'patch' and body.keys() - {'title', 'pinned', 'active'}:
            raise wire.CandidateError('invalid_request')
        if 'title' in body:
            title = body['title']
            if type(title) is not str or wire._contains_credential(title, credentials):
                raise wire.CandidateError('invalid_request')
            title.encode('utf-8')
            _safe_title(title)
        if any(type(body[key]) is not bool for key in body.keys() & {'activate', 'pinned', 'active'}):
            raise wire.CandidateError('invalid_request')
        return body
    except (ValueError, RecursionError, WebSessionProviderAuthorityError):
        raise wire.CandidateError('invalid_request') from None


async def _read_body(request, operation, envelope, credentials):
    if 'transfer-encoding' in request.headers:
        raise wire.CandidateError('invalid_request')
    raw = await wire.candidate_body(request, _BODY_LIMIT if envelope.phase == 'prepare' else 0)
    body = _payload(raw, operation, credentials) if envelope.phase == 'prepare' else None
    return raw, body


def _basis_view(snapshot):
    return {'ok': True, 'schema': BASIS_SCHEMA, 'phase': 'basis', 'generation': snapshot.authority.generation,
            'snapshot_sha': snapshot.seal, 'metadata_digest': snapshot.digest,
            'stored_active_present': snapshot.stored_active_present, 'active_session': snapshot.derived_active,
            'rows': [asdict(row) for row in snapshot.rows]}


def _metadata_rows(snapshot, target, patch):
    row = next((row for row in snapshot.rows if row.id == target), None)
    if row is None or row.provider != 'api':
        raise wire.CandidateError('conflict')
    target_row = {'id': row.id, 'title': row.title, 'pinned': row.pinned}
    WebSessionProviderAuthority._patch_rows([target_row], target, patch)
    # F applies only explicitly present fields, including for other API and Codex rows.
    changed = {'id': target} | {name: target_row[name] for name in patch.keys() & {'title', 'pinned'}}
    return [changed if row.id == target else {'id': row.id} for row in snapshot.rows]


def _reference_result(envelope, reference):
    if type(reference) is not PacketReference or reference.request_id != envelope.request_id:
        raise wire.CandidateError('unavailable')
    return {'ok': True, 'schema': REFERENCE_SCHEMA, 'phase': 'prepared', 'request_id': envelope.request_id,
            'target': envelope.target, 'packet_sha': reference.packet_sha}


def _receipt_result(envelope, receipt):
    if type(receipt) is not WriteReceipt or receipt.request_id != envelope.request_id:
        raise wire.CandidateError('unavailable')
    if receipt.state in ('pending', 'rejected', 'reconcile_required'):
        raise wire.CandidateError('conflict')
    if receipt.state not in _STATES:
        raise wire.CandidateError('unavailable')
    return {'ok': True, 'phase': envelope.phase, 'request_id': envelope.request_id, 'target': envelope.target,
            'state': receipt.state}


def _prepare(fixture, operation, envelope, body, access, scope_sha, ids):
    bindings = fixture.create._bindings
    request_sha = bindings.context_digest(['gm02u-prepare-v1', scope_sha, envelope.request_id, envelope.created_at,
                                           asdict(envelope.fence) if envelope.fence else None, body])
    ingress = PacketIngressBinding(scope_sha, request_sha)
    common = dict(created_at=envelope.created_at, access=access, ingress=ingress, **ids)
    if operation == 'create':
        adapter = fixture.create
        retry = lambda: adapter.retry_ingress_prepare(envelope.target, **common)

        def prepare():
            return adapter.prepare(request_id=envelope.request_id, session_id=envelope.target,
                                   title=_safe_title(body['title']), activate=body['activate'], **common)
    else:
        adapter = fixture.metadata
        retry = lambda: adapter.retry_ingress_prepare(**common)

        def prepare():
            fence = envelope.fence
            snapshot = adapter.read_basis(**ids)
            _check_fence(snapshot, fence.generation, fence.snapshot_sha, fence.metadata_digest)
            rows = _metadata_rows(snapshot, envelope.target, body)
            return adapter.prepare(rows, request_id=envelope.request_id, expected_generation=fence.generation,
                                   expected_snapshot_sha=fence.snapshot_sha, expected_metadata_digest=fence.metadata_digest,
                                   active=envelope.target if body.get('active') is True else None, **common)

    check_lock_order()
    with fixture.create._lock:
        original = retry()
        if original is not None:
            return original
        try:
            return prepare()
        except StorageError:
            # A matching prepare in another process may have won before the second read or link.
            original = retry()
            if original is not None:
                return original
            raise


def run(fixture, operation, envelope, body, *, credentials, config_path, relay_db):
    if type(fixture) is not SessionFixture:
        raise wire.CandidateError('unavailable')
    ids = wire._identity(fixture, credentials)
    bindings = fixture.create._bindings
    if (Path(config_path).absolute() != bindings.writer.path or Path(relay_db).absolute() != bindings.writer.canonical):
        raise wire.CandidateError('unavailable')
    if operation == 'basis':
        return _basis_view(fixture.metadata.read_basis(**ids))
    if operation == 'create':
        access = create_packet_access(bindings, target=envelope.target, request_id=envelope.request_id, **ids)
    else:
        access = metadata_packet_access(bindings, request_id=envelope.request_id, **ids)
    scope_sha = bindings.context_digest(['gm02u-session-ingress-v1', operation, envelope.target, ids])
    if envelope.phase == 'prepare':
        return _reference_result(envelope, _prepare(fixture, operation, envelope, body, access, scope_sha, ids))
    ref = PacketReference(envelope.request_id, envelope.packet_sha)
    options = dict(access=access, recover=envelope.phase == 'recover', ingress_scope=scope_sha, **ids)
    if operation == 'create':
        receipt = fixture.create.execute(envelope.target, ref, **options)
    else:
        receipt = fixture.metadata.execute(ref, **options)
    return _receipt_result(envelope, receipt)


def _valid_basis(value):
    if value.keys() != {'ok', 'schema', 'phase', 'generation', 'snapshot_sha', 'metadata_digest',
                        'stored_active_present', 'active_session', 'rows'}:
        return False
    integer(value['generation'])
    if (value['schema'] != BASIS_SCHEMA or value['phase'] != 'basis'
            or type(value['stored_active_present']) is not bool or type(value['active_session']) is not str
            or any(type(value[key]) is not str or not wire._SHA.fullmatch(value[key])
                   for key in ('snapshot_sha', 'metadata_digest'))):
        return False
    rows = value['rows']
    if type(rows) is not list or len(rows) > MAX_SESSIONS:
        return False
    ids = set()
    for row in rows:
        if (type(row) is not dict or row.keys() != {'id', 'title', 'pinned', 'provider'}
                or type(row['title']) is not str or _safe_title(row['title']) != row['title']
                or type(row['pinned']) is not bool or row['provider'] not in ('api', 'codex')):
            return False
        ids.add(_safe_session_id(row['id']))
    return len(ids) == len(rows) and (value['active_session'] in ids if ids else value['active_session'] == '')


def _relay_response(status, value, envelope):
    if type(value) is dict and status == 200 and value.get('ok') is True:
        if envelope.phase == 'basis':
            if _valid_basis(value):
                return value
        elif value.get('target') == envelope.target and value.get('request_id') == envelope.request_id:
            if envelope.phase == 'prepare':
                sha = value.get('packet_sha')
                if (value.keys() == {'ok', 'schema', 'phase', 'request_id', 'target', 'packet_sha'}
                        and value['schema'] == REFERENCE_SCHEMA and value['phase'] == 'prepared'
                        and type(sha) is str and wire._SHA.fullmatch(sha)):
                    return value
            elif (value.keys() == {'ok', 'phase', 'request_id', 'target', 'state'}
                  and value['phase'] == envelope.phase and type(value['state']) is str and value['state'] in _STATES):
                return value
    elif type(value) is dict and value.keys() == {'ok', 'error'} and value['ok'] is False:
        category = value['error']
        if type(category) is str and wire._STATUS.get(category) == status:
            raise wire.CandidateError(category)
    raise wire.CandidateError('uncertain_upstream')


def relay_sessions(loop_origin, token, operation, envelope, raw):
    origin = urlsplit(loop_origin)
    if (origin.scheme != 'http' or origin.hostname != '127.0.0.1' or origin.username is not None
            or origin.path or origin.query or origin.fragment or origin.port is None):
        raise wire.CandidateError('unavailable')
    headers = {wire.INTERNAL_TOKEN_HEADER: token, wire.PROTOCOL_HEADER: PROTOCOL, wire.PHASE_HEADER: envelope.phase}
    path = '/loop/sessions'
    if operation == 'patch':
        path += '/' + quote(envelope.target, safe='')
    elif operation == 'create':
        headers[TARGET] = envelope.target
    if operation != 'basis':
        headers[wire.REQUEST_ID_HEADER] = envelope.request_id
        if envelope.phase == 'prepare':
            headers[wire.CREATED_AT_HEADER] = envelope.created_at
            if envelope.fence is not None:
                fence = envelope.fence
                headers[GENERATION] = str(fence.generation)
                headers[SNAPSHOT_SHA] = fence.snapshot_sha
                if fence.metadata_digest is not None:
                    headers[METADATA_DIGEST] = fence.metadata_digest
        else:
            headers[wire.PACKET_SHA_HEADER] = envelope.packet_sha
    limit = _BASIS_LIMIT if operation == 'basis' else wire._RESPONSE_MAX_BYTES
    connection = http.client.HTTPConnection('127.0.0.1', origin.port, timeout=35)
    try:
        connection.request(_METHODS[operation], path, body=raw, headers=headers)
        response = connection.getresponse()
        payload = response.read(limit + 1)
        if len(payload) > limit:
            raise wire.CandidateError('uncertain_upstream')
        return _relay_response(response.status, wire._decode_json(payload), envelope)
    except (OSError, http.client.HTTPException, ValueError, TypeError, RecursionError, WebSessionProviderAuthorityError):
        raise wire.CandidateError('uncertain_upstream') from None
    finally:
        connection.close()


async def outer(request, operation, path_target, *, check_auth, relay_secret, internal_token, loop_origin):
    try:
        wire.authenticate_outer(request, check_auth)
        token = candidate_internal_token(internal_token)
        credentials = (relay_secret, internal_token, token, wire.candidate_internal_token(internal_token))
        envelope = parse(request, operation, path_target, credentials)
        raw, _ = await _read_body(request, operation, envelope, credentials)
        result = await run_in_threadpool(relay_sessions, loop_origin(), token, operation, envelope, raw)
        return JSONResponse(result, headers={'Cache-Control': 'no-store'})
    except Exception as error:
        return candidate_error(error)


async def inner(request, operation, path_target, *, check_auth, relay_secret, internal_token, fixture,
                config_path, relay_db):
    try:
        token = candidate_internal_token(internal_token)
        try:
            check_auth(request, expected_token=token)
        except TypeError:
            raise wire.CandidateError('unauthorized') from None
        wire.check_internal_shape(request)
        credentials = (relay_secret, internal_token, token, wire.candidate_internal_token(internal_token))
        envelope = parse(request, operation, path_target, credentials)
        if fixture is None:
            raise wire.CandidateError('unavailable')
        _, body = await _read_body(request, operation, envelope, credentials)
        result = await run_in_threadpool(run, fixture, operation, envelope, body, credentials=credentials,
                                         config_path=config_path, relay_db=relay_db)
        return JSONResponse(result, headers={'Cache-Control': 'no-store'})
    except Exception as error:
        return candidate_error(error)
