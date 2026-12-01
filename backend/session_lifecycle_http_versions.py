"""Explicit W HTTP ingress for the existing O, P/J and N version packets."""

from dataclasses import dataclass, replace
import hmac
import http.client
from pathlib import Path
from urllib.parse import quote, urlsplit
from uuid import UUID

from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from . import session_lifecycle_http_global_config as wire
from . import session_lifecycle_http_sessions as session_wire
from . import session_lifecycle_http_structural_sessions as structural
from .session_lifecycle_api_group_delete import ApiVersionGroupDeletionReceipt
from .session_lifecycle_api_versions import ApiVersionCreationAllocation
from .session_lifecycle_codec import StorageError, check, integer
from .session_lifecycle_command_bindings import check_lock_order
from .session_lifecycle_commands import _id
from .session_lifecycle_config_writer import WriteReceipt
from .session_lifecycle_private_fork_selection import PrivateVersionSelection, selection_packet_access
from .session_lifecycle_private_group_delete import PrivateApiGroupDelete, group_delete_packet_access
from .session_lifecycle_private_packets import PacketIngressBinding, PacketReference, _created_at
from .session_lifecycle_private_version_create import PrivateApiVersionCreate, version_create_packet_access
from .session_lifecycle_session_snapshot import SessionMetadataRow, inspect_metadata, require_access
from .session_lifecycle_version_selection import EDGES, ApiVersionSelectionReceipt, _canonical_reads, _schemas
from .web_session_provider_authority import WebSessionProviderAuthority

PROTOCOL_HEADER = wire.PROTOCOL_HEADER
PROTOCOL = 'private-api-versions-v1'
FALLBACK_HEADER = 'x-gm02-fallback-session'
VERSION_HEADER = 'x-gm02-version-id'
_METHODS = {'create': 'POST', 'selection': 'POST', 'group-delete': 'DELETE'}
_STATES = {'committed', 'already_committed', 'absent'}
_CONFLICTS = {
    'closed member or unsupported group task/tool state', 'group API job is unsettled',
    'explicit visible API fallback required', 'fallback requires stored active group member',
    'group requires an external visible API survivor', 'group requires published API members',
    'version group requires published API sessions', 'version target config conflict', 'version proof already exists',
    'version group cannot accept another alternative', 'version source has an independent context',
    'version source has no proven logical root', 'published version group unavailable or too large',
    'selection target is outside the version group', 'cross-root or root-as-version edge',
    'missing version parent or cycle', 'invalid version edge', 'invalid stored version selection',
    'invalid version point role or message', 'version prompt missing', 'version prompt attachment resend unavailable',
    'stale stored version selection', 'stale version selection snapshot', 'stale version creation snapshot',
    'stale version HTTP source metadata', 'stale version creation authority', 'invalid fixed API version allocation',
    'invalid version source root evidence', 'version create packet allocation mismatch',
    'selection packet root or target mismatch', 'unintegrated group message ingress',
    'unsupported group external message relationship',
}


@dataclass(frozen=True)
class VersionRequest:
    phase: str
    request_id: str
    path_id: str
    target: str | None
    created_at: str | None
    packet_sha: str | None
    fallback: str | None
    message_id: int | None = None
    mode: str | None = None


@dataclass(frozen=True)
class VersionHttpFixture:
    create: PrivateApiVersionCreate
    selection: PrivateVersionSelection
    delete: PrivateApiGroupDelete
    principal: str
    auth_context: str

    def __post_init__(self):
        if (type(self.create) is not PrivateApiVersionCreate or type(self.selection) is not PrivateVersionSelection
                or type(self.delete) is not PrivateApiGroupDelete):
            raise TypeError('explicit O, J and N adapters required')
        for adapter, lock, database in ((self.selection, self.selection._lock, self.selection._db),
                                        (self.delete, self.delete._session_lock, self.delete._relay_db)):
            if (adapter._bindings is not self.create._bindings or adapter._store is not self.create._store
                    or adapter._authority is not self.create._authority or lock is not self.create._session_lock
                    or database is None or self.create._relay_db is None
                    or Path(database) != Path(self.create._relay_db)):
                raise TypeError('shared canonical versions fixture resources required')
        authority = self.create._authority
        if type(authority) is not WebSessionProviderAuthority or authority._historical_provider is not None:
            raise TypeError('explicit non-native version authority required')
        _id(self.principal)
        _id(self.auth_context)


