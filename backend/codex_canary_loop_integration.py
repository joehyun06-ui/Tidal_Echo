"""Opt-in api-loop integration controller for explicit Codex Web sessions.

P3-A makes the durable Web-session record the provider authority. Existing rows
without a provider field remain API unless the durable Codex generation store proves
that exact session was previously Codex. Codex dispatch requires both Codex Web
authority and an active durable Codex pin; disagreement fails closed.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from collections.abc import Mapping
from threading import RLock

from . import web_session_provider_authority
from .codex_account_control_facade import CodexAccountFacadeError
from .codex_app_server_control import CodexControlError
from .codex_canary_controller import CodexCanaryControllerError


class CodexCanaryLoopIntegrationError(RuntimeError):
    def __init__(self, category: str, *, status_code: int = 409):
        super().__init__(category)
        self.category = category
        self.status_code = status_code


class LegacyControlAdapter:
    """Translate shared P1 facade errors back to the existing api-loop contract."""

    def __init__(self, control) -> None:
        self._control = control

    async def _call(self, name: str):
        try:
            return await getattr(self._control, name)()
        except CodexAccountFacadeError as exc:
            raise CodexControlError(exc.category) from None

    async def status(self):
        return await self._call("status")

    async def models(self):
        return await self._call("models")

    async def usage(self):
        return await self._call("usage")

    async def login_start(self):
        return await self._call("login_start")

    async def login_cancel(self):
        return await self._call("login_cancel")

    async def logout(self):
        return await self._call("logout")

    async def close(self) -> None:
        # The parent CodexGenerationRuntime owns and closes the one shared process.
        return None


def build_completion_callback(legacy):
    async def completion_callback(job: Mapping[str, object], text: str, usage):
        payload = {
            "type": "reply",
            "text": text,
            "channel": "web",
            "source": "codex_generation",
            "provider": "codex",
            "api_session": str(job["api_session"]),
            "reply_to": str(job["canonical_message_id"]),
            "generation_id": str(job["generation_id"]),
            "stream_id": str(job["generation_id"]),
            "finish_reason": "interrupted" if job.get("error_category") == "codex_turn_interrupted" else "completed",
            "client_message_id": str(job["client_message_id"]),
            "codex_callback_identity": str(job["callback_identity"]),
        }
        payload["turn_timing"] = {k: job.get(k) for k in ("model", "created_at", "updated_at")}
        if usage:
            payload["usage"] = dict(usage)
        ok, body, uncertain = await legacy.relay_out(payload)
        if not ok:
            category = "codex_callback_uncertain" if uncertain else "codex_callback_failed"
            raise CodexCanaryLoopIntegrationError(category, status_code=504 if uncertain else 502)
        if not isinstance(body, dict):
            raise CodexCanaryLoopIntegrationError("codex_callback_invalid", status_code=502)
        message_id = body.get("id")
        if isinstance(message_id, bool) or not isinstance(message_id, int) or message_id <= 0:
            raise CodexCanaryLoopIntegrationError("codex_callback_invalid", status_code=502)
        return message_id

    return completion_callback


def _authority_status(category: str) -> int:
    if category in {
        "web_session_provider_invalid",
        "web_session_id_invalid",
        "web_session_title_invalid",
        "web_session_since_id_invalid",
        "web_session_created_at_invalid",
        "web_session_patch_invalid",
    }:
        return 400
    if category == "web_session_not_found":
        return 404
    if category == "web_session_deleted":
        return 410
    if category in {"web_session_provider_immutable", "web_session_conflict"}:
        return 409
    return 503


class CodexCanaryLoopIntegration:
    def __init__(self, legacy, runtime) -> None:
        self.legacy = legacy
        self.runtime = runtime
        self._session_lock = RLock()
        historical = getattr(self.runtime.controller, "historical_provider", None)

        def historical_provider(session_id: str) -> str | None:
            if not callable(historical):
                return None
            try:
                return historical(session_id)
            except CodexCanaryControllerError:
                raise web_session_provider_authority.WebSessionProviderAuthorityError(
                    "web_session_provider_authority_unavailable"
                ) from None

        self.session_authority = web_session_provider_authority.WebSessionProviderAuthority(
            legacy,
            historical_provider=historical_provider,
        )
        self._original_create_session = legacy.create_session
        self._original_patch_session = legacy.patch_session
        self._original_save_sessions = legacy.save_sessions
        self._original_session_rows = legacy.session_rows
        self._original_active_session_id = legacy.active_session_id
        self._original_sessions_public = legacy.sessions_public

    def _authority_call(self, operation, *args, **kwargs):
        try:
            return operation(*args, **kwargs)
        except web_session_provider_authority.WebSessionProviderAuthorityError as exc:
            raise CodexCanaryLoopIntegrationError(
                exc.category,
                status_code=_authority_status(exc.category),
            ) from None

    def install_legacy_globals(self) -> None:
        """Use shared P1 control plus provider-aware serialized session mutations."""
        self.legacy.CODEX_CONTROL = LegacyControlAdapter(self.runtime.control)
        if getattr(self.legacy, "_CODEX_CANARY_SESSION_LOCK_INSTALLED", False):
            return

        def session_rows():
            with self._session_lock:
                return self._authority_call(self.session_authority.session_rows)

        def active_session_id():
            with self._session_lock:
                return self._authority_call(self.session_authority.active_session_id)

        def sessions_public():
            with self._session_lock:
                return self._authority_call(self.session_authority.sessions_public)

        def create_session(
            title="New chat",
            since_id=0,
            activate=True,
            provider=web_session_provider_authority.API_PROVIDER,
            *, coordinated=None, session_id=None, created_at=None, request_id=None, access=None,
            expected_generation=None, expected_snapshot_sha=None, recover=False,
        ):
            if provider != web_session_provider_authority.API_PROVIDER:
                raise CodexCanaryLoopIntegrationError(
                    "web_session_provider_requires_async_creation",
                    status_code=409,
                )
            with self._session_lock:
                if (coordinated is not None or session_id is not None or created_at is not None
                        or request_id is not None or access is not None or expected_generation is not None
                        or expected_snapshot_sha is not None or recover is not False):
                    if coordinated is None:
                        raise CodexCanaryLoopIntegrationError('web_session_coordination_required',status_code=409)
                    coordinated.assert_session_lock(self._session_lock)
                    return self._authority_call(self.session_authority.create_api_session,
                        title=title,since_id=since_id,activate=activate,session_id=session_id,
                        coordinated=coordinated,created_at=created_at,request_id=request_id,access=access,
                        expected_generation=expected_generation,expected_snapshot_sha=expected_snapshot_sha,recover=recover)
                return self._authority_call(
                    self.session_authority.create_api_session,
                    title=title,
                    since_id=since_id,
                    activate=activate,
                )

        def patch_session(session_id, body, *, coordinated=None, request_id=None, access=None):
            with self._session_lock:
                if coordinated is not None:
                    coordinated.assert_session_lock(self._session_lock)
                    return self._authority_call(
                        self.session_authority.patch_session, session_id, body,
                        coordinated=coordinated, request_id=request_id, access=access,
                    )
                return self._authority_call(
                    self.session_authority.patch_session,
                    session_id,
                    body,
                )

        def save_sessions(rows, active=None, *, coordinated=None, request_id=None, access=None,
                          expected_generation=None, expected_snapshot_sha=None, recover=False):
            with self._session_lock:
                if (coordinated is not None or request_id is not None or access is not None
                        or expected_generation is not None or expected_snapshot_sha is not None or recover is not False):
                    if coordinated is not None: coordinated.assert_session_lock(self._session_lock)
                    return self._authority_call(self.session_authority.save_sessions, rows, active,
                        coordinated=coordinated, request_id=request_id, access=access,
                        expected_generation=expected_generation, expected_snapshot_sha=expected_snapshot_sha, recover=recover)
                return self._authority_call(
                    self.session_authority.save_sessions,
                    rows,
                    active,
                )

        self.legacy.session_rows = session_rows
        self.legacy.active_session_id = active_session_id
        self.legacy.sessions_public = sessions_public
        self.legacy.create_session = create_session
        self.legacy.patch_session = patch_session
        self.legacy.save_sessions = save_sessions
        self.legacy._CODEX_CANARY_SESSION_LOCK_INSTALLED = True

    def _continuity_status(self, *, msg_id: int, text: str) -> str:
        if not self.legacy.TRANSIENT_CONTINUITY_ENABLED:
            return "empty"
        try:
            derived = self.legacy.continuity_context.derive_continuity_context(
                self.legacy.RELAY_DB,
                msg_id,
                text,
            )
        except Exception:
            self.legacy._log_continuity_context("unavailable")
            return "unavailable"
        if derived.developer_message is None:
            self.legacy._log_continuity_context(
                "empty",
                current_channel=derived.current_channel,
            )
            return "empty"
        self.legacy._log_continuity_context(
            "applied",
            current_channel=derived.current_channel,
            item_count=len(derived.items),
            total_chars=derived.total_chars,
        )
        return "applied"

    async def _legacy_ingest(self, body: Mapping[str, object]):
        api_runtime = getattr(self, "api_generations", None)
        if api_runtime is not None and not body.get("dry") and not body.get("channel"):
            sid = str(body.get("session_id") or body.get("api_session") or "")
            mid = body.get("id")
            if isinstance(mid, int) and not isinstance(mid, bool) and api_runtime.store.get(sid, mid):
                return await api_runtime.ingest(body)
        text = str(body.get("text") or body.get("message") or "").strip()
        if not text:
            raise CodexCanaryLoopIntegrationError("empty text", status_code=400)
        msg_id = body.get("id")
        try:
            before_id = int(msg_id) if msg_id is not None else None
        except Exception:
            before_id = None
        session_id = str(
            body.get("session_id")
            or body.get("api_session")
            or self.legacy.active_session_id()
            or ""
        ).strip()
        return await self.legacy.handle_ingest(
            text,
            before_id,
            session_id,
            dry=bool(body.get("dry")),
            stream_id=str(body.get("stream_id") or "").strip(),
            generation_id=str(body.get("generation_id") or "").strip(),
            reply_to=str(body.get("reply_to") or "").strip(),
            channel=str(body.get("channel") or "").strip(),
            channel_account=str(body.get("channel_account") or "").strip(),
            channel_conversation=str(body.get("channel_conversation") or "").strip(),
        )

    def provider_for_session(self, session_id: str) -> str:
        with self._session_lock:
            return self._authority_call(
                self.session_authority.provider_for_session,
                session_id,
            )

    async def handle_ingest(self, body: Mapping[str, object]):
        if not isinstance(body, dict):
            raise CodexCanaryLoopIntegrationError("invalid body", status_code=400)
        text = str(body.get("text") or body.get("message") or "").strip()
        if not text and (not body.get("id") or getattr(self.runtime.controller, "upload_dir", None) is None):
            raise CodexCanaryLoopIntegrationError("empty text", status_code=400)
        session_id = str(
            body.get("session_id")
            or body.get("api_session")
            or self.legacy.active_session_id()
            or ""
        ).strip()
        provider = self.provider_for_session(session_id)
        if provider == web_session_provider_authority.API_PROVIDER:
            # Preserve the generation-off transport boundary: an API-authority
            # session must not even touch the Codex generation store while the
            # generation gate is closed.
            if self.runtime.generation_enabled:
                pinned = bool(session_id and self.runtime.controller.is_pinned(session_id))
                if pinned:
                    raise CodexCanaryLoopIntegrationError(
                        "web_session_provider_authority_mismatch",
                        status_code=409,
                    )
            return await self._legacy_ingest(body)
        if provider != web_session_provider_authority.CODEX_PROVIDER:
            raise CodexCanaryLoopIntegrationError(
                "web_session_provider_invalid",
                status_code=503,
            )
        # A Codex-authority session freezes before any pin lookup. This keeps
        # generation OFF from creating or opening a Codex generation database.
        if not self.runtime.generation_enabled:
            raise CodexCanaryLoopIntegrationError(
                "codex_generation_disabled",
                status_code=503,
            )
        pinned = bool(session_id and self.runtime.controller.is_pinned(session_id))
        if not pinned:
            raise CodexCanaryLoopIntegrationError(
                "web_session_provider_authority_mismatch",
                status_code=409,
            )
        if bool(body.get("dry")):
            raise CodexCanaryLoopIntegrationError("codex_canary_dry_unsupported", status_code=409)
        msg_id = body.get("id")
        if isinstance(msg_id, bool):
            raise CodexCanaryLoopIntegrationError("codex_canary_message_invalid", status_code=409)
        try:
            canonical_message_id = int(msg_id)
        except (TypeError, ValueError):
            raise CodexCanaryLoopIntegrationError("codex_canary_message_invalid", status_code=409) from None
        if canonical_message_id <= 0:
            raise CodexCanaryLoopIntegrationError("codex_canary_message_invalid", status_code=409)
        continuity_status = self._continuity_status(
            msg_id=canonical_message_id,
            text=text,
        )
        try:
            accepted = self.runtime.controller.admit_if_pinned(
                canonical_message_id=canonical_message_id,
                api_session=session_id,
                ingress_text=text,
                continuity_status=continuity_status,
            )
        except CodexCanaryControllerError as exc:
            raise CodexCanaryLoopIntegrationError(exc.category, status_code=409) from None
        if accepted is None:
            raise CodexCanaryLoopIntegrationError(
                "web_session_provider_authority_mismatch",
                status_code=409,
            )
        return {
            "ok": True,
            "queued": True,
            "provider": "codex",
            "generation_provider": "codex",
            "generation_id": accepted["generation_id"],
            "api_session": accepted["api_session"],
            "canonical_message_id": accepted["canonical_message_id"],
            "status": accepted["status"],
        }

    async def create_web_session(
        self,
        *,
        provider: str,
        title: str = "New chat",
        since_id: int = 0,
        activate: bool = True,
        session_id: str | None = None,
        coordinated=None, created_at=None, request_id=None, access=None,
        expected_generation=None, expected_snapshot_sha=None, recover=False,
    ) -> Mapping[str, object]:
        try:
            provider = web_session_provider_authority.normalize_provider(provider)
        except web_session_provider_authority.WebSessionProviderAuthorityError as exc:
            raise CodexCanaryLoopIntegrationError(
                exc.category,
                status_code=_authority_status(exc.category),
            ) from None
        if coordinated is not None:
            if provider != web_session_provider_authority.API_PROVIDER:
                raise CodexCanaryLoopIntegrationError('coordination_native_creation_unsupported',status_code=409)
            with self._session_lock:
                coordinated.assert_session_lock(self._session_lock)
                return self._authority_call(self.session_authority.create_api_session,
                    title=title,since_id=since_id,activate=activate,session_id=session_id,
                    coordinated=coordinated,created_at=created_at,request_id=request_id,access=access,
                    expected_generation=expected_generation,expected_snapshot_sha=expected_snapshot_sha,recover=recover)
        if (created_at is not None or request_id is not None or access is not None
                or expected_generation is not None or expected_snapshot_sha is not None or recover is not False):
            raise CodexCanaryLoopIntegrationError('web_session_coordination_required',status_code=409)
        if provider == web_session_provider_authority.API_PROVIDER:
            with self._session_lock:
                return self._authority_call(
                    self.session_authority.create_api_session,
                    title=title,
                    since_id=since_id,
                    activate=activate,
                    **({'session_id':session_id} if session_id is not None else {}),
                )
        if not self.runtime.generation_enabled:
            raise CodexCanaryLoopIntegrationError("codex_generation_disabled", status_code=503)
        sid = session_id or (
            "api-"
            + dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H%M%S")
            + "-"
            + uuid.uuid4().hex[:4]
        )
        try:
            if session_id is not None and self.session_authority.row_for_session(sid):
                raise web_session_provider_authority.WebSessionProviderAuthorityError('web_session_conflict')
            row = self.session_authority.new_row(
                title=title,
                since_id=since_id,
                provider=web_session_provider_authority.CODEX_PROVIDER,
                session_id=sid,
            )
        except web_session_provider_authority.WebSessionProviderAuthorityError as exc:
            raise CodexCanaryLoopIntegrationError(
                exc.category,
                status_code=_authority_status(exc.category),
            ) from None
        try:
            await self.runtime.controller.pin_session(sid)
        except CodexCanaryControllerError as exc:
            raise CodexCanaryLoopIntegrationError(exc.category, status_code=503) from None
        try:
            with self._session_lock:
                return self._authority_call(
                    self.session_authority.publish_row,
                    row,
                    activate=activate,
                )
        except Exception:
            try:
                self.runtime.controller.retire_session(sid)
            except Exception:
                pass
            raise

    async def create_canary_session(self, *, title: str = "Codex canary") -> Mapping[str, object]:
        return await self.create_web_session(
            provider=web_session_provider_authority.CODEX_PROVIDER,
            title=title,
            since_id=0,
            activate=False,
        )

    def patch_web_session(
        self,
        session_id: str,
        body: Mapping[str, object],
    ) -> Mapping[str, object]:
        with self._session_lock:
            return self._authority_call(
                self.session_authority.patch_session,
                session_id,
                body,
            )

    def sessions_public(self) -> Mapping[str, object]:
        with self._session_lock:
            return self._authority_call(self.session_authority.sessions_public)

    def retire_canary_session(self, api_session: str) -> Mapping[str, object]:
        try:
            return self.runtime.controller.retire_session(api_session)
        except CodexCanaryControllerError as exc:
            raise CodexCanaryLoopIntegrationError(exc.category, status_code=409) from None
