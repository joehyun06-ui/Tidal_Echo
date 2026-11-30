"""Fixture-only ordinary API branch copy and recoverable config publication."""

from dataclasses import asdict, dataclass, replace
import hmac
import json
import os
from pathlib import Path
import sqlite3

from . import web_session_context
from .session_lifecycle_api_creation import ApiSessionCreationAllocation, _append, _verify_config, _verify_scope
from .session_lifecycle_api_namespace import inspect_namespace
from .session_lifecycle_codec import StorageError, check, integer, sha256, strictly_load
from .session_lifecycle_command_bindings import check_lock_order
from .session_lifecycle_commands import ConfigMutationCommand, canonical_parameters
from .session_lifecycle_config_writer import ConfigProof
from .session_lifecycle_session_snapshot import SessionMetadataRow, SessionMetadataSnapshot, require_access
from .web_session_provider_authority import WebSessionProviderAuthority, _safe_session_id


BRANCH = 'session.branch.api.v1'
POLICY = 'api-branch-v1'
_RECEIPT_SQL = ('CREATE TABLE gm02h_forks (request_id TEXT PRIMARY KEY, target TEXT NOT NULL UNIQUE, '
                'evidence TEXT NOT NULL, seal TEXT NOT NULL)')
_CONTEXT_SQL = ('CREATE TABLE web_session_context (root_id TEXT PRIMARY KEY, revision INTEGER NOT NULL, '
                'config TEXT NOT NULL, updated_at TEXT NOT NULL)')
_KINDS = ('user', 'voice', 'reply')
_MAX_MESSAGES = 5000
_MAX_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True)
class ApiBranchAllocation:
    target: ApiSessionCreationAllocation
    source: str
    message_id: int
    mode: str = 'branch'

    def __post_init__(self):
        check(type(self.target) is ApiSessionCreationAllocation and self.target.activate is False
              and self.mode == 'branch', 'only inactive ordinary API branch is supported')
        _safe_session_id(self.source)
        check(self.source != self.target.session_id, 'branch target equals source')
        integer(self.message_id, 1)


@dataclass(frozen=True)
class ApiBranchSnapshot:
    metadata: SessionMetadataSnapshot
    message_ids: tuple[int, ...]
    history_digest: str
    copy_digest: str
    context_digest: str
    byte_count: int
    namespace: str
    published_namespace: str
    seal: str
    version: int = 1


@dataclass(frozen=True)
class ApiBranch:
    allocation: ApiBranchAllocation
    snapshot: ApiBranchSnapshot
    command: ConfigMutationCommand
    bindings: object
    guard: object
    canonical_path: str | Path
    native_path: str | Path | None = None
    recover: bool = False


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False)


def _path(path):
    check(isinstance(path, (str, Path)) and bool(str(path).strip()), 'canonical path required')
    return Path(os.path.abspath(path))


def _scope(allocation, metadata, bindings, guard):
    check(type(allocation) is ApiBranchAllocation, 'fixed branch allocation required')
    _verify_scope(allocation.target, metadata, bindings, guard, 'web-sessions')
    source = next((row for row in metadata.rows if row.id == allocation.source), None)
    check(source is not None and source.provider == 'api', 'ordinary API branch source required')
    return source


def _authorize(allocation, metadata, guard, source, command_digest=None):
    target = allocation.target

    def require(permission, row=None):
        require_access(guard, metadata.scope, target.principal, target.auth_context, permission, row, command_digest)

    require('list')
    for row in metadata.rows:
        require('read', row)
    for permission in ('branch', 'history-read', 'context-read', 'context-copy'):
        require(permission, source)
    require('create')
    require('write', SessionMetadataRow(target.session_id, target.title, False, 'api'))


def _schema(conn, table):
    row = conn.execute('SELECT sql FROM main.sqlite_schema WHERE name=? COLLATE NOCASE', (table,)).fetchone()
    return row[0] if row is not None else None


def _ordinary(conn, source, schemas):
    for table, columns in (('web_message_versions', ('version_id', 'root_id', 'parent_id')),
                           ('web_version_selections', ('root_id', 'version_id'))):
        if schemas[table] is not None:
            clauses = ' OR '.join(f'"{column}"=?' for column in columns)
            check(conn.execute(f'SELECT 1 FROM main."{table}" WHERE {clauses} LIMIT 1',
                               (source,) * len(columns)).fetchone() is None,
                  'branch source has version or selection relationships')


