"""P2-B durable Codex generation session/job state.

This database is intentionally separate from relay.db so provider orchestration does
not mutate the frozen Memory schema authority. Chat text is never stored here; jobs
bind to canonical relay message ids plus SHA-256 digests.
"""

from __future__ import annotations

import os
import re
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import codex_completion_ceiling as ceiling


SCHEMA_VERSION = 1
DEFAULT_LEASE_SECONDS = 180
MAX_LEASE_SECONDS = 900
MAX_ERROR_CATEGORY = 96
THREAD_START_UNCERTAIN = "codex_thread_start_uncertain"
TURN_START_UNCERTAIN = "codex_turn_start_uncertain"
BOUND_SNAPSHOT_UNVERIFIED = "codex_bound_snapshot_unverified"

JOB_STATUSES = frozenset({
    "queued",
    "processing",
    "thread_dispatching",
    "turn_dispatching",
    "in_progress",
    "callback_pending",
    "completed",
    "failed",
    "dispatch_uncertain",
})
ACTIVE_JOB_STATUSES = frozenset(JOB_STATUSES - {"completed", "failed"})
RUNNING_JOB_STATUSES = frozenset({
    "processing",
    "thread_dispatching",
    "turn_dispatching",
    "in_progress",
    "callback_pending",
    "dispatch_uncertain",
})
RECOVERY_JOB_STATUSES = frozenset({
    "thread_dispatching",
    "turn_dispatching",
    "in_progress",
    "callback_pending",
    "dispatch_uncertain",
})

_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,159}$")
_SAFE_MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


class CodexGenerationStoreError(RuntimeError):
    """Fixed, data-free persistence failure."""

    def __init__(self, category: str):
        super().__init__(category)
        self.category = category

    def __repr__(self) -> str:
        return f"<CodexGenerationStoreError category={self.category!r}>"


@dataclass(frozen=True)
class JobClaim:
    job_id: int
    attempt_count: int
    recovery_count: int


class ClaimedJob(dict):
    """A compatible row snapshot with an internal, immutable claim identity."""

    def __init__(self, row: Mapping[str, object]):
        super().__init__(row)
        self._claim = JobClaim(row["id"], row["attempt_count"], row["recovery_count"])

    @property
    def claim(self) -> JobClaim:
        return self._claim


class JobLeaseLost(CodexGenerationStoreError):
    def __init__(self):
        super().__init__("codex_generation_lease_lost")


_RUNNING_STATUSES = tuple(sorted(RUNNING_JOB_STATUSES))
_RUNNING_STATUS_PARAMS = ",".join("?" for _ in _RUNNING_STATUSES)


def _canonical_lease(value):
    if not isinstance(value, str):
        return False
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.utcoffset() == timedelta(0) and parsed.astimezone(timezone.utc).isoformat() == value
    except (ValueError, OverflowError):
        return False


def _require_job_claim(conn, job_id, claim):
    """Check ownership under the caller's write lock before any job or session write."""
    if claim is None:
        return
    if not isinstance(claim, JobClaim) or claim.job_id != job_id:
        raise JobLeaseLost()
    row = conn.execute(
        f"""SELECT lease_until FROM codex_generation_jobs
            WHERE id=? AND attempt_count=? AND recovery_count=?
              AND status IN ({_RUNNING_STATUS_PARAMS}) AND lease_until>=?""",
        (job_id, claim.attempt_count, claim.recovery_count, *_RUNNING_STATUSES, now_iso()),
    ).fetchone()
    if row is None or not _canonical_lease(row["lease_until"]):
        raise JobLeaseLost()


def assert_job_claim(path: str | os.PathLike[str], claim: JobClaim) -> None:
    """Read-only preflight before a worker starts an existing external step."""
    if not isinstance(claim, JobClaim):
        raise JobLeaseLost()
    try:
        with closing(connect_read_only(path)) as conn:
            _require_job_claim(conn, claim.job_id, claim)
    except (OSError, sqlite3.Error):
        raise JobLeaseLost() from None


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_path(path: str | os.PathLike[str]) -> Path:
    try:
        value = Path(path)
    except (TypeError, ValueError):
        raise CodexGenerationStoreError("codex_generation_store_path_invalid") from None
    if not value.is_absolute() or ".." in value.parts:
        raise CodexGenerationStoreError("codex_generation_store_path_invalid")
    return value


def _safe_id(value: object, category: str) -> str:
    if not isinstance(value, str) or _SAFE_ID.fullmatch(value) is None:
        raise CodexGenerationStoreError(category)
    return value


def _safe_model(value: object, category: str) -> str:
    if not isinstance(value, str) or _SAFE_MODEL.fullmatch(value) is None:
        raise CodexGenerationStoreError(category)
    return value


def _safe_digest(value: object) -> str:
    if not isinstance(value, str) or _SHA256.fullmatch(value) is None:
        raise CodexGenerationStoreError("codex_generation_input_digest_invalid")
    return value


def _safe_reasoning_effort(value: object) -> str | None:
    if value is None:
        return None
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 64
        or not value.isascii()
        or any(ord(char) < 33 or ord(char) > 126 for char in value)
    ):
        raise CodexGenerationStoreError("codex_generation_reasoning_effort_invalid")
    return value


