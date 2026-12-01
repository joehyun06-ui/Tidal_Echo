"""Coordinated retirement and sealed history in the Codex native database."""

from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from enum import StrEnum
import hmac
from pathlib import Path
import sqlite3

from . import codex_generation_store as store
from .session_lifecycle_native_codex_model import ModelCandidateError, _encode, _sha, _stamp


BASIS_SCHEMA = "gm02af-codex-retire-basis-v1"
RECEIPT_SCHEMA = "gm02af-codex-retire-receipt-v1"
_INTERNAL_PREFIX = "af-internal-"
_BUSY = "codex_generation_session_busy"
_ACTIVE_STATUSES = tuple(sorted(store.ACTIVE_JOB_STATUSES))
_ACTIVE_PARAMS = ",".join("?" for _ in _ACTIVE_STATUSES)


class Origin(StrEnum):
    PUBLIC = "http-session-retire"
    ADMIN = "canary-admin-retire"
    GROUP = "version-group-retire"
    COMPENSATION = "creation-publish-compensation"


HTTP_ORIGINS = (Origin.PUBLIC, Origin.ADMIN)


class RetireError(store.CodexGenerationStoreError):
    """Data-free native retirement error."""


def _id(value):
    return store._safe_id(value, "invalid_request")


def public_request_id(value):
    if _id(value).startswith(_INTERNAL_PREFIX):
        raise RetireError("invalid_request")
    return value


def canonical_stamp(value):
    try:
        return _stamp(value)
    except ModelCandidateError:
        raise RetireError("invalid_request") from None


def _native_state(conn, session_id):
    row = conn.execute("SELECT * FROM codex_sessions WHERE api_session=?", (session_id,)).fetchone()
    jobs = conn.execute(
        f"""SELECT id,status,lease_until,attempt_count,recovery_count,thread_attempt_id,thread_id,turn_id,updated_at
            FROM codex_generation_jobs WHERE api_session=? AND status IN ({_ACTIVE_PARAMS}) ORDER BY id""",
        (session_id, *_ACTIVE_STATUSES),
    ).fetchall()
    return dict(row) if row is not None else None, [dict(job) for job in jobs], store.compaction_pending(conn, session_id)


def _state_sha(row, jobs, compaction):
    return _sha(["gm02af-codex-retire-state-v1", row, jobs, compaction])


def _receipt(session_id, rid, origin, source, stamp):
    request_sha = _sha(["gm02af-codex-retire-request-v1", rid, session_id, origin, source, stamp])
    return dict(request_id=rid, request_sha=request_sha, api_session=session_id, origin=origin,
                source_state_sha=source, target_state_sha=None, retired_at=stamp, state="prepared",
                created_at=stamp, committed_at=None, version=1)


