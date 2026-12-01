"""Explicit ingress policy for API writers with a private-packet HTTP alternative."""

from dataclasses import dataclass
from enum import Enum
import hmac
import json
import sqlite3
from typing import ClassVar

from fastapi import HTTPException
from fastapi.responses import JSONResponse

from .web_session_provider_authority import (
    API_PROVIDER, CODEX_PROVIDER, PROVIDERS, WebSessionProviderAuthorityError, _safe_session_id,
)


class Operation(Enum):
    GLOBAL_CONFIG = "global-config"
    PROVIDER_MODEL = "provider-model"
    PROVIDER_API_CONFIG = "provider-api-config"
    SESSION_CREATE = "session-create"
    SESSION_PATCH = "session-patch"
    SESSION_CONTEXT = "session-context"
    SESSION_DELETE = "session-delete"
    SESSION_FORK = "session-fork"
    VERSION_CREATE = "version-create"
    VERSION_SELECTION = "version-selection"
    VERSION_GROUP_DELETE = "version-group-delete"


_REQUIRED = "gm02_candidate_required"
_UNAVAILABLE = "gm02_authority_unavailable"
_STATUS = {_REQUIRED: 409, _UNAVAILABLE: 503}
_STATE_KEY = "gm02_legacy_api_ingress_fence"
_TOKEN_HEADER = "x-api-loop-internal-token"


class _Rejection(Exception):
    pass


@dataclass(frozen=True)
class LegacyApiIngressFence:
    version: ClassVar[str] = "api-candidate-cutover-v1"
    enabled: bool = False

    def __post_init__(self):
        if type(self.enabled) is not bool:
            raise TypeError("explicit boolean ingress-fence setting required")

    def require_legacy_allowed(self, operation: Operation, provider: str | None = None) -> None:
        if type(operation) is not Operation:
            raise TypeError("fixed ingress operation required")
        if not self.enabled:
            return
        if (operation in (Operation.GLOBAL_CONFIG, Operation.PROVIDER_MODEL, Operation.PROVIDER_API_CONFIG)
                or provider == API_PROVIDER):
            raise _Rejection(_REQUIRED)
        if provider != CODEX_PROVIDER:
            raise _Rejection(_UNAVAILABLE)


_DISABLED = LegacyApiIngressFence()


def install(app, fence: LegacyApiIngressFence) -> None:
    """Install on the serving FastAPI application from trusted setup code."""
    if type(fence) is not LegacyApiIngressFence:
        raise TypeError("explicit LegacyApiIngressFence required")
    setattr(app.state, _STATE_KEY, fence)


def current(request) -> LegacyApiIngressFence:
    state = getattr(request.scope.get("app"), "state", None)
    return getattr(state, _STATE_KEY, _DISABLED)


def _response(category):
    return JSONResponse({"ok": False, "error": category}, status_code=_STATUS[category],
                        headers={"Cache-Control": "no-store"})


def unavailable():
    return _response(_UNAVAILABLE)


def rejection(request, operation, provider=None):
    try:
        current(request).require_legacy_allowed(operation, provider)
    except _Rejection as error:
        return _response(error.args[0])
    return None


def create_rejection(request, body, *, api_only=False):
    if not current(request).enabled:
        return None
    provider = body.get("provider", API_PROVIDER) if isinstance(body, dict) else None
    if api_only and provider == CODEX_PROVIDER:
        # The base loop always writes an API row, even with a provider field.
        provider = API_PROVIDER
    return rejection(request, Operation.SESSION_CREATE, provider)


def _provider(rows, session_id):
    _safe_session_id(session_id)
    found = set()
    provider = None
    if type(rows) is not list:
        raise _Rejection(_UNAVAILABLE)
    for row in rows:
        if type(row) is not dict:
            raise _Rejection(_UNAVAILABLE)
        sid = _safe_session_id(row.get("id"))
        item_provider = row.get("provider")
        if sid in found or type(item_provider) is not str or item_provider not in PROVIDERS:
            raise _Rejection(_UNAVAILABLE)
        found.add(sid)
        if sid == session_id:
            provider = item_provider
    if provider is None:
        raise _Rejection(_UNAVAILABLE)
    return provider


def target_rejection(request, operation, authority, session_id, *, api_only=False):
    """The caller holds the existing session lock for classification and the write."""
    if not current(request).enabled:
        return None
    try:
        provider = _provider(authority.session_rows(), session_id)
        if api_only and provider == CODEX_PROVIDER:
            return unavailable()
        return rejection(request, operation, provider)
    except (WebSessionProviderAuthorityError, HTTPException, OSError, sqlite3.Error, ValueError, TypeError, _Rejection):
        return unavailable()


def readonly_token(token):
    return hmac.new(token.encode("utf-8"), b"gm02x/internal-readonly/v1", "sha256").hexdigest()


def authenticate_read(request, check_internal_auth, token):
    """Authenticate a fixed read projection or keep the original internal admission."""
    # Reuse the ordinary branch for all legacy callers, including older fixtures.
    supplied = request.headers.get(_TOKEN_HEADER, "")
    if token and supplied and hmac.compare_digest(supplied.encode("utf-8"), readonly_token(token).encode("ascii")):
        check_internal_auth(request, expected_token=readonly_token(token))
        if len(request.headers.getlist(_TOKEN_HEADER)) != 1:
            raise HTTPException(status_code=401, detail="unauthorized")
        return True
    check_internal_auth(request)
    return False


def provider_projection(authority, *, provider_aware_create=True):
    try:
        rows = [{"id": row["id"], "provider": row["provider"]} for row in authority.session_rows()]
        return {"sessions": rows, "provider_aware_create": provider_aware_create}
    except (WebSessionProviderAuthorityError, HTTPException, OSError, sqlite3.Error, ValueError, TypeError):
        return unavailable()


def relay_create_rejection(request, body, loop_json):
    blocked = create_rejection(request, body)
    if blocked is not None or not current(request).enabled:
        return blocked
    try:
        state = loop_json("/loop/sessions", read_only=True)
    except (HTTPException, OSError, ValueError, TypeError):
        return unavailable()
    # Some legacy loop entrypoints always create API rows, regardless of the body.
    if type(state) is not dict or state.get("provider_aware_create") is not True:
        return unavailable()
    return None


def relay_target_rejection(request, operation, session_id, loop_json):
    if not current(request).enabled:
        return None
    try:
        state = loop_json("/loop/sessions", read_only=True)
        provider = _provider(state.get("sessions") if type(state) is dict else None, session_id)
        return rejection(request, operation, provider)
    except (WebSessionProviderAuthorityError, HTTPException, OSError, ValueError, TypeError, _Rejection):
        return unavailable()


def proxy_rejection(status, detail):
    """Preserve the fixed loop error body over the existing legacy proxy."""
    if status not in _STATUS.values():
        return None
    try:
        body = json.loads(detail)
    except (TypeError, ValueError, RecursionError):
        return None
    if type(body) is dict and body.keys() == {"ok", "error"} and body["ok"] is False:
        category = body["error"]
        if type(category) is str and _STATUS.get(category) == status:
            return _response(category)
    return None
