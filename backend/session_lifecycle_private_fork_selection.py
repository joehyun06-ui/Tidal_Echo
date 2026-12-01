"""Explicit, fixture-only packet adapters for API branch and version selection."""

from dataclasses import asdict
import hmac
from pathlib import Path
from types import MappingProxyType

from .session_lifecycle_api_creation import ApiSessionCreationAllocation
from .session_lifecycle_api_fork import (
    BRANCH, POLICY as BRANCH_POLICY, ApiBranch, ApiBranchAllocation, ApiBranchSnapshot,
    _MAX_BYTES, _MAX_MESSAGES, _authorize as _authorize_branch, _parameters as branch_parameters,
    _scope as _branch_scope, _snapshot_seal as _branch_seal, prepare_api_branch, publish_api_branch,
)
from .session_lifecycle_codec import check, integer, sha256
from .session_lifecycle_commands import ConfigMutationCommand, _id, canonical_parameters
from .session_lifecycle_config_writer import Authority, WriteReceipt
from .session_lifecycle_private_packets import (
    SCHEMA, VERSION, PacketAccess, PacketNamespace, PacketReference, PrivateRequestPacketStore,
    PrivateRequestPacketV1,
)
from .session_lifecycle_session_snapshot import MAX_SESSIONS, SessionMetadataRow, SessionMetadataSnapshot
from .session_lifecycle_version_selection import (
    ACTION as SELECTION, POLICY as SELECTION_POLICY, EDGE_FIELDS, MAX_GROUP, OBSERVED_COLUMNS,
    ApiVersionSelection, ApiVersionSelectionReceipt, ApiVersionSelectionSnapshot, CanonicalSelectionEffect,
    VersionEdge, _dependencies, _path, read_api_version_selection_snapshot, select_api_version,
    selection_command_body,
)
from .web_session_provider_authority import WebSessionProviderAuthority, _safe_session_id, _safe_title

BRANCH_CONTRACT = 'api-branch.v1'
SELECTION_CONTRACT = 'api-version-selection.v1'
_CONTRACT_VERSION = 1
_COMMAND_FIELDS = ('request_id', 'action', 'target', 'provider', 'validation_policy', 'input_digest',
                   'fallback_digest', 'lifecycle_revision', 'canonical_generation', 'version')
_TARGET_FIELDS = ('request_id', 'session_id', 'title', 'created_at', 'activate', 'expected',
                  'metadata_digest', 'snapshot_identity', 'version', 'policy', 'provider', 'since_id', 'pinned')
_BRANCH_DIGESTS = ('history_digest', 'copy_digest', 'context_digest', 'namespace', 'published_namespace', 'seal')
_SELECTION_DIGESTS = ('metadata_digest', 'graph_digest', 'selection_digest', 'schema_digest',
                      'canonical_evidence_digest', 'seal')


def branch_packet_access(bindings, *, target, request_id, principal, auth_context):
    return _access(bindings, BRANCH, target, request_id, principal, auth_context)


def selection_packet_access(bindings, *, root, request_id, principal, auth_context):
    # The J command is scoped to the logical root. The requested version is bound by its snapshot.
    return _access(bindings, SELECTION, root, request_id, principal, auth_context)


def _access(bindings, action, target, request_id, principal, auth_context):
    return PacketAccess(
        request_id, action, target, bindings.context_digest(['gm02p-principal', action, _id(principal)]),
        bindings.context_digest(['gm02p-auth-context', action, _id(auth_context)]),
    )


def _resources(enabled, authority, relay_db, bindings, guard, session_lock, store):
    check(enabled is True, 'private branch or selection adapter disabled')
    path = _dependencies(bindings, guard, relay_db, session_lock)
    check(type(authority) is WebSessionProviderAuthority and authority._historical_provider is None,
          'explicit non-native API authority required')
    writer = bindings.writer
    config = getattr(authority.legacy, 'LOOP_CONFIG', None)
    relay = getattr(authority.legacy, 'RELAY_DB', None)
    check(isinstance(config, (str, Path)) and Path(config).absolute() == writer.path
          and relay is not None and _path(relay) == path, 'private packet authority resource mismatch')
    check(type(store) is PrivateRequestPacketStore, 'explicit private packet store required')
    store._check()
    namespace = PacketNamespace.for_coordinator(writer)
    check(store._namespace == namespace, 'private packet namespace mismatch')
    return path, namespace


