"""Explicit fixture protocol for canonical lifecycle fences. No dispatch entry point."""

from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, replace
from time import time_ns

from .session_lifecycle import digest, encode, noop
from .session_lifecycle_codec import (
    StorageError, check, decode_checkpoint, encode_checkpoint, fields, integer, sha256, strictly_load, string,
)
from .session_lifecycle_runtime_observation import (
    FixtureProgress, RuntimeObservation, boundary, observe_api, observe_codex,
)
from .session_lifecycle_storage import (
    Binding, SQLiteLifecycleRepository, _binding_bytes, _decode_binding, _owned_schema, _state,
)

VERSION = 1
TABLES = ('messages', 'web_message_versions', 'web_version_selections',
          'generation_jobs', 'api_web_generations', 'api_web_closed_sessions')
GENERATION = 'gm02b2_fence_generation'
OPERATIONS = 'gm02b2_fence_operations'
SCHEMA = {
    GENERATION: f'CREATE TABLE {GENERATION} (id INTEGER PRIMARY KEY CHECK(id=1), '
                'version INTEGER NOT NULL, value INTEGER NOT NULL '
                "CHECK(typeof(value)='integer' AND value>=0))",
    OPERATIONS: f'CREATE TABLE {OPERATIONS} (operation_id TEXT PRIMARY KEY NOT NULL, '
                'request_digest TEXT NOT NULL, command_digest TEXT NOT NULL, '
                'fence_digest TEXT NOT NULL, snapshot BLOB NOT NULL, state TEXT NOT NULL '
                "CHECK(state IN ('prepared','committed','rejected','reconcile_required')), "
                'committed_revision INTEGER, reason TEXT)',
}
for _table in TABLES:
    for _verb in ('INSERT', 'UPDATE', 'DELETE'):
        _name = f'gm02b2_fence_{_table}_{_verb.lower()}'
        SCHEMA[_name] = (f'CREATE TRIGGER {_name} AFTER {_verb} ON {_table} '
                         f'BEGIN UPDATE {GENERATION} SET value=value+1 WHERE id=1; END')


@dataclass(frozen=True)
class FenceSnapshot:
    conversation_id: str
    canonical_generation: int
    lifecycle_revision: int
    binding: Binding
    runtime_message_id: int
    runtime: RuntimeObservation
    created_at_ns: int
    version: int = VERSION


@dataclass(frozen=True)
class PreparedFence:
    operation_id: str
    request_digest: str
    snapshot: FenceSnapshot


@dataclass(frozen=True)
class FenceReceipt:
    operation_id: str
    request_digest: str
    fence_digest: str
    state: str
    committed_revision: int | None
    dispatch_state: str
    reason: str | None
    safe_to_switch: bool = False


@dataclass(frozen=True)
class _Operation:
    receipt: FenceReceipt
    command_digest: str
    snapshot: FenceSnapshot


def _wire(snapshot):
    return encode(asdict(snapshot)).encode('utf-8')


def _snapshot(raw):
    data = fields(strictly_load(raw), 'conversation_id', 'canonical_generation', 'lifecycle_revision',
                  'binding', 'runtime_message_id', 'runtime', 'created_at_ns', 'version')
    check(integer(data['version'], 1) == VERSION, 'unsupported fence version')
    rt = fields(data['runtime'], 'provider', 'state', 'identity', 'completion', 'ephemeral',
                'pending_response', 'consumed_message_cursor', 'consumed_source_cursor')
    identity = rt['identity']
    check(type(identity) is list and 2 <= len(identity) <= 7, 'invalid runtime identity')
    check(rt['provider'] == 'api' and rt['state'] == 'durable' and
          rt['completion'] in ('completion_confirmed', 'dispatch_not_started') and
          rt['pending_response'] is (rt['completion'] == 'dispatch_not_started') and
          rt['consumed_message_cursor'] is None and rt['consumed_source_cursor'] is None,
          'invalid persisted runtime evidence')
    ephemeral = rt['ephemeral']
    if ephemeral is not None:
        check(type(ephemeral) is list and len(ephemeral) == 2, 'invalid progress identity')
        ephemeral = (string(ephemeral[0]), integer(ephemeral[1]))
    binding = _decode_binding(encode(data['binding']).encode('utf-8'))
    mid = integer(data['runtime_message_id'], 1)
    check(binding.authority.provider == 'api' and identity == [binding.authority.selected, f'api-gen-{mid}']
          and mid in binding.message_refs, 'runtime identity mismatch')
    runtime = RuntimeObservation(rt['provider'], rt['state'], tuple(string(i) for i in identity),
                                 rt['completion'], ephemeral, rt['pending_response'])
    return FenceSnapshot(string(data['conversation_id']), integer(data['canonical_generation']),
                         integer(data['lifecycle_revision']), binding, mid, runtime,
                         integer(data['created_at_ns'], 1))


