"""Read named rows from existing local stores. No runtime operations or handoff receipts."""

from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
import sqlite3
import stat

from .channel_store import connect_read_only
from .session_lifecycle_codec import check, integer, string

UNAVAILABLE = 'unavailable'
UNKNOWN = 'unknown'
DURABLE = 'confirmed_durable_evidence'
PARTIAL = 'partial_evidence'
_API_TERMINAL = frozenset({'completed', 'failed', 'interrupted'})
_API_STATUS = _API_TERMINAL | {'queued', 'running', 'stopping'}
_NATIVE_STATUS = frozenset({'queued', 'processing', 'thread_dispatching', 'turn_dispatching',
                            'in_progress', 'callback_pending', 'completed', 'failed', 'dispatch_uncertain'})


@dataclass(frozen=True)
class Fact:
    confidence: str
    values: tuple = ()


@dataclass(frozen=True)
class RuntimeStoreObservation:
    provider: str
    job: Fact
    session: Fact
    relay_task: Fact
    thread_turn_binding: Fact
    continuation: Fact
    continuation_creation: Fact
    compaction: Fact
    local_task_terminal: bool | None
    upstream_unknown: bool | None = None
    dispatch_uncertain: bool | None = None
    runtime_window_id: None = None
    context_epoch: None = None
    consumed_message_cursor: None = None
    consumed_source_cursor: None = None
    active_streaming_boundary: None = None
    active_tool_boundary: None = None
    provider_completion: str = UNKNOWN
    provider_completion_receipt: None = None
    target_actually_consumed_packet: None = None
    handoff_success: None = None

    @property
    def switch_decision(self):
        return 'denied_consumption_unavailable'


@contextmanager
def _store(path):
    if path is None:
        yield None
        return
    try:
        # Avoid creating SQLite WAL sidecars. A missing sidecar means no usable
        # observation in this candidate, rather than reading a stale main file.
        if not stat.S_ISREG(path.lstat().st_mode):
            raise OSError('invalid store file')
        with path.open('rb') as handle:
            header = handle.read(20)
        if header[:16] != b'SQLite format 3\0':
            raise OSError('invalid SQLite header')
        if 2 in header[18:20]:
            for suffix in ('-wal', '-shm'):
                if not stat.S_ISREG(path.with_name(path.name + suffix).lstat().st_mode):
                    raise OSError('WAL sidecars unavailable')
        conn = connect_read_only(path, timeout_seconds=1)
        try:
            conn.execute('BEGIN')
        except sqlite3.Error:
            conn.close()
            raise
    except (OSError, sqlite3.Error):
        yield None
        return
    with closing(conn):
        yield conn


def _fact(conn, tables, sql, params, *, confidence=DURABLE):
    if conn is None:
        return Fact(UNAVAILABLE)
    try:
        for name in tables:
            if not conn.execute("SELECT 1 FROM main.sqlite_schema WHERE type='table' AND name=?",
                                (name,)).fetchone():
                return Fact(UNAVAILABLE)
        row = conn.execute(sql, params).fetchone()
    except sqlite3.Error:
        return Fact(UNAVAILABLE)
    if row is None:
        return Fact(UNKNOWN)
    return Fact(confidence, tuple(zip(row.keys(), row)))