def _fields(value, *names):
    check(type(value) is MappingProxyType and value.keys() == set(names), 'invalid P packet fields')
    return dict(value)


def _array(value, size=None):
    check(type(value) is tuple and (size is None or len(value) == size), 'invalid P packet array')
    return value


def _json_data(value):
    if type(value) is tuple:
        return [_json_data(child) for child in value]
    if type(value) is dict:
        return {name: _json_data(child) for name, child in value.items()}
    return value


def _authority(value):
    fields = _fields(value, 'generation', 'identity')
    identity = _array(fields['identity'], 6)
    check(all(type(value) is int for value in identity[:5]), 'invalid P packet authority')
    sha256(identity[5])
    return Authority(integer(fields['generation']), identity)


def _packet_fields(packet, access, reference, contract, *names):
    check(type(packet) is PrivateRequestPacketV1
          and (packet.schema, packet.version, packet.contract, packet.contract_version) ==
          (SCHEMA, VERSION, contract, _CONTRACT_VERSION)
          and packet.access == access and packet.access.request_id == reference.request_id,
          'invalid P packet contract or scope')
    return _fields(packet.arguments, *names)


def _command_evidence(command):
    return {name: getattr(command, name) for name in _COMMAND_FIELDS} | {'command_digest': command.command_digest}


def _command_fields(value):
    fields = _fields(value, *_COMMAND_FIELDS, 'command_digest')
    return fields, sha256(fields.pop('command_digest'))


def _check_access(access, expected):
    check(type(access) is PacketAccess and access == expected, 'private packet access mismatch')


def _check_execute(reference, recover):
    check(type(reference) is PacketReference and type(recover) is bool, 'explicit P packet reference and recovery mode required')


def _branch_time(created_at):
    return created_at.removesuffix('+00:00') + 'Z' if created_at.endswith('+00:00') else created_at


def _metadata(value, principal, auth_context):
    fields = _fields(value, 'version', 'scope', 'authority', 'digest', 'immutable_digest', 'rows',
                     'stored_active_present', 'stored_active', 'derived_active', 'seal')
    check(integer(fields['version'], 1) == 1 and fields['scope'] == 'web-sessions', 'invalid branch metadata scope')
    rows = []
    for item in _array(fields['rows']):
        row = _fields(item, 'id', 'title', 'pinned', 'provider')
        _safe_session_id(row['id'])
        check(type(row['title']) is str and row['title'] == _safe_title(row['title'])
              and type(row['pinned']) is bool and row['provider'] in ('api', 'codex'),
              'invalid branch metadata row')
        rows.append(SessionMetadataRow(**row))
    ids = {row.id for row in rows}
    check(0 < len(rows) == len(ids) < MAX_SESSIONS, 'invalid branch metadata IDs')
    stored = fields['stored_active']
    present = fields['stored_active_present']
    check(type(present) is bool and (stored is None or (present and type(stored) is str and len(stored) <= 160)),
          'invalid branch metadata active state')
    active = (stored or '').strip()
    if active:
        _safe_session_id(active)
    check(fields['derived_active'] == (active if active in ids else rows[-1].id), 'invalid branch metadata active derivation')
    for name in ('digest', 'immutable_digest', 'seal'):
        sha256(fields[name])
    fields.update(authority=_authority(fields['authority']), rows=tuple(rows))
    return SessionMetadataSnapshot(principal=principal, auth_context=auth_context, **fields)


def _branch_arguments(allocation, snapshot, command, path):
    target = asdict(allocation.target)
    metadata = asdict(snapshot.metadata)
    for fields in (target, metadata):
        del fields['principal'], fields['auth_context']
    return _json_data(dict(
        allocation=dict(target=target, source=allocation.source, message_id=allocation.message_id, mode=allocation.mode),
        metadata=metadata,
        snapshot={name: getattr(snapshot, name) for name in ('message_ids', 'byte_count', 'version', *_BRANCH_DIGESTS)},
        command=_command_evidence(command),
        canonical_path=str(path),
    ))