def candidate_internal_token(token):
    if type(token) is not str or len(token) < 32 or not wire._SAFE_TOKEN.fullmatch(token):
        raise wire.CandidateError('unavailable')
    return hmac.digest(token.encode('ascii'), b'gm02w/internal-api-versions/v1', 'sha256').hex()


def candidate_error(error):
    if isinstance(error, StorageError) and error.args and type(error.args[0]) is str and error.args[0] in _CONFLICTS:
        error = wire.CandidateError('conflict')
    return structural.candidate_error(error)


def _identifier(value, credentials):
    _id(value)
    if wire._contains_credential(value, credentials):
        raise wire.CandidateError('invalid_request')
    return value


def parse(request, operation, path_id, credentials):
    headers = request.headers
    if (request.method != _METHODS[operation] or wire._one(headers, PROTOCOL_HEADER) != PROTOCOL
            or any(name in headers for name in (session_wire.TARGET, session_wire.GENERATION,
                   session_wire.SNAPSHOT_SHA, session_wire.METADATA_DIGEST, structural.NEXT_ACTIVE))):
        raise wire.CandidateError('invalid_request')
    phase = wire._one(headers, wire.PHASE_HEADER)
    try:
        rid = _identifier(wire._one(headers, wire.REQUEST_ID_HEADER), credentials)
        path_id = _identifier(path_id, credentials)
        created = wire._one(headers, wire.CREATED_AT_HEADER, required=False)
        sha = wire._one(headers, wire.PACKET_SHA_HEADER, required=False)
        fallback = wire._one(headers, FALLBACK_HEADER, required=False)
        target = wire._one(headers, VERSION_HEADER, required=False)
        if (fallback is not None and (operation != 'group-delete' or phase != 'prepare')
                or target is not None and (operation != 'selection' or phase == 'prepare')):
            raise wire.CandidateError('invalid_request')
        if fallback is not None:
            _identifier(fallback, credentials)
        if phase == 'prepare':
            if sha is not None:
                raise wire.CandidateError('invalid_request')
            _created_at(created)
        elif phase not in ('execute', 'recover') or created is not None or sha is None or not wire._SHA.fullmatch(sha):
            raise wire.CandidateError('invalid_request')
        elif operation == 'selection':
            _identifier(target, credentials)
        if operation == 'create':
            uid = UUID(rid)
            if str(uid) != rid:
                raise wire.CandidateError('invalid_request')
            target = 'api-fork-' + uid.hex
        return VersionRequest(phase, rid, path_id, target, created, sha, fallback)
    except ValueError:
        raise wire.CandidateError('invalid_request') from None


async def read_body(request, operation, envelope, credentials):
    if 'transfer-encoding' in request.headers:
        raise wire.CandidateError('invalid_request')
    preparing_json = envelope.phase == 'prepare' and operation != 'group-delete'
    raw = await wire.candidate_body(request, 1024 if preparing_json else 0)
    if not preparing_json:
        return raw, envelope
    try:
        body = wire._decode_json(raw)
        if type(body) is dict:
            if operation == 'selection' and body.keys() == {'version_id'}:
                return raw, replace(envelope, target=_identifier(body['version_id'], credentials))
            if (operation == 'create' and body.keys() == {'message_id', 'mode'}
                    and body['mode'] in ('edit', 'regenerate')):
                return raw, replace(envelope, message_id=integer(body['message_id'], 1), mode=body['mode'])
    except (ValueError, RecursionError):
        pass
    raise wire.CandidateError('invalid_request')


def _creation_basis(adapter, source, ids):
    """Read only the source row and logical-root hint. K validates the full graph independently."""
    adapter._resources()
    bindings = adapter._bindings

    def authorize():
        require_access(adapter._guard, 'api-version-creation', ids['principal'], ids['auth_context'],
                       'source-read', SessionMetadataRow(source, '', False, 'api'))

    def observe(head, config, conn):
        with _canonical_reads(conn):
            rows, *_ = inspect_metadata(config, bindings, None)
            row = next((row for row in rows if row.id == source), None)
            if row is None or row.provider != 'api':
                raise wire.CandidateError('conflict')
            _, absent, _ = _schemas(conn, allow_missing_versions=True)
            matches = [] if EDGES in absent else conn.execute(
                f'SELECT version_id,root_id FROM main.{EDGES} WHERE trim(version_id)=? LIMIT 2', (source,),
            ).fetchall()
            check(not matches or (len(matches) == 1 and matches[0][0] == source and matches[0][1] != source),
                  'invalid version source root evidence')
            return head, _id(matches[0][1]) if matches else source, row.title

    return bindings.writer.read_clean(authorize, observe, with_connection=True)