def _context(conn, sid, schemas):
    if schemas['web_session_context'] is None:
        return None, web_session_context.defaults()
    rows = conn.execute("""SELECT revision,updated_at,
                    CASE WHEN typeof(config)='text' AND length(CAST(config AS BLOB))<=32768 THEN config END
                    FROM main.web_session_context WHERE root_id=? LIMIT 2""", (sid,)).fetchall()
    if not rows:
        return None, web_session_context.defaults()
    check(len(rows) == 1, 'ambiguous branch context')
    revision, updated, raw = rows[0]
    integer(revision, 1)
    check(type(updated) is str and 0 < len(updated) <= 80 and type(raw) is str, 'invalid branch context')
    try:
        value = web_session_context.validate(strictly_load(raw.encode(), 32768))
    except web_session_context.ContextError as exc:
        raise StorageError('invalid branch context') from exc
    return (revision, updated, raw), value


def _rows(conn, sid, *, boundary=None):
    # The namespace scan validates metadata first, including aliases and type.
    sql = """SELECT id,ts,direction,kind,
             CASE WHEN length(CAST(text AS BLOB))<=? THEN text END,meta
             FROM main.messages WHERE json_extract(meta,'$.api_session')=?"""
    args = [_MAX_BYTES, sid]
    if boundary is not None:
        sql += " AND id<=? AND kind IN ('user','voice','reply')"
        args.append(boundary)
    result, size = [], 0
    for record in conn.execute(sql + ' ORDER BY id LIMIT ?', (*args, _MAX_MESSAGES + 1)):
        mid, ts, direction, kind, body, raw = record
        integer(mid, 1)
        check(len(result) < _MAX_MESSAGES and type(body) is str and type(raw) is str
              and type(ts) is str and 0 < len(ts) <= 128 and direction in ('in', 'out') and kind in _KINDS,
              'invalid or oversized branch history')
        size += len(body.encode()) + len(raw.encode())
        check(size <= _MAX_BYTES, 'branch history too large')
        result.append(tuple(record))
    if boundary is not None:
        check(result and result[-1][0] == boundary, 'branch message boundary missing')
    return result, size


def _prefix(conn, allocation, bindings, schemas):
    _ordinary(conn, allocation.source, schemas)
    rows, size = _rows(conn, allocation.source, boundary=allocation.message_id)
    context, settings = _context(conn, allocation.source, schemas)
    copied = []
    for mid, ts, direction, kind, text, raw in rows:
        original = strictly_load(raw.encode(), 64 * 1024)
        check(not {'version_copy', 'version_key', 'version_id'}.intersection(original),
              'branch source has internal version metadata')
        meta = {'api_session': allocation.target.session_id, 'source': 'web_fork',
                'branch_origin': {'session_id': allocation.source, 'message_id': mid}}
        if isinstance(original.get('attachments'), list):
            meta['attachments'] = original['attachments']
        copied.append((ts, direction, kind, text, _json(meta)))
    evidence = (tuple(row[0] for row in rows), bindings.context_digest(['gm02h-source', rows]),
                bindings.context_digest(['gm02h-copy', copied]), bindings.context_digest(['gm02h-context', context]),
                size)
    return evidence, copied, settings


def _namespace(bindings, schemas):
    return bindings.context_digest(['gm02h-namespace', schemas])


def _snapshot_seal(bindings, snapshot, allocation, path):
    values = asdict(snapshot)
    del values['seal']
    return bindings.context_digest(['gm02h-snapshot-v1', values, asdict(allocation), str(path)])


def _parameters(allocation, snapshot):
    return {'source': allocation.source, 'message_id': allocation.message_id, 'mode': allocation.mode,
            'row': allocation.target.row, 'activate': False, 'snapshot': snapshot.seal, 'namespace': snapshot.namespace}