def _schema(conn, *, allow_absent=False):
    rows = conn.execute("SELECT name, sql FROM main.sqlite_schema WHERE name GLOB 'gm02b2_fence_*'").fetchall()
    if not rows and allow_absent:
        return None
    check(dict(rows) == SCHEMA, 'missing, partial or foreign fence schema')
    marker = conn.execute(f'SELECT id,version,value FROM main.{GENERATION} LIMIT 2').fetchall()
    check(len(marker) == 1 and tuple(marker[0][:2]) == (1, VERSION), 'invalid generation marker')
    return integer(marker[0][2])


def _command(checkpoint, binding, expected_revision, message_id):
    check(checkpoint.operation['kind'] != 'switch', 'safe switch unavailable: consumed cursors missing')
    return digest([encode_checkpoint(checkpoint).decode(), asdict(binding),
                   integer(expected_revision), integer(message_id, 1)])


def _operation(conn, operation_id, request_digest):
    row = conn.execute(f"""SELECT request_digest, command_digest, fence_digest, state,
           committed_revision, reason, CASE WHEN typeof(snapshot)='blob'
           AND length(snapshot) BETWEEN 1 AND 262144 THEN snapshot END
           FROM main.{OPERATIONS} WHERE operation_id=?""", (operation_id,)).fetchone()
    if not row:
        return None
    stored_request, command, fence, state, revision, reason, raw = row
    check(stored_request == request_digest, 'operation request digest conflict')
    snapshot = _snapshot(raw)
    check(sha256(fence) == digest(asdict(snapshot)), 'fence receipt integrity mismatch')
    check(state in ('prepared', 'committed', 'rejected', 'reconcile_required'), 'invalid fence receipt state')
    if state in ('committed', 'reconcile_required'):
        check(integer(revision, 1) == snapshot.lifecycle_revision + 1, 'wrong committed revision')
    else:
        check(revision is None, 'unexpected committed revision')
    if reason is not None:
        string(reason)
    return _Operation(FenceReceipt(operation_id, stored_request, fence, state, revision,
                                   'dispatch_not_started', reason), sha256(command), snapshot)


