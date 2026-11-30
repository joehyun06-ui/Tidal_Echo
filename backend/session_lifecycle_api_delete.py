"""Fixture-only plain API cleanup and recoverable tombstone publication."""

from dataclasses import asdict, dataclass, replace
from datetime import datetime
import hmac
from pathlib import Path
import sqlite3

from .session_lifecycle_api_creation import _UTC
from .session_lifecycle_api_delete_plan import CleanupPlan, RECEIPT, RECEIPT_SQL, cleanup_sql, plan_cleanup, verify_cleanup
from .session_lifecycle_api_fork import _json, _path, _schema
from .session_lifecycle_codec import StorageError, check, sha256, strictly_load
from .session_lifecycle_command_bindings import ConfigCommandBindings, check_lock_order
from .session_lifecycle_commands import ConfigMutationCommand, _id
from .session_lifecycle_config_writer import Authority, ConfigProof
from .session_lifecycle_session_snapshot import (
    SessionMetadataRow, SessionMetadataSnapshot, inspect_metadata, require_access, snapshot_seal,
)
from .web_session_delete import LEGACY_SESSION_ID, _DELETED_API_SESSION
from .web_session_provider_authority import DELETED_SESSIONS_KEY, WebSessionProviderAuthority, WebSessionProviderAuthorityError

DELETE = 'session.delete.api.v1'
POLICY = 'plain-api-delete-v1'


@dataclass(frozen=True)
class ApiSessionDeletionRequest:
    request_id: str
    target: str
    principal: str
    auth_context: str
    deleted_at: str
    expected: Authority
    metadata_digest: str
    expected_target: SessionMetadataRow
    next_active: str | None = None
    version: int = 1
    provider: str = 'api'

    def __post_init__(self):
        for value in (self.request_id, self.target, self.principal, self.auth_context):
            _id(value)
        check(self.target not in (LEGACY_SESSION_ID, _DELETED_API_SESSION) and self.provider == 'api'
              and type(self.version) is int and self.version == 1, 'plain API deletion request required')
        if self.next_active is not None:
            _id(self.next_active)
        check(type(self.expected_target) is SessionMetadataRow and
              (self.expected_target.id, self.expected_target.provider) == (self.target, 'api'),
              'plain API target evidence required')
        check(type(self.expected) is Authority and sha256(self.metadata_digest), 'invalid deletion authority')
        check(type(self.deleted_at) is str and _UTC.fullmatch(self.deleted_at), 'fixed UTC deletion time required')
        try:
            datetime.fromisoformat(self.deleted_at)
        except ValueError as exc:
            raise StorageError('invalid UTC deletion time') from exc

    @property
    def tombstone(self):
        return {'id': self.target, 'provider': 'api', 'deleted_at': self.deleted_at}


@dataclass(frozen=True)
class ApiDeleteSnapshot:
    metadata: SessionMetadataSnapshot
    cleanup: CleanupPlan
    target_digest: str
    published_digest: str
    seal: str
    version: int = 1


@dataclass(frozen=True)
class ApiDeletion:
    request: ApiSessionDeletionRequest
    snapshot: ApiDeleteSnapshot
    command: ConfigMutationCommand
    bindings: ConfigCommandBindings
    guard: object
    canonical_path: str | Path
    recover: bool = False


def _scope(request, metadata, bindings, guard):
    check(type(request) is ApiSessionDeletionRequest and type(metadata) is SessionMetadataSnapshot
          and metadata.scope == 'web-sessions' and metadata.version == 1
          and type(bindings) is ConfigCommandBindings and bindings.enabled is True and callable(guard),
          'explicit plain deletion dependencies required')
    check((request.principal, request.auth_context, request.expected, request.metadata_digest) ==
          (metadata.principal, metadata.auth_context, metadata.authority, metadata.digest),
          'deletion snapshot identity mismatch')
    check(hmac.compare_digest(metadata.seal, snapshot_seal(bindings, metadata)), 'invalid deletion authority seal')
    check(request.expected_target in metadata.rows, 'plain API target missing from snapshot')
    api = {row.id: row for row in metadata.rows if row.provider == 'api' and row.id != request.target
           and row.id not in (LEGACY_SESSION_ID, _DELETED_API_SESSION)}
    check(api, 'last API session cannot be deleted')
    if metadata.stored_active == request.target:
        check(request.next_active in api, 'explicit next_active API session required')
        return api[request.next_active]
    check(request.next_active is None, 'next_active requires raw stored active target')
    return None


