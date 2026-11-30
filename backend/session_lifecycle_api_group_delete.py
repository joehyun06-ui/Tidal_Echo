"""Explicit fixture-only deletion of one published API logical version group."""

from _thread import RLock
from dataclasses import asdict, dataclass, replace
from datetime import datetime
import hmac
from pathlib import Path

from .session_lifecycle_api_creation import _UTC
from .session_lifecycle_api_delete import _metadata
from .session_lifecycle_api_delete_plan import CLOSED
from .session_lifecycle_api_group_delete_plan import (
    PROOF, PROOF_SQL, GroupCleanupPlan, apply_group_cleanup, plan_group_cleanup, verify_group_cleanup,
)
from .session_lifecycle_api_fork import _schema
from .session_lifecycle_codec import StorageError, check, sha256
from .session_lifecycle_command_bindings import ConfigCommandBindings
from .session_lifecycle_commands import ConfigMutationCommand, _id, canonical_parameters
from .session_lifecycle_config_writer import Authority, ConfigProof, _json
from .session_lifecycle_coordination import inode, private_file
from .session_lifecycle_session_snapshot import SessionMetadataRow, require_access
from .session_lifecycle_version_selection import (
    EDGES, VersionEdge, _canonical_reads, _dependencies, _graph, _path, _placeholders, _schemas,
)
from .web_session_delete import LEGACY_SESSION_ID, _DELETED_API_SESSION
from .web_session_provider_authority import DELETED_SESSIONS_KEY, WebSessionProviderAuthority

ACTION = 'version.group.delete.api.v1'
POLICY = 'gm02l-api-version-group-delete-v1'
_RESERVED = frozenset((LEGACY_SESSION_ID, _DELETED_API_SESSION))


@dataclass(frozen=True)
class ApiVersionGroupDeletionRequest:
    request_id: str
    principal: str
    auth_context: str
    root: str
    deleted_at: str
    fallback_session_id: str | None = None
    version: int = 1

    def __post_init__(self):
        for value in (self.request_id, self.principal, self.auth_context, self.root):
            _id(value)
        if self.fallback_session_id is not None:
            _id(self.fallback_session_id)
        check(type(self.version) is int and self.version == 1 and self.root not in _RESERVED,
              'invalid group deletion request')
        check(type(self.deleted_at) is str and _UTC.fullmatch(self.deleted_at), 'fixed UTC deletion time required')
        try:
            datetime.fromisoformat(self.deleted_at)
        except ValueError as exc:
            raise StorageError('invalid UTC deletion time') from exc


@dataclass(frozen=True)
class ApiVersionGroupDeleteSnapshot:
    authority: Authority
    database: tuple[str, tuple[int, int]]
    config_digest: str
    metadata_digest: str
    published_config_digest: str
    ordered_session_rows: tuple[tuple[str, str, str], ...]
    stored_active: tuple[bool, str | None]
    tombstone_digest: str
    independent: tuple[str, ...]
    group: tuple[str, ...]
    edges: tuple[VersionEdge, ...]
    selection: str | None
    graph_digest: str
    cleanup: GroupCleanupPlan
    seal: str = ''


@dataclass(frozen=True)
class ApiVersionGroupDeletion:
    request: ApiVersionGroupDeletionRequest
    snapshot: ApiVersionGroupDeleteSnapshot
    command: ConfigMutationCommand
    bindings: ConfigCommandBindings
    guard: object
    canonical_path: str | Path
    session_lock: RLock
    recover: bool = False


@dataclass(frozen=True)
class ApiVersionGroupDeletionReceipt:
    request_id: str
    state: str
    generation: int | None
    recovery: str | None
    group: tuple[str, ...]
    canonical_cleanup_committed: bool | None
    group_publication_committed: bool
    historical: bool
    deleted_count: int | None
    redacted_count: int | None