@dataclass(frozen=True)
class CodexRetireCoordinator:
    path: Path
    identity_key: bytes = field(repr=False)
    integration: object = field(repr=False)

    def __post_init__(self):
        path = store._validate_path(self.path).resolve(strict=True)
        runtime = self.integration.runtime
        if (type(self.identity_key) is not bytes or len(self.identity_key) < 32
                or not path.is_file()
                or path != store._validate_path(runtime.config.store_path).resolve(strict=True)
                or path != store._validate_path(runtime.controller.store_path).resolve(strict=True)
                or not callable(self.integration.provider_for_session)):
            raise ValueError("explicit Codex retirement authority required")
        object.__setattr__(self, "path", path)

    @contextmanager
    def _database(self, *, write=False):
        # Both modes require an existing canonical native store.
        conn = (sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, isolation_level=None)
                if write else store.connect_read_only(self.path))
        with closing(conn):
            conn.row_factory = sqlite3.Row
            main = conn.execute("PRAGMA database_list").fetchone()
            if not main or main["name"] != "main" or Path(main["file"]) != self.path:
                raise RetireError("unavailable")
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            store._validate_schema(conn)
            if [row[0] for row in conn.execute("SELECT version FROM codex_generation_schema")] != [store.SCHEMA_VERSION]:
                raise RetireError("unavailable")
            yield conn

    def _availability(self):
        if not self.integration.runtime.generation_enabled:
            raise RetireError("unavailable")

    def _require_provider(self, session_id):
        self._availability()
        if self.integration.provider_for_session(session_id) != "codex":
            raise RetireError("unavailable")

    @staticmethod
    def _require_native(row):
        if not row or row["provider"] != "codex":
            raise RetireError("codex_generation_session_not_found")

    def _require_source(self, state, source):
        row, jobs, compaction = state
        if jobs or compaction:
            raise RetireError(_BUSY)
        if _state_sha(*state) != source:
            raise RetireError("conflict")
        self._require_native(row)
        if row["status"] != "active":
            raise RetireError("conflict")
        return row

    def _seal(self, receipt):
        return hmac.digest(self.identity_key, _encode([RECEIPT_SCHEMA, str(self.path), receipt]), "sha256").hex()

    def _lookup(self, conn, request_id, session_id, origin):
        if not store.retire_receipt_present(conn):
            return None
        row = conn.execute("SELECT * FROM gm02af_codex_retire_receipts WHERE request_id=?", (request_id,)).fetchone()
        if row is None:
            return None
        receipt = dict(row)
        seal = receipt.pop("receipt_seal")
        if not isinstance(seal, str) or not hmac.compare_digest(seal, self._seal(receipt)):
            raise RetireError("unavailable")
        if receipt["api_session"] != session_id or receipt["origin"] != origin:
            raise RetireError("conflict")
        return receipt

    def _insert(self, conn, receipt):
        if not store.retire_receipt_present(conn):
            conn.execute(store.RETIRE_RECEIPT_SQL)
        conn.execute(
            """INSERT INTO gm02af_codex_retire_receipts
               (request_id,request_sha,api_session,origin,source_state_sha,target_state_sha,
                retired_at,state,created_at,committed_at,receipt_seal,version)
               VALUES (:request_id,:request_sha,:api_session,:origin,:source_state_sha,:target_state_sha,
                       :retired_at,:state,:created_at,:committed_at,:receipt_seal,:version)""",
            dict(receipt, receipt_seal=self._seal(receipt)),
        )

    def _commit(self, conn, receipt, row, *, one_shot=False):
        stamp = receipt["retired_at"]
        target = dict(row, status="retired", retired_at=stamp, updated_at=stamp)
        target_sha = _state_sha(target, [], False)
        updated = conn.execute(
            """UPDATE codex_sessions SET status='retired',retired_at=?,updated_at=?
               WHERE api_session=? AND status='active'""",
            (stamp, stamp, row["api_session"]),
        )
        if updated.rowcount != 1:
            raise RetireError("conflict")
        if _state_sha(*_native_state(conn, row["api_session"])) != target_sha:
            raise RetireError("unavailable")
        committed = dict(receipt, state="committed", target_state_sha=target_sha, committed_at=store.now_iso())
        if one_shot:
            self._insert(conn, committed)
        else:
            updated = conn.execute(
                """UPDATE gm02af_codex_retire_receipts SET state='committed',target_state_sha=:target_state_sha,
                   committed_at=:committed_at,receipt_seal=:receipt_seal
                   WHERE request_id=:request_id AND state='prepared'""",
                dict(committed, receipt_seal=self._seal(committed)),
            )
            if updated.rowcount != 1:
                raise RetireError("conflict")
        conn.execute("COMMIT")
        return committed, target

    def basis(self, session_id):
        _id(session_id)
        with self.integration._session_lock, self._database() as conn:
            self._require_provider(session_id)
            state = _native_state(conn, session_id)
            self._require_native(state[0])
            if state[0]["status"] != "active":
                raise RetireError("conflict")
            return dict(ok=True, schema=BASIS_SCHEMA, session_id=session_id, status="active",
                        state_sha=_state_sha(*state))

    def prepare(self, session_id, request_id, origin, source, created_at):
        if origin not in HTTP_ORIGINS:
            raise RetireError("invalid_request")
        _id(session_id)
        public_request_id(request_id)
        store._safe_digest(source)
        expected = _receipt(session_id, request_id, origin, source, canonical_stamp(created_at))
        with self.integration._session_lock, self._database(write=True) as conn:
            existing = self._lookup(conn, request_id, session_id, origin)
            if existing is not None:
                if not hmac.compare_digest(existing["request_sha"], expected["request_sha"]):
                    raise RetireError("conflict")
                return existing
            self._require_provider(session_id)
            self._require_source(_native_state(conn, session_id), source)
            self._insert(conn, expected)
            conn.execute("COMMIT")
            return expected

    def execute(self, session_id, request_id, origin, *, recover=False):
        if origin not in HTTP_ORIGINS:
            raise RetireError("invalid_request")
        _id(session_id)
        public_request_id(request_id)
        with self.integration._session_lock:
            with self._database() as conn:
                receipt = self._lookup(conn, request_id, session_id, origin)
                if receipt is None:
                    self._require_provider(session_id)
                    return None
                if receipt["state"] == "committed":
                    return receipt
                if recover:
                    return None
            with self._database(write=True) as conn:
                current = self._lookup(conn, request_id, session_id, origin)
                if current is None or current["request_sha"] != receipt["request_sha"]:
                    raise RetireError("conflict")
                if current["state"] == "committed":
                    return current
                row = self._require_source(_native_state(conn, session_id), current["source_state_sha"])
                self._require_provider(session_id)
                committed, _ = self._commit(conn, current, row)
                return committed

    def _internal(self, session_id, origin, evidence, *, pinned=None):
        _id(session_id)
        with self.integration._session_lock, self._database(write=True) as conn:
            self._availability()
            state = _native_state(conn, session_id)
            row, jobs, compaction = state
            self._require_native(row)
            if jobs or compaction:
                raise RetireError(_BUSY)
            if origin != Origin.COMPENSATION:
                # Creation compensation may precede publication of any Web row.
                if origin == Origin.GROUP:
                    self._require_provider(session_id)
                evidence = [evidence, row["created_at"]]
            rid = _INTERNAL_PREFIX + hmac.digest(
                self.identity_key, _encode(["gm02af/internal-id/v1", origin, session_id, evidence]), "sha256",
            ).hex()
            existing = self._lookup(conn, rid, session_id, origin)
            if existing is not None:
                if existing["state"] != "committed" or row["status"] != "retired":
                    raise RetireError("conflict")
                return row
            if row["status"] == "retired" and origin != Origin.COMPENSATION:
                # An earlier authorized retirement is sufficient for group preflight.
                return row
            source = _state_sha(*state)
            expected = _state_sha(pinned, [], False) if origin == Origin.COMPENSATION else source
            self._require_source(state, expected)
            receipt = _receipt(session_id, rid, origin, source, store.now_iso())
            _, target = self._commit(conn, receipt, row, one_shot=True)
            return target

    def retire_group(self, root_id, session_id):
        return self._internal(session_id, Origin.GROUP, _id(root_id))

    def compensate_publication(self, session_id, pinned):
        if not isinstance(pinned, dict) or pinned.get("api_session") != session_id:
            raise RetireError("conflict")
        return self._internal(session_id, Origin.COMPENSATION, _state_sha(pinned, [], False), pinned=pinned)

    def retire_legacy(self, session_id):
        return self._internal(session_id, Origin.ADMIN, "legacy-loop")
