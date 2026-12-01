"""Explicit private request packets for fixture-only API creation and deletion."""

from dataclasses import asdict
import hmac
from pathlib import Path
from _thread import RLock
from types import MappingProxyType

from .session_lifecycle_api_creation import (
    CREATE, POLICY as CREATE_POLICY, ApiSessionCreation, ApiSessionCreationAllocation,
    _authorize as _authorize_creation, _verify_scope as _verify_creation_scope,
    _parameters as creation_parameters, prepare_api_session_creation, publish_api_session,
)
from .session_lifecycle_api_delete import (
    DELETE, POLICY as DELETE_POLICY, ApiDeleteSnapshot, ApiDeletion, ApiSessionDeletionRequest,
    _authorize as _authorize_deletion, _scope as _deletion_scope, _seal_snapshot as _deletion_seal,
    _parameters as deletion_parameters, prepare_api_deletion, publish_api_deletion,
)
from .session_lifecycle_api_delete_plan import CleanupPlan, _MAX_ROWS
from .session_lifecycle_codec import check, integer, sha256, strictly_load
from .session_lifecycle_command_bindings import ConfigCommandBindings, check_lock_order
from .session_lifecycle_commands import PARAMETER_LIMIT, ConfigMutationCommand, _id, canonical_parameters
from .session_lifecycle_config_writer import Authority, WriteReceipt
from .session_lifecycle_private_fork_selection import _COMMAND_FIELDS, _TARGET_FIELDS, _command_evidence, _json_data
from .session_lifecycle_private_packets import (
    SCHEMA, VERSION, PacketAccess, PacketNamespace, PacketReference, PrivateRequestPacketStore, PrivateRequestPacketV1,
)
from .session_lifecycle_session_snapshot import MAX_SESSIONS, SessionMetadataRow, SessionMetadataSnapshot
from .session_lifecycle_version_selection import _path
from .web_session_provider_authority import WebSessionProviderAuthority, _safe_session_id, _safe_title

CREATE_CONTRACT = 'api-session-create.v1'
DELETE_CONTRACT = 'api-session-delete.v1'
_CONTRACT_VERSION = 1
_SCOPE = 'web-sessions'
_DELETE_FIELDS = ('request_id', 'target', 'deleted_at', 'expected', 'metadata_digest', 'expected_target',
                  'next_active', 'version', 'provider')
_PLAN_DIGESTS = ('original_digest', 'redacted_digest', 'references_digest', 'owned_digest',
                 'context_digest', 'schema_digest', 'closed_schema_digest')
_PLAN_COUNTS = ('job_count', 'context_count', 'fork_count')


def _access(bindings, action, target, request_id, principal, auth_context):
    return PacketAccess(
        request_id, action, target, bindings.context_digest(['gm02q-principal', action, _id(principal)]),
        bindings.context_digest(['gm02q-auth-context', action, _id(auth_context)]),
    )


def create_packet_access(bindings, *, target, request_id, principal, auth_context):
    return _access(bindings, CREATE, target, request_id, principal, auth_context)


def delete_packet_access(bindings, *, target, request_id, principal, auth_context):
    return _access(bindings, DELETE, target, request_id, principal, auth_context)


def _fields(value, *names):
    check(type(value) is MappingProxyType and value.keys() == set(names), 'invalid Q packet fields')
    return dict(value)


def _array(value, size=None):
    check(type(value) is tuple and (size is None or len(value) == size), 'invalid Q packet array')
    return value


def _authority(value):
    fields = _fields(value, 'generation', 'identity')
    identity = _array(fields['identity'], 6)
    check(all(type(item) is int for item in identity[:5]), 'invalid Q packet authority')
    sha256(identity[5])
    return Authority(integer(fields['generation']), identity)


def _metadata_row(value):
    row = _fields(value, 'id', 'title', 'pinned', 'provider')
    _safe_session_id(row['id'])
    check(type(row['title']) is str and row['title'] == _safe_title(row['title'])
          and type(row['pinned']) is bool and row['provider'] in ('api', 'codex'), 'invalid Q packet metadata row')
    return SessionMetadataRow(**row)


