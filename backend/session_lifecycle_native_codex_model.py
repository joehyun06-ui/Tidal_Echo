"""Native same-store receipts for Codex next-message model selection."""

from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from hashlib import sha256
import hmac
import json
from pathlib import Path
import re
import sqlite3

from starlette.concurrency import run_in_threadpool

from . import codex_generation_store as store
from .codex_session_model import public_selection, require_idle

BASIS_SCHEMA = "gm02ae-codex-model-basis-v1"
RECEIPT_SCHEMA = "gm02ae-codex-model-receipt-v1"
_VERSION = 1
_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z")
_DIGEST = re.compile(r"[0-9a-f]{64}")


class ModelCandidateError(Exception):
    """A fixed error category suitable for the private HTTP projection."""


def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _sha(value):
    return sha256(_encode(value)).hexdigest()


def state_sha(row):
    return _sha(["gm02ae-codex-model-state-v1", row])


def _stamp(created_at):
    if type(created_at) is not str or not _TIME.fullmatch(created_at):
        raise ModelCandidateError("invalid_request")
    try:
        return datetime.fromisoformat(created_at).isoformat()
    except ValueError:
        raise ModelCandidateError("invalid_request") from None


def _id(value):
    return store._safe_id(value, "invalid_request")


def _model(value):
    return store._safe_model(value, "invalid_request")


@dataclass(frozen=True)
class ModelRequest:
    session_id: str
    request_id: str
    source_state_sha: str
    model: str
    reasoning_effort: str | None
    effort_present: bool
    created_at: str

    @classmethod
    def prepare(cls, session_id, request_id, source, created_at, body):
        if (type(body) is not dict or set(body) - {"model", "reasoning_effort"}
                or type(source) is not str or not _DIGEST.fullmatch(source)):
            raise ModelCandidateError("invalid_request")
        try:
            return cls(_id(session_id), _id(request_id), source, _model(body.get("model")),
                       store._safe_reasoning_effort(body.get("reasoning_effort")),
                       "reasoning_effort" in body, _stamp(created_at))
        except store.CodexGenerationStoreError:
            raise ModelCandidateError("invalid_request") from None

    def prepared_receipt(self):
        return dict(
            request_id=self.request_id,
            request_sha=_sha(["gm02ae-codex-model-request-v1", self.request_id, self.session_id,
                              self.source_state_sha, self.model, self.effort_present,
                              self.reasoning_effort, self.created_at]),
            api_session=self.session_id, source_state_sha=self.source_state_sha,
            requested_model=self.model, requested_reasoning_effort=self.reasoning_effort,
            effort_present=int(self.effort_present), state="prepared",
            qualified_model=None, qualified_reasoning_effort=None, target_state_sha=None,
            created_at=self.created_at, committed_at=None, version=_VERSION,
        )


