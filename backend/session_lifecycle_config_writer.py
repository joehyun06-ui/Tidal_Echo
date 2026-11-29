"""Recoverable JSON publication over an explicitly installed common fixture gate."""

from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from time import time_ns

from .session_lifecycle import noop
from .session_lifecycle_codec import StorageError, check, integer, sha256, strictly_load, string
from .session_lifecycle_coordination import CommonConfigGate, inode, private_file

_LIMIT = 1024 * 1024
_VERSION = 1
_HEAD = """CREATE TABLE gm02c_head (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), version INTEGER NOT NULL,
    lock_identity TEXT NOT NULL, config_name TEXT NOT NULL,
    generation INTEGER NOT NULL, identity TEXT NOT NULL)"""
_INTENT = """CREATE TABLE gm02c_intent (
    request_id TEXT PRIMARY KEY NOT NULL, request TEXT NOT NULL, state TEXT NOT NULL
      CHECK(state IN ('reserved','staged','committed','rejected','reconcile_required')),
    created_ns INTEGER NOT NULL, stage_name TEXT NOT NULL, stage_identity TEXT,
    committed_generation INTEGER)"""
_CONTEXT = ContextVar('gm02c_lifecycle_guard', default=None)


@dataclass(frozen=True)
class Authority:
    generation: int
    identity: tuple[int, int, int, int, int, str]


@dataclass(frozen=True)
class WriteRequest:
    request_id: str
    action: str
    target: str
    expected: Authority
    input_digest: str
    lifecycle_revision: int
    canonical_generation: int
    command_digest: str | None = None