def _metadata(value, principal, auth_context):
    fields = _fields(value, 'version', 'scope', 'authority', 'digest', 'immutable_digest', 'rows',
                     'stored_active_present', 'stored_active', 'derived_active', 'seal')
    check(integer(fields['version'], 1) == 1 and fields['scope'] == _SCOPE, 'invalid Q packet metadata scope')
    rows = tuple(_metadata_row(row) for row in _array(fields['rows']))
    ids = {row.id for row in rows}
    check(len(rows) == len(ids) <= MAX_SESSIONS, 'invalid Q packet metadata IDs')
    present, stored = fields['stored_active_present'], fields['stored_active']
    check(type(present) is bool and (stored is None or (present and type(stored) is str and len(stored) <= 160)),
          'invalid Q packet raw active state')
    active = (stored or '').strip()
    if active:
        _safe_session_id(active)
    check(fields['derived_active'] == (active if active in ids else rows[-1].id if rows else ''),
          'invalid Q packet derived active state')
    for name in ('digest', 'immutable_digest', 'seal'):
        sha256(fields[name])
    fields.update(authority=_authority(fields['authority']), rows=rows)
    return SessionMetadataSnapshot(principal=principal, auth_context=auth_context, **fields)


def _without_identity(value):
    fields = asdict(value)
    del fields['principal'], fields['auth_context']
    return fields


def _packet_time(value):
    # Normalize only the envelope time. G/I retain the caller's original spelling.
    return value.removesuffix('+00:00') + 'Z' if value.endswith('+00:00') else value


def _packet_fields(packet, access, reference, contract, path, *names):
    check(type(packet) is PrivateRequestPacketV1
          and (packet.schema, packet.version, packet.contract, packet.contract_version) ==
          (SCHEMA, VERSION, contract, _CONTRACT_VERSION)
          and packet.access == access and packet.access.request_id == reference.request_id,
          'invalid Q packet contract or scope')
    args = _fields(packet.arguments, 'canonical_path', 'metadata', 'command', *names)
    check(args['canonical_path'] == str(path), 'Q packet canonical path mismatch')
    return args


def _command_fields(value, access, policy, bindings):
    fields = _fields(value, *_COMMAND_FIELDS, 'command_digest')
    digest = sha256(fields.pop('command_digest'))
    check((fields['request_id'], fields['action'], fields['target'], fields['provider'],
           fields['validation_policy'], fields['fallback_digest']) ==
          (access.request_id, access.action, access.target, 'api', policy, bindings.context_digest(None)),
          'Q packet command scope mismatch')
    return fields, digest


class _PacketFixture:
    """The shared dependency checks and lock for both fixed adapters."""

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
        check(self._enabled is True, 'private API create or delete adapter disabled')
        check(type(self._bindings) is ConfigCommandBindings and self._bindings.enabled is True
              and callable(self._guard) and isinstance(self._lock, RLock), 'explicit Q fixture dependencies required')
        check_lock_order()
        writer = self._bindings.writer
        path = _path(self._db)
        check(writer.canonical is not None and path == writer.canonical, 'bound canonical relay path required')
        check(type(self._authority) is WebSessionProviderAuthority and self._authority._historical_provider is None,
              'explicit non-native API authority required')
        config = getattr(self._authority.legacy, 'LOOP_CONFIG', None)
        relay = getattr(self._authority.legacy, 'RELAY_DB', None)
        check(isinstance(config, (str, Path)) and Path(config).absolute() == writer.path
              and (relay is None or _path(relay) == path), 'Q authority resource mismatch')
        check(type(self._store) is PrivateRequestPacketStore, 'explicit private packet store required')
        self._store._check()
        namespace = PacketNamespace.for_coordinator(writer)
        check(self._store._namespace == namespace, 'Q packet namespace mismatch')
        return path, namespace

    def _read_metadata(self, principal, auth_context):
        return self._authority.read_session_metadata_snapshot(
            bindings=self._bindings, metadata_guard=self._guard, principal=principal, auth_context=auth_context,
        )

    def _check_access(self, access, action, target, request_id, principal, auth_context):
        expected = _access(self._bindings, action, target, request_id, principal, auth_context)
        check(type(access) is PacketAccess and access == expected, 'Q packet access mismatch')


