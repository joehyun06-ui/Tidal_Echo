"""Durable evidence for the individual HTTP sends of an API Web generation."""

from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import hmac
import json
from pathlib import Path
import re
import sqlite3
import time
from types import MappingProxyType


TABLE = "gm02ab_api_provider_attempts"
SCHEMA = """CREATE TABLE gm02ab_api_provider_attempts (
    message_id INTEGER NOT NULL,
    attempt_index INTEGER NOT NULL CHECK (attempt_index > 0),
    session_id TEXT NOT NULL,
    generation_id TEXT NOT NULL,
    runtime_epoch TEXT NOT NULL,
    surface TEXT NOT NULL CHECK (surface IN ('ordinary', 'mcp')),
    protocol TEXT NOT NULL CHECK (protocol IN ('chat', 'responses')),
    requested_model TEXT NOT NULL,
    route_digest TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN (
        'prepared', 'dispatching', 'response_received', 'completed', 'explicit_failed', 'uncertain', 'not_sent'
    )),
    http_status INTEGER,
    error_category TEXT,
    safe_fallback INTEGER NOT NULL DEFAULT 0 CHECK (safe_fallback IN (0, 1)),
    prepared_at REAL NOT NULL,
    dispatching_at REAL,
    response_at REAL,
    ended_at REAL,
    PRIMARY KEY (message_id, attempt_index)
)"""

_SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,159}")
_EXPLICIT = frozenset({"provider_explicit_rejection", "model_unsupported"})
_UNCERTAIN = frozenset({
    "provider_response_uncertain", "model_transport_uncertain", "model_stream_interrupted",
    "model_timeout", "invalid_model_response", "invalid_stream_response", "incomplete_stream_response",
    "incomplete_model_response", "provider_response_too_large", "model_response_too_large",
    "empty_model_response", "assistant_response_too_large", "invalid_model_tools", "model_text_invalid",
})
_ERRORS = _EXPLICIT | _UNCERTAIN | {"api_dispatch_not_started", "api_process_restarted"}
_scope = ContextVar("api_provider_attempt_scope", default=None)


class AttemptEvidenceError(RuntimeError):
    def __init__(self, *, uncertain=False, category="api_provider_attempt_unavailable"):
        self.outcome = "dispatch_uncertain" if uncertain else "explicit_failed"
        self.category = category
        super().__init__(category)


def _identifier(value):
    if type(value) is not str or not _SAFE_ID.fullmatch(value) or "://" in value:
        raise AttemptEvidenceError()
    return value


