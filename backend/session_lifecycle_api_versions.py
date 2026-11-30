"""Explicit fixture-only API edit/regenerate reservation and recoverable publication."""

from dataclasses import asdict, dataclass, replace
from datetime import datetime
import hashlib
import hmac
import json
from pathlib import Path
import sqlite3
from _thread import RLock

from .session_lifecycle_api_creation import _UTC, _matches_row
from .session_lifecycle_api_fork import _context, _rows, _schema
from .session_lifecycle_api_namespace import inspect_namespace
from .session_lifecycle_codec import StorageError, check, integer, sha256, strictly_load
from .session_lifecycle_command_bindings import ConfigCommandBindings
from .session_lifecycle_commands import ConfigMutationCommand, _id, canonical_parameters
from .session_lifecycle_config_writer import Authority, ConfigProof, _json
from .session_lifecycle_coordination import inode, private_file
from .session_lifecycle_fence import GENERATION, SCHEMA as FENCE_SCHEMA
from .session_lifecycle_session_snapshot import MAX_SESSIONS, SessionMetadataRow, inspect_metadata, require_access
from .session_lifecycle_version_selection import (
    EDGES, MAX_GROUP, SELECTION, VERSION_DDL, VersionEdge, _canonical_reads, _dependencies, _graph,
    _jobs, _message_evidence, _path, _schemas, _version_keys, historical_version_usage,
)
from .web_session_provider_authority import (
    DELETED_SESSIONS_KEY, WebSessionProviderAuthority, WebSessionProviderAuthorityError, _safe_title,
)

ACTION = 'version.create.api.v1'
POLICY = 'gm02k-api-version-create-v1'
PROOF_TABLE = 'gm02k_versions'
FORK_TABLE = 'web_session_forks'
PROOF_SQL = ('CREATE TABLE gm02k_versions (request_id TEXT PRIMARY KEY, target TEXT NOT NULL UNIQUE, '
             'evidence TEXT NOT NULL, seal TEXT NOT NULL)')
FORK_SQL = 'CREATE TABLE web_session_forks (target TEXT PRIMARY KEY, fingerprint TEXT NOT NULL)'
_EFFECT_INSERTS = frozenset((EDGES, SELECTION, 'messages', FORK_TABLE, PROOF_TABLE))
_FENCE_TRIGGERS = frozenset(name for name in FENCE_SCHEMA if name.startswith((
    'gm02b2_fence_messages_', 'gm02b2_fence_web_message_versions_', 'gm02b2_fence_web_version_selections_',
)))


@dataclass(frozen=True)
class ApiVersionCreationAllocation:
    request_id: str
    principal: str
    auth_context: str
    root: str
    source: str
    message_id: int
    mode: str
    target: str
    title: str
    created_at: str
    select: bool
    provider: str = 'api'
    version: int = 1
    policy: str = POLICY

    def __post_init__(self):
        for value in (self.request_id, self.principal, self.auth_context, self.root, self.source, self.target):
            _id(value)
        integer(self.message_id, 1)
        check(self.target not in (self.root, self.source) and self.mode in ('edit', 'regenerate')
              and self.provider == 'api' and type(self.select) is bool and integer(self.version, 1) == 1
              and self.policy == POLICY, 'invalid fixed API version allocation')
        check(type(self.title) is str and self.title == _safe_title(self.title), 'invalid fixed version title')
        check(type(self.created_at) is str and _UTC.fullmatch(self.created_at), 'invalid fixed version timestamp')
        try:
            datetime.fromisoformat(self.created_at)
        except ValueError:
            check(False, 'invalid fixed version timestamp')

    @property
    def row(self):
        return dict(id=self.target, title=self.title, created_at=self.created_at, provider='api',
                    since_id=0, pinned=False)


@dataclass(frozen=True)
class ApiVersionCreationSnapshot:
    authority: Authority
    database: tuple[str, tuple[int, int]]
    config_evidence: tuple
    group: tuple[str, ...]
    edges: tuple[VersionEdge, ...]
    stored_selection: str | None
    new_edge: VersionEdge
    source_history_digest: str
    copy_digest: str
    copy_count: int
    context_digest: str
    graph_digest: str
    canonical_evidence_digest: str
    seal: str = ''


@dataclass(frozen=True)
class ApiVersionCreation:
    allocation: ApiVersionCreationAllocation
    snapshot: ApiVersionCreationSnapshot
    command: ConfigMutationCommand
    bindings: ConfigCommandBindings
    guard: object
    canonical_path: str | Path
    session_lock: RLock
    recover: bool = False