@dataclass(frozen=True)
class CodexSessionModelFixture:
    path: Path
    identity_key: bytes = field(repr=False)
    principal: str
    auth_context: str
    runtime: object = field(repr=False)
    integration: object = field(repr=False)

    def __post_init__(self):
        if (type(self.identity_key) is not bytes or len(self.identity_key) < 32
                or not callable(self.runtime.foundation.generation.qualify)
                or not callable(self.runtime.foundation.activity_gate.control)
                or not hasattr(self.runtime.foundation.activity_gate, "generation_active")
                or not hasattr(self.integration, "_session_lock")
                or not callable(self.integration.provider_for_session)):
            raise TypeError("explicit native model authority required")
        _id(self.principal)
        _id(self.auth_context)
        path = store._validate_path(self.path).resolve(strict=True)
        if not path.is_file() or path != store._validate_path(self.runtime.config.store_path).resolve(strict=True):
            raise ValueError("native model store mismatch")
        object.__setattr__(self, "path", path)

    @contextmanager
    def _database(self, *, write=False):
        if write:
            conn = sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, isolation_level=None)
        else:
            conn = store.connect_read_only(self.path)
        with closing(conn):
            if write:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA foreign_keys = ON")
            main = conn.execute("PRAGMA database_list").fetchone()
            if not main or main["name"] != "main" or Path(main["file"]) != self.path:
                raise ModelCandidateError("unavailable")
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            store._validate_schema(conn)
            if [row[0] for row in conn.execute("SELECT version FROM codex_generation_schema")] != [store.SCHEMA_VERSION]:
                raise ModelCandidateError("unavailable")
            yield conn

    def _require_provider(self, session_id):
        if not self.runtime.generation_enabled or self.integration.provider_for_session(session_id) != "codex":
            raise ModelCandidateError("unavailable")

    def _seal(self, receipt):
        return hmac.digest(
            self.identity_key,
            _encode([RECEIPT_SCHEMA, str(self.path), self.principal, self.auth_context, receipt]),
            "sha256",
        ).hex()

    def _read_receipt(self, conn, request_id, session_id):
        if not store.model_receipt_present(conn):
            return None
        row = conn.execute("SELECT * FROM gm02ae_codex_model_receipts WHERE request_id=?", (request_id,)).fetchone()
        if row is None:
            return None
        receipt = dict(row)
        seal = receipt.pop("receipt_seal")
        if type(seal) is not str or not _DIGEST.fullmatch(seal) or not hmac.compare_digest(seal, self._seal(receipt)):
            raise ModelCandidateError("unavailable")
        if receipt["api_session"] != session_id:
            raise ModelCandidateError("conflict")
        return receipt

    @staticmethod
    def _session(conn, session_id):
        row = conn.execute("SELECT * FROM codex_sessions WHERE api_session=?", (session_id,)).fetchone()
        return dict(row) if row else None

    def _require_source(self, conn, session_id, source):
        row = self._session(conn, session_id)
        if not hmac.compare_digest(state_sha(row), source):
            raise ModelCandidateError("conflict")
        public_selection(row)
        self._require_provider(session_id)
        if self.runtime.foundation.activity_gate.generation_active:
            raise ModelCandidateError("codex_generation_busy")
        require_idle(conn, session_id)
        return row

    def basis(self, session_id):
        _id(session_id)
        with self.integration._session_lock, self._database() as conn:
            self._require_provider(session_id)
            row = self._session(conn, session_id)
            return dict(ok=True, schema=BASIS_SCHEMA, **public_selection(row), state_sha=state_sha(row))

    def prepare(self, request):
        receipt = request.prepared_receipt()
        with self.integration._session_lock, self._database(write=True) as conn:
            existing = self._read_receipt(conn, request.request_id, request.session_id)
            if existing is not None:
                if not hmac.compare_digest(existing["request_sha"], receipt["request_sha"]):
                    raise ModelCandidateError("conflict")
                return existing
            self._require_source(conn, request.session_id, request.source_state_sha)
            if not store.model_receipt_present(conn):
                conn.execute(store.MODEL_RECEIPT_SQL)
            conn.execute(
                """INSERT INTO gm02ae_codex_model_receipts
                   (request_id,request_sha,api_session,source_state_sha,requested_model,requested_reasoning_effort,
                    effort_present,state,qualified_model,qualified_reasoning_effort,target_state_sha,
                    created_at,committed_at,version,receipt_seal)
                   VALUES (:request_id,:request_sha,:api_session,:source_state_sha,:requested_model,
                    :requested_reasoning_effort,:effort_present,:state,:qualified_model,
                    :qualified_reasoning_effort,:target_state_sha,:created_at,:committed_at,:version,:receipt_seal)""",
                dict(receipt, receipt_seal=self._seal(receipt)),
            )
            conn.execute("COMMIT")
        return receipt

    def _lookup(self, session_id, request_id):
        with self._database() as conn:
            return self._read_receipt(conn, request_id, session_id)

    def _commit(self, prepared, selection):
        session_id = prepared["api_session"]
        request_id = prepared["request_id"]
        with self.integration._session_lock, self._database(write=True) as conn:
            receipt = self._read_receipt(conn, request_id, session_id)
            if receipt is None or receipt["request_sha"] != prepared["request_sha"]:
                raise ModelCandidateError("conflict")
            if receipt["state"] == "committed":
                return receipt
            row = self._require_source(conn, session_id, receipt["source_state_sha"])
            target = dict(row, model=_model(selection.model),
                          reasoning_effort=store._safe_reasoning_effort(selection.reasoning_effort),
                          updated_at=receipt["created_at"])
            target_sha = state_sha(target)
            # A successful CAS must advance the state fence even for the same model and effort.
            if target_sha == receipt["source_state_sha"]:
                raise ModelCandidateError("conflict")
            conn.execute(
                "UPDATE codex_sessions SET model=?,reasoning_effort=?,updated_at=? WHERE api_session=?",
                (target["model"], target["reasoning_effort"], target["updated_at"], session_id),
            )
            if state_sha(self._session(conn, session_id)) != target_sha:
                raise ModelCandidateError("unavailable")
            receipt.update(state="committed", qualified_model=target["model"],
                           qualified_reasoning_effort=target["reasoning_effort"],
                           target_state_sha=target_sha, committed_at=store.now_iso())
            updated = conn.execute(
                """UPDATE gm02ae_codex_model_receipts
                   SET state=:state, qualified_model=:qualified_model,
                       qualified_reasoning_effort=:qualified_reasoning_effort,
                       target_state_sha=:target_state_sha, committed_at=:committed_at, receipt_seal=:receipt_seal
                   WHERE request_id=:request_id AND state='prepared'""",
                dict(receipt, receipt_seal=self._seal(receipt)),
            )
            if updated.rowcount != 1:
                raise ModelCandidateError("conflict")
            conn.execute("COMMIT")
        return receipt

    def _preflight(self, receipt):
        with self.integration._session_lock, self._database() as conn:
            latest = self._read_receipt(conn, receipt["request_id"], receipt["api_session"])
            if latest is None or latest["request_sha"] != receipt["request_sha"]:
                raise ModelCandidateError("conflict")
            if latest["state"] == "committed":
                return latest
            self._require_source(conn, receipt["api_session"], receipt["source_state_sha"])

    def _require_codex_session(self, session_id):
        with self.integration._session_lock:
            self._require_provider(session_id)

    async def execute(self, session_id, request_id, *, recover=False):
        _id(session_id)
        _id(request_id)
        receipt = await run_in_threadpool(self._lookup, session_id, request_id)
        if receipt is None:
            await run_in_threadpool(self._require_codex_session, session_id)
            return None
        if receipt["state"] == "committed":
            return receipt
        if recover:
            return None
        foundation = self.runtime.foundation
        async with foundation.activity_gate.control():
            committed = await run_in_threadpool(self._preflight, receipt)
            if committed is not None:
                return committed
            selection = await foundation.generation.qualify(
                receipt["requested_model"], receipt["requested_reasoning_effort"],
            )
            return await run_in_threadpool(self._commit, receipt, selection)
