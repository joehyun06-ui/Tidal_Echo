"""Explicit private-packet binding for fixture-only API edit/regenerate creation."""

from dataclasses import asdict
import hmac
from pathlib import Path
from types import MappingProxyType

from .session_lifecycle_api_versions import (
    ACTION, POLICY, ApiVersionCreation, ApiVersionCreationAllocation, ApiVersionCreationSnapshot,
    _authorize, _parameters, _seal, prepare_api_version_creation, publish_api_version,
)
from .session_lifecycle_codec import check, integer, sha256
from .session_lifecycle_commands import ConfigMutationCommand, _id, canonical_parameters
from .session_lifecycle_config_writer import Authority, WriteReceipt
from .session_lifecycle_private_packets import (
    SCHEMA, VERSION, PacketAccess, PacketNamespace, PacketReference, PrivateRequestPacketStore,
    PrivateRequestPacketV1,
)
from .session_lifecycle_session_snapshot import MAX_SESSIONS
from .session_lifecycle_version_selection import MAX_GROUP, VersionEdge, _dependencies, _path
from .web_session_provider_authority import WebSessionProviderAuthority, _safe_session_id

CONTRACT = 'api-version-create.v1'
CONTRACT_VERSION = 1

_ALLOCATION = ('request_id', 'root', 'source', 'message_id', 'mode', 'target', 'title', 'created_at',
               'select', 'provider', 'version', 'policy')
_EVIDENCE = ('source_history_digest', 'copy_digest', 'context_digest', 'graph_digest',
             'canonical_evidence_digest', 'seal')
_COMMAND_SCOPE = ('request_id', 'action', 'target', 'provider', 'validation_policy')
_COMMAND_DATA = ('input_digest', 'fallback_digest', 'lifecycle_revision', 'canonical_generation', 'version')


def version_create_packet_access(bindings, *, target, request_id, principal, auth_context):
    """Bind current stable identities to the access expected by M's independent guard."""
    return PacketAccess(
        request_id, ACTION, target, bindings.context_digest(['gm02o-principal', _id(principal)]),
        bindings.context_digest(['gm02o-auth-context', _id(auth_context)]),
    )


def _fields(value, *keys):
    check(type(value) is MappingProxyType and value.keys() == set(keys), 'invalid version create packet fields')
    return dict(value)


def _tuple(value, size=None):
    check(type(value) is tuple and (size is None or len(value) == size), 'invalid version create packet array')
    return value


def _json_data(value):
    if type(value) is tuple:
        return [_json_data(item) for item in value]
    if type(value) is dict:
        return {key: _json_data(item) for key, item in value.items()}
    return value


def _packet_time(allocation):
    # M requires Z; the original K spelling is kept in the allocation.
    if allocation.created_at.endswith('+00:00'):
        return allocation.created_at.removesuffix('+00:00') + 'Z'
    return allocation.created_at


def _arguments(allocation, snapshot, command):
    return _json_data(dict(
        allocation={name: getattr(allocation, name) for name in _ALLOCATION},
        snapshot=asdict(snapshot),
        command={name: getattr(command, name) for name in (*_COMMAND_SCOPE, *_COMMAND_DATA)} |
                {'command_digest': command.command_digest},
    ))


def _edge(value):
    edge = _fields(value, 'version_id', 'root_id', 'parent_id', 'mode', 'message_id', 'point_key', 'prompt_key')
    for name in ('version_id', 'root_id', 'parent_id'):
        _id(edge[name])
    for name in ('message_id', 'point_key', 'prompt_key'):
        integer(edge[name], 1)
    check(edge['mode'] in ('edit', 'regenerate'), 'invalid version create packet edge mode')
    return VersionEdge(**edge)