def _authorize(allocation, guard, group=(), command_digest=None):
    def require(permission, sid=None):
        row = None if sid is None else SessionMetadataRow(sid, '', False, 'api')
        require_access(guard, 'api-version-creation', allocation.principal, allocation.auth_context,
                       permission, row, command_digest)

    require('create')
    require('root-read', allocation.root)
    require('root-use', allocation.root)
    require('source-read', allocation.source)
    require('source-history-read', allocation.source)
    require('target-create', allocation.target)
    require('target-write', allocation.target)
    if allocation.select:
        require('root-selection-write', allocation.root)
    for member in group:
        require('group-read', member)
        require('group-metadata-read', member)


def _config_evidence(config, allocation, bindings, group, *, published=False):
    sessions = config.get('sessions')
    if published:
        check(type(sessions) is list and sessions and _matches_row(sessions[-1], allocation)
              and all(type(row) is dict for row in sessions[:-1]), 'published version row differs')
        config = dict(config, sessions=sessions[:-1])
    rows, present, stored, digest, immutable = inspect_metadata(config, bindings, None)
    providers = {row.id: row.provider for row in rows}
    check(all(providers.get(sid) == 'api' for sid in group), 'version group requires published API sessions')
    check(len(rows) < MAX_SESSIONS and allocation.target not in providers
          and allocation.target != (stored or '').strip()
          and all(row['id'] != allocation.target for row in config.get(DELETED_SESSIONS_KEY) or []),
          'version target config conflict')
    return (digest, immutable, tuple(providers), present, stored)


def _namespace(conn, allocation, *, message_ids=(), published_effect=False):
    target = allocation.target
    schemas = inspect_namespace(
        conn, target, copied=published_effect, message_ids=message_ids,
        owned=(EDGES, FORK_TABLE) if published_effect else (),
        version_root=allocation.root if published_effect else None,
    )
    for name, ddl in ((FORK_TABLE, FORK_SQL), (PROOF_TABLE, PROOF_SQL)):
        shape = _schema(conn, name)
        check(shape in (None, ddl), 'foreign version proof or fork schema')
        schemas[name] = shape
    if schemas[PROOF_TABLE] and not published_effect:
        found = conn.execute(f'SELECT 1 FROM main.{PROOF_TABLE} WHERE target=? OR request_id=?',
                             (target, allocation.request_id)).fetchone()
        check(found is None, 'version proof already exists')
    return schemas


def _plan_copy(conn, allocation, edges):
    source = allocation.source
    rows, _ = _rows(conn, source)
    check(all((row[2] == 'in' and row[3] in ('user', 'voice')) or
              (row[2] == 'out' and row[3] == 'reply') for row in rows),
          'invalid version history role or kind')
    metadata = {row[0]: strictly_load(row[-1].encode(), 64 * 1024) for row in rows}
    roles = {mid: (direction, metadata[mid]) for mid, _, direction, _, _, _ in rows}
    key = _version_keys({source: roles}, edges)
    point = allocation.message_id
    point_role = roles.get(point, (None,))[0]
    check(point_role == ('in' if allocation.mode == 'edit' else 'out'), 'invalid version point role or message')
    prompt = next((mid for mid in reversed(roles) if mid <= point and roles[mid][0] == 'in'), None)
    check(prompt is not None, 'version prompt missing')
    check(not metadata[prompt].get('attachments'), 'version prompt attachment resend unavailable')
    edge = VersionEdge(allocation.target, allocation.root, source, allocation.mode, point,
                       key(source, point), key(source, prompt))
    copied = []
    for mid, ts, direction, kind, text, _ in rows:
        if mid >= prompt:
            break
        original = metadata[mid]
        meta = dict(api_session=allocation.target, source='web_fork',
                    branch_origin=dict(session_id=source, message_id=mid), version_copy=True,
                    version_key=key(source, mid))
        if isinstance(original.get('attachments'), list):
            meta['attachments'] = original['attachments']
        usage = historical_version_usage(original)
        if isinstance(usage, dict):
            meta['version_usage'] = usage
        encoded = _json(meta)
        check(len(encoded.encode()) <= 64 * 1024, 'annotated version metadata exceeds bounds')
        copied.append((ts, direction, kind, text, encoded))
    return edge, rows, copied


