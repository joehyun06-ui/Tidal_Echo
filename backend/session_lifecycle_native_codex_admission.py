"""Opt-in admission of already durable Web input into the native Codex job store."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3

from . import codex_canary_ingress
from . import codex_generation_store as store
from .codex_canary_controller import CodexCanaryController, CodexCanaryControllerError, _stable_ids


COMMITTED = "committed"


def _session_id(api_session):
    return store._safe_id(api_session, "codex_canary_session_invalid")


def _project_job(job, api_session, mid, *, expected_digest=None):
    generation_id, client_id, callback_id = _stable_ids(mid)
    if (job["canonical_message_id"], job["api_session"], job["generation_id"],
            job["client_message_id"], job["callback_identity"]) != (
                mid, api_session, generation_id, client_id, callback_id,
            ):
        raise CodexCanaryControllerError("codex_generation_job_conflict")
    digest = store._safe_digest(job["input_digest"])
    if expected_digest is not None and digest != expected_digest:
        raise CodexCanaryControllerError("codex_generation_job_conflict")
    try:
        created = datetime.fromisoformat(job["created_at"])
        if created.utcoffset() != timedelta(0) or job["status"] not in store.JOB_STATUSES:
            raise ValueError
    except (ValueError, TypeError):
        raise CodexCanaryControllerError("codex_generation_job_conflict") from None
    return {
        "ok": True,
        "provider": "codex",
        "generation_provider": "codex",
        "admission_state": COMMITTED,
        "generation_id": generation_id,
        "client_message_id": client_id,
        "callback_identity": callback_id,
        "api_session": api_session,
        "canonical_message_id": mid,
        "current_status": job["status"],
    }


@dataclass(frozen=True)
class CodexGenerationAdmissionCoordinator:
    integration: object = field(repr=False)
    store_path: Path = field(init=False)
    relay_db: Path = field(init=False)
    _controller: CodexCanaryController = field(init=False, repr=False)

    def __post_init__(self):
        runtime = self.integration.runtime
        controller = runtime.controller
        if not isinstance(controller, CodexCanaryController) or not callable(self.integration.provider_for_session):
            raise TypeError("explicit Codex admission authority required")
        native = store._validate_path(controller.store_path)
        relay = store._validate_path(controller.relay_db)
        if (native.resolve() == relay.resolve()
                or native != Path(runtime.config.store_path)
                or relay != Path(self.integration.legacy.RELAY_DB)):
            raise ValueError("Codex admission store mismatch")
        object.__setattr__(self, "_controller", controller)
        object.__setattr__(self, "store_path", native)
        object.__setattr__(self, "relay_db", relay)

    def _check_binding(self):
        runtime = self.integration.runtime
        if (runtime.controller is not self._controller or self._controller.store_path != self.store_path
                or Path(runtime.config.store_path) != self.store_path
                or self._controller.relay_db != self.relay_db
                or Path(self.integration.legacy.RELAY_DB) != self.relay_db):
            raise CodexCanaryControllerError("codex_generation_store_unavailable")

    def admit(self, *, api_session, canonical_message_id, ingress_text, continuity_status):
        mid = canonical_message_id
        try:
            self._check_binding()
            _session_id(api_session)
            generation_id, client_id, callback_id = _stable_ids(mid)
            if not self.integration.runtime.generation_enabled:
                raise CodexCanaryControllerError("codex_generation_disabled")
            with self.integration._session_lock:
                if self.integration.provider_for_session(api_session) != "codex":
                    raise CodexCanaryControllerError("web_session_provider_authority_mismatch")
                codex_canary_ingress.require_continuity_empty(continuity_status)
                job = store.get_job_by_canonical_message_readonly(self.store_path, mid)
                if job is not None:
                    _project_job(job, api_session, mid)
                digest = self._controller._canonical_input_digest(mid, api_session, ingress_text)
                if job is not None:
                    return _project_job(job, api_session, mid, expected_digest=digest)
                session = store.get_session_readonly(self.store_path, api_session)
                if not session or session["provider"] != "codex" or session["status"] != "active":
                    raise CodexCanaryControllerError("codex_generation_session_not_pinned")
                job = store.enqueue_job(
                    self.store_path, api_session=api_session, canonical_message_id=mid, input_digest=digest,
                    generation_id=generation_id, client_message_id=client_id, callback_identity=callback_id,
                )
                return _project_job(job, api_session, mid, expected_digest=digest)
        except (codex_canary_ingress.CodexCanaryIngressError, store.CodexGenerationStoreError) as exc:
            raise CodexCanaryControllerError(exc.category) from None
        except (OSError, sqlite3.Error, OverflowError):
            raise CodexCanaryControllerError("codex_generation_store_unavailable") from None

    def recover(self, *, api_session, canonical_message_id):
        """Project the native receipt without loading relay input or taking a lease."""
        mid = canonical_message_id
        try:
            self._check_binding()
            _session_id(api_session)
            job = store.get_job_by_canonical_message_readonly(self.store_path, mid)
            if job is None:
                return {"ok": True, "admission_state": "absent",
                        "api_session": api_session, "canonical_message_id": mid}
            return _project_job(job, api_session, mid)
        except store.CodexGenerationStoreError as exc:
            raise CodexCanaryControllerError(exc.category) from None
        except (OSError, sqlite3.Error, OverflowError):
            raise CodexCanaryControllerError("codex_generation_store_unavailable") from None


def install(integration, coordinator):
    if type(coordinator) is not CodexGenerationAdmissionCoordinator or coordinator.integration is not integration:
        raise TypeError("explicit CodexGenerationAdmissionCoordinator for the installed integration required")
    coordinator._check_binding()
    coordinator._controller.admission_coordinator = coordinator