def _authorize(request, metadata, guard, next_row, command_digest=None):
    def require(permission, row=None):
        require_access(guard, metadata.scope, request.principal, request.auth_context, permission, row, command_digest)

    require('list')
    for row in metadata.rows:
        require('read', row)
    for permission in ('delete', 'content-delete', 'context-delete'):
        require(permission, request.expected_target)
    if next_row is not None:
        require('active', request.expected_target)
        require('active', next_row)


def _metadata(config, bindings):
    try:
        return inspect_metadata(config, bindings, None)
    except WebSessionProviderAuthorityError as exc:
        raise StorageError('invalid plain API config authority') from exc


def _published_config(config, request):
    out = dict(config, sessions=[row for row in config['sessions'] if row['id'] != request.target])
    out[DELETED_SESSIONS_KEY] = [*(config.get(DELETED_SESSIONS_KEY) or ()), request.tombstone]
    if request.next_active is not None:
        out['active_session'] = request.next_active
    return out


def _verify_before(head, config, request, metadata, bindings):
    check(head == request.expected, 'stale deletion generation or identity')
    rows, present, active, digest, immutable = _metadata(config, bindings)
    check((rows, present, active, digest, immutable) == (metadata.rows, metadata.stored_active_present,
          metadata.stored_active, metadata.digest, metadata.immutable_digest), 'stale deletion config metadata')
    raw = [row for row in config['sessions'] if row['id'] == request.target and row.get('provider') == 'api']
    check(len(raw) == 1, 'plain API raw target evidence missing')
    return bindings.context_digest(['gm02i-target', raw[0]])


def _seal_snapshot(bindings, snapshot, request, path):
    values = asdict(snapshot)
    del values['seal']
    return bindings.context_digest(['gm02i-snapshot-v1', values, asdict(request), str(path)])


def _parameters(request, snapshot):
    return {'tombstone': request.tombstone, 'next_active': request.next_active, 'snapshot': snapshot.seal,
            'target_digest': snapshot.target_digest, 'version': request.version}


def prepare_api_deletion(request, metadata, bindings, guard, relay_db):
    next_row = _scope(request, metadata, bindings, guard)
    path = _path(relay_db)
    check(path == bindings.writer.canonical, 'deletion canonical path mismatch')

    def authorize():
        _authorize(request, metadata, guard, next_row)

    def inspect(head, config, conn):
        target = _verify_before(head, config, request, metadata, bindings)
        cleanup = plan_cleanup(conn, request.target, bindings)
        snapshot = ApiDeleteSnapshot(metadata, cleanup, target, _metadata(_published_config(config, request), bindings)[3], '')
        authorize()
        return replace(snapshot, seal=_seal_snapshot(bindings, snapshot, request, path))

    authorize()
    snap = bindings.writer.read_clean(authorize, inspect, with_connection=True)
    command = ConfigMutationCommand.create(body=_parameters(request, snap), request_id=request.request_id,
                                            principal=request.principal, auth_context=request.auth_context,
                                            expected=request.expected, target=request.target, action=DELETE,
                                            provider='api', validation_policy=POLICY,
                                            fallback_digest=bindings.context_digest(None))
    return snap, command