def _safe_error_category(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > MAX_ERROR_CATEGORY:
        raise CodexGenerationStoreError("codex_generation_error_category_invalid")
    if not value.isascii() or re.fullmatch(r"[a-z0-9_:-]+", value) is None:
        raise CodexGenerationStoreError("codex_generation_error_category_invalid")
    return value


def _safe_canonical_message_id(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise CodexGenerationStoreError("codex_generation_canonical_message_id_invalid")
    return value


def _safe_assistant_message_id(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise CodexGenerationStoreError("codex_generation_assistant_message_id_invalid")
    return value


def _lease_seconds(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1 or value > MAX_LEASE_SECONDS:
        raise CodexGenerationStoreError("codex_generation_lease_invalid")
    return value


def connect(path: str | os.PathLike[str], *, timeout_seconds: float = 30.0) -> sqlite3.Connection:
    database = _validate_path(path)
    if isinstance(timeout_seconds, bool):
        raise CodexGenerationStoreError("codex_generation_store_timeout_invalid")
    try:
        timeout = float(timeout_seconds)
    except (TypeError, ValueError):
        raise CodexGenerationStoreError("codex_generation_store_timeout_invalid") from None
    if timeout <= 0 or timeout > 300:
        raise CodexGenerationStoreError("codex_generation_store_timeout_invalid")
    conn = sqlite3.connect(str(database), timeout=timeout, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(f"PRAGMA busy_timeout = {max(1, int(timeout * 1000))}")
    return conn


def connect_read_only(path: str | os.PathLike[str]) -> sqlite3.Connection:
    database = _validate_path(path)
    conn = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, isolation_level=None)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
    except sqlite3.Error:
        conn.close()
        raise
    return conn


MODEL_RECEIPT_TABLE = "gm02ae_codex_model_receipts"
MODEL_RECEIPT_SQL = """CREATE TABLE gm02ae_codex_model_receipts (
        request_id TEXT PRIMARY KEY NOT NULL,
        request_sha TEXT NOT NULL,
        api_session TEXT NOT NULL,
        source_state_sha TEXT NOT NULL,
        requested_model TEXT NOT NULL,
        requested_reasoning_effort TEXT,
        effort_present INTEGER NOT NULL CHECK(effort_present IN (0,1)),
        state TEXT NOT NULL CHECK(state IN ('prepared','committed')),
        qualified_model TEXT,
        qualified_reasoning_effort TEXT,
        target_state_sha TEXT,
        created_at TEXT NOT NULL,
        committed_at TEXT,
        receipt_seal TEXT NOT NULL,
        version INTEGER NOT NULL CHECK(version=1),
        CHECK(effort_present=1 OR requested_reasoning_effort IS NULL),
        CHECK(
            (state='prepared' AND qualified_model IS NULL AND qualified_reasoning_effort IS NULL
                AND target_state_sha IS NULL AND committed_at IS NULL)
            OR
            (state='committed' AND qualified_model IS NOT NULL
                AND target_state_sha IS NOT NULL AND committed_at IS NOT NULL)
        ))"""


def model_receipt_present(conn: sqlite3.Connection) -> bool:
    return _receipt_present(conn, MODEL_RECEIPT_TABLE, MODEL_RECEIPT_SQL)


RETIRE_RECEIPT_TABLE = "gm02af_codex_retire_receipts"
RETIRE_RECEIPT_SQL = """CREATE TABLE gm02af_codex_retire_receipts (
        request_id TEXT PRIMARY KEY NOT NULL,
        request_sha TEXT NOT NULL,
        api_session TEXT NOT NULL,
        origin TEXT NOT NULL CHECK(origin IN ('http-session-retire','canary-admin-retire',
            'version-group-retire','creation-publish-compensation')),
        source_state_sha TEXT NOT NULL,
        target_state_sha TEXT,
        retired_at TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('prepared','committed')),
        created_at TEXT NOT NULL,
        committed_at TEXT,
        receipt_seal TEXT NOT NULL,
        version INTEGER NOT NULL CHECK(version=1),
        CHECK((state='prepared' AND target_state_sha IS NULL AND committed_at IS NULL)
            OR (state='committed' AND target_state_sha IS NOT NULL AND committed_at IS NOT NULL)))"""


def retire_receipt_present(conn: sqlite3.Connection) -> bool:
    return _receipt_present(conn, RETIRE_RECEIPT_TABLE, RETIRE_RECEIPT_SQL)


def _receipt_present(conn, table, schema):
    objects = conn.execute(
        "SELECT type, name, sql FROM sqlite_master WHERE name=? COLLATE NOCASE OR tbl_name=? COLLATE NOCASE",
        (table, table),
    ).fetchall()
    if not objects:
        return False
    if {tuple(obj) for obj in objects} != {
        ("table", table, schema),
        ("index", f"sqlite_autoindex_{table}_1", None),
    }:
        raise CodexGenerationStoreError("codex_generation_store_schema_invalid")
    return True


SCHEMA_SQL = (
    """CREATE TABLE codex_generation_schema (
        version INTEGER PRIMARY KEY,
        applied_at TEXT NOT NULL)""",
    """CREATE TABLE codex_sessions (
        api_session TEXT PRIMARY KEY,
        provider TEXT NOT NULL CHECK(provider='codex'),
        status TEXT NOT NULL CHECK(status IN ('active','retired')),
        model TEXT NOT NULL,
        model_provider TEXT NOT NULL,
        reasoning_effort TEXT,
        persona_hash TEXT NOT NULL,
        thread_attempt_id TEXT,
        thread_id TEXT,
        cwd TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        retired_at TEXT,
        CHECK(length(persona_hash)=64 AND persona_hash NOT GLOB '*[^0-9a-f]*'),
        CHECK(
            (thread_attempt_id IS NULL AND thread_id IS NULL AND cwd IS NULL)
            OR
            (thread_attempt_id IS NOT NULL AND thread_id IS NOT NULL AND cwd IS NOT NULL)
        ))""",
    """CREATE TABLE codex_generation_jobs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        generation_id TEXT NOT NULL UNIQUE,
        callback_identity TEXT NOT NULL UNIQUE,
        client_message_id TEXT NOT NULL UNIQUE,
        api_session TEXT NOT NULL,
        canonical_message_id INTEGER NOT NULL UNIQUE,
        input_digest TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN (
            'queued','processing','thread_dispatching','turn_dispatching','in_progress',
            'callback_pending','completed','failed','dispatch_uncertain')),
        lease_until TEXT,
        attempt_count INTEGER NOT NULL DEFAULT 0 CHECK(attempt_count >= 0),
        recovery_count INTEGER NOT NULL DEFAULT 0 CHECK(recovery_count >= 0),
        thread_attempt_id TEXT,
        thread_id TEXT,
        cwd TEXT,
        turn_id TEXT,
        assistant_message_id INTEGER,
        error_category TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        FOREIGN KEY(api_session) REFERENCES codex_sessions(api_session),
        CHECK(length(input_digest)=64 AND input_digest NOT GLOB '*[^0-9a-f]*'),
        CHECK(
            (thread_attempt_id IS NULL AND cwd IS NULL)
            OR
            (thread_attempt_id IS NOT NULL AND cwd IS NOT NULL)
        ),
        CHECK(turn_id IS NULL OR thread_id IS NOT NULL),
        CHECK(assistant_message_id IS NULL OR status='completed'))""",
    "CREATE INDEX idx_codex_generation_jobs_claim ON codex_generation_jobs(status,lease_until,id)",
    "CREATE INDEX idx_codex_generation_jobs_session ON codex_generation_jobs(api_session,id)",
)


def initialize(path: str | os.PathLike[str]) -> None:
    database = _validate_path(path)
    try:
        database.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise CodexGenerationStoreError("codex_generation_store_unavailable") from None
    try:
        with closing(connect(database)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            marker = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='codex_generation_schema'"
            ).fetchone()
            if marker is None:
                for statement in SCHEMA_SQL:
                    conn.execute(statement)
                conn.execute(
                    "INSERT INTO codex_generation_schema(version,applied_at) VALUES(?,?)",
                    (SCHEMA_VERSION, now_iso()),
                )
            else:
                row = conn.execute("SELECT version FROM codex_generation_schema").fetchall()
                if len(row) != 1 or int(row[0]["version"]) != SCHEMA_VERSION:
                    raise CodexGenerationStoreError("codex_generation_store_schema_invalid")
                _validate_schema(conn)
            conn.execute("COMMIT")
    except CodexGenerationStoreError:
        raise
    except sqlite3.Error:
        raise CodexGenerationStoreError("codex_generation_store_unavailable") from None


def _validate_schema(conn: sqlite3.Connection) -> None:
    expected_tables = {"codex_generation_schema", "codex_sessions", "codex_generation_jobs"}
    actual_tables = {
        str(row["name"])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    if actual_tables - {"web_codex_compactions", "codex_message_cutovers", "codex_steer_receipts", MODEL_RECEIPT_TABLE, RETIRE_RECEIPT_TABLE} != expected_tables:
        raise CodexGenerationStoreError("codex_generation_store_schema_invalid")
    model_receipt_present(conn)
    retire_receipt_present(conn)
    indexes = {
        str(row["name"])
        for row in conn.execute("PRAGMA index_list(codex_generation_jobs)")
        if not str(row["name"]).startswith("sqlite_autoindex_")
    }
    if indexes != {"idx_codex_generation_jobs_claim", "idx_codex_generation_jobs_session"}:
        raise CodexGenerationStoreError("codex_generation_store_schema_invalid")


def pin_session(
    path: str | os.PathLike[str],
    *,
    api_session: str,
    model: str,
    model_provider: str,
    reasoning_effort: str | None,
    persona_hash: str,
) -> dict:
    api_session = _safe_id(api_session, "codex_generation_session_invalid")
    model = _safe_model(model, "codex_generation_model_invalid")
    model_provider = _safe_model(model_provider, "codex_generation_provider_invalid")
    reasoning_effort = _safe_reasoning_effort(reasoning_effort)
    persona_hash = _safe_digest(persona_hash)
    stamp = now_iso()
    with closing(connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT * FROM codex_sessions WHERE api_session=?", (api_session,)
        ).fetchone()
        if existing is None:
            conn.execute(
                """INSERT INTO codex_sessions
                   (api_session,provider,status,model,model_provider,reasoning_effort,persona_hash,
                    thread_attempt_id,thread_id,cwd,created_at,updated_at,retired_at)
                   VALUES(?,?,?,?,?,?,?,NULL,NULL,NULL,?,?,NULL)""",
                (
                    api_session, "codex", "active", model, model_provider,
                    reasoning_effort, persona_hash, stamp, stamp,
                ),
            )
        else:
            same = (
                existing["status"] == "active"
                and existing["provider"] == "codex"
                and existing["model"] == model
                and existing["model_provider"] == model_provider
                and existing["reasoning_effort"] == reasoning_effort
                and existing["persona_hash"] == persona_hash
            )
            if not same:
                conn.execute("ROLLBACK")
                raise CodexGenerationStoreError("codex_generation_session_conflict")
        row = conn.execute(
            "SELECT * FROM codex_sessions WHERE api_session=?", (api_session,)
        ).fetchone()
        conn.execute("COMMIT")
    return dict(row)


def get_session(path: str | os.PathLike[str], api_session: str) -> dict | None:
    api_session = _safe_id(api_session, "codex_generation_session_invalid")
    with closing(connect(path)) as conn:
        row = conn.execute(
            "SELECT * FROM codex_sessions WHERE api_session=?", (api_session,)
        ).fetchone()
    return dict(row) if row is not None else None


def get_session_readonly(path: str | os.PathLike[str], api_session: str) -> dict | None:
    api_session = _safe_id(api_session, "codex_generation_session_invalid")
    with closing(connect_read_only(path)) as conn:
        row = conn.execute(
            "SELECT * FROM codex_sessions WHERE api_session=?", (api_session,)
        ).fetchone()
    return dict(row) if row is not None else None


def bind_session_thread(
    path: str | os.PathLike[str],
    *,
    job_id: int,
    thread_attempt_id: str,
    thread_id: str,
    cwd: str,
    claim: JobClaim | None = None,
) -> dict:
    thread_attempt_id = _safe_id(thread_attempt_id, "codex_generation_attempt_invalid")
    thread_id = _safe_id(thread_id, "codex_generation_thread_invalid")
    if not isinstance(cwd, str) or not cwd or len(cwd) > 4096 or not Path(cwd).is_absolute():
        raise CodexGenerationStoreError("codex_generation_workspace_invalid")
    stamp = now_iso()
    with closing(connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _require_job_claim(conn, job_id, claim)
        job = conn.execute("SELECT * FROM codex_generation_jobs WHERE id=?", (job_id,)).fetchone()
        if job is None or job["status"] != "thread_dispatching":
            conn.execute("ROLLBACK")
            raise CodexGenerationStoreError("codex_generation_state_conflict")
        if job["thread_attempt_id"] != thread_attempt_id or job["cwd"] != cwd:
            conn.execute("ROLLBACK")
            raise CodexGenerationStoreError("codex_generation_state_conflict")
        session = conn.execute(
            "SELECT * FROM codex_sessions WHERE api_session=?", (job["api_session"],)
        ).fetchone()
        if session is None or session["status"] != "active":
            conn.execute("ROLLBACK")
            raise CodexGenerationStoreError("codex_generation_session_conflict")
        if session["thread_id"] is not None and session["thread_id"] != thread_id:
            conn.execute("ROLLBACK")
            raise CodexGenerationStoreError("codex_generation_session_conflict")
        conn.execute(
            """UPDATE codex_sessions SET thread_attempt_id=?,thread_id=?,cwd=?,updated_at=?
               WHERE api_session=?""",
            (thread_attempt_id, thread_id, cwd, stamp, job["api_session"]),
        )
        conn.execute(
            """UPDATE codex_generation_jobs SET thread_id=?,status='processing',updated_at=?
               WHERE id=?""",
            (thread_id, stamp, job_id),
        )
        row = conn.execute("SELECT * FROM codex_generation_jobs WHERE id=?", (job_id,)).fetchone()
        conn.execute("COMMIT")
    return dict(row)


def compaction_pending(conn, api_session):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='web_codex_compactions'").fetchone():
        return False
    return bool(conn.execute("SELECT 1 FROM web_codex_compactions WHERE session_id=? AND status NOT IN ('completed','failed') LIMIT 1", (api_session,)).fetchone())


def message_cutover_pending(conn, api_session):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='codex_message_cutovers' AND type='table'").fetchone():
        return False
    return conn.execute("SELECT 1 FROM codex_message_cutovers WHERE session_id=?", (api_session,)).fetchone() is not None


def enqueue_job(
    path: str | os.PathLike[str],
    *,
    api_session: str,
    canonical_message_id: int,
    input_digest: str,
    generation_id: str,
    client_message_id: str,
    callback_identity: str,
) -> dict:
    api_session = _safe_id(api_session, "codex_generation_session_invalid")
    canonical_message_id = _safe_canonical_message_id(canonical_message_id)
    input_digest = _safe_digest(input_digest)
    generation_id = _safe_id(generation_id, "codex_generation_id_invalid")
    client_message_id = _safe_id(client_message_id, "codex_generation_client_id_invalid")
    callback_identity = _safe_id(callback_identity, "codex_generation_callback_identity_invalid")
    stamp = now_iso()
    with closing(connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        if message_cutover_pending(conn, api_session):
            raise CodexGenerationStoreError("codex_message_cutover_pending")
        if compaction_pending(conn, api_session):
            raise CodexGenerationStoreError("codex_compaction_pending")
        session = conn.execute(
            "SELECT * FROM codex_sessions WHERE api_session=?", (api_session,)
        ).fetchone()
        if session is None or session["status"] != "active":
            conn.execute("ROLLBACK")
            raise CodexGenerationStoreError("codex_generation_session_not_pinned")
        try:
            conn.execute(
                """INSERT INTO codex_generation_jobs
                   (generation_id,callback_identity,client_message_id,api_session,
                    canonical_message_id,input_digest,status,lease_until,attempt_count,recovery_count,
                    thread_attempt_id,thread_id,cwd,turn_id,assistant_message_id,error_category,
                    created_at,updated_at)
                   VALUES(?,?,?,?,?,?,'queued',NULL,0,0,?,?,?,NULL,NULL,NULL,?,?)""",
                (
                    generation_id, callback_identity, client_message_id, api_session,
                    canonical_message_id, input_digest,
                    session["thread_attempt_id"], session["thread_id"], session["cwd"],
                    stamp, stamp,
                ),
            )
        except sqlite3.IntegrityError:
            existing = conn.execute(
                "SELECT * FROM codex_generation_jobs WHERE canonical_message_id=?",
                (canonical_message_id,),
            ).fetchone()
            if existing is None or not (
                existing["api_session"] == api_session
                and existing["input_digest"] == input_digest
                and existing["generation_id"] == generation_id
                and existing["client_message_id"] == client_message_id
                and existing["callback_identity"] == callback_identity
            ):
                conn.execute("ROLLBACK")
                raise CodexGenerationStoreError("codex_generation_job_conflict") from None
        row = conn.execute(
            "SELECT * FROM codex_generation_jobs WHERE canonical_message_id=?",
            (canonical_message_id,),
        ).fetchone()
        conn.execute("COMMIT")
    return dict(row)


def get_job(path: str | os.PathLike[str], job_id: int) -> dict | None:
    if isinstance(job_id, bool) or not isinstance(job_id, int) or job_id <= 0:
        raise CodexGenerationStoreError("codex_generation_job_id_invalid")
    with closing(connect(path)) as conn:
        row = conn.execute("SELECT * FROM codex_generation_jobs WHERE id=?", (job_id,)).fetchone()
    return dict(row) if row is not None else None


def get_job_by_canonical_message_readonly(path: str | os.PathLike[str], canonical_message_id: int) -> dict | None:
    mid = _safe_canonical_message_id(canonical_message_id)
    with closing(connect_read_only(path)) as conn:
        conn.execute("BEGIN")
        _validate_job_store_schema(conn)
        row = conn.execute(
            "SELECT * FROM codex_generation_jobs WHERE canonical_message_id=?", (mid,),
        ).fetchone()
    return dict(row) if row is not None else None


def _validate_job_store_schema(conn):
    _validate_schema(conn)
    schema = conn.execute(
        """SELECT type,sql FROM sqlite_master WHERE name IN
           ('codex_generation_schema','codex_sessions','codex_generation_jobs',
            'idx_codex_generation_jobs_claim','idx_codex_generation_jobs_session')
           OR (type='trigger' AND tbl_name IN ('codex_sessions','codex_generation_jobs'))"""
    ).fetchall()
    if ({(row["type"], row["sql"]) for row in schema}
            != {("table" if sql.startswith("CREATE TABLE ") else "index", sql) for sql in SCHEMA_SQL}
            or [row[0] for row in conn.execute("SELECT version FROM codex_generation_schema")] != [SCHEMA_VERSION]):
        raise CodexGenerationStoreError("codex_generation_store_schema_invalid")


def renew_job_lease(path: str | os.PathLike[str], claim: JobClaim, *,
                    lease_seconds: int = DEFAULT_LEASE_SECONDS) -> None:
    lease_seconds = _lease_seconds(lease_seconds)
    if not isinstance(claim, JobClaim):
        raise JobLeaseLost()
    database = _validate_path(path)
    try:
        with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True,
                                     timeout=1.0, isolation_level=None)) as conn:
            conn.row_factory = sqlite3.Row
            conn.create_function("canonical_lease", 1, _canonical_lease, deterministic=True)
            conn.execute("BEGIN IMMEDIATE")
            _validate_job_store_schema(conn)
            now = datetime.now(timezone.utc)
            updated = conn.execute(
                f"""UPDATE codex_generation_jobs SET lease_until=MAX(lease_until,?)
                    WHERE id=? AND attempt_count=? AND recovery_count=?
                      AND status IN ({_RUNNING_STATUS_PARAMS})
                      AND lease_until>=? AND canonical_lease(lease_until)""",
                ((now + timedelta(seconds=lease_seconds)).isoformat(), claim.job_id,
                 claim.attempt_count, claim.recovery_count, *_RUNNING_STATUSES, now.isoformat()),
            )
            if updated.rowcount != 1:
                raise JobLeaseLost()
            conn.execute("COMMIT")
    except (CodexGenerationStoreError, OSError, sqlite3.Error):
        raise JobLeaseLost() from None


def release_callback_lease(path: str | os.PathLike[str], claim: JobClaim) -> None:
    """Hand off a pending callback after this owner has finished its delivery attempt."""
    if not isinstance(claim, JobClaim):
        raise JobLeaseLost()
    with closing(connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _require_job_claim(conn, claim.job_id, claim)
        updated = conn.execute(
            "UPDATE codex_generation_jobs SET lease_until=NULL WHERE id=? AND status='callback_pending'",
            (claim.job_id,),
        )
        if updated.rowcount != 1:
            raise JobLeaseLost()
        conn.execute("COMMIT")


def claim_next_job(
    path: str | os.PathLike[str],
    *,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
    max_attempts: int = 3,
) -> ClaimedJob | None:
    lease_seconds = _lease_seconds(lease_seconds)
    if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or max_attempts < 1 or max_attempts > 20:
        raise CodexGenerationStoreError("codex_generation_max_attempts_invalid")
    running = tuple(sorted(RUNNING_JOB_STATUSES))
    placeholders = ",".join("?" for _ in running)
    with closing(connect(path)) as conn:
        conn.create_function("canonical_lease", 1, _canonical_lease, deterministic=True)
        conn.execute("BEGIN IMMEDIATE")
        now = datetime.now(timezone.utc)
        stamp = now.isoformat()
        lease_until = (now + timedelta(seconds=lease_seconds)).isoformat()
        conn.execute(
            """UPDATE codex_generation_jobs
               SET status='failed',error_category='max_attempts',lease_until=NULL,updated_at=?
               WHERE attempt_count>=? AND (
                 status='queued' OR (status='processing' AND
                 (lease_until IS NULL OR (lease_until<? AND canonical_lease(lease_until))))
               )""",
            (stamp, max_attempts, stamp),
        )
        row = conn.execute(
            f"""SELECT j.* FROM codex_generation_jobs AS j
                WHERE j.attempt_count < ? AND (
                    j.status='queued'
                    OR (j.status='processing' AND
                        (j.lease_until IS NULL OR (j.lease_until < ? AND canonical_lease(j.lease_until))))
                )
                AND NOT EXISTS (
                    SELECT 1 FROM codex_generation_jobs AS active
                    WHERE active.api_session=j.api_session AND active.id!=j.id
                      AND active.status IN ({placeholders})
                )
                ORDER BY j.id LIMIT 1""",
            (max_attempts, stamp, *running),
        ).fetchone()
        if row is None:
            conn.execute("COMMIT")
            return None
        updated = conn.execute(
            f"""UPDATE codex_generation_jobs
                SET status='processing',lease_until=?,attempt_count=attempt_count+1,
                    error_category=NULL,updated_at=?
                WHERE id=? AND attempt_count < ? AND (
                    status='queued'
                    OR (status='processing' AND
                        (lease_until IS NULL OR (lease_until < ? AND canonical_lease(lease_until))))
                )
                AND NOT EXISTS (
                    SELECT 1 FROM codex_generation_jobs AS active
                    WHERE active.api_session=codex_generation_jobs.api_session
                      AND active.id!=codex_generation_jobs.id
                      AND active.status IN ({placeholders})
                )""",
            (lease_until, stamp, row["id"], max_attempts, stamp, *running),
        )
        if updated.rowcount != 1:
            conn.execute("ROLLBACK")
            return None
        claimed = conn.execute(
            "SELECT * FROM codex_generation_jobs WHERE id=?", (row["id"],)
        ).fetchone()
        conn.execute("COMMIT")
    return ClaimedJob(claimed)


def claim_recovery_job(
    path: str | os.PathLike[str],
    *,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
) -> ClaimedJob | None:
    lease_seconds = _lease_seconds(lease_seconds)
    placeholders = ",".join("?" for _ in RECOVERY_JOB_STATUSES)
    statuses = tuple(sorted(RECOVERY_JOB_STATUSES))
    with closing(connect(path)) as conn:
        conn.create_function("canonical_lease", 1, _canonical_lease, deterministic=True)
        conn.execute("BEGIN IMMEDIATE")
        now = datetime.now(timezone.utc)
        stamp = now.isoformat()
        lease_until = (now + timedelta(seconds=lease_seconds)).isoformat()
        row = conn.execute(
            f"""SELECT * FROM codex_generation_jobs
                WHERE status IN ({placeholders}) AND
                  COALESCE(error_category, '') NOT IN (?,?,?) AND
                  (lease_until IS NULL OR (lease_until < ? AND canonical_lease(lease_until)))
                ORDER BY id LIMIT 1""",
            (*statuses, THREAD_START_UNCERTAIN, TURN_START_UNCERTAIN, BOUND_SNAPSHOT_UNVERIFIED, stamp),
        ).fetchone()
        if row is None:
            conn.execute("COMMIT")
            return None
        updated = conn.execute(
            f"""UPDATE codex_generation_jobs
                SET lease_until=?,recovery_count=recovery_count+1,updated_at=?
                WHERE id=? AND status IN ({placeholders})
                  AND COALESCE(error_category, '') NOT IN (?,?,?)
                  AND (lease_until IS NULL OR (lease_until < ? AND canonical_lease(lease_until)))""",
            (lease_until, stamp, row["id"], *statuses, THREAD_START_UNCERTAIN, TURN_START_UNCERTAIN, BOUND_SNAPSHOT_UNVERIFIED, stamp),
        )
        if updated.rowcount != 1:
            conn.execute("ROLLBACK")
            return None
        claimed = conn.execute(
            "SELECT * FROM codex_generation_jobs WHERE id=?", (row["id"],)
        ).fetchone()
        conn.execute("COMMIT")
    return ClaimedJob(claimed)


def begin_thread_dispatch(
    path: str | os.PathLike[str],
    *,
    job_id: int,
    thread_attempt_id: str,
    cwd: str,
    claim: JobClaim | None = None,
) -> dict:
    thread_attempt_id = _safe_id(thread_attempt_id, "codex_generation_attempt_invalid")
    if not isinstance(cwd, str) or not cwd or len(cwd) > 4096 or not Path(cwd).is_absolute():
        raise CodexGenerationStoreError("codex_generation_workspace_invalid")
    stamp = now_iso()
    with closing(connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _require_job_claim(conn, job_id, claim)
        updated = conn.execute(
            """UPDATE codex_generation_jobs
               SET status='thread_dispatching',thread_attempt_id=?,cwd=?,updated_at=?
               WHERE id=? AND status='processing' AND thread_id IS NULL""",
            (thread_attempt_id, cwd, stamp, job_id),
        )
        if updated.rowcount != 1:
            conn.execute("ROLLBACK")
            raise CodexGenerationStoreError("codex_generation_state_conflict")
        row = conn.execute("SELECT * FROM codex_generation_jobs WHERE id=?", (job_id,)).fetchone()
        conn.execute("COMMIT")
    return dict(row)


def abandon_thread_attempt_and_requeue(path: str | os.PathLike[str], *, job_id: int,
    claim: JobClaim | None = None,
    confirmed_not_sent: bool = False,
) -> dict:
    stamp = now_iso()
    with closing(connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _require_job_claim(conn, job_id, claim)
        if confirmed_not_sent is not True:
            raise CodexGenerationStoreError("codex_generation_thread_send_unproven")
        updated = conn.execute(
            """UPDATE codex_generation_jobs
               SET status='queued',lease_until=NULL,thread_attempt_id=NULL,cwd=NULL,
                   thread_id=NULL,turn_id=NULL,error_category=NULL,updated_at=?
               WHERE id=? AND status='thread_dispatching'
                 AND thread_id IS NULL AND turn_id IS NULL""",
            (stamp, job_id),
        )
        if updated.rowcount != 1:
            conn.execute("ROLLBACK")
            raise CodexGenerationStoreError("codex_generation_state_conflict")
        row = conn.execute("SELECT * FROM codex_generation_jobs WHERE id=?", (job_id,)).fetchone()
        conn.execute("COMMIT")
    return dict(row)


_TURN_JOB_IDENTITY = (
    "id", "api_session", "canonical_message_id", "generation_id", "client_message_id",
    "input_digest", "attempt_count", "recovery_count",
)
_TURN_SESSION_IDENTITY = (
    "api_session", "status", "provider", "thread_id", "thread_attempt_id", "cwd",
    "model", "model_provider", "reasoning_effort", "persona_hash", "created_at",
)
_TURN_THREAD_BINDING = ("thread_id", "thread_attempt_id", "cwd")


@dataclass(frozen=True, repr=False)
class TurnDispatchBasis:
    """Live witness for one send. Recovery never reconstructs it to send again."""

    input_digest: str
    job_identity: tuple
    session_identity: tuple

    @classmethod
    def freeze(cls, job, session, *, input_digest):
        return cls(
            input_digest,
            tuple(job[key] for key in _TURN_JOB_IDENTITY),
            tuple(session[key] for key in _TURN_SESSION_IDENTITY),
        )


def _require_turn_basis(job, session, basis):
    if (
        not isinstance(basis, TurnDispatchBasis)
        or job is None
        or session is None
        or not all(session[key] for key in _TURN_THREAD_BINDING)
        or session["status"] != "active"
        or session["model_provider"] == "unresolved"
        or job["turn_id"] is not None
        or any(job[key] is not None and job[key] != session[key] for key in _TURN_THREAD_BINDING)
        or (job["status"] == "turn_dispatching" and job["thread_id"] is None)
        or job["input_digest"] != basis.input_digest
        or TurnDispatchBasis.freeze(job, session, input_digest=basis.input_digest) != basis
    ):
        raise CodexGenerationStoreError("codex_generation_turn_basis_changed")


def _turn_rows(conn, job_id):
    job = conn.execute("SELECT * FROM codex_generation_jobs WHERE id=?", (job_id,)).fetchone()
    session = None if job is None else conn.execute(
        "SELECT * FROM codex_sessions WHERE api_session=?", (job["api_session"],),
    ).fetchone()
    return job, session


def assert_turn_dispatch(path, *, claim: JobClaim, basis: TurnDispatchBasis) -> None:
    if not isinstance(claim, JobClaim):
        raise JobLeaseLost()
    with closing(connect_read_only(path)) as conn:
        conn.execute("BEGIN")
        _require_job_claim(conn, claim.job_id, claim)
        job, session = _turn_rows(conn, claim.job_id)
        if job is None or job["status"] != "turn_dispatching":
            raise CodexGenerationStoreError("codex_generation_state_conflict")
        _require_turn_basis(job, session, basis)


def begin_turn_dispatch(path: str | os.PathLike[str], *, job_id: int,
    claim: JobClaim | None = None, basis: TurnDispatchBasis | None = None,
) -> dict:
    stamp = now_iso()
    with closing(connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _require_job_claim(conn, job_id, claim)
        job, session = _turn_rows(conn, job_id)
        if job is None or job["status"] != "processing":
            conn.execute("ROLLBACK")
            raise CodexGenerationStoreError("codex_generation_state_conflict")
        if session is None or session["status"] != "active" or not session["thread_id"]:
            conn.execute("ROLLBACK")
            raise CodexGenerationStoreError("codex_generation_thread_missing")
        if claim is not None or basis is not None:
            _require_turn_basis(job, session, basis)
        conn.execute(
            """UPDATE codex_generation_jobs
               SET status='turn_dispatching',thread_attempt_id=?,thread_id=?,cwd=?,updated_at=?
               WHERE id=?""",
            (
                session["thread_attempt_id"], session["thread_id"], session["cwd"],
                stamp, job_id,
            ),
        )
        row = conn.execute("SELECT * FROM codex_generation_jobs WHERE id=?", (job_id,)).fetchone()
        conn.execute("COMMIT")
    return dict(row)


def record_turn_started(path: str | os.PathLike[str], *, job_id: int, turn_id: str,
    claim: JobClaim | None = None, basis: TurnDispatchBasis | None = None,
) -> dict:
    turn_id = _safe_id(turn_id, "codex_generation_turn_invalid")
    if not isinstance(claim, JobClaim):
        raise JobLeaseLost()
    stamp = now_iso()
    with closing(connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _require_job_claim(conn, job_id, claim)
        _require_turn_basis(*_turn_rows(conn, job_id), basis)
        updated = conn.execute(
            """UPDATE codex_generation_jobs
               SET status='in_progress',turn_id=?,updated_at=?
               WHERE id=? AND status='turn_dispatching' AND thread_id IS NOT NULL AND turn_id IS NULL""",
            (turn_id, stamp, job_id),
        )
        if updated.rowcount != 1:
            conn.execute("ROLLBACK")
            raise CodexGenerationStoreError("codex_generation_state_conflict")
        row = conn.execute("SELECT * FROM codex_generation_jobs WHERE id=?", (job_id,)).fetchone()
        conn.execute("COMMIT")
    return dict(row)


def _require_bound_turn(conn, job_id, turn_id, expected_session, claim):
    _require_job_claim(conn, job_id, claim)
    job, session = _turn_rows(conn, job_id)
    if (
        claim is None
        or session is None
        or job["turn_id"] != turn_id
        or session["status"] != "active"
        or job["api_session"] != expected_session["api_session"]
        or any(not job[key] or job[key] != session[key] or job[key] != expected_session[key]
               for key in _TURN_THREAD_BINDING)
    ):
        raise JobLeaseLost()
    duplicate = conn.execute(
        """SELECT 1 FROM codex_generation_jobs
           WHERE thread_id=? AND turn_id=? AND id<>? LIMIT 1""",
        (job["thread_id"], turn_id, job_id),
    ).fetchone()
    if duplicate is not None:
        raise JobLeaseLost()


def assert_bound_turn_observation(path, *, job_id, turn_id, expected_session, claim):
    """Fence an advisory observation without changing the job or session."""
    with closing(connect_read_only(path)) as conn:
        conn.execute("BEGIN")
        _require_bound_turn(conn, job_id, turn_id, expected_session, claim)


def record_reconciled_turn(
    path: str | os.PathLike[str],
    *,
    job_id: int,
    turn_id: str,
    status: str,
    claim: JobClaim | None = None,
    expected_session: Mapping[str, object] | None = None,
) -> dict:
    """Persist an uncertainty hold for an observed terminal turn under the native binding."""
    turn_id = _safe_id(turn_id, "codex_generation_turn_invalid")
    if status not in {"inProgress", "completed", "failed", "interrupted"}:
        raise CodexGenerationStoreError("codex_generation_turn_status_invalid")
    terminal = status != "inProgress"
    with closing(connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        if expected_session is None:
            _require_job_claim(conn, job_id, claim)
            if terminal:
                raise CodexGenerationStoreError(BOUND_SNAPSHOT_UNVERIFIED)
        else:
            _require_bound_turn(conn, job_id, turn_id, expected_session, claim)
        updated = conn.execute(
            """UPDATE codex_generation_jobs
               SET status=?,error_category=?,
                   lease_until=CASE WHEN ? THEN lease_until ELSE NULL END,updated_at=?
               WHERE id=? AND turn_id=? AND thread_id IS NOT NULL
                 AND (status IN ('in_progress','dispatch_uncertain') OR (status='callback_pending' AND ?))
                 AND error_category IS NOT ?""",
            (
                "dispatch_uncertain" if terminal else "in_progress",
                BOUND_SNAPSHOT_UNVERIFIED if terminal else None,
                claim is not None and not terminal,
                now_iso(), job_id, turn_id, terminal, BOUND_SNAPSHOT_UNVERIFIED,
            ),
        )
        if updated.rowcount != 1:
            raise CodexGenerationStoreError("codex_generation_state_conflict")
        row = conn.execute("SELECT * FROM codex_generation_jobs WHERE id=?", (job_id,)).fetchone()
        conn.execute("COMMIT")
    return dict(row)


def requeue_after_verified_turn_absent(path: str | os.PathLike[str], *, job_id: int,
    claim: JobClaim | None = None,
) -> dict:
    """The legacy entry point cannot use a missing result as proof of no send."""
    with closing(connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _require_job_claim(conn, job_id, claim)
        raise CodexGenerationStoreError("codex_generation_turn_send_unproven")


def quarantine_turn_start(path, *, claim: JobClaim) -> None:
    if not isinstance(claim, JobClaim):
        raise JobLeaseLost()
    with closing(connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _require_job_claim(conn, claim.job_id, claim)
        updated = conn.execute(
            """UPDATE codex_generation_jobs
               SET status='dispatch_uncertain',error_category=?,lease_until=NULL,updated_at=?
               WHERE id=? AND turn_id IS NULL AND error_category IS NOT ?
               AND (status='turn_dispatching' OR (status='dispatch_uncertain' AND thread_id IS NOT NULL))""",
            (TURN_START_UNCERTAIN, now_iso(), claim.job_id, THREAD_START_UNCERTAIN),
        )
        if updated.rowcount != 1:
            raise CodexGenerationStoreError("codex_generation_state_conflict")
        conn.execute("COMMIT")


def mark_dispatch_uncertain(
    path: str | os.PathLike[str],
    *,
    job_id: int,
    category: str = "codex_dispatch_uncertain",
    claim: JobClaim | None = None,
) -> dict:
    category = _safe_error_category(category)
    stamp = now_iso()
    with closing(connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _require_job_claim(conn, job_id, claim)
        updated = conn.execute(
            """UPDATE codex_generation_jobs
               SET status='dispatch_uncertain',error_category=?,lease_until=NULL,updated_at=?
               WHERE id=? AND status IN ('thread_dispatching','turn_dispatching','in_progress')""",
            (category, stamp, job_id),
        )
        if updated.rowcount != 1:
            conn.execute("ROLLBACK")
            raise CodexGenerationStoreError("codex_generation_state_conflict")
        row = conn.execute("SELECT * FROM codex_generation_jobs WHERE id=?", (job_id,)).fetchone()
        conn.execute("COMMIT")
    return dict(row)


def park_legacy_callback_pending(
    path: str | os.PathLike[str], *, job_id: int, turn_id: str,
    expected_session: Mapping[str, object], claim: JobClaim,
) -> None:
    """Quarantine an old callback candidate without accepting its completion evidence."""
    if not isinstance(claim, JobClaim):
        raise JobLeaseLost()
    with closing(connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _require_bound_turn(conn, job_id, turn_id, expected_session, claim)
        updated = conn.execute(
            """UPDATE codex_generation_jobs
               SET status='dispatch_uncertain',error_category=?,lease_until=NULL,updated_at=?
               WHERE id=? AND status='callback_pending'""",
            (BOUND_SNAPSHOT_UNVERIFIED, now_iso(), job_id),
        )
        if updated.rowcount != 1:
            raise CodexGenerationStoreError("codex_generation_state_conflict")
        conn.execute("COMMIT")


def mark_callback_pending(path: str | os.PathLike[str], *, job_id: int, turn_id: str,
    claim: JobClaim | None = None,
) -> dict:
    """Reject the legacy status-only promotion entry point."""
    _safe_id(turn_id, "codex_generation_turn_invalid")
    with closing(connect_read_only(path)) as conn:
        _require_job_claim(conn, job_id, claim)
        try:
            ceiling.require_native_automatic_completion()
        except ceiling.NativeAutomaticCompletionBlocked as exc:
            raise CodexGenerationStoreError(BOUND_SNAPSHOT_UNVERIFIED) from exc


def mark_completed(
    path: str | os.PathLike[str],
    *,
    job_id: int,
    assistant_message_id: int,
    claim: JobClaim | None = None,
) -> dict:
    """Fence the legacy completion writer, including already-pending rows."""
    assistant_message_id = _safe_assistant_message_id(assistant_message_id)
    with closing(connect_read_only(path)) as conn:
        conn.execute("BEGIN")
        _require_job_claim(conn, job_id, claim)
        existing = conn.execute("SELECT * FROM codex_generation_jobs WHERE id=?", (job_id,)).fetchone()
        if existing is None:
            raise CodexGenerationStoreError("codex_generation_job_not_found")
        if existing["status"] not in {"completed", "callback_pending"}:
            raise CodexGenerationStoreError("codex_generation_state_conflict")
        if existing["status"] == "completed" and existing["assistant_message_id"] != assistant_message_id:
            raise CodexGenerationStoreError("codex_generation_completion_conflict")
        try:
            ceiling.require_native_automatic_completion()
        except ceiling.NativeAutomaticCompletionBlocked as exc:
            raise CodexGenerationStoreError(exc.category) from exc


def mark_failed(path: str | os.PathLike[str], *, job_id: int, category: str,
    claim: JobClaim | None = None,
) -> dict:
    category = _safe_error_category(category)
    stamp = now_iso()
    with closing(connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _require_job_claim(conn, job_id, claim)
        updated = conn.execute(
            """UPDATE codex_generation_jobs
               SET status='failed',error_category=?,lease_until=NULL,updated_at=?
               WHERE id=? AND status!='completed'""",
            (category, stamp, job_id),
        )
        if updated.rowcount != 1:
            conn.execute("ROLLBACK")
            raise CodexGenerationStoreError("codex_generation_state_conflict")
        row = conn.execute("SELECT * FROM codex_generation_jobs WHERE id=?", (job_id,)).fetchone()
        conn.execute("COMMIT")
    return dict(row)


def retire_session(path: str | os.PathLike[str], *, api_session: str) -> dict:
    api_session = _safe_id(api_session, "codex_generation_session_invalid")
    stamp = now_iso()
    placeholders = ",".join("?" for _ in ACTIVE_JOB_STATUSES)
    statuses = tuple(sorted(ACTIVE_JOB_STATUSES))
    with closing(connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        if compaction_pending(conn, api_session) or message_cutover_pending(conn, api_session):
            raise CodexGenerationStoreError("codex_generation_session_busy")
        session = conn.execute(
            "SELECT * FROM codex_sessions WHERE api_session=?", (api_session,)
        ).fetchone()
        if session is None:
            conn.execute("ROLLBACK")
            raise CodexGenerationStoreError("codex_generation_session_not_found")
        active = conn.execute(
            f"""SELECT COUNT(*) AS c FROM codex_generation_jobs
                WHERE api_session=? AND status IN ({placeholders})""",
            (api_session, *statuses),
        ).fetchone()
        if int(active["c"]) != 0:
            conn.execute("ROLLBACK")
            raise CodexGenerationStoreError("codex_generation_session_busy")
        if session["status"] == "retired":
            return dict(session)
        if session["status"] != "active" or session["provider"] != "codex":
            raise CodexGenerationStoreError("codex_generation_session_conflict")
        conn.execute(
            """UPDATE codex_sessions SET status='retired',retired_at=?,updated_at=?
               WHERE api_session=? AND status='active'""",
            (stamp, stamp, api_session),
        )
        row = conn.execute(
            "SELECT * FROM codex_sessions WHERE api_session=?", (api_session,)
        ).fetchone()
        conn.execute("COMMIT")
    return dict(row)