def _decode_branch(args, access, created_at, source, principal, auth_context, path, bindings):
    check(args['canonical_path'] == str(path), 'branch packet canonical path mismatch')
    allocation = _fields(args['allocation'], 'target', 'source', 'message_id', 'mode')
    target_fields = _fields(allocation.pop('target'), *_TARGET_FIELDS)
    target_fields['expected'] = _authority(target_fields['expected'])
    target = ApiSessionCreationAllocation(principal=principal, auth_context=auth_context, **target_fields)
    branch = ApiBranchAllocation(target=target, **allocation)
    check((branch.source, target.session_id, target.request_id, _branch_time(target.created_at)) ==
          (source, access.target, access.request_id, created_at), 'branch packet allocation mismatch')
    metadata = _metadata(args['metadata'], principal, auth_context)
    snap = _fields(args['snapshot'], 'message_ids', 'byte_count', 'version', *_BRANCH_DIGESTS)
    for name in _BRANCH_DIGESTS:
        sha256(snap[name])
    ids = _array(snap['message_ids'])
    for mid in ids:
        integer(mid, 1)
    check(0 < len(ids) <= _MAX_MESSAGES and ids == tuple(sorted(set(ids))) and ids[-1] == branch.message_id
          and integer(snap['byte_count']) <= _MAX_BYTES and integer(snap['version'], 1) == 1,
          'invalid branch packet prefix evidence')
    snapshot = ApiBranchSnapshot(metadata=metadata, **snap)
    fields, digest = _command_fields(args['command'])
    check((fields['request_id'], fields['action'], fields['target'], fields['provider'],
           fields['validation_policy'], fields['fallback_digest']) ==
          (target.request_id, BRANCH, target.session_id, 'api', BRANCH_POLICY, bindings.context_digest(None)),
          'branch packet command scope mismatch')
    command = ConfigMutationCommand(principal=principal, auth_context=auth_context, expected=target.expected,
                                    parameters=canonical_parameters(branch_parameters(branch, snapshot)), **fields)
    check(command.command_digest == digest, 'branch packet command digest mismatch')
    return branch, snapshot, command


class PrivateApiFork:
    """Prepare the fixed H branch packet or explicitly run its one publication path."""

    production_supported = False
    cross_store_atomic = False
    automatic_recovery_supported = False

    def __init__(self, authority=None, *, relay_db=None, bindings=None, guard=None, session_lock=None,
                 packet_store=None, enabled=False):
        self._authority = authority
        self._db = relay_db
        self._bindings = bindings
        self._guard = guard
        self._lock = session_lock
        self._store = packet_store
        self._enabled = enabled

    def _resources(self):
        return _resources(self._enabled, self._authority, self._db, self._bindings,
                          self._guard, self._lock, self._store)

    def _read_source_metadata(self, *, principal, auth_context):
        self._resources()
        with self._lock:
            return self._authority.read_session_metadata_snapshot(
                bindings=self._bindings, metadata_guard=self._guard, principal=principal, auth_context=auth_context,
            )

    def prepare(self, *, source, message_id, target, request_id, title, created_at, principal, auth_context,
                access, ingress=None, expected_snapshot_sha=None) -> PacketReference:
        path, _ = self._resources()
        _check_access(access, branch_packet_access(self._bindings, target=target, request_id=request_id,
                                                   principal=principal, auth_context=auth_context))
        with self._lock:
            metadata = self._authority.read_session_metadata_snapshot(
                bindings=self._bindings, metadata_guard=self._guard, principal=principal, auth_context=auth_context,
            )
            if expected_snapshot_sha is not None:
                check(metadata.seal == sha256(expected_snapshot_sha), 'stale branch title snapshot')
            row = ApiSessionCreationAllocation(request_id, principal, auth_context, target, title, created_at, False,
                                               metadata.authority, metadata.digest, metadata.seal)
            allocation = ApiBranchAllocation(row, source, message_id)
            snapshot, command = prepare_api_branch(allocation, metadata, self._bindings, self._guard, path)
            self._bindings.authorize(command)
            return self._store.prepare(
                access, contract=BRANCH_CONTRACT, contract_version=_CONTRACT_VERSION, created_at=_branch_time(created_at),
                arguments=_branch_arguments(allocation, snapshot, command, path), ingress=ingress,
            )

    def _retry_ingress_prepare(self, source, target, *, access, principal, auth_context, created_at, ingress):
        """Reauthorize the saved H branch while keeping the original title and boundary."""
        path, _ = self._resources()
        _check_access(access, branch_packet_access(self._bindings, target=target, request_id=access.request_id,
                                                   principal=principal, auth_context=auth_context))

        def verify(arguments):
            args = _fields(arguments, 'allocation', 'metadata', 'snapshot', 'command', 'canonical_path')
            allocation, snapshot, command = _decode_branch(
                args, access, _branch_time(created_at), source, principal, auth_context, path, self._bindings,
            )
            source_row = _branch_scope(allocation, snapshot.metadata, self._bindings, self._guard)
            check(hmac.compare_digest(snapshot.seal, _branch_seal(self._bindings, snapshot, allocation, path)),
                  'branch snapshot seal mismatch')
            _authorize_branch(allocation, snapshot.metadata, self._guard, source_row, command.command_digest)
            self._bindings.authorize(command)

        with self._lock:
            return self._store._retry_prepare(access, contract=BRANCH_CONTRACT, contract_version=_CONTRACT_VERSION,
                                              created_at=_branch_time(created_at), verify_original=verify,
                                              ingress=ingress)

    def execute(self, source, target, reference, *, access, principal, auth_context, recover=False,
                ingress_scope=None) -> WriteReceipt:
        path, namespace = self._resources()
        _check_execute(reference, recover)
        _check_access(access, branch_packet_access(self._bindings, target=target, request_id=reference.request_id,
                                                   principal=principal, auth_context=auth_context))
        with self._lock:
            packet = self._store.load(reference, access, expected_namespace=namespace.binding,
                                      ingress_scope=ingress_scope)
            args = _packet_fields(packet, access, reference, BRANCH_CONTRACT, 'allocation', 'metadata',
                                  'snapshot', 'command', 'canonical_path')
            allocation, snapshot, command = _decode_branch(
                args, access, packet.created_at, source, principal, auth_context, path, self._bindings,
            )
            branch = ApiBranch(allocation, snapshot, command, self._bindings, self._guard, path, recover=recover)
            body = dict(request_id=allocation.target.request_id, message_id=allocation.message_id, mode='branch')
            return publish_api_branch(self._authority, source, body, path, branch)