def prepare_api_branch(allocation, metadata, bindings, guard, relay_db, *, native_path=None):
    """Observe the exact copy set and create a command without creating any SQLite objects."""
    source = _scope(allocation, metadata, bindings, guard)
    path = _path(relay_db)
    check(path == bindings.writer.canonical, 'branch canonical path mismatch')

    def authorize():
        _authorize(allocation, metadata, guard, source)

    def inspect(head, config, conn):
        _verify_config(allocation.target, metadata, bindings, native_path, head, config, False)
        schemas = inspect_namespace(conn, allocation.target.session_id)
        evidence, _, _ = _prefix(conn, allocation, bindings, schemas)
        expected = {**schemas, 'gm02h_forks': _RECEIPT_SQL,
                    'web_session_context': schemas['web_session_context'] or _CONTEXT_SQL}
        snap = ApiBranchSnapshot(metadata, *evidence, _namespace(bindings, schemas), _namespace(bindings, expected), '')
        authorize()
        return replace(snap, seal=_snapshot_seal(bindings, snap, allocation, path))

    authorize()
    snapshot = bindings.writer.read_clean(authorize, inspect, with_connection=True)
    target = allocation.target
    command = ConfigMutationCommand.create(body=_parameters(allocation, snapshot), request_id=target.request_id,
                                            action=BRANCH, target=target.session_id, provider='api',
                                            principal=target.principal, auth_context=target.auth_context,
                                            expected=target.expected, validation_policy=POLICY,
                                            fallback_digest=bindings.context_digest(None))
    return snapshot, command


def _copy_authorizer(action, table, _column, database, trigger):
    # The fixed effect can only insert its receipt, settings and canonical messages.
    if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ):
        return sqlite3.SQLITE_OK if trigger is None else sqlite3.SQLITE_DENY
    if (action == sqlite3.SQLITE_INSERT and database == 'main' and trigger is None
            and table in ('messages', 'web_session_context', 'gm02h_forks')):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


@dataclass(frozen=True)
class CanonicalBranchEffect:
    path: Path
    allocation: ApiBranchAllocation
    snapshot: ApiBranchSnapshot
    command: ConfigMutationCommand
    bindings: object

    def publish_config(self, config):
        return _append(config, self.allocation.target)

    def _base(self):
        target = self.allocation.target
        return {'status': 'canonical_committed', 'request_id': target.request_id,
                'source': self.allocation.source, 'target': target.session_id, 'mode': self.allocation.mode,
                'message_id': self.allocation.message_id, 'snapshot': self.snapshot.seal,
                'history_digest': self.snapshot.history_digest, 'copy_digest': self.snapshot.copy_digest,
                'source_context_digest': self.snapshot.context_digest,
                'principal_digest': self.bindings.context_digest(['gm02h-principal', target.principal]),
                'allocation_digest': self.bindings.context_digest(['gm02h-allocation', asdict(target)]),
                'command_digest': self.command.command_digest}

    def _seal(self, payload):
        return self.bindings.context_digest(['gm02h-effect-v1', payload])

    def apply(self, conn):
        check(conn.in_transaction, 'canonical branch transaction required')
        target, snap = self.allocation.target, self.snapshot
        schemas = inspect_namespace(conn, target.session_id)
        check(_namespace(self.bindings, schemas) == snap.namespace, 'branch namespace changed')
        evidence, copied, settings = _prefix(conn, self.allocation, self.bindings, schemas)
        check(evidence == (snap.message_ids, snap.history_digest, snap.copy_digest, snap.context_digest,
                           snap.byte_count), 'branch source prefix or context changed')
        check(schemas['gm02h_forks'] in (None, _RECEIPT_SQL), 'invalid branch receipt schema')
        if schemas['gm02h_forks'] is None:
            conn.execute(_RECEIPT_SQL)
        if schemas['web_session_context'] is None:
            conn.execute(_CONTEXT_SQL)
        context = (1, target.created_at, _json(settings))
        conn.set_authorizer(_copy_authorizer)
        try:
            conn.execute('INSERT INTO web_session_context (root_id,revision,updated_at,config) VALUES (?,?,?,?)',
                         (target.session_id, *context))
            ids = []
            for message in copied:
                cursor = conn.execute('INSERT INTO messages (ts,direction,kind,text,meta) VALUES (?,?,?,?,?)', message)
                ids.append(cursor.lastrowid)
            payload = {**self._base(), 'target_ids_digest': self.bindings.context_digest(['gm02h-ids', ids]),
                       'target_context_digest': self.bindings.context_digest(['gm02h-target-context', context])}
            conn.execute('INSERT INTO gm02h_forks VALUES (?,?,?,?)',
                         (target.request_id, target.session_id, _json(payload), self._seal(payload)))
        finally:
            conn.set_authorizer(None)
        self.verify(conn)

    def verify(self, conn, *, current=True):
        try:
            if conn.in_transaction:
                self._verify(conn, current)
            else:
                with conn:
                    conn.execute('BEGIN')
                    self._verify(conn, current)
        except sqlite3.Error as exc:
            raise StorageError('canonical branch evidence unavailable') from exc

    def _verify(self, conn, current):
        target = self.allocation.target
        check(_schema(conn, 'gm02h_forks') == _RECEIPT_SQL, 'branch receipt missing or foreign schema')
        rows = conn.execute('SELECT evidence,seal FROM gm02h_forks WHERE request_id=? AND target=?',
                            (target.request_id, target.session_id)).fetchall()
        check(len(rows) == 1 and type(rows[0][0]) is str and len(rows[0][0]) <= 4096, 'branch receipt missing')
        payload = strictly_load(rows[0][0].encode(), 4096)
        base = self._base()
        check(type(payload) is dict and payload.keys() == base.keys() | {'target_ids_digest', 'target_context_digest'}
              and all(payload[key] == value for key, value in base.items()), 'branch receipt identity mismatch')
        check(hmac.compare_digest(sha256(rows[0][1]), self._seal(payload)), 'invalid canonical branch seal')
        if not current:
            return
        schemas = inspect_namespace(conn, target.session_id, copied=True)
        check(_namespace(self.bindings, schemas) == self.snapshot.published_namespace, 'branch namespace changed')
        messages, _ = _rows(conn, target.session_id)
        context, _ = _context(conn, target.session_id, schemas)
        check(self.bindings.context_digest(['gm02h-ids', [row[0] for row in messages]]) == payload['target_ids_digest']
              and self.bindings.context_digest(['gm02h-copy', [row[1:] for row in messages]]) == self.snapshot.copy_digest
              and self.bindings.context_digest(['gm02h-target-context', context]) == payload['target_context_digest'],
              'copied branch state changed')