def _seal(bindings, snapshot, allocation):
    values = asdict(snapshot)
    del values['seal']
    return bindings.context_digest([POLICY, values, asdict(allocation)])


def _observe(conn, head, config, allocation, bindings, path, guard, command_digest=None):
    # The namespace reader owns its own progress budget.
    namespace = _namespace(conn, allocation)
    with _canonical_reads(conn):
        info = path.lstat()
        private_file(info)
        schemas, absent, generation = _schemas(conn, allow_missing_versions=True)
        if EDGES in absent:
            check(allocation.source == allocation.root, 'version source has no proven logical root')
            group, edges, stored = (allocation.root,), {}, None
        else:
            group, edges, stored = _graph(conn, allocation.root, allocation.source, allow_empty=True)
        check(len(group) < MAX_GROUP, 'version group cannot accept another alternative')
        _authorize(allocation, guard, group, command_digest)
        config_state = _config_evidence(config, allocation, bindings, group)
        messages, owners = _message_evidence(conn, group, edges, bindings)
        jobs = _jobs(conn, group, absent, owners)
        # Some target references are outside the ordinary API creation inventory.
        _jobs(conn, (allocation.target,), absent, {})
        context, _ = _context(conn, allocation.root, namespace)
        if allocation.source != allocation.root:
            local_context, _ = _context(conn, allocation.source, namespace)
            check(local_context is None, 'version source has an independent context')
        edge, rows, copied = _plan_copy(conn, allocation, edges)
        snapshot = ApiVersionCreationSnapshot(
            head, (str(path), inode(info)), config_state, group, tuple(edges.values()), stored, edge,
            bindings.context_digest(['gm02k-source', rows]),
            bindings.context_digest(['gm02k-copy', copied]), len(copied),
            bindings.context_digest(['gm02k-context', context]),
            bindings.context_digest(['gm02k-graph', group, [asdict(e) for e in edges.values()], stored]),
            bindings.context_digest([namespace, schemas, absent, generation, messages, jobs]),
        )
        return replace(snapshot, seal=_seal(bindings, snapshot, allocation)), copied


def _parameters(allocation, snapshot):
    return dict(allocation=asdict(allocation), snapshot=snapshot.seal, graph=snapshot.graph_digest)


def prepare_api_version_creation(allocation, *, relay_db, bindings, guard, session_lock):
    """Preflight an existing fixture without DDL, history repair or writes."""
    path = _dependencies(bindings, guard, relay_db, session_lock)
    check(type(allocation) is ApiVersionCreationAllocation, 'fixed API version allocation required')

    def authorize():
        _authorize(allocation, guard)

    def inspect(head, config, conn):
        snapshot, _ = _observe(conn, head, config, allocation, bindings, path, guard)
        _authorize(allocation, guard, snapshot.group)
        return snapshot

    authorize()
    with session_lock:
        snap = bindings.writer.read_clean(authorize, inspect, with_connection=True)
    cmd = ConfigMutationCommand.create(body=_parameters(allocation, snap), request_id=allocation.request_id,
                                       action=ACTION, principal=allocation.principal, auth_context=allocation.auth_context,
                                       target=allocation.target, provider='api', expected=snap.authority,
                                       validation_policy=POLICY, fallback_digest=bindings.context_digest(None))
    return snap, cmd


def _effect_authorizer(action, table, column, database, trigger):
    if trigger is not None and trigger not in _FENCE_TRIGGERS:
        return sqlite3.SQLITE_DENY
    if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ):
        return sqlite3.SQLITE_OK
    if database == 'main':
        if action == sqlite3.SQLITE_INSERT and trigger is None and table in _EFFECT_INSERTS:
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_UPDATE and ((table, column, trigger) == (SELECTION, 'version_id', None)
                                               or (table, column) == (GENERATION, 'value') and trigger is not None):
            return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


