"""Explicit, fixture-only GM-02L deletion from an immutable GM-02M request packet."""

from dataclasses import asdict
import hmac
from pathlib import Path
from types import MappingProxyType

from .session_lifecycle_api_group_delete import (
    ACTION, POLICY, ApiVersionGroupDeletion, ApiVersionGroupDeletionReceipt,
    ApiVersionGroupDeletionRequest, ApiVersionGroupDeleteSnapshot, _authorize, _parameters, _snapshot_seal,
    prepare_api_group_deletion, publish_api_group_deletion,
)
from .session_lifecycle_api_group_delete_plan import GroupCleanupPlan
from .session_lifecycle_codec import check, integer, sha256
from .session_lifecycle_commands import ConfigMutationCommand, _id, canonical_parameters
from .session_lifecycle_config_writer import Authority
from .session_lifecycle_private_packets import (
    SCHEMA, VERSION, PacketAccess, PacketNamespace, PacketReference,
    PrivateRequestPacketStore, PrivateRequestPacketV1,
)
from .session_lifecycle_version_selection import VersionEdge, _dependencies, _path
from .web_session_provider_authority import WebSessionProviderAuthority, _safe_session_id

CONTRACT = 'api-version-group-delete.v1'
CONTRACT_VERSION = 1

_SNAPSHOT_DIGESTS = ('config_digest', 'metadata_digest', 'published_config_digest',
                     'tombstone_digest', 'graph_digest', 'seal')
_PLAN_DIGESTS = ('content_digest', 'redacted_digest', 'references_digest', 'owned_digest',
                 'external_branch_digest', 'final_schema_digest')
_COMMAND_FIELDS = ('version', 'input_digest', 'fallback_digest', 'lifecycle_revision', 'canonical_generation')


def group_delete_packet_access(bindings, *, root, request_id, principal, auth_context):
    """Bind trusted current L identities to a packet access value, without authorizing it."""
    _id(principal)
    _id(auth_context)
    return PacketAccess(
        request_id, ACTION, root, bindings.context_digest(['gm02n-principal', principal]),
        bindings.context_digest(['gm02n-auth-context', auth_context]),
    )


def _values(obj, *keys):
    check(type(obj) is MappingProxyType and obj.keys() == set(keys), 'invalid group delete packet fields')
    return dict(obj)


def _array(obj, size=None):
    check(type(obj) is tuple and (size is None or len(obj) == size), 'invalid group delete packet array')
    return obj


def _ids(obj):
    return tuple(integer(mid, 1) for mid in _array(obj))


def _digest_plan(bindings, plan):
    return bindings.context_digest(['gm02l-plan', asdict(plan)])


def _json_data(obj):
    # L dataclasses contain only primitives, dictionaries and tuples. M accepts JSON arrays.
    if type(obj) is tuple:
        return [_json_data(item) for item in obj]
    if type(obj) is dict:
        return {name: _json_data(value) for name, value in obj.items()}
    return obj


def _arguments(request, snapshot, command, bindings):
    return _json_data(dict(
        request={'version': request.version, 'deleted_at': request.deleted_at,
                 'fallback_session_id': request.fallback_session_id},
        snapshot=asdict(snapshot),
        cleanup_plan_digest=_digest_plan(bindings, snapshot.cleanup),
        command={name: getattr(command, name) for name in _COMMAND_FIELDS} |
                {'command_digest': command.command_digest},
    ))


def _authority(obj):
    values = _values(obj, 'generation', 'identity')
    identity = _array(values['identity'], 6)
    # File timestamps in an original snapshot are signed integers.
    check(all(type(value) is int for value in identity[:5]), 'invalid group delete config identity')
    sha256(identity[5])
    return Authority(integer(values['generation']), identity)


def _edge(obj):
    values = _values(obj, 'version_id', 'root_id', 'parent_id', 'mode', 'message_id', 'point_key', 'prompt_key')
    check(values['mode'] in ('edit', 'regenerate'), 'invalid group delete version edge')
    for name in ('version_id', 'root_id', 'parent_id'):
        _id(values[name])
    for name in ('message_id', 'point_key', 'prompt_key'):
        integer(values[name], 1)
    return VersionEdge(**values)


