"""Legacy canary recovery ingress kept closed by the Native completion ceiling."""

from __future__ import annotations

import os
import re

from fastapi import Request
from fastapi.responses import JSONResponse

from . import codex_completion_ceiling as ceiling


_SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


class CodexCanaryRecoveryAdminError(RuntimeError):
    def __init__(self, category: str, *, status_code: int = 409):
        super().__init__(category)
        self.category = category
        self.status_code = status_code


def _session_id(value: object) -> str:
    if not isinstance(value, str) or _SESSION_ID.fullmatch(value) is None:
        raise CodexCanaryRecoveryAdminError("invalid_canary_request", status_code=400)
    return value


def _require_frozen_generation() -> None:
    if os.environ.get("CODEX_GENERATION_ENABLED", "false") != "false":
        raise CodexCanaryRecoveryAdminError(
            "codex_canary_recovery_requires_disabled_generation",
            status_code=409,
        )


def _arm_existing_completion_recovery(expected_session: str) -> dict[str, object]:
    _require_frozen_generation()
    try:
        ceiling.require_native_automatic_completion()
    except ceiling.NativeAutomaticCompletionBlocked as exc:
        raise CodexCanaryRecoveryAdminError(str(exc)) from None


def _error(exc: CodexCanaryRecoveryAdminError) -> JSONResponse:
    return JSONResponse(
        {"ok": False, "error": exc.category},
        status_code=exc.status_code,
    )


def install(relay_module) -> None:
    if getattr(relay_module, "_CODEX_CANARY_RECOVERY_ADMIN_INSTALLED", False):
        return

    @relay_module.app.post("/provider/canary/{session_id}/recover-existing")
    async def recover_existing(session_id: str, request: Request):
        relay_module.check_auth(request)
        try:
            return _arm_existing_completion_recovery(_session_id(session_id))
        except CodexCanaryRecoveryAdminError as exc:
            return _error(exc)

    relay_module._CODEX_CANARY_RECOVERY_ADMIN_INSTALLED = True
