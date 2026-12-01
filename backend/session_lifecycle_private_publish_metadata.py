"""Private packets for fixed API rows and metadata drafts bound to their original fence."""

from datetime import datetime
from pathlib import Path
from _thread import RLock
from types import MappingProxyType

from .session_lifecycle_api_creation import (
    CREATE, POLICY as CREATE_POLICY, ApiSessionCreation, ApiSessionCreationAllocation, _UTC,
    _parameters as creation_parameters, prepare_api_session_creation,
)
from .session_lifecycle_codec import StorageError, check, integer, sha256, strictly_load
from .session_lifecycle_command_bindings import ConfigCommandBindings, check_lock_order
from .session_lifecycle_commands import PARAMETER_LIMIT, ConfigMutationCommand, _id, canonical_parameters
from .session_lifecycle_config_writer import WriteReceipt
from .session_lifecycle_coordination import inode, private_file
from .session_lifecycle_private_create_delete import (
    _array, _authority, _command_fields, _fields, _metadata, _packet_time, _without_identity,
)
from .session_lifecycle_private_fork_selection import _TARGET_FIELDS, _command_evidence, _json_data
from .session_lifecycle_private_packets import (
    SCHEMA, VERSION, PacketAccess, PacketNamespace, PacketReference, PrivateRequestPacketStore, PrivateRequestPacketV1,
)
from .session_lifecycle_session_bulk import SAVE, POLICY as SAVE_POLICY, _authorize_metadata_save, metadata_save_parameters
from .session_lifecycle_session_snapshot import MAX_SESSIONS, snapshot_seal
from .session_lifecycle_version_selection import _path
from .web_session_provider_authority import WebSessionProviderAuthority, _safe_title

ROW_CONTRACT = 'api-row-publish.v1'
METADATA_CONTRACT = 'session-metadata-save.v1'
_SCOPE = 'web-sessions'
_CONTRACT_VERSION = 1
_ROW_FIELDS = ('id', 'title', 'created_at', 'provider', 'since_id', 'pinned')


def _access(bindings, contract, action, target, request_id, principal, auth_context):
    return PacketAccess(request_id, action, target,
                        bindings.context_digest(['gm02r-principal', contract, _id(principal)]),
                        bindings.context_digest(['gm02r-auth-context', contract, _id(auth_context)]))


def row_packet_access(bindings, *, target, request_id, principal, auth_context):
    return _access(bindings, ROW_CONTRACT, CREATE, target, request_id, principal, auth_context)


def metadata_packet_access(bindings, *, request_id, principal, auth_context):
    return _access(bindings, METADATA_CONTRACT, SAVE, _SCOPE, request_id, principal, auth_context)


def _fixed_row(row, activate):
    check(type(row) is dict, 'exact fixed API row required')
    row = dict(row)
    check(row.keys() == set(_ROW_FIELDS), 'exact fixed API row required')
    _id(row['id'])
    check(type(activate) is bool and type(row['provider']) is str and row['provider'] == 'api'
          and type(row['since_id']) is int
          and row['since_id'] == 0 and row['pinned'] is False, 'fixed row must be an empty API session')
    check(type(row['title']) is str and row['title'] == _safe_title(row['title']), 'invalid fixed API row title')
    value = row['created_at']
    check(type(value) is str and _UTC.fullmatch(value), 'fixed UTC row creation time required')
    try:
        datetime.fromisoformat(value)
    except ValueError:
        raise StorageError('invalid fixed UTC row creation time') from None
    return row


def _check_access(access, expected):
    check(type(access) is PacketAccess and access == expected, 'R packet access mismatch')


def _check_reference(reference, recover):
    check(type(reference) is PacketReference and type(recover) is bool, 'explicit R packet reference required')