def _selection_snapshot(value, root, version_id, principal, auth_context, path):
    fields = _fields(value, 'root', 'target', 'version', 'authority', 'database', 'group', 'edges',
                     'stored_selection', 'absent_optional_tables', *_SELECTION_DIGESTS)
    check(integer(fields['version'], 1) == 1 and (fields['root'], fields['target']) == (_id(root), _id(version_id)),
          'selection packet root or target mismatch')
    db, inode = _array(fields['database'], 2)
    check(db == str(path), 'selection packet canonical path mismatch')
    for part in _array(inode, 2):
        integer(part)
    group = tuple(_id(sid) for sid in _array(fields['group']))
    check(2 <= len(group) <= MAX_GROUP and group == (root, *sorted(set(group) - {root}))
          and version_id in group, 'invalid selection packet group')
    edges = []
    for value in _array(fields['edges']):
        edge = _fields(value, *EDGE_FIELDS)
        check(edge['root_id'] == root and _id(edge['parent_id']) in group and edge['mode'] in ('edit', 'regenerate'),
              'invalid selection packet edge')
        _id(edge['version_id'])
        for name in ('message_id', 'point_key', 'prompt_key'):
            integer(edge[name], 1)
        edges.append(VersionEdge(**edge))
    check(tuple(edge.version_id for edge in edges) == group[1:], 'invalid selection packet graph')
    parents = {edge.version_id: edge.parent_id for edge in edges}
    for member in parents:
        visited = set()
        while member != root:
            check(member in parents and member not in visited, 'invalid selection packet parent chain')
            visited.add(member)
            member = parents[member]
    current = fields['stored_selection']
    check(current is None or _id(current) in group, 'invalid selection packet stored selection')
    absent = _array(fields['absent_optional_tables'])
    check(absent == tuple(name for name in OBSERVED_COLUMNS if name != 'messages' and name in absent),
          'invalid selection packet schema evidence')
    for name in _SELECTION_DIGESTS:
        sha256(fields[name])
    fields.update(authority=_authority(fields['authority']), edges=tuple(edges))
    return ApiVersionSelectionSnapshot(principal=principal, auth_context=auth_context, **fields)