def _authorize(request, guard, group=(), command_digest=None):
    def require(permission, sid=None):
        row = None if sid is None else SessionMetadataRow(sid, '', False, 'api')
        require_access(guard, 'api-version-group-delete', request.principal, request.auth_context,
                       permission, row, command_digest)

    require('group-delete')
    require('graph-read', request.root)
    require('graph-write', request.root)
    for sid in (group or (request.root,)):
        for permission in ('read', 'write', 'delete', 'content-delete', 'context-delete'):
            require(permission, sid)
    if request.fallback_session_id is not None:
        for permission in ('fallback-read', 'fallback-use', 'active-write'):
            require(permission, request.fallback_session_id)


def _digest_config(bindings, config):
    return bindings.context_digest(['gm02l-config', config])


def _published_config(config, request, group):
    ids = set(group)
    out = dict(config, sessions=[row for row in config['sessions'] if row['id'] not in ids])
    out[DELETED_SESSIONS_KEY] = [*(config.get(DELETED_SESSIONS_KEY) or ()),
                                 *({'id': sid, 'provider': 'api', 'deleted_at': request.deleted_at} for sid in group)]
    if request.fallback_session_id is not None:
        out['active_session'] = request.fallback_session_id
    return out


def _live_survivors(conn, candidates):
    if not candidates:
        return ()
    values = _placeholders(candidates)
    internal = {row[0] for row in conn.execute(
        f'SELECT trim(version_id) FROM main.{EDGES} WHERE trim(version_id) IN ({values})', candidates)}
    closed = {row[0] for row in conn.execute(
        f'SELECT trim(session_id) FROM main.{CLOSED} WHERE trim(session_id) IN ({values})', candidates)
    } if _schema(conn, CLOSED) is not None else set()
    return tuple(sid for sid in candidates if sid not in internal and sid not in closed)


def _read_scope(conn, config, request, group, bindings):
    rows, present, stored, meta_digest, _ = _metadata(config, bindings)
    api = {row.id for row in rows if row.provider == 'api'} - _RESERVED
    check(set(group) <= api, 'group requires published API members')
    independent = _live_survivors(conn, tuple(sorted(api - set(group))))
    check(independent, 'group requires an external visible API survivor')
    active_is_member = (stored or '').strip() in group
    if active_is_member:
        check(request.fallback_session_id in independent, 'explicit visible API fallback required')
    else:
        check(request.fallback_session_id is None, 'fallback requires stored active group member')
    raw_rows = tuple((row.id, row.provider, bindings.context_digest(['gm02l-row', raw]))
                     for row, raw in zip(rows, config['sessions'], strict=True))
    return meta_digest, (present, stored), raw_rows, independent


def _snapshot_seal(bindings, snapshot, request):
    values = asdict(snapshot)
    del values['seal']
    return bindings.context_digest([POLICY, values, asdict(request)])


def _observe(conn, head, config, request, bindings, path, guard, command_digest=None):
    with _canonical_reads(conn):
        info = path.lstat()
        private_file(info)
        _schemas(conn)
        group, edges, selection = _graph(conn, request.root, request.root)
        _authorize(request, guard, group, command_digest)
        meta, active, rows, independent = _read_scope(conn, config, request, group, bindings)
        group_edges = tuple(edges.values())
        published = _published_config(config, request, group)
        _metadata(published, bindings)
    cleanup = plan_group_cleanup(conn, group, group_edges, independent, bindings)
    snap = ApiVersionGroupDeleteSnapshot(
        head, (str(path), inode(info)), _digest_config(bindings, config), meta, _digest_config(bindings, published),
        rows, active, bindings.context_digest(['gm02l-tombstones', config.get(DELETED_SESSIONS_KEY)]),
        independent, group, group_edges, selection,
        bindings.context_digest(['gm02l-graph', group, [asdict(edge) for edge in group_edges], selection]), cleanup,
    )
    return replace(snap, seal=_snapshot_seal(bindings, snap, request))


def _parameters(request, snap):
    return dict(request=asdict(request), group=list(snap.group), graph=snap.graph_digest, snapshot=snap.seal)