@dataclass(frozen=True)
class CanonicalVersionCreationEffect:
    path: Path
    creation: ApiVersionCreation

    @property
    def allocation(self):
        return self.creation.allocation

    @property
    def snapshot(self):
        return self.creation.snapshot

    @property
    def command(self):
        return self.creation.command

    @property
    def bindings(self):
        return self.creation.bindings

    @property
    def attestation(self):
        return _json({'snapshot': self.snapshot.seal})

    @property
    def fingerprint(self):
        a = self.allocation
        return hashlib.sha256(json.dumps([a.source, a.message_id, a.mode]).encode()).hexdigest()

    def check_binding(self, writer, attestation):
        a, snap, cmd = self.allocation, self.snapshot, self.command
        check(type(a) is ApiVersionCreationAllocation and type(snap) is ApiVersionCreationSnapshot
              and type(cmd) is ConfigMutationCommand and type(self.creation.recover) is bool
              and isinstance(self.creation.session_lock, RLock) and self.creation.session_lock._is_owned()
              and self.bindings.writer is writer and self.path == _path(self.creation.canonical_path)
              and str(self.path) == snap.database[0], 'version command or fixture binding required')
        check(hmac.compare_digest(snap.seal, _seal(self.bindings, snap, a)) and attestation == self.attestation
              and (cmd.action, cmd.target, cmd.provider, cmd.validation_policy, cmd.request_id, cmd.principal,
                   cmd.auth_context, cmd.expected) ==
              (ACTION, a.target, 'api', POLICY, a.request_id, a.principal, a.auth_context, snap.authority)
              and cmd.parameters == canonical_parameters(_parameters(a, snap)), 'version creation command mismatch')

    def publish_config(self, config):
        return dict(config, sessions=[*config['sessions'], self.allocation.row])

    def verify_config(self, head, config, published):
        check(head == self.snapshot.authority, 'stale version creation authority')
        try:
            found = _config_evidence(config, self.allocation, self.bindings, self.snapshot.group,
                                     published=published)
        except WebSessionProviderAuthorityError as exc:
            raise StorageError('version creation config evidence unavailable') from exc
        check(found == self.snapshot.config_evidence, 'version creation config evidence changed')

    def _base(self):
        a, snap = self.allocation, self.snapshot
        return dict(status='canonical_committed', request_id=a.request_id, edge=asdict(snap.new_edge),
                    selection_requested=a.select, previous_selection=snap.stored_selection,
                    allocation_digest=self.bindings.context_digest(['gm02k-allocation', asdict(a)]),
                    actor_digest=self.bindings.context_digest(['gm02k-actor', a.principal]),
                    snapshot=snap.seal, source=snap.source_history_digest, copy=snap.copy_digest,
                    context=snap.context_digest, graph=snap.graph_digest, config=snap.config_evidence[0],
                    generation=snap.authority.generation, command=self.command.command_digest,
                    fork_fingerprint=self.fingerprint)

    def _proof_seal(self, value):
        return self.bindings.context_digest(['gm02k-effect', value])

    def apply(self, conn):
        a, snap = self.allocation, self.snapshot
        check(conn.in_transaction, 'canonical version transaction required')
        identity, config = self.bindings.writer._live()
        check(identity == snap.authority.identity, 'version config authority changed')
        observed, copied = _observe(conn, snap.authority, config, a, self.bindings, self.path, self.creation.guard,
                                    self.command.command_digest)
        check(observed == snap, 'stale version creation snapshot')
        for table, ddl in (*VERSION_DDL.items(), (FORK_TABLE, FORK_SQL), (PROOF_TABLE, PROOF_SQL)):
            if _schema(conn, table) is None:
                conn.execute(ddl)
        conn.set_authorizer(_effect_authorizer)
        try:
            conn.execute(f'INSERT INTO main.{EDGES} VALUES (?,?,?,?,?,?,?)', tuple(asdict(snap.new_edge).values()))
            self.bindings._fault('after_version_edge')
            ids = []
            for message in copied:
                saved = conn.execute('INSERT INTO main.messages (ts,direction,kind,text,meta) VALUES (?,?,?,?,?)',
                                     message)
                ids.append(saved.lastrowid)
                self.bindings._fault('after_version_copy_row')
            conn.execute(f'INSERT INTO main.{FORK_TABLE} VALUES (?,?)', (a.target, self.fingerprint))
            if a.select:
                if snap.stored_selection is None:
                    conn.execute(f'INSERT INTO main.{SELECTION} VALUES (?,?)', (a.root, a.target))
                else:
                    updated = conn.execute(f'UPDATE main.{SELECTION} SET version_id=? WHERE root_id=? AND version_id=?',
                                           (a.target, a.root, snap.stored_selection))
                    check(updated.rowcount == 1, 'stale stored version selection')
            evidence = dict(self._base(), target_ids=self.bindings.context_digest(['gm02k-ids', ids]))
            conn.execute(f'INSERT INTO main.{PROOF_TABLE} VALUES (?,?,?,?)',
                         (a.request_id, a.target, _json(evidence), self._proof_seal(evidence)))
            self.bindings._fault('after_version_effect')
        finally:
            conn.set_authorizer(None)
        self.verify(conn)

    def verify(self, conn, *, current=True):
        if conn.in_transaction:
            self._verify(conn, current)
        else:
            with conn:
                conn.execute('BEGIN')
                self._verify(conn, current)

    def _verify(self, conn, current):
        a, snap = self.allocation, self.snapshot
        with _canonical_reads(conn):
            check(_schema(conn, PROOF_TABLE) == PROOF_SQL, 'version creation proof unavailable')
            row = conn.execute(f"""SELECT CASE WHEN typeof(evidence)='text'
                AND length(CAST(evidence AS BLOB))<=4096 THEN evidence END, seal
                FROM main.{PROOF_TABLE} WHERE request_id=? AND target=?""", (a.request_id, a.target)).fetchone()
            check(row is not None and type(row[0]) is str, 'version creation proof missing')
            payload = strictly_load(row[0].encode(), 4096)
            base = self._base()
            check(type(payload) is dict and payload.keys() == base.keys() | {'target_ids'}
                  and all(payload[key] == value for key, value in base.items())
                  and hmac.compare_digest(sha256(row[1]), self._proof_seal(payload)),
                  'invalid version creation proof')
            if not current:
                return
            _, absent, _ = _schemas(conn)
            _, edges, selected = _graph(conn, a.root, a.target)
            check(edges.pop(a.target) == snap.new_edge and tuple(edges.values()) == snap.edges
                  and selected == (a.target if a.select else snap.stored_selection),
                  'version creation edge, graph or selection changed')
            check(_schema(conn, FORK_TABLE) == FORK_SQL and conn.execute(
                f'SELECT fingerprint FROM main.{FORK_TABLE} WHERE target=?', (a.target,),
            ).fetchone() == (self.fingerprint,), 'version fork fingerprint changed')
            rows, _ = _rows(conn, a.target)
            ids = [row[0] for row in rows]
            check(len(rows) == snap.copy_count and payload['target_ids'] == self.bindings.context_digest(['gm02k-ids', ids])
                  and self.bindings.context_digest(['gm02k-copy', [row[1:] for row in rows]]) == snap.copy_digest,
                  'version target history or annotations changed')
            check(not _jobs(conn, (a.target,), absent, dict.fromkeys(ids, a.target)), 'version target has job ingress')
        _namespace(conn, a, message_ids=ids, published_effect=True)