@dataclass(frozen=True)
class WriteReceipt:
    request_id: str
    state: str
    generation: int | None = None
    recovery: str | None = None


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _file_stamp(info):
    return (*inode(info), info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _object(raw):
    value = strictly_load(raw, _LIMIT)
    check(type(value) is dict, 'config must be a JSON object')
    return value


def _read(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as handle:
        before = os.fstat(handle.fileno())
        private_file(before)
        check(0 < before.st_size <= _LIMIT, 'config file size invalid')
        raw = handle.read(_LIMIT + 1)
        stamp = _file_stamp(before)
        check(stamp == _file_stamp(os.fstat(handle.fileno())), 'config changed during read')
    current = path.lstat()
    private_file(current)
    check(stamp == _file_stamp(current) and len(raw) == before.st_size, 'config changed during read')
    return (*stamp, hashlib.sha256(raw).hexdigest()), _object(raw)


def _identity(encoded):
    values = strictly_load(encoded.encode('utf-8'), 512)
    check(type(values) is list and len(values) == 6
          and all(type(value) is int for value in values[:5]), 'invalid file identity')
    sha256(values[-1])
    return tuple(values)


def _request_bytes(request):
    check(type(request) is WriteRequest and type(request.expected) is Authority, 'invalid write request')
    for value in (request.request_id, request.action, request.target):
        string(value, 128)
    for value in (request.expected.generation, request.lifecycle_revision, request.canonical_generation):
        integer(value)
    sha256(request.input_digest)
    check(type(request.expected.identity) is tuple and len(request.expected.identity) == 6,
          'invalid expected identity')
    value = asdict(request)
    if request.command_digest is None:
        del value['command_digest']  # Preserve GM-02C request identities.
    else:
        sha256(request.command_digest)
    encoded = _json(value)
    check(request.expected.identity == _identity(_json(request.expected.identity)), 'invalid expected identity')
    return encoded


class ConfigWriter:
    """One private JSON authority and journal in the gate's fixture directory."""

    production_supported = False
    all_writers_integrated = False
    cross_store_atomic = False
    http_integrated = False

    def __init__(self, gate, config):
        check(type(gate) is CommonConfigGate, 'common config gate required')
        self.gate = gate
        self.path = Path(config).absolute()
        check(self.path.parent == gate.directory and not self.path.name.startswith('.gm02c-'),
              'config must be a separate file in the private gate directory')
        self.metadata = gate.directory / '.gm02c-journal.sqlite'

    def _connect(self):
        try:
            private_file(self.metadata.lstat())
            return sqlite3.connect(self.metadata.as_uri() + '?mode=rw', uri=True, timeout=1)
        except (OSError, sqlite3.Error) as exc:
            raise StorageError('config journal unavailable') from exc

    def _head(self, conn, lock):
        objects = conn.execute("SELECT name,sql FROM sqlite_schema WHERE sql IS NOT NULL").fetchall()
        check(dict(objects) == {'gm02c_head': _HEAD, 'gm02c_intent': _INTENT}, 'config journal schema invalid')
        rows = conn.execute('SELECT * FROM gm02c_head LIMIT 2').fetchall()
        check(len(rows) == 1 and rows[0][:4] == (1, _VERSION, _json(lock), self.path.name),
              'config journal lock or authority identity mismatch')
        return Authority(integer(rows[0][4]), _identity(rows[0][5]))

    def _live(self):
        try:
            return _read(self.path)
        except OSError as exc:
            raise StorageError('config unavailable') from exc

    def install_fixture(self):
        self.gate.install_fixture()
        with self.gate.hold() as lock:
            try:
                fd = os.open(self.metadata, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600)
            except FileExistsError:
                with closing(self._connect()) as conn:
                    self._head(conn, lock)
                return
            os.close(fd)
            identity, _ = self._live()
            with closing(self._connect()) as conn, conn:
                conn.execute('BEGIN IMMEDIATE')
                conn.execute(_HEAD)
                conn.execute(_INTENT)
                conn.execute('INSERT INTO gm02c_head VALUES (1,?,?,?,?,?)',
                             (_VERSION, _json(lock), self.path.name, 0, _json(identity)))
            self.gate.sync_directory()

    def _clean(self, conn, head):
        pending = conn.execute("""SELECT 1 FROM gm02c_intent
            WHERE state IN ('reserved','staged','reconcile_required') LIMIT 1""").fetchone()
        check(not pending, 'unresolved config intent requires reconciliation')
        identity, value = self._live()
        check(identity == head.identity, 'config authority changed outside the gate')
        return value

    def observe(self):
        with self.lifecycle_guard() as head:
            return head

    @contextmanager
    def lifecycle_guard(self):
        # Only a guard established by this writer's lifecycle context may be reused.
        active = _CONTEXT.get()
        if active is not None and active[0] is self:
            yield active[1]
            return
        with self.gate.hold() as lock, closing(self._connect()) as conn:
            head = self._head(conn, lock)
            self._clean(conn, head)
            token = _CONTEXT.set((self, head))
            try:
                yield head
            finally:
                _CONTEXT.reset(token)

    @staticmethod
    def _stage_name(request_id):
        return '.gm02c-stage-' + hashlib.sha256(request_id.encode('utf-8')).hexdigest()

    @staticmethod
    def _row(conn, request, encoded):
        row = conn.execute("""SELECT request,state,stage_name,stage_identity,committed_generation
            FROM gm02c_intent WHERE request_id=?""", (request.request_id,)).fetchone()
        if row:
            check(row[0] == encoded, 'request identity or digest conflict')
            check(row[2] == ConfigWriter._stage_name(request.request_id), 'invalid stage path')
        return row

    @staticmethod
    def _mark(conn, rid, state):
        with conn:
            conn.execute('UPDATE gm02c_intent SET state=? WHERE request_id=?', (state, rid))
        return WriteReceipt(rid, state)

    def _attest_recovered_stage(self, stage, recorded):
        mark = strictly_load(recorded.encode(), 512)
        check(type(mark) is dict and set(mark) == {'inode', 'output_digest'}, 'invalid stage reservation')
        identity, _ = _read(stage)
        check(list(identity[:2]) == mark['inode'] and identity[-1] == mark['output_digest'],
              'reserved stage identity mismatch')
        with os.fdopen(os.open(stage, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as handle:
            info = os.fstat(handle.fileno())
            private_file(info)
            check(_file_stamp(info) == identity[:5], 'reserved stage changed')
            os.fsync(handle.fileno())
        self.gate.sync_directory()
        return _json(identity)

    @contextmanager
    def _command_connection(self, request, authorization, validate):
        bound = request.command_digest is not None
        check((bound and callable(authorization) and callable(validate)) or
              (not bound and authorization is None and validate is None), 'command authorization required')
        with self.gate.hold() as lock:
            if bound:
                authorization()
            with closing(self._connect()) as conn:
                yield lock, conn

    def _finish(self, conn, request, row, head, fault, *, recovering=True,
                authorization=None, validate=None):
        rid = request.request_id
        state, stage_name, staged, generation = row[1:]
        if authorization is not None:
            authorization()  # Reauthorize after matching the exact journal request.
        if state == 'committed':
            try:
                check(self._live()[0] == head.identity, 'config authority changed outside the gate')
            except StorageError:
                return WriteReceipt(rid, 'reconcile_required', integer(generation, 1))
            return WriteReceipt(rid, 'already_committed', integer(generation, 1))
        if state in ('rejected', 'reconcile_required'):
            return WriteReceipt(rid, state)
        stage = self.gate.directory / stage_name
        if state == 'reserved':
            # GM-02D seals the reserved inode and output digest before writing bytes.
            # Older unattested or partial stages remain unresolved.
            try:
                stage.lstat()
            except FileNotFoundError:
                return self._mark(conn, rid, 'rejected')
            if authorization is None or staged is None or head != request.expected:
                return self._mark(conn, rid, 'reconcile_required')
            try:
                check(self._live()[0] == head.identity, 'config authority changed')
                staged = self._attest_recovered_stage(stage, staged)
            except (OSError, StorageError):
                return self._mark(conn, rid, 'reconcile_required')
            with conn:
                conn.execute("UPDATE gm02c_intent SET state='staged',stage_identity=? WHERE request_id=?",
                             (staged, rid))
        expected_stage = _identity(staged)
        try:
            current, current_config = self._live()
            try:
                on_disk, _ = _read(stage)
            except FileNotFoundError:
                on_disk = None
            # Rename can change ctime. Inode, size, mtime and digest must all survive.
            if head != request.expected:
                return self._mark(conn, rid, 'reconcile_required')
            if validate is not None:
                validate(current_config)
            if on_disk is not None:
                if current != head.identity or on_disk != expected_stage:
                    return self._mark(conn, rid, 'reconcile_required')
                fault('before_publish')
                if authorization is not None:
                    authorization()
                check(self._live()[0] == current and _read(stage)[0] == expected_stage,
                      'publish precondition changed')
                os.replace(stage, self.path)
                fault('after_publish')
            self.gate.sync_directory()
            published, _ = self._live()
            check(published[:4] == expected_stage[:4] and published[-1] == expected_stage[-1],
                  'publication identity mismatch')
        except (OSError, StorageError):
            return self._mark(conn, rid, 'reconcile_required')

        fault('before_finalize')
        if authorization is not None:
            authorization()
        try:
            check(self._live()[0] == published, 'publication changed before finalization')
        except StorageError:
            return self._mark(conn, rid, 'reconcile_required')
        generation = integer(head.generation + 1)
        with conn:
            conn.execute('UPDATE gm02c_head SET generation=?,identity=? WHERE singleton=1',
                         (generation, _json(published)))
            conn.execute("UPDATE gm02c_intent SET state='committed',committed_generation=? WHERE request_id=?",
                         (generation, rid))
        fault('after_finalize')
        recovery = ('resumed' if on_disk is not None else 'finalized_published') if recovering else None
        return WriteReceipt(rid, 'committed', generation, recovery)

    def recover(self, request, *, fault=noop, authorization=None, validate=None):
        encoded = _request_bytes(request)
        with self._command_connection(request, authorization, validate) as (lock, conn):
            head = self._head(conn, lock)
            row = self._row(conn, request, encoded)
            if row is None:
                return WriteReceipt(request.request_id, 'absent')
            return self._finish(conn, request, row, head, fault, authorization=authorization, validate=validate)

    def write(self, request, transform, *, fault=noop, authorization=None, validate=None):
        """Transform private fixture data only. An existing attempt never calls transform."""
        encoded = _request_bytes(request)
        with self._command_connection(request, authorization, validate) as (lock, conn):
            head = self._head(conn, lock)
            row = self._row(conn, request, encoded)
            if row:
                return self._finish(conn, request, row, head, fault, authorization=authorization, validate=validate)
            check(request.expected == head, 'stale config generation or identity')
            current = self._clean(conn, head)
            if validate is not None:
                validate(current)
                # The bound transform is pure. Preserve business validation errors before reserving.
                replacement = transform(current)
            rid = request.request_id
            name = self._stage_name(rid)
            fault('before_intent')
            with conn:
                conn.execute("INSERT INTO gm02c_intent VALUES (?,?,'reserved',?,?,NULL,NULL)",
                             (rid, encoded, time_ns(), name))
            fault('before_stage')
            try:
                data = _json(replacement if validate is not None else transform(current)).encode('utf-8')
                _object(data)
                output_digest = hashlib.sha256(data).hexdigest()
                stage = self.gate.directory / name
                with os.fdopen(os.open(stage, os.O_WRONLY | os.O_EXCL | os.O_CREAT | os.O_NOFOLLOW, 0o600), 'wb') as handle:
                    if authorization is not None:
                        reservation = _json({'inode': inode(os.fstat(handle.fileno())),
                                             'output_digest': output_digest})
                        with conn:
                            conn.execute('UPDATE gm02c_intent SET stage_identity=? WHERE request_id=?',
                                         (reservation, rid))
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                self.gate.sync_directory()
                identity, _ = _read(stage)
                check(identity[-1] == output_digest, 'stage changed during creation')
            except (OSError, StorageError, ValueError, TypeError) as exc:
                self._mark(conn, rid, 'reconcile_required')
                raise StorageError('config stage unavailable') from exc
            fault('after_stage')
            with conn:
                conn.execute("UPDATE gm02c_intent SET state='staged',stage_identity=? WHERE request_id=?",
                             (_json(identity), rid))
            fault('after_intent')
            return self._finish(conn, request, self._row(conn, request, encoded), head, fault,
                                recovering=False, authorization=authorization, validate=validate)