def _model_name(value):
    # Compatible providers can expose readable, non-ASCII model aliases.
    if (type(value) is not str or not 1 <= len(value) <= 160 or "://" in value
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise AttemptEvidenceError()
    return value


class ProviderAttemptStore:
    """Canonical relay SQLite evidence with a caller-supplied stable HMAC key."""

    def __init__(self, path, *, identity_key):
        if type(identity_key) is not bytes or len(identity_key) < 32:
            raise ValueError("provider attempt identity key unavailable")
        self.path = Path(path).resolve()
        self._identity_key = identity_key

    @contextmanager
    def _connection(self, *, readonly=False):
        mode = "ro" if readonly else "rw"
        conn = sqlite3.connect(f"{self.path.as_uri()}?mode={mode}", uri=True, isolation_level=None, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            databases = [(row[1], row[2]) for row in conn.execute("PRAGMA database_list")]
            if databases != [("main", str(self.path))]:
                raise AttemptEvidenceError()
            if readonly:
                conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN" if readonly else "BEGIN IMMEDIATE")
            yield conn
            if not readonly:
                conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _schema_present(conn):
        row = conn.execute("SELECT type, sql FROM main.sqlite_schema WHERE name=? COLLATE NOCASE",
                           (TABLE,)).fetchone()
        if row is None:
            return False
        if tuple(row) != ("table", SCHEMA):
            raise AttemptEvidenceError()
        return True

    def initialize(self):
        with self._connection() as conn:
            if not self._schema_present(conn):
                conn.execute(SCHEMA)

    def terminalize_prior(self, epoch):
        _identifier(epoch)
        with self._connection() as conn:
            if not self._schema_present(conn):
                raise AttemptEvidenceError()
            conn.execute("""UPDATE gm02ab_api_provider_attempts
                SET error_category=CASE state WHEN 'prepared' THEN 'api_dispatch_not_started'
                    ELSE 'api_process_restarted' END,
                    state=CASE state WHEN 'prepared' THEN 'not_sent' ELSE 'uncertain' END,
                    ended_at=?
                WHERE runtime_epoch<>? AND state IN ('prepared', 'dispatching', 'response_received')""",
                         (time.time(), epoch))

    def _route_digest(self, url, key, model, protocol):
        # The credential and endpoint identity are HMAC inputs only.
        data = json.dumps(["gm02ab-provider-route-v1", url, key, model, protocol],
                          separators=(",", ":")).encode()
        return hmac.digest(self._identity_key, data, "sha256").hex()

    def prepare(self, sid, mid, epoch, *, surface, protocol, route):
        try:
            if type(mid) is not int or mid <= 0 or surface not in ("ordinary", "mcp") or protocol not in ("chat", "responses"):
                raise AttemptEvidenceError()
            sid, epoch, model = _identifier(sid), _identifier(epoch), _model_name(route["model"])
            url, key = route["url"], route["key"]
            if type(url) is not str or not url or type(key) is not str or not key:
                raise AttemptEvidenceError()
            evidence_ids = (model, sid, epoch)
            if any(value == url or value == key or (len(key) >= 8 and key in value) for value in evidence_ids):
                raise AttemptEvidenceError()
            digest = self._route_digest(url, key, model, protocol)
            with self._connection() as conn:
                if not self._schema_present(conn) or not self._running(conn, mid, sid):
                    raise AttemptEvidenceError()
                last = conn.execute("""SELECT attempt_index, session_id, runtime_epoch, surface, state, safe_fallback
                    FROM gm02ab_api_provider_attempts WHERE message_id=? ORDER BY attempt_index DESC LIMIT 1""",
                                    (mid,)).fetchone()
                if last is not None:
                    previous_allowed = (last["state"] == "completed" if surface == "mcp"
                                        else last["state"] == "explicit_failed" and last["safe_fallback"] == 1)
                    if tuple(last)[1:4] != (sid, epoch, surface) or not previous_allowed:
                        raise AttemptEvidenceError(uncertain=last["state"] != "not_sent")
                index = 1 if last is None else last["attempt_index"] + 1
                conn.execute("""INSERT INTO gm02ab_api_provider_attempts
                    (message_id, attempt_index, session_id, generation_id, runtime_epoch, surface,
                     protocol, requested_model, route_digest, state, prepared_at)
                    VALUES (?,?,?,?,?,?,?,?,?,'prepared',?)""",
                             (mid, index, sid, f"api-gen-{mid}", epoch, surface, protocol, model, digest, time.time()))
            return _Attempt(self, mid, index, sid, epoch)
        except (sqlite3.Error, OSError, ValueError, KeyError, TypeError, OverflowError):
            raise AttemptEvidenceError() from None

    @staticmethod
    def _running(conn, mid, sid):
        return conn.execute("""SELECT 1 FROM api_web_generations
            WHERE message_id=? AND session_id=? AND status='running'""", (mid, sid)).fetchone() is not None

    def _transition(self, attempt, state, *, status=None, error=None, fallback=False):
        expected = attempt.state
        if (expected, state) not in {
            ("prepared", "dispatching"), ("prepared", "not_sent"),
            ("dispatching", "response_received"), ("dispatching", "uncertain"),
            ("response_received", "completed"), ("response_received", "explicit_failed"),
            ("response_received", "uncertain"),
        }:
            raise AttemptEvidenceError(uncertain=expected != "prepared")
        try:
            with self._connection() as conn:
                if not self._schema_present(conn) or (error is not None and error not in _ERRORS):
                    raise AttemptEvidenceError()
                if state == "dispatching" and not self._running(conn, attempt.mid, attempt.sid):
                    raise AttemptEvidenceError()
                fields = "state=?"
                values = [state]
                if state == "dispatching":
                    fields += ", dispatching_at=?"
                    values.append(time.time())
                elif state == "response_received":
                    if type(status) is not int or not 100 <= status <= 599:
                        raise AttemptEvidenceError(uncertain=True)
                    fields += ", response_at=?, http_status=?"
                    values.extend((time.time(), status))
                else:
                    fields += ", ended_at=?, error_category=?, safe_fallback=?"
                    values.extend((time.time(), error, int(fallback)))
                changed = conn.execute(f"""UPDATE gm02ab_api_provider_attempts SET {fields}
                    WHERE message_id=? AND attempt_index=? AND session_id=? AND runtime_epoch=? AND state=?""",
                                       (*values, attempt.mid, attempt.index, attempt.sid, attempt.epoch, expected)).rowcount
                if changed != 1:
                    raise AttemptEvidenceError(uncertain=expected != "prepared")
        except (AttemptEvidenceError, sqlite3.Error, OSError, ValueError):
            raise AttemptEvidenceError(uncertain=expected != "prepared") from None

    def attempts_for(self, mid):
        if not self.path.exists():
            return ()
        with self._connection(readonly=True) as conn:
            if not self._schema_present(conn):
                return ()
            rows = conn.execute("""SELECT * FROM gm02ab_api_provider_attempts
                WHERE message_id=? ORDER BY attempt_index""", (mid,))
            return tuple(MappingProxyType(dict(row)) for row in rows)


def provider_attempt_scope_active():
    return _scope.get() is not None


@contextmanager
def provider_attempt_scope(store, sid, mid, epoch):
    token = _scope.set((store, sid, mid, epoch) if store is not None else None)
    try:
        yield
    finally:
        _scope.reset(token)


class _NoAttempt:
    def post(self, client, url, **kwargs):
        return client.stream("POST", url, **kwargs)

    def require_text(self, text):
        pass


_NO_ATTEMPT = _NoAttempt()


@dataclass
class _Attempt:
    store: ProviderAttemptStore
    mid: int
    index: int
    sid: str
    epoch: str
    state: str = "prepared"
    http_status: int | None = None

    def move(self, state, **kwargs):
        self.store._transition(self, state, **kwargs)
        self.state = state

    @asynccontextmanager
    async def post(self, client, url, **kwargs):
        self.move("dispatching")
        async with client.stream("POST", url, **kwargs) as response:
            self.move("response_received", status=response.status_code)
            self.http_status = response.status_code
            yield response

    def require_text(self, text):
        if not text:
            self.move("uncertain", error="empty_model_response")
            raise AttemptEvidenceError(uncertain=True, category="empty_model_response")

    def failed(self, error, route_error):
        if self.state == "prepared":
            self.move("not_sent", error="api_dispatch_not_started")
            return
        category = getattr(error, "category", None)
        if isinstance(error, route_error) and self.state == "response_received":
            outcome = error.outcome
            if (type(category) is str and category in _EXPLICIT
                    and outcome in ("explicit_failed", "safe_to_fallback")
                    and error.provider_http_status == self.http_status):
                self.move("explicit_failed", error=category, fallback=outcome == "safe_to_fallback")
                return
        if isinstance(error, TimeoutError):
            category = "model_timeout"
        elif category is None and error.args and type(error.args[0]) is str:
            category = error.args[0]
        if type(category) is not str or category not in _UNCERTAIN:
            category = "model_transport_uncertain"
        self.move("uncertain", error=category)


@contextmanager
def provider_attempt(surface, protocol, route, *, route_error=()):
    scope = _scope.get()
    if scope is None:
        yield _NO_ATTEMPT
        return
    store, sid, mid, epoch = scope
    attempt = store.prepare(sid, mid, epoch, surface=surface, protocol=protocol, route=route)
    try:
        yield attempt
    except AttemptEvidenceError:
        # A failed evidence write leaves its last durable state for startup.
        raise
    except BaseException as error:
        attempt.failed(error, route_error)
        raise
    else:
        attempt.move("completed")