class _PacketFixture:
    """Lock and current resource checks shared by these two explicit adapters."""

    cross_store_atomic = False
    production_supported = False
    automatic_recovery_supported = False

    def __init__(self, authority=None, *, relay_db=None, bindings=None, guard=None, session_lock=None,
                 packet_store=None, native_path=None, enabled=False):
        self._authority = authority
        self._db = relay_db
        self._bindings = bindings
        self._guard = guard
        self._lock = session_lock
        self._store = packet_store
        self._native = native_path
        self._enabled = enabled

    def _resources(self, *, allow_sidecar=False):
        check(self._enabled is True, 'private publish or metadata adapter disabled')
        check(type(self._bindings) is ConfigCommandBindings and self._bindings.enabled is True
              and callable(self._guard) and isinstance(self._lock, RLock), 'explicit R fixture dependencies required')
        check_lock_order()
        writer = self._bindings.writer
        check(type(self._authority) is WebSessionProviderAuthority, 'explicit R session authority required')
        config = getattr(self._authority.legacy, 'LOOP_CONFIG', None)
        relay = getattr(self._authority.legacy, 'RELAY_DB', None)
        check(isinstance(config, (str, Path)) and Path(config).absolute() == writer.path, 'R config authority mismatch')
        if writer.canonical is None:
            check(allow_sidecar and self._db is None, 'bound canonical relay path required')
        else:
            path = _path(self._db)
            check(path == writer.canonical and (relay is None or _path(relay) == path),
                  'R canonical relay binding mismatch')
        check(type(self._store) is PrivateRequestPacketStore, 'explicit private packet store required')
        self._store._check()
        namespace = PacketNamespace.for_coordinator(writer, allow_sidecar=allow_sidecar)
        check(self._store._namespace == namespace, 'R packet namespace mismatch')
        return namespace

    def _native_evidence(self):
        if self._native is None:
            self._authority._require_native_snapshot_path(None)
            return None
        path = _path(self._native)
        try:
            check(path.resolve(strict=True) == path, 'resolved native metadata evidence path required')
            info = path.lstat()
            private_file(info)
        except (OSError, RuntimeError):
            raise StorageError('native metadata evidence unavailable') from None
        return self._bindings.context_digest(['gm02r-native-evidence', str(path), inode(info)])

    def _snapshot(self, principal, auth_context):
        return self._authority.read_session_metadata_snapshot(
            bindings=self._bindings, metadata_guard=self._guard, principal=principal,
            auth_context=auth_context, native_path=self._native,
        )

    def _prepare_packet(self, access, contract, created_at, arguments, native, *, ingress=None):
        check(native == self._native_evidence(), 'native metadata evidence changed during prepare')
        return self._store.prepare(
            access, contract=contract, contract_version=_CONTRACT_VERSION, created_at=_packet_time(created_at),
            arguments=_json_data(arguments | {'native_evidence': native}), ingress=ingress,
        )

    def _load_packet(self, reference, access, namespace, contract, *fields, ingress_scope=None):
        packet = self._store.load(reference, access, expected_namespace=namespace.binding, ingress_scope=ingress_scope)
        check(type(packet) is PrivateRequestPacketV1
              and (packet.schema, packet.version, packet.contract, packet.contract_version) ==
              (SCHEMA, VERSION, contract, _CONTRACT_VERSION)
              and packet.access == access,
              'invalid R packet contract or scope')
        return packet, self._packet_arguments(packet.arguments, *fields)

    def _packet_arguments(self, arguments, *fields):
        args = _fields(arguments, 'metadata', 'command', 'native_evidence', *fields)
        native = args.pop('native_evidence')
        check((native is None or sha256(native)) and native == self._native_evidence(),
              'R packet native metadata evidence mismatch')
        return args