class RuntimeStoreReader:
    """Paths are caller-supplied. Relay, native and usage evidence are independent snapshots."""

    production_supported = False
    runtime_dispatch_supported = False
    runtime_consumption_verified = False
    automatic_switch_ready = False

    def __init__(self, *, enabled=False, relay=None, native=None, ledger=None):
        self.enabled = enabled
        self.relay = Path(relay).absolute() if relay is not None else None
        self.native = Path(native).absolute() if native is not None else None
        self.ledger = Path(ledger).absolute() if ledger is not None else None

    def _args(self, session, message_id, continuation, compaction=None):
        check(self.enabled is True, 'runtime store observation disabled')
        for rid in (continuation, compaction):
            if rid is not None:
                string(rid, 128)
        return string(session), integer(message_id, 1)

    def _continuations(self, provider, session, request_id):
        if request_id is None:
            return Fact(UNAVAILABLE), Fact(UNAVAILABLE)
        with _store(self.ledger) as conn:
            args = (request_id, provider, session, session)
            return (
                _fact(conn, ('usage_ledger_continuations',),
                      """SELECT request_id,source_id,target_id,input_id,reply_id,result,ended_at
                         FROM main.usage_ledger_continuations
                         WHERE request_id=? AND mode=? AND (source_id=? OR target_id=?)""",
                      args, confidence=PARTIAL),
                _fact(conn, ('usage_ledger_continuation_creations',),
                      """SELECT request_id,source_id,version_id,target_id,phase,created_at
                         FROM main.usage_ledger_continuation_creations
                         WHERE request_id=? AND mode=? AND (source_id=? OR target_id=?)""",
                      args, confidence=PARTIAL),
            )

    def observe_api(self, session, message_id, *, continuation=None):
        session, mid = self._args(session, message_id, continuation)
        with _store(self.relay) as conn:
            job = _fact(conn, ('api_web_generations',),
                        """SELECT message_id,session_id,status,started_at,ended_at,reply_id,
                                  upstream_unknown,error IS NOT NULL AS error_recorded
                           FROM main.api_web_generations WHERE session_id=? AND message_id=?""",
                        (session, mid))
            meta = _fact(conn, ('api_web_closed_sessions',),
                         """SELECT EXISTS(SELECT 1 FROM main.api_web_closed_sessions
                            WHERE session_id=?) AS closed_marker""", (session,), confidence=PARTIAL)
            task = _fact(conn, ('generation_jobs',),
                         """SELECT id,canonical_message_id,status,generation_id,stream_id,
                                   reply_message_id,error_category IS NOT NULL AS error_recorded
                            FROM main.generation_jobs WHERE api_session=? AND canonical_message_id=?
                            ORDER BY id LIMIT 1""", (session, mid), confidence=PARTIAL)
        durable = dict(job.values)
        status = durable.get('status')
        unknown = durable.get('upstream_unknown')
        terminal = (status in _API_TERMINAL) if status in _API_STATUS else None
        receipt, creation = self._continuations('api', session, continuation)
        return RuntimeStoreObservation('api', job, meta, task, Fact(UNAVAILABLE),
                                       receipt, creation, Fact(UNAVAILABLE), terminal,
                                       bool(unknown) if type(unknown) is int and unknown in (0, 1) else None)

    def observe_codex(self, session, message_id, *, continuation=None, compaction=None):
        session, mid = self._args(session, message_id, continuation, compaction)
        with _store(self.native) as conn:
            job = _fact(conn, ('codex_generation_jobs',),
                        """SELECT id,api_session,canonical_message_id,generation_id,client_message_id,
                                  thread_attempt_id,thread_id,turn_id,status,assistant_message_id,
                                  attempt_count,recovery_count,error_category IS NOT NULL AS error_recorded
                           FROM main.codex_generation_jobs WHERE api_session=? AND canonical_message_id=?""",
                        (session, mid))
            meta = _fact(conn, ('codex_sessions',),
                         """SELECT api_session,status,thread_id,thread_attempt_id,retired_at
                            FROM main.codex_sessions WHERE provider='codex' AND api_session=?""",
                         (session,))
            binding = _fact(conn, ('codex_sessions', 'codex_generation_jobs'),
                            """SELECT j.thread_id,j.turn_id,j.thread_attempt_id,j.generation_id
                               FROM main.codex_generation_jobs j JOIN main.codex_sessions s
                               ON s.api_session=j.api_session AND s.thread_id=j.thread_id
                                 AND s.thread_attempt_id=j.thread_attempt_id AND s.cwd=j.cwd
                               WHERE j.api_session=? AND j.canonical_message_id=?
                                 AND s.provider='codex' AND s.status='active'
                                 AND j.turn_id IS NOT NULL""", (session, mid), confidence=PARTIAL)
            compact = Fact(UNAVAILABLE)
            if compaction is not None:
                compact = _fact(conn, ('web_codex_compactions',),
                                """SELECT request_id,session_id,status,thread_id,turn_id,item_done
                                   FROM main.web_codex_compactions WHERE session_id=? AND request_id=?""",
                                (session, compaction), confidence=PARTIAL)
        status = dict(job.values).get('status')
        terminal = status in ('completed', 'failed') if status in _NATIVE_STATUS else None
        receipt, creation = self._continuations('codex', session, continuation)
        return RuntimeStoreObservation('codex', job, meta, Fact(UNAVAILABLE), binding, receipt, creation,
                                       compact, terminal,
                                       dispatch_uncertain=status == 'dispatch_uncertain' if terminal is not None else None)