def _plan(obj, group):
    values = _values(obj, 'member_messages', 'deleted_ids', 'redacted_ids', 'owned_counts',
                     'cascade_tables', *_PLAN_DIGESTS)
    members = []
    for pair in _array(values['member_messages']):
        sid, ids = _array(pair, 2)
        members.append((_id(sid), _ids(ids)))
    deleted, redacted = _ids(values['deleted_ids']), _ids(values['redacted_ids'])
    all_ids = tuple(mid for _, ids in members for mid in ids)
    check(tuple(sid for sid, _ in members) == group and
          sorted(all_ids) == sorted(set(all_ids)) == sorted(deleted + redacted),
          'invalid group delete message scope')
    counts = []
    for row in _array(values['owned_counts']):
        table, count = _array(row, 2)
        check(type(table) is str and bool(table), 'invalid group delete owned table')
        counts.append((table, integer(count)))
    cascades = _array(values['cascade_tables'])
    check(all(type(table) is str and bool(table) for table in cascades), 'invalid group delete cascade scope')
    for name in _PLAN_DIGESTS:
        sha256(values[name])
    return GroupCleanupPlan(**(values | {
        'member_messages': tuple(members), 'deleted_ids': deleted, 'redacted_ids': redacted,
        'owned_counts': tuple(counts),
    }))


def _snapshot(obj, root, relay_db):
    values = _values(obj, 'authority', 'database', 'ordered_session_rows', 'stored_active',
                     'independent', 'group', 'edges', 'selection', 'cleanup', *_SNAPSHOT_DIGESTS)
    for name in _SNAPSHOT_DIGESTS:
        sha256(values[name])
    path, inode = _array(values['database'], 2)
    check(path == str(relay_db), 'group delete packet canonical database mismatch')
    for part in _array(inode, 2):
        integer(part)
    group = tuple(_id(sid) for sid in _array(values['group']))
    check(len(group) >= 2 and group[0] == root and len(group) == len(set(group)),
          'invalid original group delete scope')
    edges = tuple(_edge(edge) for edge in _array(values['edges']))
    check(tuple(edge.version_id for edge in edges) == group[1:]
          and all(edge.root_id == root and edge.parent_id in group for edge in edges),
          'invalid original group delete graph')
    check(values['selection'] is None or values['selection'] in group, 'invalid original group delete selection')
    present, active = _array(values['stored_active'], 2)
    check(type(present) is bool and (active is None or (present and type(active) is str and len(active) <= 160)),
          'invalid original group delete active state')
    for row in _array(values['ordered_session_rows']):
        sid, provider, digest = _array(row, 3)
        _safe_session_id(sid)
        check(provider in ('api', 'codex'), 'invalid original group delete provider')
        sha256(digest)
    for sid in _array(values['independent']):
        _safe_session_id(sid)
    return ApiVersionGroupDeleteSnapshot(**(values | {
        'authority': _authority(values['authority']), 'edges': edges, 'cleanup': _plan(values['cleanup'], group),
    }))


def _rehydrate(arguments, created_at, access, *, principal, auth_context, bindings, relay_db):
    values = _values(arguments, 'request', 'snapshot', 'cleanup_plan_digest', 'command')
    request = ApiVersionGroupDeletionRequest(
        request_id=access.request_id, root=access.target, principal=principal, auth_context=auth_context,
        **_values(values['request'], 'version', 'deleted_at', 'fallback_session_id'),
    )
    check(created_at == _packet_time(request), 'invalid group delete packet time binding')
    snapshot = _snapshot(values['snapshot'], request.root, relay_db)
    check(sha256(values['cleanup_plan_digest']) == _digest_plan(bindings, snapshot.cleanup),
          'group delete packet cleanup plan mismatch')
    original = _values(values['command'], *_COMMAND_FIELDS, 'command_digest')
    command_digest = sha256(original.pop('command_digest'))
    command = ConfigMutationCommand(
        request_id=request.request_id, action=ACTION, target=request.root, principal=principal,
        auth_context=auth_context, provider='api', validation_policy=POLICY, expected=snapshot.authority,
        parameters=canonical_parameters(_parameters(request, snapshot)), **original,
    )
    check(command.command_digest == command_digest, 'group delete packet command digest mismatch')
    return request, snapshot, command


def _packet_time(request):
    # M uses a Z timestamp. Preserve the exact original spelling in the separate L request.
    if request.deleted_at.endswith('+00:00'):
        return request.deleted_at.removesuffix('+00:00') + 'Z'
    return request.deleted_at