def _graph_evidence(values, allocation):
    group = tuple(_id(sid) for sid in _tuple(values['group']))
    check(0 < len(group) < MAX_GROUP and group[0] == allocation.root and len(set(group)) == len(group)
          and allocation.source in group and allocation.target not in group,
          'invalid version create packet group')
    edges = tuple(_edge(item) for item in _tuple(values['edges']))
    parents = {edge.version_id: edge.parent_id for edge in edges}
    check(tuple(edge.version_id for edge in edges) == group[1:] == tuple(sorted(parents))
          and all(edge.root_id == allocation.root and edge.parent_id in group for edge in edges),
          'invalid version create packet graph')
    for member in parents:
        visited = set()
        while member != allocation.root:
            check(member in parents and member not in visited, 'invalid version create packet parent chain')
            visited.add(member)
            member = parents[member]
    selected = values['stored_selection']
    check(selected is None or _id(selected) in group, 'invalid version create packet selection')
    new = _edge(values['new_edge'])
    check((new.version_id, new.root_id, new.parent_id, new.mode, new.message_id) ==
          (allocation.target, allocation.root, allocation.source, allocation.mode, allocation.message_id),
          'version create packet edge and allocation mismatch')
    return edges, new


def _snapshot(value, allocation, path):
    fields = _fields(value, 'authority', 'database', 'config_evidence', 'group', 'edges',
                     'stored_selection', 'new_edge', 'copy_count', *_EVIDENCE)
    head = _fields(fields['authority'], 'generation', 'identity')
    identity = _tuple(head['identity'], 6)
    check(all(type(item) is int for item in identity[:5]), 'invalid version create packet authority')
    sha256(identity[5])
    database, inode = _tuple(fields['database'], 2)
    check(database == str(path), 'version create packet canonical database mismatch')
    for item in _tuple(inode, 2):
        integer(item)
    edges, new_edge = _graph_evidence(fields, allocation)
    metadata, immutable, providers, present, stored = _tuple(fields['config_evidence'], 5)
    sha256(metadata)
    sha256(immutable)
    sessions = {_safe_session_id(session) for session in _tuple(providers)}
    check(len(providers) == len(sessions) < MAX_SESSIONS and set(_tuple(fields['group'])) <= sessions
          and allocation.target not in sessions, 'invalid version create packet publication scope')
    check(type(present) is bool and (stored is None or (present and type(stored) is str and len(stored) <= 160)),
          'invalid version create packet config evidence')
    integer(fields['copy_count'])
    for name in _EVIDENCE:
        sha256(fields[name])
    fields.update(authority=Authority(integer(head['generation']), identity), edges=edges, new_edge=new_edge)
    return ApiVersionCreationSnapshot(**fields)


def _rehydrate(arguments, access, created_at, root, principal, auth_context, path, *, source=None):
    fields = _fields(arguments, 'allocation', 'snapshot', 'command')
    allocation = ApiVersionCreationAllocation(principal=principal, auth_context=auth_context,
                                              **_fields(fields['allocation'], *_ALLOCATION))
    check((allocation.target, allocation.request_id, _packet_time(allocation)) ==
          (access.target, access.request_id, created_at), 'version create packet allocation mismatch')
    check(allocation.root == root if source is None else
          root is None and allocation.source == source and allocation.select is True,
          'version create packet allocation mismatch')
    snap = _snapshot(fields['snapshot'], allocation, path)
    original = _fields(fields['command'], *_COMMAND_SCOPE, *_COMMAND_DATA, 'command_digest')
    command_digest = sha256(original.pop('command_digest'))
    check(tuple(original[name] for name in _COMMAND_SCOPE) ==
          (allocation.request_id, ACTION, allocation.target, allocation.provider, POLICY),
          'version create packet command scope mismatch')
    command = ConfigMutationCommand(
        principal=principal, auth_context=auth_context, expected=snap.authority,
        parameters=canonical_parameters(_parameters(allocation, snap)), **original,
    )
    check(command.command_digest == command_digest, 'version create packet command digest mismatch')
    return allocation, snap, command