class PrivateApiSessionCreate(_PacketFixture):
    """Persist and explicitly execute or recover one exact G creation request."""

    def prepare(self, *, request_id, session_id, title, created_at, activate, principal, auth_context,
                access, ingress=None) -> PacketReference:
        path, _ = self._resources()
        self._check_access(access, CREATE, session_id, request_id, principal, auth_context)
        with self._lock:
            metadata = self._read_metadata(principal, auth_context)
            allocation = ApiSessionCreationAllocation(
                request_id, principal, auth_context, session_id, title, created_at, activate,
                metadata.authority, metadata.digest, metadata.seal,
            )
            command = prepare_api_session_creation(allocation, metadata, self._bindings, self._guard, path)
            self._bindings.authorize(command)
            namespace = sha256(strictly_load(command.parameters, PARAMETER_LIMIT)['namespace'])
            arguments = _json_data(dict(
                canonical_path=str(path), allocation=_without_identity(allocation), metadata=_without_identity(metadata),
                command=_command_evidence(command), namespace=namespace,
            ))
            return self._store.prepare(
                access, contract=CREATE_CONTRACT, contract_version=_CONTRACT_VERSION,
                created_at=_packet_time(created_at), arguments=arguments, ingress=ingress,
            )

    def _creation(self, args, access, path, session_id, created_at, principal, auth_context, recover=False):
        check(args['canonical_path'] == str(path), 'Q packet canonical path mismatch')
        fields = _fields(args['allocation'], *_TARGET_FIELDS)
        fields['expected'] = _authority(fields['expected'])
        allocation = ApiSessionCreationAllocation(principal=principal, auth_context=auth_context, **fields)
        check((allocation.session_id, allocation.request_id, _packet_time(allocation.created_at)) ==
              (session_id, access.request_id, created_at), 'Q packet creation allocation mismatch')
        metadata = _metadata(args['metadata'], principal, auth_context)
        fields, digest = _command_fields(args['command'], access, CREATE_POLICY, self._bindings)
        parameters = creation_parameters(allocation, sha256(args['namespace']))
        command = ConfigMutationCommand(principal=principal, auth_context=auth_context,
                                        expected=allocation.expected, parameters=canonical_parameters(parameters),
                                        **fields)
        check(command.command_digest == digest, 'Q packet creation command digest mismatch')
        return ApiSessionCreation(allocation, metadata, command, self._bindings, self._guard, path, recover=recover)

    def retry_ingress_prepare(self, session_id, *, access, principal, auth_context, created_at, ingress):
        """Reauthorize an exact original ingress prepare without taking a new snapshot."""
        path, _ = self._resources()
        self._check_access(access, CREATE, session_id, access.request_id, principal, auth_context)

        def verify(arguments):
            args = _fields(arguments, 'canonical_path', 'metadata', 'command', 'allocation', 'namespace')
            creation = self._creation(args, access, path, session_id, _packet_time(created_at), principal, auth_context)
            _verify_creation_scope(creation.allocation, creation.snapshot, self._bindings, self._guard, _SCOPE)
            _authorize_creation(creation.allocation, creation.snapshot, self._guard, creation.command.command_digest)
            self._bindings.authorize(creation.command)

        with self._lock:
            return self._store._retry_prepare(access, contract=CREATE_CONTRACT, contract_version=_CONTRACT_VERSION,
                                              created_at=_packet_time(created_at), verify_original=verify,
                                              ingress=ingress)

    def execute(self, session_id, reference, *, access, principal, auth_context, recover=False,
                ingress_scope=None) -> WriteReceipt:
        path, namespace = self._resources()
        check(type(reference) is PacketReference and type(recover) is bool, 'explicit Q packet reference required')
        self._check_access(access, CREATE, session_id, reference.request_id, principal, auth_context)
        with self._lock:
            packet = self._store.load(reference, access, expected_namespace=namespace.binding,
                                      ingress_scope=ingress_scope)
            args = _packet_fields(packet, access, reference, CREATE_CONTRACT, path, 'allocation', 'namespace')
            creation = self._creation(args, access, path, session_id, packet.created_at, principal, auth_context, recover)
            return publish_api_session(self._bindings.writer.path, _SCOPE, creation, relay_path=path)


def _cleanup(value):
    fields = _fields(value, 'deleted_ids', 'redacted_ids', 'cascade_tables', *_PLAN_COUNTS, *_PLAN_DIGESTS)
    deleted, retained = (_array(fields[name]) for name in ('deleted_ids', 'redacted_ids'))
    for group in (deleted, retained):
        for row_id in group:
            integer(row_id, 1)
        check(group == tuple(sorted(set(group))), 'invalid Q packet cleanup row IDs')
    check(len(deleted) + len(retained) <= _MAX_ROWS and not set(deleted).intersection(retained),
          'invalid Q packet cleanup row scope')
    cascade = _array(fields['cascade_tables'])
    check(all(type(name) is str and name and name == name.lower() and '\0' not in name for name in cascade)
          and cascade == tuple(sorted(set(cascade))), 'invalid Q packet cleanup FK scope')
    for name in _PLAN_COUNTS:
        integer(fields[name])
    for name in _PLAN_DIGESTS:
        sha256(fields[name])
    return CleanupPlan(**fields)