def _prepare(fixture, operation, envelope, access, scope, ids):
    bindings = fixture.create._bindings
    request = [envelope.request_id, envelope.created_at, envelope.fallback, envelope.message_id, envelope.mode]
    ingress = PacketIngressBinding(scope, bindings.context_digest(['gm02w-original-request-v1', scope, request]))
    options = dict(access=access, ingress=ingress, **ids)
    path_id, target, created_at = envelope.path_id, envelope.target, envelope.created_at
    if operation == 'create':
        adapter = fixture.create

        def retry():
            return adapter._retry_ingress_prepare(path_id, created_at=created_at, **options)

        def prepare():
            head, root, title = _creation_basis(adapter, path_id, ids)
            suffix = ' · 编辑' if envelope.mode == 'edit' else ' · 新回答'
            allocation = ApiVersionCreationAllocation(
                request_id=envelope.request_id, root=root, source=path_id, message_id=envelope.message_id,
                mode=envelope.mode, target=target, title=title[:120 - len(suffix)] + suffix, created_at=created_at,
                select=True, **ids,
            )
            return adapter.prepare(allocation, access=access, ingress=ingress, expected_authority=head)
    elif operation == 'selection':
        adapter = fixture.selection

        def retry():
            return adapter._retry_ingress_prepare(path_id, target, created_at=created_at, **options)

        def prepare():
            return adapter.prepare(path_id, target, request_id=envelope.request_id, created_at=created_at, **options)
    else:
        adapter = fixture.delete

        def retry():
            return adapter._retry_ingress_prepare(path_id, deleted_at=created_at, **options)

        def prepare():
            return adapter.prepare(root=path_id, request_id=envelope.request_id, deleted_at=created_at,
                                   fallback_session_id=envelope.fallback, **options)

    check_lock_order()
    with fixture.create._session_lock:
        original = retry()
        if original is not None:
            return original
        try:
            return prepare()
        except StorageError:
            # A matching peer prepare can win the immutable slot during a fresh observation.
            original = retry()
            if original is not None:
                return original
            raise


def _view(operation, envelope):
    fields = {'request_id': envelope.request_id}
    if operation == 'create':
        return fields | {'source': envelope.path_id, 'target': envelope.target}
    if operation == 'selection':
        return fields | {'root': envelope.path_id, 'version_id': envelope.target}
    return fields | {'root': envelope.path_id}


def run(fixture, operation, envelope, *, credentials, config_path, relay_db):
    if type(fixture) is not VersionHttpFixture:
        raise wire.CandidateError('unavailable')
    ids = wire._identity(fixture, credentials)
    bindings = fixture.create._bindings
    if (Path(config_path).absolute() != bindings.writer.path or Path(relay_db).absolute() != bindings.writer.canonical):
        raise wire.CandidateError('unavailable')
    fields = _view(operation, envelope)
    access_args = dict(request_id=envelope.request_id, **ids)
    if operation == 'create':
        access = version_create_packet_access(bindings, target=envelope.target, **access_args)
    elif operation == 'selection':
        access = selection_packet_access(bindings, root=envelope.path_id, **access_args)
    else:
        access = group_delete_packet_access(bindings, root=envelope.path_id, **access_args)
    scope = bindings.context_digest(['gm02w-version-ingress-v1', fixture.create._store._namespace.binding,
                                     operation, envelope.path_id, envelope.target, ids])
    if envelope.phase == 'prepare':
        ref = _prepare(fixture, operation, envelope, access, scope, ids)
        if type(ref) is not PacketReference or ref.request_id != envelope.request_id:
            raise wire.CandidateError('unavailable')
        return {'ok': True, 'schema': wire.REFERENCE_SCHEMA, 'phase': 'prepared', **fields,
                'packet_sha': ref.packet_sha}
    ref = PacketReference(envelope.request_id, envelope.packet_sha)
    options = dict(access=access, recover=envelope.phase == 'recover', ingress_scope=scope, **ids)
    if operation == 'create':
        receipt = fixture.create.execute(None, envelope.target, ref, source=envelope.path_id, **options)
        expected_type = WriteReceipt
    elif operation == 'selection':
        receipt = fixture.selection.execute(envelope.path_id, envelope.target, ref, **options)
        expected_type = ApiVersionSelectionReceipt
    else:
        receipt = fixture.delete.execute(envelope.path_id, ref, **options)
        expected_type = ApiVersionGroupDeletionReceipt
    if type(receipt) is not expected_type or receipt.request_id != envelope.request_id:
        raise wire.CandidateError('unavailable')
    if receipt.state in ('pending', 'rejected', 'reconcile_required'):
        raise wire.CandidateError('conflict')
    if receipt.state not in _STATES:
        raise wire.CandidateError('unavailable')
    return {'ok': True, 'phase': envelope.phase, **fields, 'state': receipt.state}