@dataclass(frozen=True)
class CanonicalDeleteEffect:
    path: Path
    request: ApiSessionDeletionRequest
    snapshot: ApiDeleteSnapshot
    command: ConfigMutationCommand
    bindings: ConfigCommandBindings

    def publish_config(self, config):
        return _published_config(config, self.request)

    def _proof(self):
        request, plan = self.request, self.snapshot.cleanup
        return {
            'status': 'canonical_committed', 'request_id': request.request_id, 'target': request.target,
            'provider': 'api', 'command_digest': self.command.command_digest,
            'principal_digest': self.bindings.context_digest(['gm02i-principal', request.principal]),
            'snapshot_digest': self.snapshot.seal, 'config_generation': request.expected.generation,
            'deleted_count': len(plan.deleted_ids),
            'deleted_ids_digest': self.bindings.context_digest(['gm02i-deleted-ids', plan.deleted_ids]),
            'redacted_count': len(plan.redacted_ids),
            'redacted_ids_digest': self.bindings.context_digest(['gm02i-redacted-ids', plan.redacted_ids]),
            'closed_marker': request.target, 'removed_context_digest': plan.context_digest,
            'removed_context_count': plan.context_count, 'removed_job_count': plan.job_count,
            'removed_fork_count': plan.fork_count, 'deleted_at': request.deleted_at,
        }

    def _seal(self, payload):
        return self.bindings.context_digest(['gm02i-effect-v1', payload])

    def apply(self, conn):
        request, plan = self.request, self.snapshot.cleanup
        check(plan_cleanup(conn, request.target, self.bindings) == plan, 'deletion canonical snapshot changed')
        with cleanup_sql(conn, request.target, plan):
            payload = self._proof()
            conn.execute('INSERT INTO gm02i_deletions VALUES (?,?,?,?)',
                         (request.request_id, request.target, _json(payload), self._seal(payload)))
        self.verify(conn)

    def _verify(self, conn, current):
        check(_schema(conn, RECEIPT) == RECEIPT_SQL, 'deletion proof missing')
        row = conn.execute('SELECT evidence,seal FROM gm02i_deletions WHERE request_id=? AND target=?',
                           (self.request.request_id, self.request.target)).fetchone()
        check(row is not None and type(row[0]) is str and len(row[0]) <= 4096, 'deletion proof missing')
        payload = self._proof()
        check(row[0] == _json(payload) and hmac.compare_digest(sha256(row[1]), self._seal(payload)),
              'invalid canonical deletion proof')
        if current:
            verify_cleanup(conn, self.request.target, self.snapshot.cleanup, self.bindings)

    def verify(self, conn, *, current=True):
        try:
            if conn.in_transaction:
                self._verify(conn, current)
            else:
                with conn:
                    conn.execute('BEGIN')
                    self._verify(conn, current)
        except sqlite3.Error as exc:
            raise StorageError('canonical deletion proof unavailable') from exc


def publish_api_deletion(authority, target, relay_db, deletion, *, upload_dir, codex_store, usage_ledger):
    check(upload_dir is None and codex_store is None and usage_ledger is None,
          'external cleanup dependencies are unsupported')
    check(type(deletion) is ApiDeletion and type(deletion.snapshot) is ApiDeleteSnapshot
          and type(deletion.command) is ConfigMutationCommand and type(authority) is WebSessionProviderAuthority,
          'explicit deletion dependencies required')
    check(authority._historical_provider is None, 'native authority cleanup is unsupported')
    request, snap, command, bindings = deletion.request, deletion.snapshot, deletion.command, deletion.bindings
    next_row = _scope(request, snap.metadata, bindings, deletion.guard)
    path = _path(relay_db)
    configured = getattr(authority.legacy, 'RELAY_DB', None)
    check(target == request.target and path == _path(deletion.canonical_path) == bindings.writer.canonical
          and (configured is None or path == _path(configured)), 'deletion target or canonical path mismatch')
    check(snap.version == 1 and hmac.compare_digest(snap.seal, _seal_snapshot(bindings, snap, request, path)),
          'invalid deletion snapshot seal')
    check((command.request_id, command.principal, command.auth_context, command.expected) ==
          (request.request_id, request.principal, request.auth_context, request.expected),
          'deletion command identity mismatch')

    def authorize():
        _authorize(request, snap.metadata, deletion.guard, next_row, command.command_digest)

    def verify(head, config, published, _source):
        check(head == request.expected, 'stale deletion generation or identity')
        if published:
            check(_metadata(config, bindings)[3] == snap.published_digest, 'tombstone publication changed')
        else:
            check(_verify_before(head, config, request, snap.metadata, bindings) == snap.target_digest,
                  'deletion target evidence changed')

    def seal(encoded, generation, identity):
        return bindings.context_digest(['gm02i-publication-v1', encoded, generation, identity])

    check_lock_order()
    authorize()
    effect = CanonicalDeleteEffect(path, request, snap, command, bindings)
    proof = ConfigProof(_json({'snapshot': snap.seal}), None, lambda _, cfg: _json(cfg).encode(), verify, seal,
                        effect=effect)
    receipt = bindings.run(command, action=DELETE, target=request.target, provider='api',
                           body=_parameters(request, snap), policy=POLICY, path=authority.legacy.LOOP_CONFIG,
                           context=authorize, recover=deletion.recover, proof=proof,
                           validate=lambda *_: None, transform=lambda *_: None)
    if receipt.state in ('committed', 'already_committed'):
        committed = receipt.committed
        check(committed is not None and committed.generation == request.expected.generation + 1
              and hmac.compare_digest(committed.seal, seal(committed.request, committed.generation, committed.identity)),
              'invalid tombstone publication seal')
    return replace(receipt, committed=None)