class PrivateApiRowPublish(_PacketFixture):
    """Publish or recover a complete caller-fixed row through the G authority seam."""

    def prepare(self, row, *, activate, request_id, principal, auth_context, access) -> PacketReference:
        self._resources()
        row = _fixed_row(row, activate)
        _check_access(access, row_packet_access(self._bindings, target=row['id'], request_id=request_id,
                                                principal=principal, auth_context=auth_context))
        with self._lock:
            native = self._native_evidence()
            snapshot = self._snapshot(principal, auth_context)
            allocation = ApiSessionCreationAllocation(
                request_id, principal, auth_context, row['id'], row['title'], row['created_at'], activate,
                snapshot.authority, snapshot.digest, snapshot.seal,
            )
            path = self._bindings.writer.canonical
            command = prepare_api_session_creation(allocation, snapshot, self._bindings, self._guard, path,
                                                   native_path=self._native)
            self._bindings.authorize(command)
            evidence = sha256(strictly_load(command.parameters, PARAMETER_LIMIT)['namespace'])
            return self._prepare_packet(access, ROW_CONTRACT, row['created_at'], dict(
                row=row, activate=activate, allocation=_without_identity(allocation),
                metadata=_without_identity(snapshot), command=_command_evidence(command),
                canonical_path=str(path), namespace=evidence,
            ), native)

    def execute(self, row_id, reference, *, access, principal, auth_context, recover=False) -> WriteReceipt:
        namespace = self._resources()
        _check_reference(reference, recover)
        _check_access(access, row_packet_access(self._bindings, target=row_id, request_id=reference.request_id,
                                                principal=principal, auth_context=auth_context))
        with self._lock:
            packet, args = self._load_packet(reference, access, namespace, ROW_CONTRACT, 'row', 'activate',
                                             'allocation', 'canonical_path', 'namespace')
            path = self._bindings.writer.canonical
            check(args['canonical_path'] == str(path), 'R row packet canonical path mismatch')
            activate = args['activate']
            row = _fixed_row(_fields(args['row'], *_ROW_FIELDS), activate)
            values = _fields(args['allocation'], *_TARGET_FIELDS)
            values['expected'] = _authority(values['expected'])
            allocation = ApiSessionCreationAllocation(principal=principal, auth_context=auth_context, **values)
            check((row_id, reference.request_id, packet.created_at, activate, row) ==
                  (allocation.session_id, allocation.request_id, _packet_time(allocation.created_at),
                   allocation.activate, allocation.row), 'R fixed row and allocation mismatch')
            snapshot = _metadata(args['metadata'], principal, auth_context)
            fields, digest = _command_fields(args['command'], access, CREATE_POLICY, self._bindings)
            command = ConfigMutationCommand(
                principal=principal, auth_context=auth_context, expected=allocation.expected,
                parameters=canonical_parameters(creation_parameters(allocation, sha256(args['namespace']))), **fields,
            )
            check(command.command_digest == digest, 'R row packet command digest mismatch')
            creation = ApiSessionCreation(allocation, snapshot, command, self._bindings, self._guard,
                                          path, self._native, recover)
            return self._authority.publish_row(row, activate=activate, creation=creation)


def _check_fence(snapshot, generation, seal, metadata_digest):
    check((integer(generation), sha256(seal)) == (snapshot.authority.generation, snapshot.seal)
          and (metadata_digest is None or sha256(metadata_digest) == snapshot.digest),
          'stale metadata draft fence')


