"""Opt-in, non-production persistence for GM-02A observations."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import stat
from contextlib import closing, contextmanager, nullcontext
from dataclasses import asdict, dataclass
from pathlib import Path

from .session_lifecycle import digest, encode, noop
from .session_lifecycle_coordination import repository_transaction
from .session_lifecycle_codec import (
    MAX_PAYLOAD, MAX_REFS, Checkpoint, StorageError, check, decode_checkpoint,
    encode_checkpoint, fields, integer, sha256, strictly_load, string,
)


SCHEMA_VERSION = 1
CONFIG_LIMIT = 1024 * 1024
PREFIX = 'gm02b_lifecycle_'
SCHEMA = {
    'gm02b_lifecycle_meta': (
        'CREATE TABLE gm02b_lifecycle_meta (singleton INTEGER PRIMARY KEY CHECK(singleton=1), '
        'version INTEGER NOT NULL)'
    ),
    'gm02b_lifecycle_state': (
        'CREATE TABLE gm02b_lifecycle_state (conversation TEXT PRIMARY KEY NOT NULL, '
        'revision INTEGER NOT NULL CHECK(revision>0), binding BLOB NOT NULL, '
        'checkpoint BLOB NOT NULL, checksum TEXT NOT NULL)'
    ),
    'gm02b_lifecycle_receipts': (
        'CREATE TABLE gm02b_lifecycle_receipts (conversation TEXT NOT NULL REFERENCES '
        'gm02b_lifecycle_state(conversation), request_id TEXT NOT NULL, '
        'request_digest TEXT NOT NULL, mutation_digest TEXT NOT NULL, '
        'revision INTEGER NOT NULL CHECK(revision>0), state_checksum TEXT NOT NULL, '
        'PRIMARY KEY(conversation,request_id), UNIQUE(conversation,revision))'
    ),
}


@dataclass(frozen=True)
class AuthoritySnapshot:
    root: str
    selected: str
    provider: str
    identity: tuple[int, int, int, int, int]
    sha256: str


class JsonAuthorityReader:
    """Read one explicit snapshot. No credentials or config dictionary escape."""

    def __init__(self, path):
        self.path = Path(path).absolute()

    @staticmethod
    def _identity(info):
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    @staticmethod
    def _private_regular(info):
        check(stat.S_ISREG(info.st_mode) and 0 < info.st_size <= CONFIG_LIMIT,
              'authority is not a bounded regular file')
        if os.name == 'posix':
            check(info.st_uid == os.geteuid() and info.st_mode & 0o077 == 0,
                  'authority is not private')

    def observe(self, root, selected):
        string(root)
        string(selected)
        try:
            before = self.path.lstat()
            self._private_regular(before)
            flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
            with os.fdopen(os.open(self.path, flags), 'rb') as stream:
                opened = os.fstat(stream.fileno())
                self._private_regular(opened)
                identity = self._identity(opened)
                check(identity == self._identity(before), 'authority changed during open')
                raw = stream.read(CONFIG_LIMIT + 1)
                after = os.fstat(stream.fileno())
                self._private_regular(after)
                check(identity == self._identity(after), 'authority changed during read')
            current = self.path.lstat()
            self._private_regular(current)
            check(identity == self._identity(current), 'authority changed during read')
        except OSError as exc:
            raise StorageError('authority unavailable') from exc

        config = strictly_load(raw, CONFIG_LIMIT)
        check(type(config) is dict, 'invalid authority')
        sessions, deleted = config.get('sessions'), config.get('deleted_sessions', [])
        check(type(sessions) is list and type(deleted) is list, 'invalid authority rows')
        rows, tombstones = {}, set()
        for item in deleted:
            fields(item, 'id', 'provider', 'deleted_at')
            sid = string(item['id'])
            check(sid not in tombstones and item['provider'] in ('api', 'codex'),
                  'invalid authority tombstone')
            string(item['deleted_at'], 128)
            tombstones.add(sid)
        for row in sessions:
            check(type(row) is dict, 'invalid authority row')
            sid = string(row.get('id'))
            check(sid not in rows and sid not in tombstones, 'invalid authority session identity')
            rows[sid] = row.get('provider')
        check(root in rows and selected in rows, 'authority session missing or deleted')
        provider = rows[root]
        check(provider in ('api', 'codex') and provider == rows[selected],
              'authority provider missing or conflicting')
        return AuthoritySnapshot(root, selected, provider, identity, hashlib.sha256(raw).hexdigest())


@dataclass(frozen=True)
class Binding:
    authority: AuthoritySnapshot
    message_cursor: int
    message_refs: tuple[int, ...]
    edge_digest: str


@dataclass(frozen=True)
class StateRecord:
    revision: int
    binding: Binding
    checkpoint: Checkpoint


@dataclass(frozen=True)
class Receipt:
    conversation: str
    request_id: str
    request_digest: str
    revision: int
    state_checksum: str


@dataclass(frozen=True)
class CommitResult:
    receipt: Receipt
    status: str


def _decode_binding(raw):
    value = fields(strictly_load(raw), 'authority', 'message_cursor', 'message_refs', 'edge_digest')
    authority = fields(value['authority'], 'root', 'selected', 'provider', 'identity', 'sha256')
    identity = authority['identity']
    check(type(identity) is list and len(identity) == 5)
    for item in identity:
        check(type(item) is int and -(2**63) <= item <= 2**64 - 1)
    provider = authority['provider']
    check(provider in ('api', 'codex'))
    token = AuthoritySnapshot(string(authority['root']), string(authority['selected']), provider,
                              tuple(identity), sha256(authority['sha256']))
    refs, cursor = value['message_refs'], integer(value['message_cursor'])
    check(type(refs) is list and len(refs) <= MAX_REFS)
    for item in refs:
        integer(item, 1)
    check(refs == sorted(set(refs)) and (refs[-1] if refs else 0) == cursor)
    return Binding(token, cursor, tuple(refs), sha256(value['edge_digest']))


def _binding_bytes(value):
    check(type(value) is Binding and type(value.authority) is AuthoritySnapshot
          and type(value.message_refs) is tuple)
    result = encode(asdict(value)).encode('utf-8')
    check(_decode_binding(result) == value)
    return result


def _checksum(binding, checkpoint):
    return hashlib.sha256(binding + b'\0' + checkpoint).hexdigest()


def _owned_schema(conn, *, absent=False):
    placeholders = ','.join('?' for _ in SCHEMA)
    rows = conn.execute(f"""SELECT name, type, sql FROM main.sqlite_schema
                           WHERE name GLOB ? OR (tbl_name IN ({placeholders}) AND sql IS NOT NULL)""",
                        (PREFIX + '*', *SCHEMA)).fetchall()
    if absent and not rows:
        return False
    check({tuple(r) for r in rows} == {(name, 'table', sql) for name, sql in SCHEMA.items()},
          'partial or foreign lifecycle schema')
    version = conn.execute('SELECT singleton, version FROM main.gm02b_lifecycle_meta LIMIT 2').fetchall()
    check(len(version) == 1 and tuple(version[0]) == (1, SCHEMA_VERSION)
          and type(version[0][1]) is int, 'unknown lifecycle schema version')
    return True


CANONICAL_COLUMNS = {
    'messages': ('id', 'ts', 'direction', 'kind', 'text', 'meta'),
    'web_message_versions': ('version_id', 'root_id', 'parent_id', 'mode', 'message_id',
                             'point_key', 'prompt_key'),
    'web_version_selections': ('root_id', 'version_id'),
}


def _canonical_schema(conn):
    for name, expected in CANONICAL_COLUMNS.items():
        definition = conn.execute('SELECT type, sql FROM main.sqlite_schema WHERE name=?', (name,)).fetchone()
        check(definition is not None and definition[0] == 'table'
              and definition[1].upper().startswith('CREATE TABLE '), 'canonical schema unavailable')
        columns = conn.execute(f'PRAGMA main.table_info({name})').fetchall()
        check(tuple(row[1] for row in columns) == expected and columns[0][5] == 1,
              'canonical schema unavailable')


@contextmanager
def _select_only(conn):
    previous = conn.execute('PRAGMA query_only').fetchone()[0]
    conn.execute('PRAGMA query_only=ON')
    try:
        yield
    finally:
        if not previous:
            conn.execute('PRAGMA query_only=OFF')


def _edge_digest(conn, root, selected):
    def edge(sid):
        return conn.execute("""SELECT version_id,root_id,parent_id,mode,message_id,point_key,prompt_key
                               FROM main.web_message_versions WHERE version_id=?""", (sid,)).fetchone()

    check(edge(root) is None, 'canonical root is an alternative')
    row = conn.execute('SELECT version_id FROM main.web_version_selections WHERE root_id=?', (root,)).fetchone()
    check((row[0] if row else root) == selected, 'stale selected version')
    chain = []
    seen = set()
    sid = selected
    while sid != root:
        check(sid not in seen and len(seen) < 64, 'invalid version edge')
        seen.add(sid)
        row = edge(sid)
        check(row is not None and row[0] == sid and row[1] == root
              and row[3] in ('edit', 'regenerate'), 'invalid version edge')
        for value in tuple(row)[4:]:
            integer(value, 1)
        chain.append(tuple(row))
        sid = string(row[2])
    return digest(chain)


def _validate_canonical(conn, authority, cursor, refs):
    integer(cursor)
    check(type(refs) is tuple and len(refs) <= MAX_REFS, 'invalid message references')
    for message_id in refs:
        integer(message_id, 1)
    check(tuple(sorted(set(refs))) == refs and (refs[-1] if refs else 0) == cursor,
          'invalid message cursor')
    with _select_only(conn):
        _canonical_schema(conn)
        edge = _edge_digest(conn, authority.root, authority.selected)
        scoped = """CASE WHEN json_valid(meta) THEN json_extract(meta,'$.api_session') END = ?
                    AND ((direction='in' AND kind IN ('user','voice'))
                         OR (direction='out' AND kind='reply'))"""
        actual = conn.execute(f'SELECT coalesce(max(id),0) FROM main.messages WHERE {scoped}',
                              (authority.selected,)).fetchone()[0]
        check(actual == cursor, 'stale message cursor')
        if refs:
            params = ','.join('?' for _ in refs)
            found = conn.execute(f'SELECT id FROM main.messages WHERE {scoped} AND id IN ({params}) ORDER BY id',
                                 (authority.selected, *refs)).fetchall()
            check(tuple(row[0] for row in found) == refs, 'canonical message reference changed')
        return edge


def _state(conn, conversation):
    row = conn.execute("""SELECT revision,checksum,
              CASE WHEN typeof(binding)='blob' AND length(binding) BETWEEN 1 AND ? THEN binding END,
              CASE WHEN typeof(checkpoint)='blob' AND length(checkpoint) BETWEEN 1 AND ? THEN checkpoint END
              FROM main.gm02b_lifecycle_state WHERE conversation=?""",
                       (MAX_PAYLOAD, MAX_PAYLOAD, conversation)).fetchone()
    if row is None:
        return None
    revision, checksum, binding, checkpoint = row
    integer(revision, 1)
    check(type(binding) is bytes and type(checkpoint) is bytes, 'invalid stored payload type or size')
    check(sha256(checksum) == _checksum(binding, checkpoint), 'stored payload checksum mismatch')
    value = decode_checkpoint(checkpoint)
    check(value.target.conversation == conversation, 'stored conversation mismatch')
    receipt = conn.execute("""SELECT state_checksum FROM main.gm02b_lifecycle_receipts
                              WHERE conversation=? AND revision=?""", (conversation, revision)).fetchone()
    check(receipt is not None and receipt[0] == checksum, 'missing state receipt')
    return StateRecord(revision, _decode_binding(binding), value)


def _receipt(conn, conversation, request_id):
    row = conn.execute("""SELECT request_digest, mutation_digest, revision, state_checksum
                          FROM main.gm02b_lifecycle_receipts WHERE conversation=? AND request_id=?""",
                       (conversation, request_id)).fetchone()
    if row is None:
        return None
    request_digest, mutation, revision, checksum = row
    return Receipt(conversation, request_id, sha256(request_digest), integer(revision, 1),
                   sha256(checksum)), sha256(mutation)


def _next_checkpoint(previous, current):
    kind, phase = current.operation['kind'], current.operation['phase']
    check(kind == 'switch' or current.operation['final_receipt'] is None,
          'historical observation cannot replace lifecycle state')
    if previous is None:
        check(kind == 'close' and current.target.epoch == 0, 'missing initial closeout')
        return
    prior = previous.operation
    check(previous.target.owner == current.target.owner, 'owner changed')
    final = prior['final_receipt']
    if final is not None:
        check(kind == 'close' and (current.target.window, current.target.epoch) ==
              (final['window'], final['epoch']) and current.operation['id'] != prior['id'],
              'invalid next window')
        return
    check(previous.target == current.target and prior['id'] == current.operation['id']
          and prior['candidate'] == current.operation['candidate'], 'handoff changed')
    phase_order = {'close': 0, 'prepare': 1, 'switch': 2}
    before = phase_order[prior['kind']]
    refresh = (prior['kind'] == 'switch' and prior['phase'] == 'FAILED_PRE_BOUNDARY'
               and kind == 'prepare' and phase == 'COMMITTED')
    check(refresh or before <= phase_order[kind] <= before + 1, 'invalid checkpoint sequence')
    if kind != prior['kind'] and not refresh:
        check(prior['phase'] == 'COMMITTED', 'previous phase unresolved')
    if kind == prior['kind']:
        check(current.operation['request_hash'] == prior['request_hash'], 'operation digest changed')
    if prior['phase'] == 'UNKNOWN_POST_BOUNDARY':
        check(kind == prior['kind'] and phase in ('UNKNOWN_POST_BOUNDARY', 'COMMITTED'),
              'unknown dispatch requires reconciliation')
    if kind == prior['kind'] and prior['phase'] == 'COMMITTED':
        check(phase == 'COMMITTED', 'committed phase cannot regress')
    if previous.closeout is not None:
        check(current.closeout == previous.closeout, 'closeout changed')
    if previous.package is not None:
        check(current.package is not None, 'reentry package lost')
        old = previous.package['source_refs']
        check(current.package['source_refs'][:len(old)] == old, 'source cursor or references regressed')
        if kind == 'switch':
            check(current.package == previous.package, 'switch package changed')


class SQLiteLifecycleRepository:
    """Caller owns the database choice and trusted synthetic owner identity."""

    cross_store_atomic = False
    production_supported = False
    runtime_dispatch_supported = False
    real_g3_verified = False

    def __init__(self, connect, authority, *, enabled=False, config_gate=None):
        if config_gate is not None:
            from .session_lifecycle_config_writer import ConfigWriter
            check(type(config_gate) is ConfigWriter and config_gate.path == authority.path,
                  'repository config gate authority mismatch')
        self.connect = connect
        self.authority = authority
        self.enabled = enabled
        self.config_gate = config_gate

    def _guard(self):
        check(self.enabled is True, 'lifecycle repository disabled')
        return (self.config_gate.lifecycle_guard() if self.config_gate is not None else nullcontext())

    @contextmanager
    def _tx(self, *, write):
        with (self._guard(), repository_transaction(reject_nested=self.config_gate is not None),
              closing(self.connect()) as conn):
            check(not conn.in_transaction, 'lifecycle requires a fresh connection')
            databases = conn.execute('PRAGMA database_list').fetchall()
            check(len(databases) == 1 and databases[0][1] == 'main' and databases[0][2],
                  'lifecycle requires one file-backed canonical database')
            conn.execute('PRAGMA foreign_keys=ON')
            if not write:
                conn.execute('PRAGMA query_only=ON')
            conn.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            try:
                yield conn
                conn.commit()
            except BaseException:
                if conn.in_transaction:
                    conn.rollback()
                raise

    def install_schema(self):
        """Explicit test fixture installation, with no changes to relay schema."""
        with self._tx(write=True) as conn:
            with _select_only(conn):
                _canonical_schema(conn)
            if not _owned_schema(conn, absent=True):
                for sql in SCHEMA.values():
                    conn.execute(sql)
                conn.execute('INSERT INTO main.gm02b_lifecycle_meta VALUES (1,?)', (SCHEMA_VERSION,))
            _owned_schema(conn)

    def rollback_empty_schema(self):
        with self._tx(write=True) as conn:
            if _owned_schema(conn, absent=True):
                for name in ('gm02b_lifecycle_state', 'gm02b_lifecycle_receipts'):
                    check(conn.execute(f'SELECT 1 FROM main.{name} LIMIT 1').fetchone() is None,
                          'lifecycle schema is not empty')
                for name in reversed(SCHEMA):
                    conn.execute(f'DROP TABLE main.{name}')

    def observe(self, root, selected, message_cursor, message_refs):
        """Capture evidence before the caller obtains a synthetic checkpoint."""
        with self._tx(write=False) as conn:
            _owned_schema(conn)
            token = self.authority.observe(root, selected)
            edge = _validate_canonical(conn, token, message_cursor, message_refs)
            return Binding(token, message_cursor, message_refs, edge)

    def _check_json(self, binding):
        token = binding.authority
        check(self.authority.observe(token.root, token.selected) == token, 'JSON authority changed')

    def _check_binding(self, conn, binding):
        self._check_json(binding)
        edge = _validate_canonical(conn, binding.authority, binding.message_cursor, binding.message_refs)
        check(edge == binding.edge_digest, 'version edge changed')

    def _read_status(self, binding, receipt):
        try:
            self._check_json(binding)
        except StorageError:
            return CommitResult(receipt, 'committed_authority_changed_reconcile_required')
        return CommitResult(receipt, 'committed')

    def load(self, conversation, owner):
        string(conversation)
        string(owner)
        with self._tx(write=False) as conn:
            _owned_schema(conn)
            record = _state(conn, conversation)
            if record is not None:
                check(record.checkpoint.target.owner == owner, 'lifecycle owner mismatch')
                self._check_binding(conn, record.binding)
            return record

    def _replay(self, conn, saved, owner, request_digest, mutation_digest=None):
        receipt, saved_mutation = saved
        check(receipt.request_digest == request_digest
              and (mutation_digest is None or saved_mutation == mutation_digest),
              'request digest conflict')
        record = _state(conn, receipt.conversation)
        check(record is not None and record.checkpoint.target.owner == owner
              and receipt.revision <= record.revision, 'lifecycle receipt identity mismatch')
        try:
            self._check_binding(conn, record.binding)
        except StorageError:
            return CommitResult(receipt, 'committed_authority_changed_reconcile_required')
        return CommitResult(receipt, 'committed')

    def reconcile(self, conversation, owner, request_id, request_digest):
        string(conversation)
        string(owner)
        string(request_id)
        sha256(request_digest)
        with self._tx(write=False) as conn:
            _owned_schema(conn)
            saved = _receipt(conn, conversation, request_id)
            return self._replay(conn, saved, owner, request_digest) if saved else None

    def save(self, checkpoint, binding, *, expected_revision, request_id, request_digest, fault=noop):
        """Commit a checkpoint and its repository receipt, without dispatch or retry."""
        with self._guard():
            return self._save(checkpoint, binding, expected_revision, request_id, request_digest, fault)

    def _save(self, checkpoint, binding, expected_revision, request_id, request_digest, fault):
        integer(expected_revision)
        string(request_id)
        sha256(request_digest)
        raw = encode_checkpoint(checkpoint)
        checkpoint = decode_checkpoint(raw)
        bound = _binding_bytes(binding)
        binding = _decode_binding(bound)
        conversation = checkpoint.target.conversation
        checksum = _checksum(bound, raw)
        mutation_digest = digest([expected_revision, checksum])
        # A committed request is recovered without entering the write transaction.
        with self._tx(write=False) as conn:
            _owned_schema(conn)
            duplicate = _receipt(conn, conversation, request_id)
            if duplicate:
                return self._replay(conn, duplicate, checkpoint.target.owner, request_digest,
                                    mutation_digest)
        with self._tx(write=True) as conn:
            _owned_schema(conn)
            duplicate = _receipt(conn, conversation, request_id)
            if duplicate:
                return self._replay(conn, duplicate, checkpoint.target.owner, request_digest,
                                    mutation_digest)
            receipt = self._save_on(conn, checkpoint, binding, expected_revision,
                                    request_id, request_digest, fault=fault)
        fault('after_commit')
        result = self._read_status(binding, receipt)
        fault('after_post_commit_observation')
        return result

    def _save_on(self, conn, checkpoint, binding, expected_revision, request_id, request_digest, *,
                 fault=noop):
        """Stage validated state and receipt on the caller's existing write transaction."""
        check(conn.in_transaction, 'lifecycle write transaction required')
        raw, bound = encode_checkpoint(checkpoint), _binding_bytes(binding)
        conversation = checkpoint.target.conversation
        checksum = _checksum(bound, raw)
        mutation_digest = digest([expected_revision, checksum])
        prior = _state(conn, conversation)
        revision = (prior.revision if prior else 0)
        check(revision == expected_revision, 'stale lifecycle revision')
        if prior:
            check((prior.binding.authority, prior.binding.edge_digest) ==
                  (binding.authority, binding.edge_digest), 'stored authority or version changed')
            check(binding.message_cursor >= prior.binding.message_cursor and
                  set(prior.binding.message_refs).issubset(binding.message_refs),
                  'message references regressed')
        _next_checkpoint(prior.checkpoint if prior else None, checkpoint)
        self._check_binding(conn, binding)
        revision = integer(revision + 1)
        if prior:
            updated = conn.execute("""UPDATE main.gm02b_lifecycle_state
                SET revision=?,binding=?,checkpoint=?,checksum=? WHERE conversation=? AND revision=?""",
                                   (revision, bound, raw, checksum, conversation, expected_revision))
            check(updated.rowcount == 1, 'stale lifecycle revision')
        else:
            conn.execute('INSERT INTO main.gm02b_lifecycle_state VALUES (?,?,?,?,?)',
                         (conversation, revision, bound, raw, checksum))
        fault('after_state')
        conn.execute('INSERT INTO main.gm02b_lifecycle_receipts VALUES (?,?,?,?,?,?)',
                     (conversation, request_id, request_digest, mutation_digest, revision, checksum))
        fault('before_final_observation')
        self._check_json(binding)
        fault('after_final_observation')
        return Receipt(conversation, request_id, request_digest, revision, checksum)