class LifecycleFence:
    cross_store_atomic = False
    production_supported = False
    runtime_dispatch_supported = False
    real_g3_verified = False
    automatic_switch_ready = False
    json_writer_generation = None

    def __init__(self, repository, *, enabled=False, fixture_progress=None, codex_connect=None):
        check(type(repository) is SQLiteLifecycleRepository, 'fixture repository required')
        check(fixture_progress is None or type(fixture_progress) is FixtureProgress, 'fixture progress required')
        self.repo = repository
        self.enabled = enabled
        self.progress = fixture_progress
        self.codex_connect = codex_connect

    def _enabled(self):
        check(self.enabled is True and self.repo.enabled is True, 'lifecycle fence disabled')

    @contextmanager
    def _tx(self, write=False):
        self._enabled()
        with boundary('sqlite'), self.repo._tx(write=write) as conn:
            _owned_schema(conn)
            yield conn

    def install_fixture_schema(self):
        """Explicitly opt in on a synthetic database with existing canonical tables."""
        with self._tx(write=True) as conn:
            live = {row[0] for row in conn.execute("SELECT name FROM main.sqlite_schema WHERE type='table'")}
            check(set(TABLES) <= live, 'canonical writer tables required')
            if _schema(conn, allow_absent=True) is None:
                for ddl in SCHEMA.values():
                    conn.execute(ddl)
                conn.execute(f'INSERT INTO main.{GENERATION} VALUES (1,?,0)', (VERSION,))
            _schema(conn)

    def generation(self):
        with self._tx() as conn:
            return _schema(conn)

    def _observation(self, conn, binding, mid, progress):
        if binding.authority.provider == 'api':
            return observe_api(conn, binding.authority.selected, mid, progress)
        return RuntimeObservation('codex', 'unsupported', (), 'unknown')

    def runtime_observation(self, binding, message_id):
        """Inspect either provider under its own evidence boundary. Missing input fails closed."""
        self._enabled()
        mid = integer(message_id, 1)
        check(mid in binding.message_refs, 'runtime input absent from canonical boundary')
        with self._tx() as conn:
            _schema(conn)
            self.repo._check_binding(conn, binding)
            observed = self._observation(conn, binding, mid, None)
            if binding.authority.provider == 'codex':
                source = conn.execute("""SELECT direction,kind,
                    CASE WHEN json_valid(meta) THEN json_extract(meta,'$.channel') END,
                    CASE WHEN json_valid(meta) THEN json_extract(meta,'$.source') END,
                    CASE WHEN json_valid(meta) THEN json_extract(meta,'$.api_generation_id') END
                    FROM main.messages WHERE id=?""", (mid,)).fetchone()
                if source is None or tuple(source) != ('in', 'user', 'web', 'relay', None):
                    return observed
        if binding.authority.provider != 'codex' or self.codex_connect is None:
            return observed
        with boundary('native'), closing(self.codex_connect()) as conn:
            check(not conn.in_transaction, 'fresh native observation connection required')
            conn.execute('PRAGMA query_only=ON')
            conn.execute('BEGIN')
            return observe_codex(conn, binding.authority.selected, mid)

    def _current(self, conn, conversation_id, binding, owner=None):
        gen = _schema(conn)
        self.repo._check_binding(conn, binding)
        state = _state(conn, conversation_id)
        if state is not None and owner is not None:
            check(state.checkpoint.target.owner == owner, 'lifecycle owner mismatch')
        return gen, state.revision if state else 0

    def _capture(self, conversation_id, binding, mid, owner=None):
        check(mid in binding.message_refs, 'runtime input absent from canonical boundary')
        if binding.authority.provider == 'codex':
            observed = self.runtime_observation(binding, mid)
            raise StorageError(f'codex runtime observation {observed.state}')
        progress = self.progress.observe(f'api-gen-{mid}') if self.progress is not None else None
        with self._tx() as conn:
            gen, revision = self._current(conn, conversation_id, binding, owner)
            runtime = self._observation(conn, binding, mid, progress)
        check(runtime.state == 'durable' and runtime.identity, 'runtime identity unsupported or completion unknown')
        return FenceSnapshot(conversation_id, gen, revision, binding, mid, runtime, time_ns())

    def _assert_current(self, conn, token, *, offset=0, owner=None):
        gen, revision = self._current(conn, token.conversation_id, token.binding, owner)
        check(gen == token.canonical_generation, 'stale canonical generation')
        check(revision == token.lifecycle_revision + offset, 'stale lifecycle revision')

    def _lookup(self, operation_id, request_digest):
        with self._tx() as conn:
            _schema(conn)
            return _operation(conn, string(operation_id, 128), sha256(request_digest))

    def prepare(self, operation_id, request_digest, checkpoint, binding, *,
                expected_revision, runtime_message_id):
        self._enabled()
        string(operation_id, 128)
        sha256(request_digest)
        checkpoint = decode_checkpoint(encode_checkpoint(checkpoint))
        binding = _decode_binding(_binding_bytes(binding))
        command = _command(checkpoint, binding, expected_revision, runtime_message_id)
        old = self._lookup(operation_id, request_digest)
        if old:
            check(old.command_digest == command, 'operation command digest conflict')
            return old.receipt
        token = self._capture(checkpoint.target.conversation, binding, runtime_message_id,
                              checkpoint.target.owner)
        check(token.lifecycle_revision == expected_revision, 'stale lifecycle revision')
        with self._tx(write=True) as conn:
            self._assert_current(conn, token, owner=checkpoint.target.owner)
            old = _operation(conn, operation_id, request_digest)
            if old:
                check(old.command_digest == command, 'operation command digest conflict')
                return old.receipt
            conn.execute(f"""INSERT INTO main.{OPERATIONS} VALUES (?,?,?,?,?,'prepared',NULL,NULL)""",
                         (operation_id, request_digest, command, digest(asdict(token)), _wire(token)))
        return PreparedFence(operation_id, request_digest, token)

    def _compare_observations(self, token, *, offset=0, owner=None):
        fresh = self._capture(token.conversation_id, token.binding, token.runtime_message_id, owner)
        check(fresh.canonical_generation == token.canonical_generation, 'stale canonical generation')
        check(fresh.lifecycle_revision == token.lifecycle_revision + offset, 'stale lifecycle revision')
        check(fresh.runtime == token.runtime, 'runtime observation changed')

    def _record_disposition(self, operation_id, request_digest, expected, state, reason):
        with self._tx(write=True) as conn:
            _schema(conn)
            old = _operation(conn, operation_id, request_digest)
            check(old is not None, 'operation receipt missing')
            if old.receipt.state == expected:
                conn.execute(f'UPDATE main.{OPERATIONS} SET state=?,reason=? WHERE operation_id=?',
                             (state, reason, operation_id))
            return _operation(conn, operation_id, request_digest).receipt

    def commit(self, prepared, checkpoint, *, after_commit=noop):
        """Commit fixture state and both receipts. Unknown outcomes are read-only reconciliation."""
        self._enabled()
        check(type(prepared) is PreparedFence, 'prepared fence required')
        operation_id, request_digest, token = prepared.operation_id, prepared.request_digest, prepared.snapshot
        old = self._lookup(operation_id, request_digest)
        checkpoint = decode_checkpoint(encode_checkpoint(checkpoint))
        command = _command(checkpoint, token.binding, token.lifecycle_revision, token.runtime_message_id)
        check(old is not None and old.snapshot == token and old.command_digest == command,
              'prepared fence identity mismatch')
        if old.receipt.state != 'prepared':
            return old.receipt
        try:
            self._compare_observations(token, owner=checkpoint.target.owner)
            with self._tx(write=True) as conn:
                existing = _operation(conn, operation_id, request_digest)
                check(existing is not None and existing.snapshot == token
                      and existing.command_digest == command, 'prepared fence disappeared')
                if existing.receipt.state != 'prepared':
                    return existing.receipt
                self._assert_current(conn, token, owner=checkpoint.target.owner)
                saved = self.repo._save_on(conn, checkpoint, token.binding, token.lifecycle_revision,
                                           f'gm02b2:{operation_id}', request_digest)
                conn.execute(f"""UPDATE main.{OPERATIONS} SET state='committed',committed_revision=?
                                WHERE operation_id=?""", (saved.revision, operation_id))
                result = _operation(conn, operation_id, request_digest).receipt
        except StorageError as exc:
            return self._record_disposition(operation_id, request_digest, 'prepared', 'rejected', str(exc))

        after_commit('after_commit')
        try:
            self._compare_observations(token, offset=1, owner=checkpoint.target.owner)
        except StorageError:
            return self._record_disposition(operation_id, request_digest, 'committed',
                                            'reconcile_required', 'post-commit observation changed')
        return result

    def reconcile(self, operation_id, request_digest):
        """Read the historical receipt and report currently detectable drift without writes."""
        operation = self._lookup(operation_id, request_digest)
        if operation is None:
            return None
        receipt = operation.receipt
        if receipt.state == 'committed':
            try:
                self._compare_observations(operation.snapshot, offset=1)
            except StorageError:
                return replace(receipt, state='reconcile_required', reason='reconciliation observation changed')
        return receipt