class PrivateSessionMetadataSave(_PacketFixture):
    """Use the caller's editing fence before persisting a draft or executing it through F."""

    def read_basis(self, *, principal, auth_context):
        self._resources(allow_sidecar=True)
        with self._lock:
            return self._snapshot(principal, auth_context)

    def prepare(self, requested_rows, *, expected_generation, expected_snapshot_sha, request_id, principal,
                auth_context, created_at, access, active=None, expected_metadata_digest=None, ingress=None) -> PacketReference:
        self._resources(allow_sidecar=True)
        _check_access(access, metadata_packet_access(self._bindings, request_id=request_id,
                                                     principal=principal, auth_context=auth_context))
        with self._lock:
            native = self._native_evidence()
            snapshot = self._snapshot(principal, auth_context)
            _check_fence(snapshot, expected_generation, expected_snapshot_sha, expected_metadata_digest)
            check(type(requested_rows) in (list, tuple) and len(requested_rows) <= MAX_SESSIONS
                  and all(type(row) is dict for row in requested_rows), 'invalid R draft rows')
            rows = [dict(row) for row in requested_rows]
            body = metadata_save_parameters(snapshot, rows, active)
            command = ConfigMutationCommand.create(
                body=body, request_id=request_id, action=SAVE, target=_SCOPE, provider='api',
                principal=principal, auth_context=auth_context, expected=snapshot.authority,
                validation_policy=SAVE_POLICY, fallback_digest=self._bindings.context_digest(None),
            )
            self._bindings.authorize(command)
            _authorize_metadata_save(snapshot, body, self._guard, command.command_digest)
            return self._prepare_packet(access, METADATA_CONTRACT, created_at, dict(
                fence=dict(generation=expected_generation, snapshot_sha=expected_snapshot_sha,
                           metadata_digest=snapshot.digest),
                metadata=_without_identity(snapshot), rows=rows, active=active, command=_command_evidence(command),
            ), native, ingress=ingress)

    def _draft(self, args, access, principal, auth_context):
        snapshot = _metadata(args['metadata'], principal, auth_context)
        fence = _fields(args['fence'], 'generation', 'snapshot_sha', 'metadata_digest')
        _check_fence(snapshot, fence['generation'], fence['snapshot_sha'], sha256(fence['metadata_digest']))
        rows = []
        for value in _array(args['rows']):
            check(type(value) is MappingProxyType and 'id' in value and value.keys() <= {'id', 'title', 'pinned'},
                  'invalid R draft row fields')
            rows.append(_fields(value, *value.keys()))
        active = args['active']
        body = metadata_save_parameters(snapshot, rows, active)
        fields, digest = _command_fields(args['command'], access, SAVE_POLICY, self._bindings)
        command = ConfigMutationCommand(
            principal=principal, auth_context=auth_context, expected=snapshot.authority,
            parameters=canonical_parameters(body), **fields,
        )
        check(command.command_digest == digest, 'R metadata packet command digest mismatch')
        return snapshot, rows, active, body, command

    def retry_ingress_prepare(self, *, access, principal, auth_context, created_at, ingress):
        """Compare ingress evidence and authorize the original F draft without observing new config."""
        self._resources(allow_sidecar=True)
        _check_access(access, metadata_packet_access(self._bindings, request_id=access.request_id,
                                                     principal=principal, auth_context=auth_context))

        def verify(arguments):
            args = self._packet_arguments(arguments, 'fence', 'rows', 'active')
            snapshot, _, _, body, command = self._draft(args, access, principal, auth_context)
            check(snapshot.seal == snapshot_seal(self._bindings, snapshot), 'invalid session metadata seal')
            self._bindings.authorize(command)
            _authorize_metadata_save(snapshot, body, self._guard, command.command_digest)

        with self._lock:
            return self._store._retry_prepare(access, contract=METADATA_CONTRACT, contract_version=_CONTRACT_VERSION,
                                              created_at=_packet_time(created_at), verify_original=verify,
                                              ingress=ingress)

    def execute(self, reference, *, access, principal, auth_context, recover=False, ingress_scope=None) -> WriteReceipt:
        namespace = self._resources(allow_sidecar=True)
        _check_reference(reference, recover)
        _check_access(access, metadata_packet_access(self._bindings, request_id=reference.request_id,
                                                     principal=principal, auth_context=auth_context))
        with self._lock:
            _, args = self._load_packet(reference, access, namespace, METADATA_CONTRACT, 'fence', 'rows', 'active',
                                        ingress_scope=ingress_scope)
            snapshot, rows, active, _, command = self._draft(args, access, principal, auth_context)
            return self._authority.save_sessions(rows, active, snapshot=snapshot, command=command,
                                                 bindings=self._bindings, metadata_guard=self._guard, recover=recover,
                                                 native_path=self._native)