class PrivateApiSessionDelete(_PacketFixture):
    """Persist and explicitly execute or recover one exact I plain deletion."""

    def prepare(self, *, request_id, target, deleted_at, next_active, principal, auth_context,
                access, ingress=None) -> PacketReference:
        path, _ = self._resources()
        self._check_access(access, DELETE, target, request_id, principal, auth_context)
        with self._lock:
            metadata = self._read_metadata(principal, auth_context)
            row = next((candidate for candidate in metadata.rows if candidate.id == target), None)
            request = ApiSessionDeletionRequest(
                request_id, target, principal, auth_context, deleted_at, metadata.authority,
                metadata.digest, row, next_active,
            )
            snapshot, command = prepare_api_deletion(request, metadata, self._bindings, self._guard, path)
            self._bindings.authorize(command)
            evidence = asdict(snapshot)
            del evidence['metadata']
            arguments = _json_data(dict(
                canonical_path=str(path), request=_without_identity(request), metadata=_without_identity(metadata),
                snapshot=evidence, command=_command_evidence(command),
            ))
            return self._store.prepare(
                access, contract=DELETE_CONTRACT, contract_version=_CONTRACT_VERSION,
                created_at=_packet_time(deleted_at), arguments=arguments, ingress=ingress,
            )

    def _deletion(self, args, access, path, target, created_at, principal, auth_context, recover=False):
        check(args['canonical_path'] == str(path), 'Q packet canonical path mismatch')
        fields = _fields(args['request'], *_DELETE_FIELDS)
        fields.update(expected=_authority(fields['expected']), expected_target=_metadata_row(fields['expected_target']))
        request = ApiSessionDeletionRequest(principal=principal, auth_context=auth_context, **fields)
        check((request.target, request.request_id, _packet_time(request.deleted_at)) ==
              (target, access.request_id, created_at), 'Q packet deletion request mismatch')
        metadata = _metadata(args['metadata'], principal, auth_context)
        evidence = _fields(args['snapshot'], 'cleanup', 'target_digest', 'published_digest', 'seal', 'version')
        check(integer(evidence['version'], 1) == 1, 'invalid Q packet deletion version')
        for name in ('target_digest', 'published_digest', 'seal'):
            sha256(evidence[name])
        evidence['cleanup'] = _cleanup(evidence['cleanup'])
        snapshot = ApiDeleteSnapshot(metadata=metadata, **evidence)
        fields, digest = _command_fields(args['command'], access, DELETE_POLICY, self._bindings)
        command = ConfigMutationCommand(
            principal=principal, auth_context=auth_context, expected=request.expected,
            parameters=canonical_parameters(deletion_parameters(request, snapshot)), **fields,
        )
        check(command.command_digest == digest, 'Q packet deletion command digest mismatch')
        return ApiDeletion(request, snapshot, command, self._bindings, self._guard, path, recover=recover)

    def _retry_ingress_prepare(self, target, *, access, principal, auth_context, deleted_at, ingress):
        """Reauthorize the saved I request and plan without observing or replanning cleanup."""
        path, _ = self._resources()
        self._check_access(access, DELETE, target, access.request_id, principal, auth_context)

        def verify(arguments):
            args = _fields(arguments, 'canonical_path', 'metadata', 'command', 'request', 'snapshot')
            deletion = self._deletion(args, access, path, target, _packet_time(deleted_at), principal, auth_context)
            request, snapshot, command = deletion.request, deletion.snapshot, deletion.command
            next_row = _deletion_scope(request, snapshot.metadata, self._bindings, self._guard)
            check(snapshot.version == 1 and hmac.compare_digest(
                snapshot.seal, _deletion_seal(self._bindings, snapshot, request, path)), 'invalid deletion snapshot seal')
            _authorize_deletion(request, snapshot.metadata, self._guard, next_row, command.command_digest)
            self._bindings.authorize(command)

        with self._lock:
            return self._store._retry_prepare(access, contract=DELETE_CONTRACT, contract_version=_CONTRACT_VERSION,
                                              created_at=_packet_time(deleted_at), verify_original=verify,
                                              ingress=ingress)

    def execute(self, target, reference, *, access, principal, auth_context, recover=False,
                upload_dir=None, codex_store=None, usage_ledger=None, ingress_scope=None) -> WriteReceipt:
        path, namespace = self._resources()
        check(upload_dir is None and codex_store is None and usage_ledger is None,
              'external cleanup dependencies are unsupported')
        check(type(reference) is PacketReference and type(recover) is bool, 'explicit Q packet reference required')
        self._check_access(access, DELETE, target, reference.request_id, principal, auth_context)
        with self._lock:
            packet = self._store.load(reference, access, expected_namespace=namespace.binding,
                                      ingress_scope=ingress_scope)
            args = _packet_fields(packet, access, reference, DELETE_CONTRACT, path, 'request', 'snapshot')
            deletion = self._deletion(args, access, path, target, packet.created_at, principal, auth_context, recover)
            return publish_api_deletion(self._authority, target, path, deletion,
                                        upload_dir=None, codex_store=None, usage_ledger=None)