def prepare_api_group_deletion(request, *, relay_db, bindings, guard, session_lock):
    """Read both authorities under the fixture gate without building or repairing schema."""
    path = _dependencies(bindings, guard, relay_db, session_lock)
    check(type(request) is ApiVersionGroupDeletionRequest, 'fixed group deletion request required')

    def authorize():
        _authorize(request, guard)

    def observe(head, config, conn):
        snapshot = _observe(conn, head, config, request, bindings, path, guard)
        _authorize(request, guard, snapshot.group)
        return snapshot

    authorize()
    with session_lock:
        snap = bindings.writer.read_clean(authorize, observe, with_connection=True)
    command = ConfigMutationCommand.create(
        body=_parameters(request, snap), request_id=request.request_id, principal=request.principal,
        auth_context=request.auth_context, action=ACTION, target=request.root, provider='api',
        expected=snap.authority, validation_policy=POLICY, fallback_digest=bindings.context_digest(None),
    )
    return snap, command


@dataclass(frozen=True)
class CanonicalGroupDeletionEffect:
    path: Path
    deletion: ApiVersionGroupDeletion

    @property
    def request(self):
        return self.deletion.request

    @property
    def snapshot(self):
        return self.deletion.snapshot

    @property
    def command(self):
        return self.deletion.command

    @property
    def bindings(self):
        return self.deletion.bindings

    @property
    def attestation(self):
        return _json({'snapshot': self.snapshot.seal})

    def check_binding(self, writer, attestation):
        request, snap, cmd = self.request, self.snapshot, self.command
        check(type(request) is ApiVersionGroupDeletionRequest and type(snap) is ApiVersionGroupDeleteSnapshot
              and type(cmd) is ConfigMutationCommand and type(self.deletion.recover) is bool
              and isinstance(self.deletion.session_lock, RLock) and self.deletion.session_lock._is_owned()
              and self.bindings.writer is writer and self.path == _path(self.deletion.canonical_path)
              and str(self.path) == snap.database[0], 'group deletion command or fixture binding required')
        check(attestation == self.attestation and hmac.compare_digest(
            snap.seal, _snapshot_seal(self.bindings, snap, request)), 'invalid group deletion snapshot seal')
        check((cmd.action, cmd.target, cmd.provider, cmd.validation_policy, cmd.request_id, cmd.principal,
               cmd.auth_context, cmd.expected) ==
              (ACTION, request.root, 'api', POLICY, request.request_id, request.principal,
               request.auth_context, snap.authority)
              and cmd.parameters == canonical_parameters(_parameters(request, snap)),
              'group deletion command mismatch')

    def publish_config(self, config):
        return _published_config(config, self.request, self.snapshot.group)

    def verify_config(self, head, config, published):
        snap = self.snapshot
        check(head == snap.authority, 'stale group deletion authority')
        expected = snap.published_config_digest if published else snap.config_digest
        check(_digest_config(self.bindings, config) == expected, 'group deletion config evidence changed')

    def _proof(self):
        request, snap, digest = self.request, self.snapshot, self.bindings.context_digest
        plan = snap.cleanup
        return dict(
            status='canonical_committed', request_id=request.request_id, root=request.root,
            command_digest=self.command.command_digest, principal_digest=digest(['gm02l-actor', request.principal]),
            group=list(snap.group), graph=snap.graph_digest, previous_selection=snap.selection,
            original_generation=snap.authority.generation, original_metadata_digest=snap.metadata_digest,
            deleted_digest=digest(['gm02l-deleted', plan.deleted_ids]), deleted_count=len(plan.deleted_ids),
            redacted_digest=digest(['gm02l-redacted-ids', plan.redacted_ids]), redacted_count=len(plan.redacted_ids),
            plan_digest=digest(['gm02l-plan', asdict(plan)]), closed=list(snap.group), fallback=request.fallback_session_id,
            deleted_at=request.deleted_at, snapshot=snap.seal,
        )

    def _proof_seal(self, value):
        return self.bindings.context_digest(['gm02l-effect', value])

    def apply(self, conn):
        snap, request = self.snapshot, self.request
        identity, config = self.bindings.writer._live()
        check(identity == snap.authority.identity, 'group deletion config authority changed')
        observed = _observe(conn, snap.authority, config, request, self.bindings, self.path,
                            self.deletion.guard, self.command.command_digest)
        check(observed == snap, 'stale group deletion snapshot')
        value = self._proof()
        apply_group_cleanup(conn, snap.group, snap.cleanup, (
            request.request_id, request.root, _json(value), self._proof_seal(value),
        ), self.bindings._fault)
        self.verify(conn)

    def verify(self, conn, *, current=True):
        if conn.in_transaction:
            self._verify(conn, current)
        else:
            with conn:
                conn.execute('BEGIN')
                self._verify(conn, current)

    def _verify(self, conn, current):
        with _canonical_reads(conn):
            check(_schema(conn, PROOF) == PROOF_SQL, 'group deletion proof schema unavailable')
            row = conn.execute(f"""SELECT CASE WHEN typeof(evidence)='text'
                AND length(CAST(evidence AS BLOB))<=32768 THEN evidence END, seal
                FROM main.{PROOF} WHERE request_id=? AND root=?""",
                               (self.request.request_id, self.request.root)).fetchone()
            value = self._proof()
            check(row is not None and row[0] == _json(value)
                  and hmac.compare_digest(sha256(row[1]), self._proof_seal(value)), 'invalid group deletion proof')
        if current:
            snap = self.snapshot
            verify_group_cleanup(conn, snap.group, snap.independent, snap.cleanup, self.bindings)
            with _canonical_reads(conn):
                survivors = _live_survivors(conn, snap.independent)
                check(survivors and (self.request.fallback_session_id is None or
                                     self.request.fallback_session_id in survivors),
                      'group deletion fallback or survivor changed')


