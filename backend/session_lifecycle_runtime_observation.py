"""Read-only runtime evidence for non-production lifecycle fixtures."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from threading import RLock

from .session_lifecycle_codec import check, integer, string

_phase = ContextVar('lifecycle_fence_lock_phase', default=None)


@contextmanager
def boundary(name):
    # External observations and SQLite transactions are sequential in either direction.
    check(_phase.get() is None, 'nested or reverse lifecycle lock order')
    token = _phase.set(name)
    try:
        yield
    finally:
        _phase.reset(token)


@dataclass(frozen=True)
class RuntimeObservation:
    provider: str
    state: str
    identity: tuple[str, ...]
    completion: str
    ephemeral: tuple[str, int] | None = None
    pending_response: bool | None = None
    consumed_message_cursor: None = None
    consumed_source_cursor: None = None

    @property
    def dispatch_state(self):
        if self.completion == 'completion_unknown':
            return 'dispatch_started_unknown'
        return self.completion


class FixtureProgress:
    """An optional process-local producer of observations, with no dispatch interface."""

    def __init__(self):
        self._lock = RLock()
        self._data = {}

    def put(self, run_id, epoch, revision):
        with boundary('runtime'), self._lock:
            self._data[string(run_id)] = (string(epoch), integer(revision))

    def observe(self, run_id):
        with boundary('runtime'), self._lock:
            return self._data.get(run_id)


def _unsupported(provider):
    return RuntimeObservation(provider, 'unsupported', (), 'unknown')


def _has_tables(conn, *names):
    return all(conn.execute("SELECT 1 FROM main.sqlite_schema WHERE name=? AND type='table'",
                            (name,)).fetchone() for name in names)


def observe_api(conn, selected, message_id, progress=None):
    """Read the named canonical managed API run without expiring jobs or calling status()."""
    if not _has_tables(conn, 'api_web_generations', 'api_web_closed_sessions', 'messages'):
        return _unsupported('api')
    row = conn.execute("""SELECT j.status, j.upstream_unknown, j.reply_id,
               m.direction, m.kind,
               CASE WHEN json_valid(m.meta) THEN json_extract(m.meta,'$.api_session') END,
               CASE WHEN json_valid(m.meta) THEN json_extract(m.meta,'$.api_generation_id') END,
               CASE WHEN json_valid(m.meta) THEN json_extract(m.meta,'$.channel') END,
               CASE WHEN json_valid(m.meta) THEN json_extract(m.meta,'$.source') END
        FROM main.api_web_generations j JOIN main.messages m ON m.id=j.message_id
        WHERE j.session_id=? AND j.message_id=? AND NOT EXISTS (
            SELECT 1 FROM main.api_web_closed_sessions c WHERE c.session_id=j.session_id)
    """, (selected, integer(message_id, 1))).fetchone()
    run = f'api-gen-{message_id}'
    if not row or tuple(row[3:]) != ('in', 'user', selected, run, 'web', 'relay'):
        return _unsupported('api')
    status, unknown, reply = row[:3]
    if status == 'queued' and type(unknown) is int and unknown == 0:
        completion, pending = 'dispatch_not_started', True
    elif status == 'completed' and type(unknown) is int and unknown == 0 and type(reply) is int:
        correlated = conn.execute("""SELECT direction, kind,
                CASE WHEN json_valid(meta) THEN json_extract(meta,'$.api_session') END,
                CASE WHEN json_valid(meta) THEN json_extract(meta,'$.generation_id') END,
                CASE WHEN json_valid(meta) THEN json_extract(meta,'$.reply_to') END,
                CASE WHEN json_valid(meta) THEN json_extract(meta,'$.provider') END
            FROM main.messages WHERE id=?""", (reply,)).fetchone()
        if correlated is None or tuple(correlated) != ('out', 'reply', selected, run, str(message_id), 'api'):
            return RuntimeObservation('api', 'unknown', (selected, run), 'completion_unknown')
        completion, pending = 'completion_confirmed', False
    else:
        return RuntimeObservation('api', 'unknown', (selected, run), 'completion_unknown', progress,
                                  True if status in ('running', 'stopping') else None)
    return RuntimeObservation('api', 'durable', (selected, run), completion, progress, pending)


def observe_codex(conn, selected, message_id):
    """Observe an exact bound native job. Cross-store completion still requires reconciliation."""
    if not _has_tables(conn, 'codex_generation_jobs', 'codex_sessions'):
        return _unsupported('codex')
    row = conn.execute("""SELECT j.generation_id,j.client_message_id,j.thread_id,j.turn_id,j.status,
               s.thread_id,s.thread_attempt_id,j.thread_attempt_id
        FROM main.codex_generation_jobs j JOIN main.codex_sessions s ON s.api_session=j.api_session
        WHERE j.api_session=? AND j.canonical_message_id=?
          AND s.provider='codex' AND s.status='active' AND j.cwd=s.cwd""",
                       (selected, integer(message_id, 1))).fetchone()
    if (row is None or not row[2] or not row[3] or not row[6] or
            row[2] != row[5] or row[6] != row[7]):
        return _unsupported('codex')
    identity = (selected, *(string(item) for item in row[:4]), string(row[6]))
    pending = True if row[4] in ('in_progress', 'callback_pending', 'turn_dispatching') else None
    return RuntimeObservation('codex', 'unknown', identity, 'completion_unknown', pending_response=pending)