def _relay_response(status, value, operation, envelope):
    if type(value) is dict and status == 200 and value.get('ok') is True:
        fields = _view(operation, envelope)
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


def relay_versions(loop_origin, token, operation, envelope, raw):
    origin = urlsplit(loop_origin)
    if (origin.scheme != 'http' or origin.hostname != '127.0.0.1' or origin.username is not None
            or origin.path or origin.query or origin.fragment or origin.port is None):
        raise wire.CandidateError('unavailable')
    headers = {wire.INTERNAL_TOKEN_HEADER: token, PROTOCOL_HEADER: PROTOCOL, wire.PHASE_HEADER: envelope.phase,
               wire.REQUEST_ID_HEADER: envelope.request_id}
    if envelope.phase == 'prepare':
        headers[wire.CREATED_AT_HEADER] = envelope.created_at
        if envelope.fallback is not None:
            headers[FALLBACK_HEADER] = envelope.fallback
    else:
        headers[wire.PACKET_SHA_HEADER] = envelope.packet_sha
        if operation == 'selection':
            headers[VERSION_HEADER] = envelope.target
    key = quote(envelope.path_id, safe='')
    path = {'create': f'/loop/sessions/{key}/versions', 'selection': f'/loop/sessions/{key}/version-selection',
            'group-delete': f'/loop/conversations/{key}'}[operation]
    connection = http.client.HTTPConnection('127.0.0.1', origin.port, timeout=35)
    try:
        connection.request(_METHODS[operation], path, body=raw, headers=headers)
        response = connection.getresponse()
        payload = response.read(wire._RESPONSE_MAX_BYTES + 1)
        if len(payload) > wire._RESPONSE_MAX_BYTES:
            raise wire.CandidateError('uncertain_upstream')
        return _relay_response(response.status, wire._decode_json(payload), operation, envelope)
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        raise wire.CandidateError('uncertain_upstream') from None
    finally:
        connection.close()


def _credentials(relay_secret, internal_token, token):
    return (*structural._credentials(relay_secret, internal_token, structural.candidate_internal_token(internal_token)),
            token)


async def outer(request, operation, path_id, *, relay):
    try:
        wire.authenticate_outer(request, relay.check_auth)
        token = candidate_internal_token(relay.API_LOOP_INTERNAL_TOKEN)
        credentials = _credentials(relay.SECRET, relay.API_LOOP_INTERNAL_TOKEN, token)
        envelope = parse(request, operation, path_id, credentials)
        raw, envelope = await read_body(request, operation, envelope, credentials)
        result = await run_in_threadpool(relay_versions, relay.loop_base_url(), token, operation, envelope, raw)
        return JSONResponse(result, headers={'Cache-Control': 'no-store'})
    except Exception as error:
        return candidate_error(error)


async def inner(request, operation, path_id, *, legacy, get_fixture):
    try:
        token = candidate_internal_token(legacy.API_LOOP_INTERNAL_TOKEN)
        try:
            legacy.check_internal_auth(request, expected_token=token)
        except TypeError:
            raise wire.CandidateError('unauthorized') from None
        wire.check_internal_shape(request)
        credentials = _credentials(legacy.RELAY_SECRET, legacy.API_LOOP_INTERNAL_TOKEN, token)
        envelope = parse(request, operation, path_id, credentials)
        _, envelope = await read_body(request, operation, envelope, credentials)
        result = await run_in_threadpool(run, get_fixture(), operation, envelope, credentials=credentials,
                                         config_path=legacy.LOOP_CONFIG, relay_db=legacy.RELAY_DB)
        return JSONResponse(result, headers={'Cache-Control': 'no-store'})
    except Exception as error:
        return candidate_error(error)
