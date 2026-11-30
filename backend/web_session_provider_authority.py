"""Durable per-Web-session generation-provider authority for P3.

The api-loop config file is the durable authority for visible Web sessions and for
small deleted-session tombstones. Provider identity is never inferred from UI state.

Safety rules:
- a present provider must be exactly ``api`` or ``codex``;
- missing provider on an ordinary pre-P3 row means ``api``;
- missing provider with durable historical Codex evidence means ``codex``;
- explicit API authority conflicting with Codex history fails closed;
- provider is immutable after session publication;
- deleted session ids are tombstoned and may never silently become ordinary API;
- tombstones retain only id/provider/deleted_at, never chat text or titles;
- UI title/current-window/``pinned`` metadata never determines provider authority.
"""

from __future__ import annotations

import datetime as dt
import re
import uuid
from collections.abc import Callable, Mapping
from typing import Any


API_PROVIDER = "api"
CODEX_PROVIDER = "codex"
PROVIDERS = frozenset({API_PROVIDER, CODEX_PROVIDER})
DELETED_SESSIONS_KEY = "deleted_sessions"
_SAFE_SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,159}$")


class WebSessionProviderAuthorityError(RuntimeError):
    """Fixed, data-free session-authority failure."""

    def __init__(self, category: str):
        super().__init__(category)
        self.category = category

    def __repr__(self) -> str:
        return f"<WebSessionProviderAuthorityError category={self.category!r}>"


def normalize_provider(value: object, *, missing_means_api: bool = False) -> str:
    if value is None and missing_means_api:
        return API_PROVIDER
    if not isinstance(value, str) or value not in PROVIDERS:
        raise WebSessionProviderAuthorityError("web_session_provider_invalid")
    return value


def _safe_session_id(value: object) -> str:
    if not isinstance(value, str) or _SAFE_SESSION_ID.fullmatch(value) is None:
        raise WebSessionProviderAuthorityError("web_session_id_invalid")
    return value


def _safe_title(value: object, fallback: str = "New chat") -> str:
    if value is None:
        value = fallback
    if not isinstance(value, str):
        raise WebSessionProviderAuthorityError("web_session_title_invalid")
    title = value.strip()
    if not title:
        title = fallback
    if len(title) > 120:
        raise WebSessionProviderAuthorityError("web_session_title_invalid")
    return title


def _safe_since_id(value: object) -> int:
    if value is None:
        return 0
    if isinstance(value, bool):
        raise WebSessionProviderAuthorityError("web_session_since_id_invalid")
    if isinstance(value, int):
        result = value
    elif isinstance(value, str) and value.isascii() and value.isdecimal():
        result = int(value, 10)
    else:
        raise WebSessionProviderAuthorityError("web_session_since_id_invalid")
    if result < 0:
        raise WebSessionProviderAuthorityError("web_session_since_id_invalid")
    return result


def _safe_created_at(value: object) -> str:
    if value is None or value == "":
        return ""
    if not isinstance(value, str) or len(value) > 80:
        raise WebSessionProviderAuthorityError("web_session_created_at_invalid")
    return value