def publish_api_group_deletion(authority, root, relay_db, deletion, *, upload_dir, codex_store, usage_ledger):
    check(upload_dir is None and codex_store is None and usage_ledger is None,
          'external group cleanup dependencies unsupported')
    check(type(deletion) is ApiVersionGroupDeletion and type(authority) is WebSessionProviderAuthority
          and type(deletion.request) is ApiVersionGroupDeletionRequest
          and type(deletion.snapshot) is ApiVersionGroupDeleteSnapshot, 'explicit group deletion dependencies required')
    path = _dependencies(deletion.bindings, deletion.guard, relay_db, deletion.session_lock)
    bindings, cmd, request, snap = deletion.bindings, deletion.command, deletion.request, deletion.snapshot
    config = getattr(authority.legacy, 'LOOP_CONFIG', None)
    relay = getattr(authority.legacy, 'RELAY_DB', None)
    check(root == request.root and authority._historical_provider is None and (relay is None or _path(relay) == path)
          and isinstance(config, (str, Path)) and Path(config).absolute() == bindings.writer.path,
          'group deletion authority binding unavailable')

    def authorize():
        _authorize(request, deletion.guard, snap.group, cmd.command_digest)

    def verify(head, config, published, _source):
        effect.verify_config(head, config, published)

    def seal(encoded, generation, identity):
        return bindings.context_digest(['gm02l-publication', encoded, generation, identity])

    effect = CanonicalGroupDeletionEffect(path, deletion)
    with deletion.session_lock:
        effect.check_binding(bindings.writer, effect.attestation)
        authorize()
        proof = ConfigProof(effect.attestation, None, lambda _, value: _json(value).encode(), verify, seal,
                            effect=effect)
        receipt = bindings.run(cmd, action=ACTION, target=root, provider='api', body=_parameters(request, snap),
                               policy=POLICY, path=config, transform=lambda *_: None, validate=lambda *_: None,
                               context=authorize, recover=deletion.recover, proof=proof)
    complete = receipt.state in ('committed', 'already_committed')
    if complete:
        committed = receipt.committed
        check(committed is not None and committed.generation == snap.authority.generation + 1
              and hmac.compare_digest(committed.seal, seal(committed.request, committed.generation,
                                                           committed.identity)), 'invalid group publication seal')
    return ApiVersionGroupDeletionReceipt(
        receipt.request_id, receipt.state, receipt.generation, receipt.recovery, snap.group,
        True if complete else None, complete, receipt.state == 'already_committed',
        len(snap.cleanup.deleted_ids) if complete else None, len(snap.cleanup.redacted_ids) if complete else None,
    )
