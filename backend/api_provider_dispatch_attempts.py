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

from . import api_provider_response_evidence as response_evidence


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
    if not response_evidence.bounded_model_name(value):
        raise AttemptEvidenceError()
    return value


class ProviderAttemptStore:
    """Canonical relay SQLite evidence with a caller-supplied stable HMAC key."""

    def __init__(self, path, *, identity_key, response_evidence=False):
        if type(identity_key) is not bytes or len(identity_key) < 32:
            raise ValueError("provider attempt identity key unavailable")
        self.path = Path(path).resolve()
        self._identity_key = identity_key
        if type(response_evidence) is not bool:
            raise ValueError("invalid provider response evidence option")
        self._response_evidence_enabled = response_evidence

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
    def _schema_present(conn, table=TABLE, schema=SCHEMA):
        row = conn.execute("SELECT type, sql FROM main.sqlite_schema WHERE name=? COLLATE NOCASE",
                           (table,)).fetchone()
        if row is None:
            return False
        if tuple(row) != ("table", schema):
            raise AttemptEvidenceError()
        return True

    def initialize(self):
        with self._connection() as conn:
            if not self._schema_present(conn):
                conn.execute(SCHEMA)
            if self._response_evidence_enabled and not self._response_schema_present(conn):
                conn.execute(response_evidence.SCHEMA)

    def _response_schema_present(self, conn):
        return self._schema_present(conn, response_evidence.TABLE, response_evidence.SCHEMA)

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
            identity = response_evidence.ResponseIdentity(key, url) if self._response_evidence_enabled else None
            return _Attempt(self, mid, index, sid, epoch, response_identity=identity)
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
                    ended_at = time.time()
                    fields += ", ended_at=?, error_category=?, safe_fallback=?"
                    values.extend((ended_at, error, int(fallback)))
                where = "message_id=? AND attempt_index=? AND session_id=? AND runtime_epoch=? AND state=?"
                identity = (attempt.mid, attempt.index, attempt.sid, attempt.epoch, expected)
                companion = None
                if state == "completed" and self._response_evidence_enabled:
                    companion = self._insert_response_evidence(conn, attempt, where, identity, ended_at)
                changed = conn.execute(f"""UPDATE gm02ab_api_provider_attempts SET {fields} WHERE {where}""",
                                       (*values, *identity)).rowcount
                if changed != 1:
                    raise AttemptEvidenceError(uncertain=expected != "prepared")
                if companion is not None:
                    row = conn.execute("""SELECT e.evidence_status, e.reported_model, e.provider_response_id, e.observed_at
                        FROM gm02ac_api_provider_response_evidence e
                        JOIN gm02ab_api_provider_attempts a USING (message_id, attempt_index)
                        WHERE e.message_id=? AND e.attempt_index=? AND a.state='completed'""",
                                       (attempt.mid, attempt.index)).fetchone()
                    if row is None or tuple(row) != companion:
                        raise AttemptEvidenceError()
        except (AttemptEvidenceError, sqlite3.Error, OSError, ValueError):
            raise AttemptEvidenceError(uncertain=expected != "prepared") from None

    def _insert_response_evidence(self, conn, attempt, where, identity, observed_at):
        if (attempt.response_identity is None or not self._response_schema_present(conn)
                or conn.execute(f"""SELECT 1 FROM gm02ab_api_provider_attempts WHERE {where}
                    AND generation_id=?""", (*identity, f"api-gen-{attempt.mid}")).fetchone() is None):
            raise AttemptEvidenceError()
        # Guard the companion write against triggers which could alter or skip the insert.
        if conn.execute("""SELECT 1 FROM main.sqlite_schema
            WHERE type='trigger' AND tbl_name=? COLLATE NOCASE""", (response_evidence.TABLE,)).fetchone():
            raise AttemptEvidenceError()
        result = (*attempt.response_identity.result(), observed_at)
        conn.execute("""INSERT INTO gm02ac_api_provider_response_evidence
            (message_id, attempt_index, evidence_status, reported_model, provider_response_id, observed_at)
            VALUES (?,?,?,?,?,?)""", (attempt.mid, attempt.index, *result))
        return result

    def response_evidence_for(self, mid):
        if not self.path.exists():
            return ()
        with self._connection(readonly=True) as conn:
            if not self._response_schema_present(conn) or not self._schema_present(conn):
                return ()
            rows = conn.execute("""SELECT e.* FROM gm02ac_api_provider_response_evidence e
                JOIN gm02ab_api_provider_attempts a USING (message_id, attempt_index)
                WHERE e.message_id=? AND a.state='completed' ORDER BY e.attempt_index""", (mid,))
            return tuple(MappingProxyType(dict(row)) for row in rows)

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

    def observe_response_identity(self, payload, *, eligible=True):
        return payload.get("model")

    def observe_response_progress(self, event):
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
    response_identity: response_evidence.ResponseIdentity | None = None

    def observe_response_identity(self, payload, *, eligible=True):
        if self.state != "response_received":
            return None
        if self.response_identity is None:
            return payload.get("model")
        return self.response_identity.observe(payload, eligible=eligible)

    def observe_response_progress(self, event):
        if self.response_identity is not None and self.state == "response_received":
            self.response_identity.observe_progress(event)

    def move(self, state, **kwargs):
        self.store._transition(self, state, **kwargs)
        self.state = state
        if state in ("completed", "explicit_failed", "uncertain", "not_sent"):
            self.response_identity = None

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
