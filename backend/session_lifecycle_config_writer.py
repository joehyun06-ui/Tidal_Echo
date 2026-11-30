"""Recoverable JSON publication over an explicitly installed common fixture gate."""

from contextlib import closing, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import asdict, dataclass, replace
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from time import time_ns
from typing import Callable

from .session_lifecycle import noop
from .session_lifecycle_codec import StorageError, check, integer, sha256, strictly_load, string
from .session_lifecycle_coordination import CommonConfigGate, inode, private_file, repository_transaction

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
    attestation: str | None = None


@dataclass(frozen=True)
class CommittedWrite:
    request: str
    generation: int
    identity: tuple
    seal: str


@dataclass(frozen=True)
class ConfigProof:
    metadata: str
    source_id: str | None
    encode: Callable[[bytes, dict], bytes]
    verify: Callable[[Authority, dict, bool, CommittedWrite | None], None]
    seal: Callable[[str, int, tuple], str]
    recheck_reservation: bool = False
    effect: object = None


@dataclass(frozen=True)
class WriteReceipt:
    request_id: str
    state: str
    generation: int | None = None
    recovery: str | None = None
    committed: CommittedWrite | None = None


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _file_stamp(info):
    return (*inode(info), info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _object(raw):
    value = strictly_load(raw, _LIMIT)
    check(type(value) is dict, 'config must be a JSON object')
    return value


def _read(path, *, retain_bytes=False):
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
    result = ((*stamp, hashlib.sha256(raw).hexdigest()), _object(raw))
    return (*result, raw) if retain_bytes else result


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
    if request.attestation is None:
        del value['attestation']
    else:
        check(request.command_digest is not None and type(request.attestation) is str
              and type(strictly_load(request.attestation.encode(), 4096)) is dict, 'invalid write attestation')
    encoded = _json(value)
    check(request.expected.identity == _identity(_json(request.expected.identity)), 'invalid expected identity')
    return encoded


class ConfigWriter:
    """One private JSON authority and journal in the gate's fixture directory."""

    production_supported = False
    all_writers_integrated = False
    cross_store_atomic = False
    http_integrated = False

    def __init__(self, gate, config, *, canonical_path=None):
        check(type(gate) is CommonConfigGate, 'common config gate required')
        self.gate = gate
        self.path = Path(config).absolute()
        check(self.path.parent == gate.directory and not self.path.name.startswith('.gm02c-'),
              'config must be a separate file in the private gate directory')
        self._sidecar = gate.directory / '.gm02c-journal.sqlite'
        self._binding = gate.directory / '.gm02c-canonical-binding'
        self.canonical = None if canonical_path is None else Path(os.path.abspath(canonical_path))
        check(self.canonical is None or (self.canonical.parent == gate.directory and self.canonical != self.path
              and not self.canonical.name.startswith('.gm02c-')), 'invalid canonical journal path')
        self.metadata = self.canonical or self._sidecar

    def _connect(self):
        try:
            private_file(self.metadata.lstat())
            return sqlite3.connect(self.metadata.as_uri() + '?mode=rw', uri=True, timeout=1)
        except (OSError, sqlite3.Error) as exc:
            raise StorageError('config journal unavailable') from exc

    def _canonical_binding(self, conn, *, install=False):
        if self.canonical is None:
            check(not os.path.lexists(self._binding), 'config gate bound to a canonical journal')
            return
        check(not os.path.lexists(self._sidecar), 'sidecar journal already exists')
        info = self.canonical.lstat()
        private_file(info)
        databases = conn.execute('PRAGMA database_list').fetchall()
        check([(row[1], os.path.abspath(row[2])) for row in databases if row[1] != 'temp']
              == [('main', str(self.canonical))], 'canonical connection path mismatch')
        expected = _json([str(self.canonical), inode(info)]).encode()
        if install and not os.path.lexists(self._binding):
            with os.fdopen(os.open(self._binding, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600),
                           'wb') as stream:
                stream.write(expected)
                stream.flush()
                os.fsync(stream.fileno())
            self.gate.sync_directory()
        try:
            with os.fdopen(os.open(self._binding, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
                private_file(os.fstat(stream.fileno()))
                found = stream.read(len(expected) + 1)
        except OSError as exc:
            raise StorageError('canonical journal binding unavailable') from exc
        check(found == expected, 'canonical journal binding mismatch')

    def _journal_objects(self, conn):
        sql = "SELECT name,sql FROM main.sqlite_schema WHERE sql IS NOT NULL"
        if self.canonical is not None:
            sql += " AND (name GLOB 'gm02c_*' OR tbl_name GLOB 'gm02c_*')"
        return dict(conn.execute(sql).fetchall())

    def _head(self, conn, lock):
        self._canonical_binding(conn)
        objects = self._journal_objects(conn)
        check(objects == {'gm02c_head': _HEAD, 'gm02c_intent': _INTENT}, 'config journal schema invalid')
        rows = conn.execute('SELECT * FROM gm02c_head LIMIT 2').fetchall()
        check(len(rows) == 1 and rows[0][:4] == (1, _VERSION, _json(lock), self.path.name),
              'config journal lock or authority identity mismatch')
        return Authority(integer(rows[0][4]), _identity(rows[0][5]))

    def _live(self, *, retain_bytes=False):
        try:
            return _read(self.path, retain_bytes=retain_bytes)
        except OSError as exc:
            raise StorageError('config unavailable') from exc

    def install_fixture(self):
        self.gate.install_fixture()
        with self.gate.hold() as lock:
            if self.canonical is not None:
                with closing(self._connect()) as conn, conn:
                    self._canonical_binding(conn, install=True)
                    conn.execute('BEGIN IMMEDIATE')
                    if self._journal_objects(conn):
                        self._head(conn, lock)
                    else:
                        self._initialize(conn, lock)
                return
            self._canonical_binding(None)
            try:
                fd = os.open(self.metadata, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600)
            except FileExistsError:
                with closing(self._connect()) as conn:
                    self._head(conn, lock)
                return
            os.close(fd)
            with closing(self._connect()) as conn, conn:
                conn.execute('BEGIN IMMEDIATE')
                self._initialize(conn, lock)
            self.gate.sync_directory()

    def _initialize(self, conn, lock):
        identity, _ = self._live()
        conn.execute(_HEAD)
        conn.execute(_INTENT)
        conn.execute('INSERT INTO gm02c_head VALUES (1,?,?,?,?,?)',
                     (_VERSION, _json(lock), self.path.name, 0, _json(identity)))

    def _clean(self, conn, head, *, retain_bytes=False):
        pending = conn.execute("""SELECT 1 FROM gm02c_intent
            WHERE state IN ('reserved','staged','reconcile_required') LIMIT 1""").fetchone()
        check(not pending, 'unresolved config intent requires reconciliation')
        snapshot = self._live(retain_bytes=True) if retain_bytes else self._live()
        check(snapshot[0] == head.identity, 'config authority changed outside the gate')
        return snapshot[1:] if retain_bytes else snapshot[1]

    def read_clean(self, authorize, inspect, *, with_connection=False):
        """Observe an installed fixture with a read-only journal connection."""
        from .session_lifecycle_runtime_store_observation import _store

        with self.gate.hold() as lock:
            authorize()
            try:
                private_file(self.metadata.lstat())
            except OSError as exc:
                raise StorageError('config journal unavailable') from exc
            with _store(self.metadata) as conn:
                check(conn is not None, 'config journal unavailable')
                conn.row_factory = None
                head = self._head(conn, lock)
                config = self._clean(conn, head)
                result = inspect(head, config, conn) if with_connection else inspect(head, config)
                check(self._live()[0] == head.identity, 'config authority changed during snapshot')
                return result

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

    @staticmethod
    def _committed(conn, rid):
        if rid is None:
            return None
        row = conn.execute("SELECT request,committed_generation,stage_identity FROM gm02c_intent "
                           "WHERE request_id=? AND state='committed'", (rid,)).fetchone()
        if row is None:
            return None
        check(type(row[0]) is str and type(row[2]) is str, 'invalid committed write proof')
        evidence = strictly_load(row[2].encode(), 512)
        if type(evidence) is not dict or set(evidence) != {'identity', 'seal'}:
            return None  # An older C/D receipt cannot authorize a model rollback.
        return CommittedWrite(row[0], integer(row[1], 1), _identity(_json(evidence['identity'])),
                              sha256(evidence['seal']))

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
    def _command_connection(self, request, authorization, validate, proof):
        check(request.action != 'version.selection.api.v1', 'version selection requires SQL-only coordination')
        bound = request.command_digest is not None
        check((bound and callable(authorization) and callable(validate)) or
              (not bound and authorization is None and validate is None), 'command authorization required')
        check((request.attestation is None and proof is None) or
              (type(proof) is ConfigProof and request.attestation == proof.metadata
               and request.attestation is not None and callable(proof.verify) and callable(proof.encode)
               and callable(proof.seal)),
              'write attestation requires its precondition')
        if request.action in ('provider.model.migrate.v1', 'provider.model.rollback.v1',
                              'session.metadata.save.v1', 'session.create.api.v1'):
            check(proof is not None, 'config action requires a committed proof contract')
        if request.action in ('session.branch.api.v1', 'session.delete.api.v1', 'version.create.api.v1',
                              'version.group.delete.api.v1'):
            if request.action == 'session.branch.api.v1':
                from .session_lifecycle_api_fork import CanonicalBranchEffect as expected_effect
            elif request.action == 'session.delete.api.v1':
                from .session_lifecycle_api_delete import CanonicalDeleteEffect as expected_effect
            elif request.action == 'version.create.api.v1':
                from .session_lifecycle_api_versions import CanonicalVersionCreationEffect as expected_effect
            else:
                from .session_lifecycle_api_group_delete import CanonicalGroupDeletionEffect as expected_effect

            check(proof is not None and type(proof.effect) is expected_effect
                  and self.canonical == proof.effect.path
                  and replace(proof.effect.command.write_request(), attestation=proof.metadata) == request,
                  'canonical effect binding required')
            if request.action in ('version.create.api.v1', 'version.group.delete.api.v1'):
                proof.effect.check_binding(self, proof.metadata)
        elif proof is not None:
            check(proof.effect is None, 'unexpected canonical effect')
        with self.gate.hold() as lock:
            if bound:
                authorization()
            with closing(self._connect()) as conn:
                if request.action in ('session.delete.api.v1', 'version.group.delete.api.v1'):
                    conn.execute('PRAGMA foreign_keys=ON')
                    check(conn.execute('PRAGMA foreign_keys').fetchone() == (1,), 'foreign keys required')
                yield lock, conn

    def _finish(self, conn, request, row, head, fault, *, recovering=True,
                authorization=None, validate=None, proof=None):
        rid = request.request_id
        state, stage_name, staged, generation = row[1:]
        if authorization is not None:
            authorization()  # Reauthorize after matching the exact journal request.
        if state == 'committed':
            if proof is not None:
                if proof.effect is not None:
                    proof.effect.verify(conn, current=False)
                # An authenticated historical statement, regardless of current config identity.
                committed = self._committed(conn, rid)
                check(committed is not None, 'committed write proof missing')
                return WriteReceipt(rid, 'already_committed', committed.generation, committed=committed)
            try:
                check(self._live()[0] == head.identity, 'config authority changed outside the gate')
            except StorageError:
                return WriteReceipt(rid, 'reconcile_required', integer(generation, 1))
            return WriteReceipt(rid, 'already_committed', integer(generation, 1))
        if state in ('rejected', 'reconcile_required'):
            return WriteReceipt(rid, state)
        effect = proof.effect if proof is not None else None
        stage = self.gate.directory / stage_name
        if state == 'reserved' and effect is not None and staged is None and not os.path.lexists(stage):
            try:
                identity, config, raw = self._live(retain_bytes=True)
                check(head == request.expected and identity == head.identity, 'stale canonical effect config generation or identity')
                proof.verify(head, config, False, None)
                effect.verify(conn)
                data = proof.encode(raw, effect.publish_config(config))
                _object(data)
                fault('before_stage')
                identity = self._write_stage(conn, rid, stage, data, authorization)
                self._attest_stage(conn, rid, identity, fault)
            except OSError:
                return WriteReceipt(rid, 'pending')
            except StorageError:
                return self._mark(conn, rid, 'reconcile_required')
            row = self._row(conn, request, row[0])
            state, stage_name, staged, generation = row[1:]
        if state == 'reserved':
            # GM-02D seals the reserved inode and output digest before writing bytes.
            # Older unattested or partial stages remain unresolved.
            try:
                stage.lstat()
            except FileNotFoundError:
                return self._mark(conn, rid, 'reconcile_required' if effect is not None else 'rejected')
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
                latest_identity, latest = self._live()
                check(latest_identity == current and _read(stage)[0] == expected_stage,
                      'publish precondition changed')
                if proof is not None:
                    proof.verify(head, latest, False, self._committed(conn, proof.source_id))
                if effect is not None:
                    effect.verify(conn)
                    check(self._live()[0] == latest_identity and _read(stage)[0] == expected_stage,
                          'canonical effect publication precondition changed')
                os.replace(stage, self.path)
                fault('after_publish')
            self.gate.sync_directory()
            published, _ = self._live()
            check(published[:4] == expected_stage[:4] and published[-1] == expected_stage[-1],
                  'publication identity mismatch')
        except OSError:
            if effect is not None:
                return WriteReceipt(rid, 'pending')
            return self._mark(conn, rid, 'reconcile_required')
        except StorageError:
            return self._mark(conn, rid, 'reconcile_required')

        fault('before_finalize')
        transaction = repository_transaction(reject_nested=True) if effect is not None else nullcontext()
        with transaction, conn:
            if effect is not None:
                conn.execute('BEGIN IMMEDIATE')
            if authorization is not None:
                authorization()
            try:
                latest_identity, latest = self._live()
                check(latest_identity == published, 'publication changed before finalization')
                if proof is not None:
                    proof.verify(head, latest, True, self._committed(conn, proof.source_id))
                if effect is not None:
                    effect.verify(conn)
                    check(self._live()[0] == latest_identity, 'canonical effect config changed during finalization')
            except StorageError:
                conn.execute("UPDATE gm02c_intent SET state='reconcile_required' WHERE request_id=?", (rid,))
                return WriteReceipt(rid, 'reconcile_required')
            generation = integer(head.generation + 1)
            if proof is not None:
                evidence = _json({'identity': published, 'seal': sha256(proof.seal(row[0], generation, published))})
            conn.execute('UPDATE gm02c_head SET generation=?,identity=? WHERE singleton=1',
                         (generation, _json(published)))
            conn.execute("UPDATE gm02c_intent SET state='committed',committed_generation=? WHERE request_id=?",
                         (generation, rid))
            if proof is not None:
                conn.execute('UPDATE gm02c_intent SET stage_identity=? WHERE request_id=?', (evidence, rid))
        fault('after_finalize')
        recovery = ('resumed' if on_disk is not None else 'finalized_published') if recovering else None
        committed = self._committed(conn, rid) if proof is not None else None
        return WriteReceipt(rid, 'committed', generation, recovery, committed)

    def mutate_canonical(self, effect, *, fault=noop):
        """Commit a reviewed SQL-only effect and its receipt without a JSON publication."""
        from .session_lifecycle_version_selection import CanonicalSelectionEffect

        check(type(effect) is CanonicalSelectionEffect and effect.path == self.canonical
              and effect.bindings.writer is self and effect.selection.session_lock._is_owned(),
              'canonical selection binding and session lock required')
        request = effect.checked_request()
        encoded = _request_bytes(request)
        effect.authorize()
        with self.gate.hold() as lock:
            effect.authorize()
            with closing(self._connect()) as conn, repository_transaction(reject_nested=True), conn:
                conn.execute('BEGIN IMMEDIATE')
                head = self._head(conn, lock)
                effect.authorize()
                row = self._row(conn, request, encoded)
                if row is not None:
                    check(row[1] == 'committed' and type(row[4]) is int, 'invalid SQL-only receipt')
                    generation = row[4]
                    check(generation == effect.committed_generation and
                          row[3] == effect.receipt_seal(encoded, generation), 'invalid SQL-only receipt seal')
                    return WriteReceipt(request.request_id, 'already_committed', generation, recovery='historical')
                if effect.recover:
                    return WriteReceipt(request.request_id, 'absent')
                check(head == request.expected, 'stale config generation or identity')
                effect.apply(conn, head, self._clean(conn, head))
                generation = effect.committed_generation
                if generation != head.generation:
                    conn.execute('UPDATE gm02c_head SET generation=? WHERE singleton=1', (generation,))
                fault('after_selection_before_receipt')
                seal = effect.receipt_seal(encoded, generation)
                conn.execute("INSERT INTO gm02c_intent VALUES (?,?,'committed',?,?,?,?)",
                             (request.request_id, encoded, time_ns(), self._stage_name(request.request_id),
                              seal, generation))
                fault('before_canonical_commit')
                effect.authorize()
                check(self._live()[0] == head.identity, 'config authority changed during canonical selection')
            fault('after_canonical_commit')
        return WriteReceipt(request.request_id, 'committed', generation)

    def recover(self, request, *, fault=noop, authorization=None, validate=None, proof=None):
        encoded = _request_bytes(request)
        with self._command_connection(request, authorization, validate, proof) as (lock, conn):
            head = self._head(conn, lock)
            row = self._row(conn, request, encoded)
            if row is None:
                return WriteReceipt(request.request_id, 'absent')
            return self._finish(conn, request, row, head, fault, authorization=authorization,
                                validate=validate, proof=proof)

    def write(self, request, transform, *, fault=noop, authorization=None, validate=None, proof=None):
        """Transform private fixture data only. An existing attempt never calls transform."""
        encoded = _request_bytes(request)
        with self._command_connection(request, authorization, validate, proof) as (lock, conn):
            head = self._head(conn, lock)
            row = self._row(conn, request, encoded)
            if row:
                return self._finish(conn, request, row, head, fault, authorization=authorization,
                                    validate=validate, proof=proof)
            if proof is not None and proof.effect is not None:
                return self._write_canonical_effect(conn, lock, request, encoded, authorization, validate, proof, fault)
            check(request.expected == head, 'stale config generation or identity')
            if proof is None:
                current = self._clean(conn, head)
            else:
                current, raw = self._clean(conn, head, retain_bytes=True)
                proof.verify(head, current, False, self._committed(conn, proof.source_id))
            if validate is not None:
                validate(current)
                # The bound transform is pure. Preserve business validation errors before reserving.
                replacement = transform(current)
            if proof is not None:
                planned = proof.encode(raw, replacement)
                check(_object(planned) == replacement, 'encoded stage differs from planned config')
            rid = request.request_id
            name = self._stage_name(rid)
            fault('before_intent')
            if proof is not None and proof.recheck_reservation:
                authorization()
                proof.verify(head, self._clean(conn, head), False, self._committed(conn, proof.source_id))
            with conn:
                conn.execute("INSERT INTO gm02c_intent VALUES (?,?,'reserved',?,?,NULL,NULL)",
                             (rid, encoded, time_ns(), name))
            fault('before_stage')
            try:
                data = (planned if proof is not None else
                        _json(replacement if validate is not None else transform(current)).encode('utf-8'))
                _object(data)
                identity = self._write_stage(conn, rid, self.gate.directory / name, data, authorization)
            except (OSError, StorageError, ValueError, TypeError) as exc:
                self._mark(conn, rid, 'reconcile_required')
                raise StorageError('config stage unavailable') from exc
            self._attest_stage(conn, rid, identity, fault)
            return self._finish(conn, request, self._row(conn, request, encoded), head, fault,
                                recovering=False, authorization=authorization, validate=validate, proof=proof)

    def _write_stage(self, conn, rid, stage, data, authorization):
        output_digest = hashlib.sha256(data).hexdigest()
        with os.fdopen(os.open(stage, os.O_WRONLY | os.O_EXCL | os.O_CREAT | os.O_NOFOLLOW, 0o600), 'wb') as handle:
            if authorization is not None:
                reservation = _json({'inode': inode(os.fstat(handle.fileno())), 'output_digest': output_digest})
                with conn:
                    conn.execute('UPDATE gm02c_intent SET stage_identity=? WHERE request_id=?', (reservation, rid))
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        self.gate.sync_directory()
        identity, _ = _read(stage)
        check(identity[-1] == output_digest, 'stage changed during creation')
        return identity

    @staticmethod
    def _attest_stage(conn, rid, identity, fault):
        fault('after_stage')
        with conn:
            conn.execute("UPDATE gm02c_intent SET state='staged',stage_identity=? WHERE request_id=?",
                         (_json(identity), rid))
        fault('after_intent')

    def _write_canonical_effect(self, conn, lock, request, encoded, authorization, validate, proof, fault):
        # One commit reserves the publication and applies the canonical operation and writes its receipt.
        with repository_transaction(reject_nested=True), conn:
            conn.execute('BEGIN IMMEDIATE')
            head = self._head(conn, lock)
            authorization()
            check(head == request.expected, 'stale config generation or identity')
            current, raw = self._clean(conn, head, retain_bytes=True)
            proof.verify(head, current, False, None)
            _object(proof.encode(raw, proof.effect.publish_config(current)))
            proof.effect.apply(conn)
            authorization()
            check(self._live()[0] == head.identity, 'config authority changed during canonical effect')
            conn.execute("INSERT INTO gm02c_intent VALUES (?,?,'reserved',?,?,NULL,NULL)",
                         (request.request_id, encoded, time_ns(), self._stage_name(request.request_id)))
            fault('before_canonical_commit')
            if request.action in ('version.create.api.v1', 'version.group.delete.api.v1'):
                authorization()
                check(self._live()[0] == head.identity, 'config authority changed before version commit')
        fault('after_canonical_commit')
        return self._finish(conn, request, self._row(conn, request, encoded), head, fault,
                            recovering=False, authorization=authorization, validate=validate, proof=proof)