class PrivateVersionSelection:
    """Prepare the fixed J selection packet or explicitly run its SQL-only entry point."""

    production_supported = False
    cross_store_atomic = False
    automatic_recovery_supported = False
    runtime_selection_confirmed = False

    def __init__(self, authority=None, *, relay_db=None, bindings=None, guard=None, session_lock=None,
                 packet_store=None, enabled=False):
        self._authority = authority
        self._db = relay_db
        self._bindings = bindings
        self._guard = guard
        self._lock = session_lock
        self._store = packet_store
        self._enabled = enabled

    def _resources(self):
        return _resources(self._enabled, self._authority, self._db, self._bindings,
                          self._guard, self._lock, self._store)

    def prepare(self, root, version_id, *, request_id, principal, auth_context, created_at, access,
                ingress=None) -> PacketReference:
        path, _ = self._resources()
        _check_access(access, selection_packet_access(self._bindings, root=root, request_id=request_id,
                                                      principal=principal, auth_context=auth_context))
        with self._lock:
            snap = read_api_version_selection_snapshot(
                root, version_id, relay_db=path, bindings=self._bindings, guard=self._guard,
                principal=principal, auth_context=auth_context, session_lock=self._lock,
            )
            command = ConfigMutationCommand.create(
                body=selection_command_body(snap), request_id=request_id, action=SELECTION, target=root,
                provider='api', principal=principal, auth_context=auth_context, expected=snap.authority,
                validation_policy=SELECTION_POLICY, fallback_digest=self._bindings.context_digest(None),
            )
            selection = ApiVersionSelection(snap, command, self._bindings, self._guard, path, self._lock)
            effect = CanonicalSelectionEffect(path, selection)
            effect.checked_request()
            effect.authorize()
            evidence = asdict(snap)
            del evidence['principal'], evidence['auth_context']
            return self._store.prepare(
                access, contract=SELECTION_CONTRACT, contract_version=_CONTRACT_VERSION, created_at=created_at,
                arguments=_json_data(dict(snapshot=evidence, command=_command_evidence(command))), ingress=ingress,
            )

    def _selection(self, args, access, path, root, version_id, principal, auth_context, recover=False):
        snap = _selection_snapshot(args['snapshot'], root, version_id, principal, auth_context, path)
        fields, digest = _command_fields(args['command'])
        check((fields['request_id'], fields['action'], fields['target'], fields['provider'],
               fields['validation_policy'], fields['fallback_digest']) ==
              (access.request_id, SELECTION, root, 'api', SELECTION_POLICY, self._bindings.context_digest(None)),
              'selection packet command scope mismatch')
        command = ConfigMutationCommand(
            principal=principal, auth_context=auth_context, expected=snap.authority,
            parameters=canonical_parameters(selection_command_body(snap)), **fields,
        )
        check(command.command_digest == digest, 'selection packet command digest mismatch')
        return ApiVersionSelection(snap, command, self._bindings, self._guard, path, self._lock, recover)

    def _retry_ingress_prepare(self, root, version_id, *, access, principal, auth_context, created_at, ingress):
        path, _ = self._resources()
        _check_access(access, selection_packet_access(self._bindings, root=root, request_id=access.request_id,
                                                      principal=principal, auth_context=auth_context))

        def verify(arguments):
            args = _fields(arguments, 'snapshot', 'command')
            selection = self._selection(args, access, path, root, version_id, principal, auth_context)
            effect = CanonicalSelectionEffect(path, selection)
            effect.checked_request()
            effect.authorize()

        with self._lock:
            return self._store._retry_prepare(access, contract=SELECTION_CONTRACT,
                                              contract_version=_CONTRACT_VERSION, created_at=created_at,
                                              verify_original=verify, ingress=ingress)

    def execute(self, root, version_id, reference, *, access, principal, auth_context,
                recover=False, ingress_scope=None) -> ApiVersionSelectionReceipt:
        path, namespace = self._resources()
        _check_execute(reference, recover)
        _check_access(access, selection_packet_access(self._bindings, root=root, request_id=reference.request_id,
                                                      principal=principal, auth_context=auth_context))
        with self._lock:
            packet = self._store.load(reference, access, expected_namespace=namespace.binding,
                                      ingress_scope=ingress_scope)
            args = _packet_fields(packet, access, reference, SELECTION_CONTRACT, 'snapshot', 'command')
            selection = self._selection(args, access, path, root, version_id, principal, auth_context, recover)
            return select_api_version(self._authority, root, {'version_id': version_id}, path, selection)