def publish_api_branch(authority, session_id, body, relay_db, branch):
    check(type(branch) is ApiBranch and type(branch.snapshot) is ApiBranchSnapshot
          and type(branch.command) is ConfigMutationCommand and type(authority) is WebSessionProviderAuthority,
          'explicit branch dependencies required')
    allocation, snap, bindings = branch.allocation, branch.snapshot, branch.bindings
    source = _scope(allocation, snap.metadata, bindings, branch.guard)
    target = allocation.target
    expected_body = {'request_id': target.request_id, 'message_id': allocation.message_id, 'mode': 'branch'}
    check(session_id == allocation.source and type(body) is dict and type(body.get('message_id')) is int
          and body == expected_body, 'ordinary API branch request mismatch')
    path = _path(relay_db)
    check(path == _path(branch.canonical_path) == bindings.writer.canonical, 'branch canonical path mismatch')
    configured = getattr(authority.legacy, 'RELAY_DB', None)
    check(configured is None or path == _path(configured), 'branch canonical authority mismatch')
    check(authority._historical_provider is None or branch.native_path is not None, 'native provider evidence unavailable')
    check(snap.version == 1 and hmac.compare_digest(snap.seal, _snapshot_seal(bindings, snap, allocation, path)),
          'branch snapshot seal mismatch')
    command = branch.command
    check((command.request_id, command.principal, command.auth_context, command.expected) ==
          (target.request_id, target.principal, target.auth_context, target.expected), 'branch command identity mismatch')
    parameters = _parameters(allocation, snap)
    check(command.parameters == canonical_parameters(parameters), 'branch command digest mismatch')

    def authorize():
        _authorize(allocation, snap.metadata, branch.guard, source, command.command_digest)

    def verify(head, config, published, _source):
        _verify_config(target, snap.metadata, bindings, branch.native_path, head, config, published)

    def seal(request, generation, identity):
        return bindings.context_digest(['gm02h-publication-v1', request, generation, identity])

    check_lock_order()
    authorize()
    effect = CanonicalBranchEffect(path, allocation, snap, command, bindings)
    proof = ConfigProof(_json({'snapshot': snap.seal}), None, lambda _, cfg: _json(cfg).encode(), verify, seal,
                        effect=effect)
    receipt = bindings.run(command, action=BRANCH, target=target.session_id, provider='api',
                           body=parameters, policy=POLICY, path=authority.legacy.LOOP_CONFIG, context=authorize,
                           recover=branch.recover, proof=proof, validate=lambda *_: None,
                           transform=lambda *_: None)
    if receipt.state in ('committed', 'already_committed'):
        committed = receipt.committed
        check(committed is not None and committed.generation == target.expected.generation + 1
              and hmac.compare_digest(committed.seal, seal(committed.request, committed.generation, committed.identity)),
              'invalid branch publication seal')
    return replace(receipt, committed=None)