class PrivateApiVersionCreate:
    """Persist the fixed K request, then explicitly invoke that same K operation."""

    production_supported = False
    automatic_recovery_supported = False
    cross_store_atomic = False

    def __init__(self, authority=None, *, relay_db=None, bindings=None, guard=None, session_lock=None,
                 packet_store=None, enabled=False):
        self._authority = authority
        self._relay_db = relay_db
        self._bindings = bindings
        self._guard = guard
        self._session_lock = session_lock
        self._store = packet_store
        self._enabled = enabled

    def _resources(self):
        check(self._enabled is True, 'private version create adapter disabled')
        path = _dependencies(self._bindings, self._guard, self._relay_db, self._session_lock)
        check(type(self._authority) is WebSessionProviderAuthority and self._authority._historical_provider is None,
              'explicit API version create authority required')
        writer = self._bindings.writer
        config = getattr(self._authority.legacy, 'LOOP_CONFIG', None)
        relay = getattr(self._authority.legacy, 'RELAY_DB', None)
        check(isinstance(config, (str, Path)) and Path(config).absolute() == writer.path
              and (relay is None or _path(relay) == path), 'version create authority resource mismatch')
        check(type(self._store) is PrivateRequestPacketStore, 'explicit private packet store required')
        self._store._check()
        namespace = PacketNamespace.for_coordinator(writer)
        check(self._store._namespace == namespace, 'version create packet namespace mismatch')
        return path, namespace

    def _check_access(self, access, *, target, request_id, principal, auth_context):
        expected = version_create_packet_access(self._bindings, target=target, request_id=request_id,
                                                 principal=principal, auth_context=auth_context)
        check(type(access) is PacketAccess and access == expected, 'version create packet access mismatch')

    def prepare(self, allocation, *, access, ingress=None, expected_authority=None) -> PacketReference:
        path, _ = self._resources()
        check(type(allocation) is ApiVersionCreationAllocation, 'fixed API version allocation required')
        self._check_access(access, target=allocation.target, request_id=allocation.request_id,
                           principal=allocation.principal, auth_context=allocation.auth_context)
        _authorize(allocation, self._guard)
        with self._session_lock:
            snapshot, command = prepare_api_version_creation(
                allocation, relay_db=path, bindings=self._bindings, guard=self._guard,
                session_lock=self._session_lock,
            )
            if expected_authority is not None:
                check(snapshot.authority == expected_authority, 'stale version HTTP source metadata')
            self._bindings.authorize(command)
            return self._store.prepare(access, contract=CONTRACT, contract_version=CONTRACT_VERSION,
                                       created_at=_packet_time(allocation),
                                       arguments=_arguments(allocation, snapshot, command), ingress=ingress)

    def _retry_ingress_prepare(self, source, *, access, principal, auth_context, created_at, ingress):
        path, _ = self._resources()
        self._check_access(access, target=access.target, request_id=access.request_id, principal=principal,
                           auth_context=auth_context)

        def verify(arguments):
            allocation, snap, command = _rehydrate(arguments, access, created_at, None, principal, auth_context,
                                                    path, source=source)
            check(hmac.compare_digest(snap.seal, _seal(self._bindings, snap, allocation)),
                  'invalid version creation snapshot seal')
            _authorize(allocation, self._guard, snap.group, command.command_digest)
            self._bindings.authorize(command)

        with self._session_lock:
            return self._store._retry_prepare(access, contract=CONTRACT, contract_version=CONTRACT_VERSION,
                                              created_at=created_at, verify_original=verify, ingress=ingress)

    def execute(self, root, target, reference, *, access, principal, auth_context, recover=False,
                ingress_scope=None, source=None) -> WriteReceipt:
        path, namespace = self._resources()
        if source is None:
            _id(root)
        else:
            _id(source)
            check(root is None and ingress_scope is not None, 'bound version source required')
        check(type(reference) is PacketReference and type(recover) is bool,
              'explicit version create packet reference and recovery mode required')
        self._check_access(access, target=target, request_id=reference.request_id, principal=principal,
                           auth_context=auth_context)
        with self._session_lock:
            packet = self._store.load(reference, access, expected_namespace=namespace.binding,
                                      ingress_scope=ingress_scope)
            check(type(packet) is PrivateRequestPacketV1
                  and (packet.schema, packet.version, packet.contract, packet.contract_version) ==
                  (SCHEMA, VERSION, CONTRACT, CONTRACT_VERSION)
                  and packet.access == access and packet.access.request_id == reference.request_id,
                  'invalid version create packet contract or scope')
            allocation, snapshot, command = _rehydrate(packet.arguments, access, packet.created_at, root,
                                                        principal, auth_context, path, source=source)
            creation = ApiVersionCreation(allocation, snapshot, command, self._bindings, self._guard,
                                          path, self._session_lock, recover)
            return publish_api_version(self._authority, path, creation)