def publish_api_version(authority, relay_db, creation):
    check(type(creation) is ApiVersionCreation and type(authority) is WebSessionProviderAuthority
          and type(creation.snapshot) is ApiVersionCreationSnapshot,
          'explicit API version creation dependencies required')
    path = _dependencies(creation.bindings, creation.guard, relay_db, creation.session_lock)
    bindings, cmd, a, snap = creation.bindings, creation.command, creation.allocation, creation.snapshot
    config = getattr(authority.legacy, 'LOOP_CONFIG', None)
    relay = getattr(authority.legacy, 'RELAY_DB', None)
    check(authority._historical_provider is None and (relay is None or _path(relay) == path)
          and isinstance(config, (str, Path)) and Path(config).absolute() == bindings.writer.path,
          'version creation authority binding unavailable')

    def authorize():
        _authorize(a, creation.guard, snap.group, cmd.command_digest)

    def verify(head, config, published, _source):
        effect.verify_config(head, config, published)

    def seal(encoded, generation, identity):
        return bindings.context_digest(['gm02k-publication', encoded, generation, identity])

    effect = CanonicalVersionCreationEffect(path, creation)
    with creation.session_lock:
        effect.check_binding(bindings.writer, effect.attestation)
        authorize()
        proof = ConfigProof(effect.attestation, None, lambda _, value: _json(value).encode(), verify, seal,
                            effect=effect)
        receipt = bindings.run(cmd, action=ACTION, target=a.target, provider='api', body=_parameters(a, snap),
                               policy=POLICY, path=config, transform=lambda *_: None, validate=lambda *_: None,
                               context=authorize, recover=creation.recover, proof=proof)
    if receipt.state in ('committed', 'already_committed'):
        committed = receipt.committed
        check(committed is not None and committed.generation == snap.authority.generation + 1
              and hmac.compare_digest(committed.seal, seal(committed.request, committed.generation, committed.identity)),
              'invalid version publication seal')
    return replace(receipt, committed=None)