class PrivateApiGroupDelete:
    """Save the exact L request and invoke only its explicit deletion API."""

    production_supported = False
    automatic_recovery_supported = False
    cross_store_atomic = False

    def __init__(self, authority=None, *, relay_db=None, bindings=None, guard=None,
                 session_lock=None, packet_store=None, enabled=False):
        self._authority = authority
        self._relay_db = relay_db
        self._bindings = bindings
        self._guard = guard
        self._session_lock = session_lock
        self._store = packet_store
        self._enabled = enabled

    def _resources(self):
        check(self._enabled is True, 'private group delete adapter disabled')
        path = _dependencies(self._bindings, self._guard, self._relay_db, self._session_lock)
        check(type(self._authority) is WebSessionProviderAuthority and self._authority._historical_provider is None,
              'explicit API group delete authority required')
        writer = self._bindings.writer
        config = getattr(self._authority.legacy, 'LOOP_CONFIG', None)
        relay = getattr(self._authority.legacy, 'RELAY_DB', None)
        check(isinstance(config, (str, Path)) and Path(config) == writer.path
              and (relay is None or _path(relay) == path), 'group delete authority resource mismatch')
        check(type(self._store) is PrivateRequestPacketStore, 'explicit private packet store required')
        self._store._check()
        namespace = PacketNamespace.for_coordinator(writer)
        check(self._store._namespace == namespace, 'group delete packet namespace mismatch')
        return path, namespace

    def _check_access(self, access, *, root, request_id, principal, auth_context):
        expected = group_delete_packet_access(self._bindings, root=root, request_id=request_id,
                                              principal=principal, auth_context=auth_context)
        check(type(access) is PacketAccess and access == expected, 'group delete packet access mismatch')

    def prepare(self, *, root, request_id, principal, auth_context, deleted_at,
                fallback_session_id=None, access, ingress=None):
        path, _ = self._resources()
        self._check_access(access, root=root, request_id=request_id, principal=principal, auth_context=auth_context)
        with self._session_lock:
            request = ApiVersionGroupDeletionRequest(request_id, principal, auth_context, root, deleted_at,
                                                     fallback_session_id)
            snapshot, command = prepare_api_group_deletion(
                request, relay_db=path, bindings=self._bindings, guard=self._guard, session_lock=self._session_lock,
            )
            self._bindings.authorize(command)
            return self._store.prepare(access, contract=CONTRACT, contract_version=CONTRACT_VERSION,
                                       created_at=_packet_time(request),
                                       arguments=_arguments(request, snapshot, command, self._bindings), ingress=ingress)

    def _retry_ingress_prepare(self, root, *, access, principal, auth_context, deleted_at, ingress):
        path, _ = self._resources()
        self._check_access(access, root=root, request_id=access.request_id, principal=principal,
                           auth_context=auth_context)

        def verify(arguments):
            request, snapshot, command = _rehydrate(arguments, deleted_at, access, principal=principal,
                                                      auth_context=auth_context, bindings=self._bindings, relay_db=path)
            check(hmac.compare_digest(snapshot.seal, _snapshot_seal(self._bindings, snapshot, request)),
                  'invalid group deletion snapshot seal')
            _authorize(request, self._guard, snapshot.group, command.command_digest)
            self._bindings.authorize(command)

        with self._session_lock:
            return self._store._retry_prepare(access, contract=CONTRACT, contract_version=CONTRACT_VERSION,
                                              created_at=deleted_at, verify_original=verify, ingress=ingress)

    def execute(self, root, reference, *, access, principal, auth_context, recover=False,
                ingress_scope=None) -> ApiVersionGroupDeletionReceipt:
        path, namespace = self._resources()
        check(type(reference) is PacketReference and type(recover) is bool,
              'explicit group delete packet reference and recovery mode required')
        self._check_access(access, root=root, request_id=reference.request_id, principal=principal,
                           auth_context=auth_context)
        with self._session_lock:
            packet = self._store.load(reference, access, expected_namespace=namespace.binding,
                                      ingress_scope=ingress_scope)
            check(type(packet) is PrivateRequestPacketV1 and packet.schema == SCHEMA and packet.version == VERSION
                  and packet.contract == CONTRACT and packet.contract_version == CONTRACT_VERSION
                  and packet.access == access and packet.access.request_id == reference.request_id,
                  'invalid group delete packet contract or scope')
            request, snapshot, command = _rehydrate(packet.arguments, packet.created_at, access, principal=principal,
                                                    auth_context=auth_context, bindings=self._bindings, relay_db=path)
            deletion = ApiVersionGroupDeletion(request, snapshot, command, self._bindings, self._guard, path,
                                                self._session_lock, recover)
            return publish_api_group_deletion(self._authority, root, path, deletion,
                                              upload_dir=None, codex_store=None, usage_ledger=None)