def _safe_deleted_at(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > 80:
        raise WebSessionProviderAuthorityError("web_session_tombstone_invalid")
    return value


class WebSessionProviderAuthority:
    """Read/write provider-aware Web sessions through the legacy api-loop config."""

    def __init__(
        self,
        legacy,
        *,
        historical_provider: Callable[[str], str | None] | None = None,
    ) -> None:
        self.legacy = legacy
        self._historical_provider = historical_provider

    def _raw_rows(self, config=None) -> list[Mapping[str, object]]:
        rows = (self.legacy.load_config() if config is None else config).get("sessions")
        if rows is None:
            return []
        if not isinstance(rows, list):
            raise WebSessionProviderAuthorityError("web_session_authority_invalid")
        out: list[Mapping[str, object]] = []
        for item in rows:
            if not isinstance(item, dict):
                raise WebSessionProviderAuthorityError("web_session_authority_invalid")
            out.append(item)
        return out

    def _raw_tombstones(self, config=None) -> list[Mapping[str, object]]:
        rows = (self.legacy.load_config() if config is None else config).get(DELETED_SESSIONS_KEY, [])
        if rows is None:
            return []
        if not isinstance(rows, list):
            raise WebSessionProviderAuthorityError("web_session_tombstone_invalid")
        out: list[Mapping[str, object]] = []
        for item in rows:
            if not isinstance(item, dict) or set(item) != {"id", "provider", "deleted_at"}:
                raise WebSessionProviderAuthorityError("web_session_tombstone_invalid")
            out.append(item)
        return out

    def _historical(self, session_id: str) -> str | None:
        if self._historical_provider is None:
            return None
        historical = self._historical_provider(session_id)
        return normalize_provider(historical) if historical is not None else None

    def normalize_row(self, item: Mapping[str, object]) -> dict[str, Any]:
        if "id" not in item:
            raise WebSessionProviderAuthorityError("web_session_authority_invalid")
        session_id = _safe_session_id(item.get("id"))
        historical = self._historical(session_id)
        if "provider" in item:
            provider = normalize_provider(item.get("provider"))
            if historical is not None and historical != provider:
                raise WebSessionProviderAuthorityError(
                    "web_session_provider_authority_conflict"
                )
        else:
            provider = historical or API_PROVIDER
        return {
            "id": session_id,
            "title": _safe_title(item.get("title")),
            "since_id": _safe_since_id(item.get("since_id")),
            "created_at": _safe_created_at(item.get("created_at")),
            "pinned": bool(item.get("pinned", False)),
            "provider": provider,
        }

    def normalize_tombstone(self, item: Mapping[str, object]) -> dict[str, str]:
        if not isinstance(item, Mapping) or set(item) != {"id", "provider", "deleted_at"}:
            raise WebSessionProviderAuthorityError("web_session_tombstone_invalid")
        session_id = _safe_session_id(item.get("id"))
        provider = normalize_provider(item.get("provider"))
        historical = self._historical(session_id)
        if historical is not None and historical != provider:
            raise WebSessionProviderAuthorityError(
                "web_session_provider_authority_conflict"
            )
        return {
            "id": session_id,
            "provider": provider,
            "deleted_at": _safe_deleted_at(item.get("deleted_at")),
        }

    def tombstones(self, config=None) -> list[dict[str, str]]:
        rows = [self.normalize_tombstone(item) for item in self._raw_tombstones(config)]
        ids = [row["id"] for row in rows]
        if len(ids) != len(set(ids)):
            raise WebSessionProviderAuthorityError("web_session_tombstone_invalid")
        return rows

    def tombstone_for_session(self, session_id: str, config=None) -> dict[str, str] | None:
        if not session_id:
            return None
        session_id = _safe_session_id(session_id)
        matches = [item for item in self.tombstones(config) if item["id"] == session_id]
        if len(matches) > 1:
            raise WebSessionProviderAuthorityError("web_session_tombstone_invalid")
        return matches[0] if matches else None

    def session_rows(self, config=None) -> list[dict[str, Any]]:
        rows = [self.normalize_row(item) for item in self._raw_rows(config)]
        ids = [row["id"] for row in rows]
        if len(ids) != len(set(ids)):
            raise WebSessionProviderAuthorityError("web_session_authority_invalid")
        tombstone_ids = {row["id"] for row in self.tombstones(config)}
        if tombstone_ids.intersection(ids):
            raise WebSessionProviderAuthorityError("web_session_authority_invalid")
        return rows

    def row_for_session(self, session_id: str) -> dict[str, Any] | None:
        if not session_id:
            return None
        session_id = _safe_session_id(session_id)
        matches: list[Mapping[str, object]] = []
        for item in self._raw_rows():
            if item.get("id") == session_id:
                matches.append(item)
        if len(matches) > 1:
            raise WebSessionProviderAuthorityError("web_session_authority_invalid")
        return self.normalize_row(matches[0]) if matches else None

    def provider_for_session(self, session_id: str) -> str:
        """Return provider for live Web rows; deleted ids fail closed forever."""
        if not session_id:
            return API_PROVIDER
        if self.tombstone_for_session(session_id) is not None:
            raise WebSessionProviderAuthorityError("web_session_deleted")
        row = self.row_for_session(session_id)
        return str(row["provider"]) if row is not None else API_PROVIDER

    def active_session_id(self, config=None) -> str:
        cfg = self.legacy.load_config() if config is None else config
        active = str(cfg.get("active_session") or "").strip()
        rows = self.session_rows(config)
        ids = {row["id"] for row in rows}
        if active in ids:
            return active
        return rows[-1]["id"] if rows else ""

    def sessions_public(self, config=None) -> dict[str, Any]:
        return {
            "active_session": self.active_session_id(config),
            "sessions": self.session_rows(config),
        }

    def _require_native_snapshot_path(self, native_path):
        if self._historical_provider is not None and native_path is None:
            raise WebSessionProviderAuthorityError("web_session_provider_authority_unavailable")

    def read_session_metadata_snapshot(self, *, native_path=None, **dependencies):
        from .session_lifecycle_session_snapshot import read_session_metadata_snapshot

        self._require_native_snapshot_path(native_path)
        return read_session_metadata_snapshot(self.legacy.LOOP_CONFIG, scope='web-sessions',
                                              native_path=native_path, **dependencies)

    def save_sessions(
        self,
        rows: list[Mapping[str, object]],
        active: str | None = None,
        *,
        snapshot=None,
        command=None,
        bindings=None,
        metadata_guard=None,
        recover=False,
        native_path=None,
    ):
        if recover is not False or any(value is not None for value in
                                       (snapshot, command, bindings, metadata_guard, native_path)):
            from .session_lifecycle_session_bulk import save_session_metadata

            self._require_native_snapshot_path(native_path)
            return save_session_metadata(self.legacy.LOOP_CONFIG, rows, active, scope='web-sessions',
                                         snapshot=snapshot, command=command, bindings=bindings,
                                         metadata_guard=metadata_guard, recover=recover, native_path=native_path)
        normalized = self._prepare_session_rows(rows, active)
        cfg = self.legacy.load_config()
        self._put_session_rows(cfg, normalized, active)
        self.legacy.save_config(cfg)
        return self.sessions_public()

    def _prepare_session_rows(self, rows, active, config=None):
        normalized = [self.normalize_row(item) for item in rows]
        ids = [row["id"] for row in normalized]
        if len(ids) != len(set(ids)):
            raise WebSessionProviderAuthorityError("web_session_authority_invalid")
        tombstone_ids = {row["id"] for row in self.tombstones(config)}
        if tombstone_ids.intersection(ids):
            raise WebSessionProviderAuthorityError("web_session_authority_invalid")
        if active is not None:
            active = _safe_session_id(active)
            if active not in set(ids):
                raise WebSessionProviderAuthorityError("web_session_active_invalid")
        return normalized

    @staticmethod
    def _put_session_rows(cfg, normalized, active):
        cfg["sessions"] = normalized
        if active is not None:
            cfg["active_session"] = active

    def new_row(
        self,
        *,
        title: str = "New chat",
        since_id: int = 0,
        provider: str = API_PROVIDER,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        provider = normalize_provider(provider)
        sid = session_id or (
            "api-"
            + dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H%M%S")
            + "-"
            + uuid.uuid4().hex[:4]
        )
        sid = _safe_session_id(sid)
        if self.tombstone_for_session(sid) is not None:
            raise WebSessionProviderAuthorityError("web_session_conflict")
        return {
            "id": sid,
            "title": _safe_title(title),
            "since_id": _safe_since_id(since_id),
            "created_at": self.legacy.now_iso(),
            "pinned": False,
            "provider": provider,
        }

    def create_api_session(
        self,
        *,
        title: str = "New chat",
        since_id: int = 0,
        activate: bool = True,
        session_id: str | None = None,
        creation=None,
    ):
        if creation is not None:
            from .session_lifecycle_api_creation import publish_api_session

            return publish_api_session(self.legacy.LOOP_CONFIG, 'web-sessions', creation, title=title,
                                       since_id=since_id, activate=activate, session_id=session_id,
                                       history_required=self._historical_provider is not None,
                                       relay_path=getattr(self.legacy, 'RELAY_DB', None))
        rows = self.session_rows()
        row = self.new_row(
            title=title,
            since_id=since_id,
            provider=API_PROVIDER,
            **({'session_id':session_id} if session_id is not None else {}),
        )
        rows.append(row)
        self.save_sessions(rows, row["id"] if activate else None)
        return row

    def publish_row(self, row: Mapping[str, object], *, activate: bool, creation=None):
        if creation is not None:
            from .session_lifecycle_api_creation import publish_api_session

            return publish_api_session(self.legacy.LOOP_CONFIG, 'web-sessions', creation, row=row, activate=activate,
                                       history_required=self._historical_provider is not None,
                                       relay_path=getattr(self.legacy, 'RELAY_DB', None))
        normalized = self.normalize_row(row)
        rows = self.session_rows()
        if (
            any(item["id"] == normalized["id"] for item in rows)
            or self.tombstone_for_session(normalized["id"]) is not None
        ):
            raise WebSessionProviderAuthorityError("web_session_conflict")
        rows.append(normalized)
        self.save_sessions(rows, normalized["id"] if activate else None)
        return normalized

    def patch_session(
        self,
        session_id: str,
        body: Mapping[str, object],
        *,
        command=None,
        bindings=None,
        recover=False,
    ) -> dict[str, Any]:
        if command is not None or bindings is not None or recover:
            return self._patch_command(session_id, body, command, bindings, recover, 'web-session-patch')
        session_id = _safe_session_id(session_id)
        self._validate_patch_request(session_id, body)
        rows = self.session_rows()
        self._patch_rows(rows, session_id, body)
        return self.save_sessions(rows, session_id if body.get("active") else None)

    def _validate_patch_request(self, session_id, body, config=None):
        if self.tombstone_for_session(session_id, config) is not None:
            raise WebSessionProviderAuthorityError("web_session_deleted")
        if not isinstance(body, dict):
            raise WebSessionProviderAuthorityError("web_session_patch_invalid")
        if "provider" in body:
            raise WebSessionProviderAuthorityError("web_session_provider_immutable")
        if set(body) - {"title", "pinned", "active"}:
            raise WebSessionProviderAuthorityError("web_session_patch_invalid")

    @staticmethod
    def _patch_rows(rows, session_id, body):
        found = False
        for item in rows:
            if item["id"] != session_id:
                continue
            found = True
            if "title" in body:
                item["title"] = _safe_title(body.get("title"), item["title"])
            if "pinned" in body:
                item["pinned"] = bool(body.get("pinned"))
        if not found:
            raise WebSessionProviderAuthorityError("web_session_not_found")

    def _patch_command(self, session_id, body, command, bindings, recover, action):
        from .deployment_config import validate_loop_config_payload
        from .session_lifecycle_codec import check
        from .session_lifecycle_command_bindings import ConfigCommandBindings

        check(type(bindings) is ConfigCommandBindings, 'explicit config bindings required')
        session_id = _safe_session_id(session_id)
        render_mvp = bool(getattr(self.legacy, 'RENDER_TELEGRAM_MVP', False))

        def validate(cfg, provider, parameters):
            self._validate_patch_request(session_id, parameters, cfg)
            row = next((row for row in self.session_rows(cfg) if row['id'] == session_id), None)
            if row is None:
                raise WebSessionProviderAuthorityError('web_session_not_found')
            if row['provider'] != provider:
                raise WebSessionProviderAuthorityError('web_session_provider_authority_conflict')

        def transform(cfg, parameters, provider, context):
            rows = self.session_rows(cfg)
            self._patch_rows(rows, session_id, parameters)
            active = session_id if parameters.get('active') else None
            self._put_session_rows(cfg, self._prepare_session_rows(rows, active, cfg), active)
            validate_loop_config_payload(cfg, render_mvp=render_mvp)
            return cfg, self.sessions_public(cfg)

        return bindings.run(command, action=action, target=session_id, provider=None, body=body,
                            policy=f'web-session-v1:{"render" if render_mvp else "local"}',
                            path=self.legacy.LOOP_CONFIG, transform=transform, validate=validate,
                            context=lambda: None, recover=recover)
