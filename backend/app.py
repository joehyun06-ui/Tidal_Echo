#!/usr/bin/env python3
"""
companion relay backend — a private 1:1 message channel between a person and
their AI companion (an AI running locally as a Claude Code "channel" plugin).

Two ends, one shared secret:
  - AI side   (local CC channel plugin):  POST /channel/out  ·  SSE GET /channel/in
  - Human side (phone PWA):               POST /app/send     ·  SSE GET /app/stream  ·  GET /app/history

No framework magic: messages land in sqlite and fan out to SSE subscribers via
one asyncio.Queue per connection. A single shared Bearer secret guards every
endpoint (single user). The secret may travel in the Authorization header *or*
as a ?token= query param — because the browser's native EventSource cannot set
custom headers.

Everything personal — names, secrets, domain, paths — comes from environment
variables (see .env.example). Nothing identifying is hard-coded.
"""

import asyncio
import hashlib
import mimetypes
import hmac
import json
import os
import re
import secrets
import subprocess
import sys
import sqlite3
import urllib.error
import urllib.request
import urllib.parse
import signal
from contextlib import asynccontextmanager, closing
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
import httpx

try:
    from . import (
        channel_store,
        deployment_config,
        kelivo_service,
        push_privacy,
        lockscreen,
        homecoming,
        memory_candidate_decision_composition,
        memory_candidate_decision_ledger,
        memory_candidate_review,
        memory_candidate_review_composition,
        memory_context_integration,
        memory_explicit_actions,
        memory_formation,
        memory_formation_extractor,
        memory_formation_integration,
        memory_runtime,
        telegram_integration,
    )
    from .telegram_integration import LoopDispatchError, TelegramConfig, TelegramWorker, validate_update
except ImportError:  # support `python backend/app.py`
    import channel_store
    import deployment_config
    import kelivo_service
    import push_privacy
    import lockscreen
    import homecoming
    import memory_candidate_decision_composition
    import memory_candidate_decision_ledger
    import memory_candidate_review
    import memory_candidate_review_composition
    import memory_context_integration
    import memory_explicit_actions
    import memory_formation
    import memory_formation_extractor
    import memory_formation_integration
    import memory_runtime
    import telegram_integration
    from telegram_integration import LoopDispatchError, TelegramConfig, TelegramWorker, validate_update

try:
    from pywebpush import webpush, WebPushException
except Exception:  # a missing lib must not stop the relay from starting
    webpush = None
    class WebPushException(Exception):
        pass


# --- identity (parameterized — set these to your own names) ----------------
AI_NAME = os.environ.get("RELAY_AI_NAME", "晏川")        # AI companion's display name (push title, narration)
HUMAN_NAME = os.environ.get("RELAY_HUMAN_NAME", "对方")   # how the AI is told about you in voice/call narration

# --- core config / secrets (all from env) ----------------------------------
SECRET = os.environ.get("RELAY_SECRET", "")
DB_PATH = os.environ.get("RELAY_DB", str(Path(__file__).parent / "relay.db"))
PORT = deployment_config.parse_port(os.environ.get("RELAY_PORT", "3011"), "invalid_relay_port")
UPLOAD_DIR = Path(os.environ.get("RELAY_UPLOAD_DIR", str(Path(__file__).parent / "uploads")))
PUBLIC_PREFIX = os.environ.get("RELAY_PUBLIC_PREFIX", "/relay").rstrip("/")
APP_PATH = os.environ.get("RELAY_APP_PATH", "/")  # where a push-notification tap opens the PWA
from backend.cors_config import allowed_origins
ALLOW_ORIGINS = allowed_origins()
MAX_UPLOAD_BYTES = int(os.environ.get("RELAY_MAX_UPLOAD_BYTES", str(10 * 1024 * 1024)))
VOICE_MAX_BYTES = int(os.environ.get("RELAY_VOICE_MAX_BYTES", str(8 * 1024 * 1024)))
VOICE_TRANSCRIBE_CMD = os.environ.get("RELAY_VOICE_TRANSCRIBE_CMD", "")

# --- MiniMax TTS (optional — leave keys blank to disable spoken replies) ----
MINIMAX_API_BASE = os.environ.get("MINIMAX_API_BASE", "https://api.minimaxi.com")
MINIMAX_API_KEY = os.environ.get("MINIMAX_API_KEY", "")
MINIMAX_GROUP_ID = os.environ.get("MINIMAX_GROUP_ID", "")
MINIMAX_MODEL = os.environ.get("MINIMAX_MODEL", "speech-02-hd")
MINIMAX_VOICE_ZH = os.environ.get("MINIMAX_VOICE_ZH", "")
MINIMAX_TTS_TIMEOUT = float(os.environ.get("MINIMAX_TTS_TIMEOUT", "30"))

# --- Web Push (VAPID, optional) — push unread replies to the PWA lock screen
VAPID_PUBLIC_KEY = os.environ.get("VAPID_PUBLIC_KEY", "")
VAPID_PRIVATE_PEM = os.environ.get("VAPID_PRIVATE_PEM", "")   # PEM file path OR inline PEM text
VAPID_SUBJECT = os.environ.get("VAPID_SUBJECT", "mailto:admin@example.com")
PUSH_PREVIEW_CHARS = int(os.environ.get("RELAY_PUSH_PREVIEW_CHARS", "120"))

# --- presence tuning (seconds) ---------------------------------------------
PRESENCE_ONLINE_SEC = int(os.environ.get("RELAY_PRESENCE_ONLINE_SEC", "180"))
PRESENCE_RECENT_SEC = int(os.environ.get("RELAY_PRESENCE_RECENT_SEC", "1800"))

# --- Optional server-side API loop -----------------------------------------
# "desktop" keeps the original Claude Code channel path. "loop" forwards new
# human messages to a local HTTP loop, which replies through /channel/out.
BRAIN_FILE = Path(os.environ.get("RELAY_BRAIN_FILE", str(Path(__file__).parent / "brain_target")))
LOOP_INGEST_URL = os.environ.get("RELAY_LOOP_INGEST_URL", "http://127.0.0.1:3020/loop/ingest")
STREAM_DRAFT_TTL = int(os.environ.get("RELAY_STREAM_DRAFT_TTL", "600"))
API_LOOP_EXPECTED_NONCE = os.environ.get("API_LOOP_EXPECTED_NONCE", "")
API_LOOP_INTERNAL_TOKEN = os.environ.get("API_LOOP_INTERNAL_TOKEN", "")
try:
    LOOP_TARGET_REQUESTED = (
        os.environ.get("RELAY_BRAIN_TARGET", "").strip() == "loop"
        or BRAIN_FILE.read_text(encoding="utf-8").strip() == "loop"
    )
except OSError:
    LOOP_TARGET_REQUESTED = False
try:
    TELEGRAM = TelegramConfig.from_env()
    DEPLOYMENT = deployment_config.load_deployment_config(TELEGRAM)
    if DEPLOYMENT.render_telegram_mvp and not API_LOOP_EXPECTED_NONCE:
        raise deployment_config.DeploymentConfigError("api_loop_expected_nonce_missing")
    if (
        LOOP_TARGET_REQUESTED or DEPLOYMENT.render_telegram_mvp
        or DEPLOYMENT.kelivo.enabled or DEPLOYMENT.operit_share.enabled
    ) and len(API_LOOP_INTERNAL_TOKEN) < 32:
        raise deployment_config.DeploymentConfigError("api_loop_internal_token_missing")
    deployment_config.prepare_persistent_paths(DEPLOYMENT)
    deployment_config.initialize_brain_target(DEPLOYMENT)
except deployment_config.DeploymentConfigError as exc:
    raise SystemExit(f"invalid deployment configuration: {exc.category}") from None
except OSError:
    raise SystemExit("invalid deployment configuration: brain_target_initialization_failed") from None
LOOP_MODEL_TOTAL_TIMEOUT_SECONDS = DEPLOYMENT.timeouts.model_total
LOOP_CALLBACK_TIMEOUT_SECONDS = DEPLOYMENT.timeouts.callback
LOOP_TIMEOUT_SAFETY_MARGIN_SECONDS = DEPLOYMENT.timeouts.safety_margin
LOOP_DISPATCH_TIMEOUT_SECONDS = DEPLOYMENT.timeouts.dispatch
validate_loop_timeouts = deployment_config.validate_loop_timeouts
KELIVO_PERSONA, KELIVO_PERSONA_SOURCE = deployment_config.load_server_persona()
MEMORY_SERVICE = memory_runtime.bootstrap_memory_read_service_from_environment(
    TELEGRAM
)
MEMORY_PRIVILEGED_RUNTIME = None
MEMORY_CANDIDATE_PERSISTENCE = None
MEMORY_CANDIDATE_PERSISTENCE_ERROR = ""
MEMORY_CANDIDATE_REVIEW_SERVICE = None
MEMORY_CANDIDATE_REVIEW_OPERATOR = None
MEMORY_CANDIDATE_REVIEW_MCP = None
MEMORY_CANDIDATE_REVIEW_ERROR = ""
MEMORY_CANDIDATE_DECISION_SERVICE = None
MEMORY_CANDIDATE_DECISION_OPERATOR = None
MEMORY_CANDIDATE_DECISION_MCP = None
MEMORY_CANDIDATE_DECISION_ERROR = None
MEMORY_EXPLICIT_ENTRY_SERVICES = None
MEMORY_EXPLICIT_ENTRY_ERROR = ""
MEMORY_STARTUP_ERROR = ""
CORE_STARTUP_ERROR = ""

if not SECRET:
    raise SystemExit("RELAY_SECRET is required (set it in the systemd EnvironmentFile)")


# ---------------------------------------------------------------------------
# storage
# ---------------------------------------------------------------------------

def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(
        DB_PATH, timeout=DEPLOYMENT.sqlite_busy_timeout_seconds,
        factory=channel_store.ClosingConnection,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(f"PRAGMA busy_timeout = {max(1, int(DEPLOYMENT.sqlite_busy_timeout_seconds * 1000))}")
    return conn


_MEMORY_PRIVILEGED_STARTUP_CATEGORIES = frozenset({
    "feature_disabled",
    "memory_configuration_invalid",
    "memory_explicit_entry_invalid",
    "memory_fingerprint_hmac_secret_invalid",
    "memory_fingerprint_hmac_secret_missing",
    "memory_fingerprint_hmac_secret_must_be_distinct",
    "memory_fingerprint_key_id_invalid",
    "memory_fingerprint_key_id_missing",
    "memory_fingerprint_profile_mismatch",
    "memory_runtime_already_initialized",
    "memory_schema_invalid",
    "runtime_authority_invalid",
})


def _safe_memory_startup_category(error: object, fallback: str) -> str:
    category = error if type(error) is str else getattr(error, "category", "")
    return (
        category
        if type(category) is str
        and category in _MEMORY_PRIVILEGED_STARTUP_CATEGORIES
        else fallback
    )


_MEMORY_CANDIDATE_REVIEW_CATEGORIES = frozenset({
    "candidate_review_disabled",
    "candidate_review_configuration_invalid",
    "candidate_review_schema_invalid",
    "candidate_review_profile_mismatch",
    "candidate_review_state_invalid",
    "candidate_unreviewable",
    "candidate_not_found",
    "invalid_candidate_key",
    "invalid_candidate_kind",
    "invalid_candidate_limit",
    "invalid_candidate_cursor",
    "storage_unavailable",
    "candidate_review_unavailable",
})


def _safe_candidate_review_category(
    error: object,
    fallback: str = "candidate_review_unavailable",
) -> str:
    category = error if type(error) is str else getattr(error, "category", "")
    return (
        category
        if type(category) is str
        and category in _MEMORY_CANDIDATE_REVIEW_CATEGORIES
        else fallback
    )


_MEMORY_CANDIDATE_DECISION_CATEGORIES = frozenset({
    "candidate_decisions_disabled",
    "candidate_decision_configuration_invalid",
    "candidate_decision_schema_invalid",
    "candidate_decision_profile_mismatch",
    "candidate_decision_state_invalid",
    "runtime_authority_invalid",
    "storage_unavailable",
})


def _safe_candidate_decision_category(
    error: object,
    fallback: str = "candidate_decision_state_invalid",
) -> str:
    category = error if type(error) is str else getattr(error, "category", "")
    return (
        category
        if type(category) is str
        and category in _MEMORY_CANDIDATE_DECISION_CATEGORIES
        else fallback
    )


def _compose_memory_candidate_review() -> None:
    global MEMORY_CANDIDATE_REVIEW_SERVICE
    global MEMORY_CANDIDATE_REVIEW_OPERATOR, MEMORY_CANDIDATE_REVIEW_MCP
    global MEMORY_CANDIDATE_REVIEW_ERROR
    MEMORY_CANDIDATE_REVIEW_SERVICE = None
    MEMORY_CANDIDATE_REVIEW_OPERATOR = None
    MEMORY_CANDIDATE_REVIEW_MCP = None
    MEMORY_CANDIDATE_REVIEW_ERROR = ""
    config = DEPLOYMENT.memory
    if not config.candidate_review_enabled:
        return
    if not config.configuration_valid:
        MEMORY_CANDIDATE_REVIEW_ERROR = (
            "candidate_review_configuration_invalid"
        )
        return
    if CORE_STARTUP_ERROR or MEMORY_STARTUP_ERROR:
        MEMORY_CANDIDATE_REVIEW_ERROR = "candidate_review_schema_invalid"
        return
    try:
        capabilities = (
            memory_candidate_review_composition
            .compose_candidate_review_capabilities(DEPLOYMENT)
        )
        MEMORY_CANDIDATE_REVIEW_SERVICE = capabilities.service
        MEMORY_CANDIDATE_REVIEW_OPERATOR = capabilities.operator_cli
        MEMORY_CANDIDATE_REVIEW_MCP = capabilities.mcp
    except memory_candidate_review.MemoryCandidateReviewError as error:
        MEMORY_CANDIDATE_REVIEW_ERROR = _safe_candidate_review_category(error)
    except Exception:
        MEMORY_CANDIDATE_REVIEW_ERROR = "candidate_review_unavailable"


def _compose_memory_privileged_runtime() -> None:
    global MEMORY_SERVICE, MEMORY_PRIVILEGED_RUNTIME
    global MEMORY_CANDIDATE_PERSISTENCE
    global MEMORY_CANDIDATE_PERSISTENCE_ERROR
    global MEMORY_EXPLICIT_ENTRY_ERROR, MEMORY_EXPLICIT_ENTRY_SERVICES
    config = DEPLOYMENT.memory
    explicit_required = config.explicit_entry_enabled
    candidate_required = config.auto_candidate_persistence_enabled
    decision_required = config.candidate_decisions_enabled
    if not explicit_required and not candidate_required and not decision_required:
        return
    explicit_valid = explicit_required and config.entry_configuration_valid
    candidate_valid = candidate_required and config.configuration_valid
    decision_valid = decision_required and config.configuration_valid
    if explicit_required and not config.entry_configuration_valid:
        MEMORY_EXPLICIT_ENTRY_ERROR = (
            config.entry_error_category or "memory_explicit_entry_invalid"
        )
    if candidate_required and not config.configuration_valid:
        MEMORY_CANDIDATE_PERSISTENCE_ERROR = (
            config.error_category or "memory_configuration_invalid"
        )
    if CORE_STARTUP_ERROR or MEMORY_STARTUP_ERROR:
        category = MEMORY_STARTUP_ERROR or "memory_schema_invalid"
        if explicit_valid:
            MEMORY_EXPLICIT_ENTRY_ERROR = category
        if candidate_valid:
            MEMORY_CANDIDATE_PERSISTENCE_ERROR = category
        return
    memory_ready, memory_error = MEMORY_SERVICE.readiness()
    if not memory_ready:
        if explicit_valid:
            MEMORY_EXPLICIT_ENTRY_ERROR = _safe_memory_startup_category(
                memory_error,
                "memory_explicit_entry_invalid",
            )
        if candidate_valid:
            MEMORY_CANDIDATE_PERSISTENCE_ERROR = _safe_memory_startup_category(
                memory_error,
                "memory_auto_candidate_persistence_unavailable",
            )
        return
    if not explicit_valid and not candidate_valid and not decision_valid:
        return
    runtime = MEMORY_PRIVILEGED_RUNTIME
    if runtime is None:
        try:
            runtime = memory_runtime.bootstrap_memory_runtime_from_environment(
                TELEGRAM
            )
        except Exception as error:
            if explicit_valid:
                MEMORY_EXPLICIT_ENTRY_ERROR = _safe_memory_startup_category(
                    error,
                    "memory_explicit_entry_invalid",
                )
            if candidate_valid:
                MEMORY_CANDIDATE_PERSISTENCE_ERROR = (
                    _safe_memory_startup_category(
                        error,
                        "memory_auto_candidate_persistence_unavailable",
                    )
                )
            return
        MEMORY_PRIVILEGED_RUNTIME = runtime
    MEMORY_SERVICE = runtime.read_service
    if candidate_valid:
        candidate_persistence = getattr(runtime, "candidate_persistence", None)
        if candidate_persistence is None:
            MEMORY_CANDIDATE_PERSISTENCE_ERROR = (
                "memory_auto_candidate_persistence_unavailable"
            )
        else:
            MEMORY_CANDIDATE_PERSISTENCE = candidate_persistence
            MEMORY_CANDIDATE_PERSISTENCE_ERROR = ""
    if explicit_valid and MEMORY_EXPLICIT_ENTRY_SERVICES is None:
        try:
            backend = memory_explicit_actions.create_entry_backend(
                runtime.privileged_actions
            )
            MEMORY_EXPLICIT_ENTRY_SERVICES = (
                memory_explicit_actions.bind_operator_cli(backend),
                memory_explicit_actions.bind_mcp(backend),
                memory_explicit_actions.bind_telegram(backend),
                memory_explicit_actions.bind_operit(backend),
            )
            MEMORY_EXPLICIT_ENTRY_ERROR = ""
        except Exception as error:
            MEMORY_EXPLICIT_ENTRY_ERROR = _safe_memory_startup_category(
                error,
                "memory_explicit_entry_invalid",
            )


def _compose_memory_candidate_decisions() -> None:
    global MEMORY_CANDIDATE_DECISION_SERVICE
    global MEMORY_CANDIDATE_DECISION_OPERATOR, MEMORY_CANDIDATE_DECISION_MCP
    global MEMORY_CANDIDATE_DECISION_ERROR
    MEMORY_CANDIDATE_DECISION_SERVICE = None
    MEMORY_CANDIDATE_DECISION_OPERATOR = None
    MEMORY_CANDIDATE_DECISION_MCP = None
    MEMORY_CANDIDATE_DECISION_ERROR = None
    config = DEPLOYMENT.memory
    if not config.candidate_decisions_enabled:
        return
    if not config.configuration_valid:
        MEMORY_CANDIDATE_DECISION_ERROR = (
            "candidate_decision_configuration_invalid"
        )
        return
    if CORE_STARTUP_ERROR or MEMORY_STARTUP_ERROR:
        MEMORY_CANDIDATE_DECISION_ERROR = "candidate_decision_schema_invalid"
        return
    if (
        MEMORY_CANDIDATE_REVIEW_SERVICE is None
        or MEMORY_CANDIDATE_REVIEW_ERROR
    ):
        MEMORY_CANDIDATE_DECISION_ERROR = "candidate_decision_state_invalid"
        return
    runtime = MEMORY_PRIVILEGED_RUNTIME
    if runtime is None:
        MEMORY_CANDIDATE_DECISION_ERROR = "runtime_authority_invalid"
        return
    writer = getattr(runtime, "candidate_decisions", None)
    if writer is None:
        MEMORY_CANDIDATE_DECISION_ERROR = "runtime_authority_invalid"
        return
    try:
        ready, category = writer.readiness()
        if not ready:
            MEMORY_CANDIDATE_DECISION_ERROR = (
                _safe_candidate_decision_category(category)
            )
            return
        composition = (
            memory_candidate_decision_composition.compose_candidate_decisions(
                writer
            )
        )
        MEMORY_CANDIDATE_DECISION_SERVICE = composition.writer
        MEMORY_CANDIDATE_DECISION_OPERATOR = composition.operator
        MEMORY_CANDIDATE_DECISION_MCP = composition.mcp
    except memory_candidate_decision_ledger.MemoryCandidateDecisionLedgerError as error:
        MEMORY_CANDIDATE_DECISION_ERROR = _safe_candidate_decision_category(error)
    except Exception:
        MEMORY_CANDIDATE_DECISION_ERROR = "candidate_decision_state_invalid"


def init_db() -> None:
    global CORE_STARTUP_ERROR, MEMORY_STARTUP_ERROR
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    CORE_STARTUP_ERROR = ""
    MEMORY_STARTUP_ERROR = ""
    try:
        with db() as conn:
            migration_table_exists = bool(conn.execute(
                """SELECT 1 FROM sqlite_master
                   WHERE type='table' AND name='schema_migrations'"""
            ).fetchone())
            has_applied_core = (
                bool(conn.execute(
                    """SELECT 1 FROM schema_migrations
                       WHERE version BETWEEN 1 AND 6 AND status='applied'
                       LIMIT 1"""
                ).fetchone())
                if migration_table_exists
                else False
            )
            # Only a new/legacy pre-migration database may create the relay
            # tables. An applied core marker plus a missing object is corruption,
            # not an invitation to silently recreate a data-bearing table.
            if not has_applied_core:
                for statement in channel_store.RELAY_TABLE_DDL.values():
                    conn.execute(
                        statement.replace(
                            "CREATE TABLE", "CREATE TABLE IF NOT EXISTS", 1,
                        )
                    )
            conn.commit()
        channel_store.run_migrations(
            DB_PATH, channel_store.CORE_MIGRATIONS,
        )
        with db() as conn:
            channel_store.validate_core_schema_v1_v6(
                conn, require_relay_tables=True,
            )
    except (OSError, sqlite3.Error, ValueError):
        CORE_STARTUP_ERROR = "core_schema_invalid"
        _compose_memory_candidate_review()
        _compose_memory_candidate_decisions()
        return
    if DEPLOYMENT.memory.enabled:
        try:
            channel_store.run_migrations(DB_PATH)
        except (OSError, sqlite3.Error, ValueError):
            MEMORY_STARTUP_ERROR = "memory_schema_invalid"
    _compose_memory_candidate_review()
    _compose_memory_privileged_runtime()
    _compose_memory_candidate_decisions()
    channel_store.recover_inflight_generations(DB_PATH)
    channel_store.recover_inflight_deliveries(DB_PATH)
    # A process restart makes every prior in-flight dispatch uncertain; never
    # assume a provider call did not happen merely because this worker died.
    kelivo_service.recover_dispatching_requests(DB_PATH, stale_seconds=0)
    if DEPLOYMENT.kelivo.enabled:
        kelivo_service.initialize_client_mapping(
            DB_PATH, DEPLOYMENT.kelivo.client_id, DEPLOYMENT.kelivo.api_session,
            allow_session_remap=DEPLOYMENT.kelivo.allow_session_remap,
            require_telegram_session=DEPLOYMENT.kelivo.require_telegram_session,
            allowed_account_ids=frozenset({TELEGRAM.account_id}),
            allowed_chat_ids=frozenset(str(value) for value in TELEGRAM.allowed_chat_ids),
            allowed_user_ids=frozenset(str(value) for value in TELEGRAM.allowed_user_ids),
        )
    if DEPLOYMENT.operit_share.enabled:
        kelivo_service.initialize_client_mapping(
            DB_PATH, DEPLOYMENT.operit_share.client_id, DEPLOYMENT.operit_share.api_session,
        )


def save_message(direction: str, kind: str, text: str, meta: dict) -> dict:
    ts = meta.get("ts") or now_iso()
    ticket = meta.pop("_gt_ticket", None) if direction == "in" and kind == "user" else None
    song = meta.pop("_song_gift", None) if direction == "in" and kind == "user" else None
    pickup = meta.pop("_night_pickup", None) if direction == "in" and kind == "user" else None
    with db() as conn:
        if direction == "out" and meta.get("source") == "autonomous_wake":
            from backend.autonomous_wake_session_guard import AutonomousWakeSessionError, selected_wake_version
            conn.execute("BEGIN IMMEDIATE")
            sid = meta.get("api_session", "")
            from backend import chat_choices
            if selected_wake_version(conn, sid) != sid or not chat_choices.valid(conn, sid, meta.get("autonomous_wake_run_id")):
                raise AutonomousWakeSessionError("active_session_changed")
        # API inputs use Store.accept. Only a fresh, context-admitted Web input
        # for the native path can consume a pending single-message selection here.
        if (direction == "in" and kind == "user" and meta.get("channel") == "web"
                and meta.get("source") == "relay" and meta.get("api_session") and "web_context_v1" in meta):
            from backend.web_model_routing import attach
            conn.execute("BEGIN IMMEDIATE")
            from backend import chat_choices
            if not chat_choices.accepts(conn, meta["api_session"], text, ticket or meta.get("attachments") or meta.get("_call")):
                raise HTTPException(409, detail="emoji_only")
            chat_choices.rhythm.cancel(conn, meta["api_session"])
            meta = attach(conn, meta["api_session"], text, meta, "codex")
        cur = conn.execute(
            "INSERT INTO messages (ts, direction, kind, text, meta) VALUES (?,?,?,?,?)",
            (ts, direction, kind, text, json.dumps(meta, ensure_ascii=False)),
        )
        if song is not None:
            from backend import web_records
            web_records.accept(conn, DB_PATH, meta.get("api_session"), cur.lastrowid, song)
        if pickup is not None:
            from backend import web_overnight
            web_overnight.accept(conn, meta.get("api_session"), cur.lastrowid, pickup)
        if direction == "out" and meta.get("source") == "autonomous_wake":
            chat_choices.on_delivery(conn, DB_PATH, sid, meta.get("autonomous_wake_run_id"), cur.lastrowid, "api")
        if ticket is not None:
            from backend import web_handoff
            try:
                web_handoff.claim(conn, meta["api_session"], cur.lastrowid, "codex", ticket)
            except web_handoff.Error as exc:
                raise HTTPException(409, detail="handoff_changed") from exc
        conn.commit()
        mid = cur.lastrowid
    return {"id": mid, "ts": ts, "direction": direction, "kind": kind, "text": text, "meta": meta}


def set_reaction(message_id, who, emoji):
    # Set/clear one party's reaction on an existing message.
    # Returns the message's reactions dict, or None if the target doesn't exist.
    with db() as conn:
        row = conn.execute("SELECT meta FROM messages WHERE id = ? AND json_extract(meta,'$.web_deleted') IS NULL", (message_id,)).fetchone()
        if not row:
            return None
        meta = json.loads(row["meta"] or "{}")
        reactions = meta.get("reactions") or {}
        if emoji:
            reactions[who] = emoji
        else:
            reactions.pop(who, None)
        if reactions:
            meta["reactions"] = reactions
        else:
            meta.pop("reactions", None)
        conn.execute(
            "UPDATE messages SET meta = ? WHERE id = ?",
            (json.dumps(meta, ensure_ascii=False), message_id),
        )
        conn.commit()
    return reactions


def history(since: int, limit: int) -> list:
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM messages WHERE id > ? AND json_extract(meta,'$.web_deleted') IS NULL ORDER BY id ASC LIMIT ?",
            (since, limit),
        ).fetchall()
    return rows_to_messages(rows)


def history_for_session(session_id: str, since: int, limit: int) -> list:
    session_id = (session_id or "").strip()
    if not session_id:
        return history(since, limit)
    with db() as conn:
        if session_id == "__legacy__":
            rows = conn.execute(
                "SELECT * FROM messages "
                "WHERE id > ? AND (json_extract(meta, '$.api_session') IS NULL OR json_extract(meta, '$.api_session') = '') "
                "ORDER BY id ASC LIMIT ?",
                (since, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM messages "
                "WHERE id > ? AND json_extract(meta, '$.api_session') = ? AND json_extract(meta,'$.web_deleted') IS NULL "
                "ORDER BY id ASC LIMIT ?",
                (since, session_id, limit),
            ).fetchall()
    return rows_to_messages(rows)


def inbound_history(since: int, limit: int) -> list:
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM messages WHERE id > ? AND direction = 'in' AND json_extract(meta,'$.web_deleted') IS NULL ORDER BY id ASC LIMIT ?",
            (since, limit),
        ).fetchall()
    return rows_to_messages(rows)


def rows_to_messages(rows) -> list:
    return [
        {
            "id": r["id"], "ts": r["ts"], "direction": r["direction"],
            "kind": r["kind"], "text": r["text"], "meta": json.loads(r["meta"] or "{}"),
        }
        for r in rows
    ]


# ---------------------------------------------------------------------------
# web push — subscription storage + send
# ---------------------------------------------------------------------------

PUSH_KEY = lockscreen.signer(VAPID_PRIVATE_PEM, VAPID_PUBLIC_KEY, VAPID_SUBJECT) if webpush else None
push_delivery = lockscreen.Delivery()


def save_subscription(endpoint: str, p256dh: str, auth: str, ua: str = "", *, preview=None) -> None:
    with db() as conn:
        conn.execute(
            """
            INSERT INTO push_subscriptions (endpoint, p256dh, auth, ua, created, last_ok)
            VALUES (?,?,?,?,?,?)
            ON CONFLICT(endpoint) DO UPDATE SET p256dh=excluded.p256dh, auth=excluded.auth, ua=excluded.ua
            """,
            (endpoint, p256dh, auth, ua, now_iso(), None),
        )
        push_privacy.remember(conn, endpoint, preview)
        conn.commit()


def delete_subscription(endpoint: str) -> None:
    push_delivery.cancel_test(lockscreen.device_id(endpoint))
    with db() as conn:
        push_privacy.forget(conn, endpoint)
        homecoming.forget(conn, lockscreen.device_id(endpoint))
        conn.execute("DELETE FROM push_subscriptions WHERE endpoint = ?", (endpoint,))
        conn.commit()


def list_subscriptions() -> list:
    with db() as conn:
        rows = conn.execute("SELECT endpoint, p256dh, auth FROM push_subscriptions").fetchall()
    return [{"endpoint": r["endpoint"], "keys": {"p256dh": r["p256dh"], "auth": r["auth"]}} for r in rows]


def mark_subscription_ok(endpoint: str) -> None:
    with db() as conn:
        conn.execute("UPDATE push_subscriptions SET last_ok = ? WHERE endpoint = ?", (now_iso(), endpoint))
        conn.commit()


def _send_one_push(sub: dict, data: str, ttl: int = 300):
    """Return 0 only on a successful provider response. Never log provider payloads."""
    if PUSH_KEY is None or not lockscreen.valid_subscription(sub):
        return sub["endpoint"], -1
    try:
        result = webpush(
            subscription_info=sub,
            data=data,
            vapid_private_key=PUSH_KEY,
            vapid_claims={"sub": VAPID_SUBJECT},
            timeout=8, ttl=ttl, headers={"Urgency": "high"},
            requests_session=lockscreen.DirectPost(),
        )
        return sub["endpoint"], 0 if result.status_code in (200, 201, 202) else -1
    except WebPushException as exc:
        code = getattr(getattr(exc, "response", None), "status_code", None)
        return sub["endpoint"], code or -1
    except Exception:
        return sub["endpoint"], -1


def push_targets():
    with db() as conn:
        return {lockscreen.device_id(s["endpoint"]): (s, mode)
                for s, mode in push_privacy.subscriptions(conn)}


async def send_subscription(sub, data, ttl=300):
    endpoint, status = await asyncio.to_thread(_send_one_push, sub, data, ttl)
    if status == 0:
        mark_subscription_ok(endpoint)
        return "accepted"
    if status in (404, 410):
        delete_subscription(endpoint)
        return "expired"
    return "failed"


async def deliver_test(device, data):
    current = push_targets().get(device)
    if not current:
        return "expired"
    return await send_subscription(current[0], data, lockscreen.TEST_TTL)


async def push_to_all(payload: dict, *, message=None) -> dict:
    """A desktop stream is not evidence that the phone received the reply."""
    if PUSH_KEY is None:
        return {"sent": 0, "dead": 0, "skipped": "not_configured"}
    initial = push_targets()
    if not initial:
        return {"sent": 0, "dead": 0}

    async def deliver(devices, explicit=False):
        if explicit:
            await asyncio.sleep(homecoming.DELAY)
        # Re-check opt-in and preview settings after the foreground receipt window.
        current = push_targets()
        targets = []
        with db() as conn:
            for device in devices:
                if device not in current or current[device][0] != initial[device][0]:
                    continue
                sub, mode = current[device]
                data = push_privacy.payload(payload, mode, message)
                if message and mode:
                    data = homecoming.envelope(conn, device, data, message, explicit)
                if data is not None:
                    targets.append((sub, data))
        results = await asyncio.gather(*[send_subscription(*pair) for pair in targets], return_exceptions=True)
        return {"sent": results.count("accepted"), "dead": results.count("expired")}

    if message is not None:
        mid = message.get("id")
        if type(mid) is not int or mid <= 0 or message.get("kind") != "reply":
            return {"sent": 0, "dead": 0}
        with db() as conn:
            invited = homecoming.requested(conn, message).intersection(initial)
        if invited:
            # A requested call is deliberately delayed even if the app was open.
            async def call():
                try:
                    await deliver(invited, True)
                except (sqlite3.Error, OSError, ValueError):
                    print("[homecoming] delivery unavailable", flush=True)
            push_delivery.spawn(call())
        remaining = set(initial) - invited
        if remaining:
            push_delivery.queue(mid, remaining, bool(app_subs), deliver)
        return {"queued": len(initial)}
    return await deliver(initial)


_PUSH_TAG_RE = re.compile(r"<[^>]+>")


def notification_from_message(msg: dict) -> dict:
    raw = (msg.get("text") or "").strip()
    body = _PUSH_TAG_RE.sub("", raw)
    body = re.sub(r"\s+", " ", body).strip()
    if len(body) > PUSH_PREVIEW_CHARS:
        body = body[:PUSH_PREVIEW_CHARS].rstrip() + "…"
    if not body:
        body = f"{AI_NAME}给你发来一条消息"
    return {"title": AI_NAME, "body": body, "url": APP_PATH, "id": msg.get("id"), "ts": msg.get("ts")}


# ---------------------------------------------------------------------------
# pub/sub — one asyncio.Queue per connected SSE client
# ---------------------------------------------------------------------------

plugin_subs: set[asyncio.Queue] = set()  # AI side    (GET /channel/in)
app_subs: set[asyncio.Queue] = set()     # human side (GET /app/stream)
stream_drafts: dict[tuple[str, str, str], dict] = {}


async def broadcast(subs: set, payload: dict) -> None:
    for q in list(subs):
        try:
            q.put_nowait(payload)
        except asyncio.QueueFull:
            subs.discard(q)  # slow/dead consumer — drop it


def _summary_meta(meta: dict) -> dict:
    # A skipped legacy row needs only the session for the history cursor.
    public = {"api_session": meta["api_session"]} if isinstance(meta.get("api_session"), str) else {}
    if meta.get("public_summary") is True:
        public["public_summary"] = True
        if isinstance(meta.get("stream_id"), str):
            public["stream_id"] = meta["stream_id"]
        if meta.get("channel") in ("web", "telegram"):
            public["channel"] = meta["channel"]
    return public


def app_payload(msg: dict) -> dict:
    """Shape the PWA renders: from = 'human' | 'ai', plus kind for styling."""
    text, meta = msg["text"], msg["meta"]
    if isinstance(meta, dict) and "web_correction" in meta:
        meta = dict(meta)
        correction = meta.pop("web_correction")
        if msg["direction"] == "in" and msg["kind"] == "user" and not meta.get("web_recalled"):
            text = correction["text"]
            meta["correction_revision"] = correction["revision"]
    hidden = {"web_quote_enabled", "pending_eligible", "time_sense", "_time_request"}
    if isinstance(meta, dict) and not hidden.isdisjoint(meta):
        meta = {k:v for k,v in meta.items() if k not in hidden}
    # Relationship snapshots belong to the generation receipt. Never copy them
    # into chat history or SSE. The owner reads current names via /app/relationship.
    frozen = meta.get("web_context_v1") if isinstance(meta, dict) else None
    if isinstance(frozen, dict) and ("remarks" in frozen or "core_refs" in frozen or "listening" in frozen or "confirmed_notes" in frozen):
        meta = {**meta, "web_context_v1": {k: v for k, v in frozen.items() if k not in ("remarks", "core_refs", "listening", "confirmed_notes")}}
    if msg["kind"] == "thinking":
        # Preserve the pagination cursor even for legacy, unclassified rows.
        meta = meta if isinstance(meta, dict) else {}
        if msg["direction"] != "out" or meta.get("public_summary") is not True or not isinstance(text, str):
            text = ""
            meta = {"api_session": meta.get("api_session")}
        meta = _summary_meta(meta)
    return {
        "id": msg["id"], "ts": msg["ts"],
        "from": "human" if msg["direction"] == "in" else "ai",
        "kind": msg["kind"], "text": text, "meta": meta,
    }


def plugin_payload(msg: dict) -> dict:
    meta = msg.get("meta") or {}
    return {
        "id": msg["id"],
        "content": msg["text"],
        "user": meta.get("user") or "human",
        "ts": msg["ts"],
        "attachments": meta.get("attachments") or [],
    }


def brain_target() -> str:
    try:
        target = BRAIN_FILE.read_text(encoding="utf-8").strip()
        return target if target in ("desktop", "loop") else "desktop"
    except FileNotFoundError:
        return "desktop"
    except Exception:
        return "desktop"


def _forward_to_loop_sync(msg: dict, routing: dict | None = None) -> dict:
    meta = msg.get("meta") or {}
    payload = {
        "id": msg.get("id"),
        "text": msg.get("text", ""),
        "session_id": meta.get("api_session") or "",
    }
    if routing:
        payload.update(routing)
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        LOOP_INGEST_URL,
        data=data,
        method="POST",
        headers={"Content-Type": "application/json", "X-API-Loop-Internal-Token": API_LOOP_INTERNAL_TOKEN},
    )
    try:
        with urllib.request.urlopen(req, timeout=LOOP_DISPATCH_TIMEOUT_SECONDS) as response:
            response_bytes = response.read(DEPLOYMENT.kelivo.internal_response_max_bytes + 1)
            if len(response_bytes) > DEPLOYMENT.kelivo.internal_response_max_bytes:
                raise LoopDispatchError("loop_response_too_large", True)
            raw = response_bytes.decode("utf-8")
    except urllib.error.HTTPError as exc:
        error_bytes = exc.read(DEPLOYMENT.kelivo.internal_response_max_bytes + 1)
        if len(error_bytes) > DEPLOYMENT.kelivo.internal_response_max_bytes:
            raise LoopDispatchError("loop_response_too_large", True) from None
        try:
            payload = json.loads(error_bytes.decode("utf-8"))
        except Exception:
            payload = {}
        uncertain = bool(payload.get("dispatch_uncertain")) if isinstance(payload, dict) else False
        raise LoopDispatchError("loop_dispatch_uncertain" if uncertain else "loop_explicit_failed", uncertain) from None
    except (TimeoutError, urllib.error.URLError, ConnectionError, OSError):
        raise LoopDispatchError("loop_dispatch_timeout", True) from None
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        raise LoopDispatchError("loop_invalid_ack", True) from None
    if not isinstance(payload, dict):
        raise LoopDispatchError("loop_invalid_ack", True)
    if payload.get("ok") is False:
        raise LoopDispatchError("loop_dispatch_uncertain" if payload.get("dispatch_uncertain") else "loop_explicit_failed",
                                bool(payload.get("dispatch_uncertain")))
    required_ack = ("callback_delivered", "generation_id", "stream_id", "api_session")
    if payload.get("ok") is not True or any(key not in payload for key in required_ack):
        raise LoopDispatchError("correlation_missing", True)
    if payload.get("callback_delivered") is not True:
        raise LoopDispatchError("loop_callback_failed", False)
    if routing:
        expected = {
            "generation_id": routing.get("generation_id"), "stream_id": routing.get("stream_id"),
            "api_session": routing.get("api_session"),
        }
        if any(str(payload.get(key) or "") != str(value or "") for key, value in expected.items()):
            raise LoopDispatchError("loop_ack_correlation_mismatch", False)
    return payload


async def forward_to_loop(msg: dict) -> None:
    try:
        await asyncio.to_thread(_forward_to_loop_sync, msg)
    except Exception as exc:
        print(f"[loop] forward failed: {type(exc).__name__}: {exc}")


async def dispatch_telegram_generation(job: dict, msg: dict) -> None:
    """Dispatch one claimed Telegram job only to loop with explicit correlation IDs."""
    if brain_target() != "loop":
        raise LoopDispatchError("loop_required", False)
    await asyncio.to_thread(_forward_to_loop_sync, msg, {
        "api_session": job["api_session"],
        "stream_id": job["stream_id"],
        "generation_id": job["generation_id"],
        "reply_to": job["reply_to"],
        "channel": "telegram",
        "channel_account": job["external_account_id"],
        "channel_conversation": job["external_conversation_id"],
    })


async def dispatch_human_message(
    text: str,
    *,
    attachments: list | None = None,
    api_session: str = "",
    existing_message: dict | None = None,
    route: bool = True,
    extra_meta: dict | None = None,
) -> dict:
    """Canonical human-message path shared by Web and channel adapters."""
    attachments = attachments or []
    if existing_message is None:
        meta = {"user": "human", "attachments": attachments}
        if api_session:
            meta["api_session"] = api_session
        if extra_meta:
            meta.update(extra_meta)
        msg = save_message("in", "user", text, meta)
    else:
        msg = existing_message
    if route:
        if brain_target() == "loop":
            asyncio.create_task(forward_to_loop(msg))
        else:
            await broadcast(plugin_subs, plugin_payload(msg))
    await broadcast(app_subs, app_payload(msg))
    await broadcast(app_subs, {"type": "typing", "active": True})
    return msg


def telegram_completion_for(msg: dict) -> dict | None:
    """Atomically complete a strongly correlated Telegram reply, if present."""
    if msg.get("kind") != "reply":
        return None
    meta = msg.get("meta") or {}
    result = channel_store.complete_telegram_generation(DB_PATH, meta=meta, text=msg.get("text") or "", kind="reply")
    if result:
        return result
    complete_keys = ("channel_account", "channel_conversation", "api_session", "reply_to")
    if meta.get("channel") == "telegram" and all(meta.get(key) for key in complete_keys) and (meta.get("generation_id") or meta.get("stream_id")):
        return None  # the transactional validator already wrote one fixed-category audit event
    if any(meta.get(key) for key in ("generation_id", "reply_to", "channel_account", "channel_conversation")) or str(meta.get("stream_id") or "").startswith("tg-stream-"):
        channel_store.mark_uncorrelated(DB_PATH, meta)
    return None


def prune_stream_drafts() -> None:
    now = datetime.now(timezone.utc).timestamp()
    stale = [k for k, v in stream_drafts.items() if now - float(v.get("updated_at") or 0) > STREAM_DRAFT_TTL]
    for k in stale:
        stream_drafts.pop(k, None)


async def handle_stream_delta(kind: str, body: dict) -> dict:
    base_kind = kind[:-6] if kind.endswith("_delta") else kind
    if base_kind not in ("thinking", "reply"):
        raise HTTPException(status_code=400, detail="unknown stream kind")
    stream_id = str(body.get("stream_id") or "").strip()
    if not stream_id:
        raise HTTPException(status_code=400, detail="stream_id required")

    done = bool(body.get("done"))
    chunk = str(body.get("text") or "")
    meta = {k: v for k, v in body.items() if k not in ("type", "text", "done", "final_text")}
    meta["stream_id"] = stream_id
    key = (stream_id, base_kind, str(meta.get("api_session") or "") if base_kind == "thinking" else "")
    prune_stream_drafts()
    if base_kind == "thinking":
        if (meta.get("public_summary") is not True or not isinstance(body.get("text", ""), str)
                or not isinstance(body.get("api_session", ""), str) or not isinstance(body.get("stream_id"), str)):
            stream_drafts.pop(key, None)
            return {"ok": True, "stream_id": stream_id, "saved": False}
        meta = _summary_meta(meta)

    now_ts = datetime.now(timezone.utc).timestamp()
    draft = stream_drafts.get(key)
    if not draft:
        draft = {"text": "", "meta": meta, "ts": now_iso(), "updated_at": now_ts}
        stream_drafts[key] = draft
    draft["text"] += chunk
    if done and isinstance(body.get("final_text"), str):
        draft["text"] = body.get("final_text") or ""
    draft["meta"].update(meta)
    draft["updated_at"] = now_ts

    if not done:
        await broadcast(app_subs, {
            "type": kind,
            "stream_id": stream_id,
            "text": chunk,
            "done": False,
            "ts": draft["ts"],
            "api_session": draft["meta"].get("api_session") or "",
            **({"public_summary": True} if base_kind == "thinking" else {}),
        })
        return {"ok": True, "stream_id": stream_id, "draft": True}

    text = draft.get("text") or ""
    stream_drafts.pop(key, None)
    if not text:
        if (draft.get("meta") or {}).get("channel") == "telegram":
            raise HTTPException(status_code=422, detail="empty Telegram reply")
        return {"ok": True, "stream_id": stream_id, "saved": False}
    final_meta = dict(draft.get("meta") or {})
    completion = telegram_completion_for({"kind": base_kind, "text": text, "meta": final_meta})
    if completion:
        msg = completion["message"]
        if completion.get("duplicate"):
            return {"id": msg["id"], "stream_id": stream_id, "saved": True, "duplicate": True}
    else:
        if final_meta.get("channel") == "telegram":
            raise HTTPException(status_code=409, detail="telegram correlation rejected")
        msg = save_message("out", base_kind, text, final_meta)
    if base_kind == "reply":
        await broadcast(app_subs, {"type": "typing", "active": False})
    await broadcast(app_subs, app_payload(msg))
    if base_kind == "reply":
        try:
            await push_to_all(notification_from_message(msg), message=msg)
        except Exception:
            pass
    return {"id": msg["id"], "stream_id": stream_id, "saved": True}


def loop_base_url() -> str:
    parsed = urllib.parse.urlparse(LOOP_INGEST_URL)
    if not parsed.scheme or not parsed.netloc:
        return "http://127.0.0.1:3020"
    return f"{parsed.scheme}://{parsed.netloc}"


def loop_json(path: str, method: str = "GET", body=None):
    data = None
    headers = {"Content-Type": "application/json", "X-API-Loop-Internal-Token": API_LOOP_INTERNAL_TOKEN}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(loop_base_url() + path, data=data, headers=headers, method=method)
    timeout = 110 if path in ("/loop/au/draft", "/loop/marginalia/coach") else 35
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            response_bytes = resp.read(DEPLOYMENT.kelivo.internal_response_max_bytes + 1)
            if len(response_bytes) > DEPLOYMENT.kelivo.internal_response_max_bytes:
                raise HTTPException(status_code=502, detail="loop response too large")
            raw = response_bytes.decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read(501).decode("utf-8", "replace")[:500]
        raise HTTPException(status_code=exc.code, detail=detail)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"loop proxy error: {exc}")


_PROVIDER_CONTROL_ERROR_CATEGORIES = frozenset({
    "codex_models_unavailable",
    "codex_generation_busy",
    "codex_control_disabled",
    "codex_app_server_unavailable",
    "codex_app_server_protocol_error",
    "codex_app_server_timeout",
    "codex_not_authenticated",
    "codex_login_in_progress",
    "codex_login_unavailable",
    "codex_usage_unavailable",
})


def provider_loop_json(path: str, method: str = "GET") -> dict:
    """Proxy one bounded provider-control request without reflecting raw errors."""
    try:
        result = loop_json(path, method=method)
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, str) else ""
        if detail not in _PROVIDER_CONTROL_ERROR_CATEGORIES and len(detail) <= 512:
            try:
                parsed = json.loads(detail)
            except (json.JSONDecodeError, TypeError, ValueError):
                parsed = None
            if isinstance(parsed, dict) and set(parsed) == {"detail"}:
                nested = parsed.get("detail")
                detail = nested if isinstance(nested, str) else ""
        category = (
            detail if detail in _PROVIDER_CONTROL_ERROR_CATEGORIES
            else "codex_app_server_unavailable"
        )
        status = exc.status_code if exc.status_code in {401, 409, 503} else 503
        raise HTTPException(status_code=status, detail=category) from None
    if not isinstance(result, dict):
        raise HTTPException(status_code=503, detail="codex_app_server_protocol_error")
    return result


SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def clean_filename(name: str) -> str:
    name = Path(name or "file").name
    name = SAFE_NAME_RE.sub("_", name).strip("._") or "file"
    return name[:80]


def ext_for(name: str, mime: str) -> str:
    ext = Path(name).suffix.lower()
    if ext and re.fullmatch(r"\.[A-Za-z0-9]{1,8}", ext):
        return ext
    guessed = mimetypes.guess_extension((mime or "").split(";", 1)[0].strip())
    return guessed or ".bin"


def save_upload_bytes(data: bytes, name: str, mime: str, prefix: str = "att") -> dict:
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="file too large")
    safe = clean_filename(name)
    ext = ext_for(safe, mime)
    stored = f"{prefix}-{secrets.token_urlsafe(10)}{ext}"
    path = UPLOAD_DIR / stored
    path.write_bytes(data)
    kind = "image" if (mime or "").startswith("image/") else ("audio" if (mime or "").startswith("audio/") else "file")
    return {
        "url": f"{PUBLIC_PREFIX}/uploads/{stored}" if PUBLIC_PREFIX else f"/uploads/{stored}",
        "name": safe,
        "size": len(data),
        "mime": mime or "application/octet-stream",
        "kind": kind,
    }


def transcribe_with_command(audio_path: Path, mime: str) -> str:
    """Optional local ASR hook. The command receives <audio_path> <mime> and prints a transcript."""
    if not VOICE_TRANSCRIBE_CMD:
        return ""
    try:
        proc = subprocess.run(
            [VOICE_TRANSCRIBE_CMD, str(audio_path), mime or "application/octet-stream"],
            text=True,
            capture_output=True,
            timeout=45,
            check=False,
        )
    except Exception:
        return ""
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


def minimax_tts_mp3(text: str) -> bytes:
    if not MINIMAX_API_KEY or not MINIMAX_VOICE_ZH:
        raise HTTPException(status_code=503, detail="minimax tts not configured")
    clean = (text or "").strip()
    if not clean:
        raise HTTPException(status_code=400, detail="empty text")
    clean = clean[:900]
    url = f"{MINIMAX_API_BASE.rstrip('/')}/v1/t2a_v2"
    if MINIMAX_GROUP_ID:
        url += f"?GroupId={MINIMAX_GROUP_ID}"
    payload = {
        "model": MINIMAX_MODEL,
        "text": clean,
        "stream": False,
        "voice_setting": {
            "voice_id": MINIMAX_VOICE_ZH,
            "speed": 1.0,
            "vol": 1.0,
            "pitch": 0,
        },
        "audio_setting": {
            "sample_rate": 32000,
            "bitrate": 128000,
            "format": "mp3",
            "channel": 1,
        },
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {MINIMAX_API_KEY}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=MINIMAX_TTS_TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"minimax tts failed: {exc}")
    audio_hex = (data.get("data") or {}).get("audio")
    if not audio_hex:
        raise HTTPException(status_code=502, detail="minimax tts returned no audio")
    try:
        return bytes.fromhex(audio_hex)
    except ValueError:
        raise HTTPException(status_code=502, detail="bad minimax audio payload")


def sse_data(payload: dict) -> str:
    lines: list[str] = []
    event_id = payload.get("id")
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"data: {json.dumps(payload, ensure_ascii=False)}")
    return "\n".join(lines) + "\n\n"


def sse_ping() -> str:
    payload = {"type": "ping", "ts": datetime.now(timezone.utc).isoformat()}
    return "event: ping\n" + sse_data(payload)


async def sse_stream(subs: set, request: Request, initial: list[dict] | None = None):
    q: asyncio.Queue = asyncio.Queue(maxsize=1000)
    subs.add(q)
    try:
        yield "retry: 3000\n: connected\n\n"
        for payload in initial or []:
            yield sse_data(payload)
        while True:
            if await request.is_disconnected():
                break
            try:
                payload = await asyncio.wait_for(q.get(), timeout=15)
                yield sse_data(payload)
            except asyncio.TimeoutError:
                yield sse_ping()  # keep the connection alive and let clients watchdog it
    finally:
        subs.discard(q)


SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "X-Accel-Buffering": "no",  # tell nginx not to buffer the stream
    "Connection": "keep-alive",
}


# ---------------------------------------------------------------------------
# auth — one shared Bearer secret on every endpoint (single user)
# ---------------------------------------------------------------------------

def check_auth(request: Request) -> None:
    auth = request.headers.get("authorization", "")
    token = auth[7:] if auth.startswith("Bearer ") else request.query_params.get("token")
    if not token or not hmac.compare_digest(token, SECRET):
        raise HTTPException(status_code=401, detail="unauthorized")


def check_kelivo_auth(request: Request) -> None:
    if not DEPLOYMENT.kelivo.enabled:
        raise HTTPException(status_code=404, detail="not found")
    auth = request.headers.get("authorization", "")
    token = auth[7:] if auth.startswith("Bearer ") else ""
    if not token or not hmac.compare_digest(token, DEPLOYMENT.kelivo.api_key):
        raise HTTPException(status_code=401, detail="unauthorized")


def check_operit_share_auth(request: Request) -> None:
    if not DEPLOYMENT.operit_share.enabled:
        raise HTTPException(status_code=404, detail="not found")
    values = request.headers.getlist("authorization")
    if len(values) != 1:
        raise HTTPException(status_code=401, detail="unauthorized")
    auth = values[0]
    if (
        len(auth) > 519
        or not auth.isascii()
        or any(ord(char) < 32 or ord(char) == 127 for char in auth)
        or not auth.startswith("Bearer ")
    ):
        raise HTTPException(status_code=401, detail="unauthorized")
    token = auth[7:]
    if not token or any(char.isspace() for char in token):
        raise HTTPException(status_code=401, detail="unauthorized")
    supplied = hashlib.sha256(token.encode("ascii")).digest()
    expected = hashlib.sha256(DEPLOYMENT.operit_share.api_key.encode("ascii")).digest()
    if not hmac.compare_digest(supplied, expected):
        raise HTTPException(status_code=401, detail="unauthorized")


def kelivo_error(status_code: int, category: str, *, retry_after: int | None = None) -> JSONResponse:
    error_type = "authentication_error" if status_code == 401 else (
        "rate_limit_error" if status_code == 429 else "invalid_request_error"
    )
    return JSONResponse(
        {"error": {"message": category, "type": error_type, "param": None, "code": category}},
        status_code=status_code,
        headers={"Retry-After": str(retry_after)} if retry_after is not None else None,
    )


def _reject_duplicate_json_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _reject_json_constant(_value):
    raise ValueError("non-finite JSON number")


def _validate_json_complexity(value) -> None:
    nodes = 0
    string_chars = 0
    stack = [(value, 1)]
    while stack:
        current, depth = stack.pop()
        nodes += 1
        if nodes > 4096 or depth > 32:
            raise kelivo_service.KelivoError(400, "json_too_complex")
        if isinstance(current, str):
            string_chars += len(current)
            if string_chars > 100_000:
                raise kelivo_service.KelivoError(413, "json_strings_too_large")
        elif isinstance(current, dict):
            if len(current) > 128:
                raise kelivo_service.KelivoError(400, "json_object_too_large")
            stack.extend((item, depth + 1) for pair in current.items() for item in pair)
        elif isinstance(current, list):
            if len(current) > 256:
                raise kelivo_service.KelivoError(400, "json_array_too_large")
            stack.extend((item, depth + 1) for item in current)


KELIVO_GENERATOR = (
    kelivo_service.LoopGenerationClient(
        LOOP_INGEST_URL, LOOP_MODEL_TOTAL_TIMEOUT_SECONDS, API_LOOP_INTERNAL_TOKEN,
        DEPLOYMENT.kelivo.internal_response_max_bytes,
    ).generate
    if DEPLOYMENT.kelivo.enabled or DEPLOYMENT.operit_share.enabled else None
)
KELIVO_ADMISSION = kelivo_service.KelivoAdmissionController(
    DEPLOYMENT.kelivo.global_concurrency,
    DEPLOYMENT.kelivo.client_concurrency,
    DEPLOYMENT.kelivo.queue_timeout_seconds,
)
KELIVO_KEY_LOCKS = kelivo_service.IdempotencyLockRegistry()


def _log_memory_formation_shadow(
    *,
    status: str,
    category: str = "",
    proposal_count: int = 0,
    candidate_count: int = 0,
) -> None:
    """Emit only fixed bounded shadow telemetry and never affect request flow."""

    allowed_categories = frozenset({
        "busy",
        "candidate_rejected",
        "extractor_invalid_output",
        "extractor_timeout",
        "extractor_unavailable",
        "scheduler_unavailable",
        "shutdown",
        "source_ineligible",
        "source_unavailable",
    })
    try:
        if status == "completed":
            proposals = max(0, min(int(proposal_count), 3))
            candidates = max(0, min(int(candidate_count), 3))
            print(
                "[memory-formation-shadow] "
                f"status=completed proposals={proposals} candidates={candidates}",
                flush=True,
            )
        elif status in {"failed", "skipped"} and category in allowed_categories:
            print(
                f"[memory-formation-shadow] status={status} category={category}",
                flush=True,
            )
    except Exception:
        pass


def _log_memory_retrieval_v2_shadow(report: object) -> None:
    """Emit only independently bounded structural shadow telemetry."""

    try:
        line = (
            memory_context_integration.memory_retrieval_v2_shadow
            .render_memory_retrieval_v2_shadow_telemetry(report)
        )
        if line is not None:
            print(line, flush=True)
    except BaseException:
        pass


def _log_memory_retrieval_v2_active(report: object) -> None:
    """Emit only independently bounded active-retrieval telemetry."""

    try:
        line = (
            memory_context_integration.memory_retrieval_v2_active
            .render_memory_retrieval_v2_active_telemetry(report)
        )
        if line is not None:
            print(line, flush=True)
    except BaseException:
        pass


_MEMORY_CANDIDATE_PERSISTENCE_CATEGORIES = frozenset({
    "auto_candidate_persistence_disabled",
    "candidate_budget_exceeded",
    "candidate_persistence_conflict",
    "candidate_persistence_failed",
    "candidate_policy_rejected",
    "candidate_state_conflict",
    "duplicate_proposal",
    "feature_disabled",
    "formation_replay_conflict",
    "ineligible_proposal",
    "invalid_canonical_source",
    "invalid_contract_version",
    "invalid_max_item_chars",
    "invalid_proposal",
    "invalid_proposals",
    "invalid_signal_type",
    "invalid_source_message_id",
    "invalid_source_text",
    "invalid_span",
    "memory_auto_candidate_persistence_unavailable",
    "memory_configuration_invalid",
    "memory_fingerprint_profile_mismatch",
    "memory_formation_error",
    "memory_schema_invalid",
    "overlapping_proposals",
    "runtime_authority_invalid",
    "source_text_too_long",
    "storage_unavailable",
    "too_many_proposals",
})


def _log_memory_candidate_persistence(
    *,
    status: str,
    result: object | None = None,
    category: object = "",
) -> None:
    """Emit bounded candidate persistence telemetry without data identifiers."""

    try:
        if status == "completed" and result is not None:
            def bounded_count(name: str) -> int:
                return max(0, min(int(getattr(result, name, 0)), 3))

            replayed = 1 if getattr(result, "replayed", False) is True else 0
            print(
                "[memory-candidate-persistence] status=completed "
                f"created={bounded_count('created_count')} "
                f"existing={bounded_count('existing_candidate_count')} "
                f"active_duplicate={bounded_count('active_duplicate_count')} "
                f"suppressed={bounded_count('suppressed_count')} "
                f"replayed={replayed}",
                flush=True,
            )
        elif status == "failed":
            safe_category = (
                category
                if type(category) is str
                and category in _MEMORY_CANDIDATE_PERSISTENCE_CATEGORIES
                else "candidate_persistence_failed"
            )
            print(
                "[memory-candidate-persistence] "
                f"status=failed category={safe_category}",
                flush=True,
            )
    except Exception:
        pass


async def _persist_accepted_memory_proposals(
    canonical_message_id: int,
    source_text: str,
    proposals: tuple,
) -> None:
    if not DEPLOYMENT.memory.auto_candidate_persistence_enabled:
        return
    persistence = MEMORY_CANDIDATE_PERSISTENCE
    if persistence is None:
        _log_memory_candidate_persistence(
            status="failed",
            category=(
                MEMORY_CANDIDATE_PERSISTENCE_ERROR
                or "memory_auto_candidate_persistence_unavailable"
            ),
        )
        return
    try:
        result = await asyncio.to_thread(
            persistence.persist,
            canonical_message_id=canonical_message_id,
            source_text=source_text,
            proposals=proposals,
            formation_contract_version=(
                memory_formation.FORMATION_CONTRACT_VERSION
            ),
            extractor_contract_version=(
                memory_formation_extractor.EXTRACTOR_CONTRACT_VERSION
            ),
        )
    except asyncio.CancelledError:
        raise
    except Exception as error:
        _log_memory_candidate_persistence(
            status="failed",
            category=getattr(error, "category", ""),
        )
        return
    _log_memory_candidate_persistence(status="completed", result=result)


def _memory_formation_shadow_done(task: asyncio.Task) -> None:
    if getattr(app.state, "memory_formation_shadow_task", None) is task:
        app.state.memory_formation_shadow_task = None
    if task.cancelled():
        return
    try:
        task.result()
    except asyncio.CancelledError:
        pass
    except Exception:
        _log_memory_formation_shadow(
            status="failed", category="extractor_unavailable",
        )


async def _run_memory_formation_shadow_task(
    *,
    client_id: str,
    idempotency_key: str,
    provider_model: str,
    generation_callable,
) -> None:
    try:
        canonical = await asyncio.to_thread(
            kelivo_service.load_completed_canonical_formation_source,
            DB_PATH,
            client_id,
            idempotency_key,
            channel="kelivo",
        )

        async def extractor(source_text: str):
            return await memory_formation_extractor.extract_auto_memory_proposals(
                generation_callable,
                source_text,
                provider_model=provider_model,
                provider_prompt_contract_version=kelivo_service.PROMPT_CONTRACT_VERSION,
            )

        formation_kwargs = {
            "max_item_chars": DEPLOYMENT.memory.max_item_chars,
        }
        if DEPLOYMENT.memory.auto_candidate_persistence_enabled:
            formation_kwargs["accepted_proposals_callable"] = (
                _persist_accepted_memory_proposals
            )
        result = await memory_formation_integration.run_memory_formation_shadow(
            canonical.canonical_message_id,
            canonical.text,
            extractor,
            **formation_kwargs,
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        _log_memory_formation_shadow(
            status="failed", category="source_unavailable",
        )
        return
    if result.status == "completed":
        _log_memory_formation_shadow(
            status="completed",
            proposal_count=result.proposal_count,
            candidate_count=result.candidate_count,
        )
    else:
        _log_memory_formation_shadow(
            status="failed", category=result.category,
        )


def _telegram_attachment_only_formation_source(
    text: object,
    meta: object,
    *,
    channel: str,
    source: str,
) -> bool:
    """Identify server-proven Telegram image-only canonical sources."""

    if (
        (channel, source) != ("telegram", "telegram")
        or type(text) is not str
        or text != telegram_integration.TELEGRAM_IMAGE_PLACEHOLDER
        or not isinstance(meta, dict)
    ):
        return False

    telegram_photo = meta.get("telegram_photo")
    if isinstance(telegram_photo, dict) and bool(telegram_photo):
        return True

    attachments = meta.get("attachments")
    if not isinstance(attachments, list):
        return False
    return any(
        isinstance(attachment, dict)
        and attachment.get("kind") == "image"
        and isinstance(attachment.get("mime"), str)
        and attachment["mime"].lower().startswith("image/")
        for attachment in attachments
    )


class _TelegramAttachmentOnlyFormationSource(ValueError):
    """Signal a confirmed server-proven Telegram attachment-only source."""


def _load_natural_ingress_formation_source(
    canonical_message_id: int,
    *,
    channel: str,
    source: str,
) -> tuple[int, str]:
    if type(canonical_message_id) is not int or canonical_message_id <= 0:
        raise ValueError("invalid_natural_ingress_source")
    if (channel, source) not in {
        ("web", "relay"),
        ("telegram", "telegram"),
    }:
        raise ValueError("invalid_natural_ingress_source")

    with db() as conn:
        row = conn.execute(
            """SELECT id,direction,kind,text,meta
               FROM messages WHERE id=?""",
            (canonical_message_id,),
        ).fetchone()

    if (
        row is None
        or row["direction"] != "in"
        or row["kind"] != "user"
        or type(row["text"]) is not str
        or not row["text"].strip()
    ):
        raise ValueError("invalid_natural_ingress_source")

    try:
        meta = json.loads(row["meta"] or "{}")
    except (TypeError, ValueError, json.JSONDecodeError):
        raise ValueError("invalid_natural_ingress_source") from None

    if (
        not isinstance(meta, dict)
        or meta.get("channel") != channel
        or meta.get("source") != source
    ):
        raise ValueError("invalid_natural_ingress_source")
    if _telegram_attachment_only_formation_source(
        row["text"],
        meta,
        channel=channel,
        source=source,
    ):
        raise _TelegramAttachmentOnlyFormationSource(
            "telegram_attachment_only_formation_source"
        )

    return int(row["id"]), row["text"]


async def _run_natural_ingress_memory_formation_shadow_task(
    *,
    canonical_message_id: int,
    channel: str,
    source: str,
    generation_callable,
) -> None:
    try:
        canonical_id, source_text = await asyncio.to_thread(
            _load_natural_ingress_formation_source,
            canonical_message_id,
            channel=channel,
            source=source,
        )
    except asyncio.CancelledError:
        raise
    except _TelegramAttachmentOnlyFormationSource:
        _log_memory_formation_shadow(
            status="skipped", category="source_ineligible",
        )
        return
    except Exception:
        _log_memory_formation_shadow(
            status="failed", category="source_unavailable",
        )
        return

    try:
        provider_defaults = await asyncio.to_thread(
            deployment_config.resolve_kelivo_provider_contract_defaults,
            os.environ,
            DEPLOYMENT.loop_config,
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        _log_memory_formation_shadow(
            status="failed", category="extractor_unavailable",
        )
        return

    async def extractor(text: str):
        return await memory_formation_extractor.extract_auto_memory_proposals(
            generation_callable,
            text,
            provider_model=provider_defaults.provider_model,
            provider_prompt_contract_version=(
                kelivo_service.PROMPT_CONTRACT_VERSION
            ),
        )

    formation_kwargs = {
        "max_item_chars": DEPLOYMENT.memory.max_item_chars,
    }
    if DEPLOYMENT.memory.auto_candidate_persistence_enabled:
        formation_kwargs["accepted_proposals_callable"] = (
            _persist_accepted_memory_proposals
        )

    result = await memory_formation_integration.run_memory_formation_shadow(
        canonical_id,
        source_text,
        extractor,
        **formation_kwargs,
    )

    if result.status == "completed":
        _log_memory_formation_shadow(
            status="completed",
            proposal_count=result.proposal_count,
            candidate_count=result.candidate_count,
        )
    else:
        _log_memory_formation_shadow(
            status="failed", category=result.category,
        )


def _schedule_natural_ingress_memory_formation_shadow(
    *,
    canonical_message_id: int,
    channel: str,
    source: str,
    generation_callable,
) -> bool:
    if (
        not DEPLOYMENT.memory.auto_formation_enabled
        or not DEPLOYMENT.memory.natural_ingress_formation_enabled
    ):
        return False
    if (channel, source) not in {
        ("web", "relay"),
        ("telegram", "telegram"),
    }:
        return False
    if (channel, source) == ("telegram", "telegram"):
        try:
            _load_natural_ingress_formation_source(
                canonical_message_id,
                channel=channel,
                source=source,
            )
        except _TelegramAttachmentOnlyFormationSource:
            return False
        except Exception:
            _log_memory_formation_shadow(
                status="failed", category="source_unavailable",
            )
            return False
    if generation_callable is None:
        _log_memory_formation_shadow(
            status="failed", category="extractor_unavailable",
        )
        return False
    if getattr(app.state, "shutting_down", False):
        _log_memory_formation_shadow(status="skipped", category="shutdown")
        return False

    existing = getattr(app.state, "memory_formation_shadow_task", None)
    if existing is not None and not existing.done():
        _log_memory_formation_shadow(status="skipped", category="busy")
        return False

    try:
        task = asyncio.create_task(
            _run_natural_ingress_memory_formation_shadow_task(
                canonical_message_id=canonical_message_id,
                channel=channel,
                source=source,
                generation_callable=generation_callable,
            )
        )
    except Exception:
        _log_memory_formation_shadow(
            status="failed", category="scheduler_unavailable",
        )
        return False

    app.state.memory_formation_shadow_task = task
    task.add_done_callback(_memory_formation_shadow_done)
    return True

def _schedule_memory_formation_shadow(
    *,
    client_id: str,
    idempotency_key: str,
    provider_model: str,
    generation_callable,
) -> bool:
    if not DEPLOYMENT.memory.auto_formation_enabled:
        return False
    if getattr(app.state, "shutting_down", False):
        _log_memory_formation_shadow(status="skipped", category="shutdown")
        return False
    existing = getattr(app.state, "memory_formation_shadow_task", None)
    if existing is not None and not existing.done():
        _log_memory_formation_shadow(status="skipped", category="busy")
        return False
    try:
        task = asyncio.create_task(_run_memory_formation_shadow_task(
            client_id=client_id,
            idempotency_key=idempotency_key,
            provider_model=provider_model,
            generation_callable=generation_callable,
        ))
    except Exception:
        _log_memory_formation_shadow(
            status="failed", category="scheduler_unavailable",
        )
        return False
    app.state.memory_formation_shadow_task = task
    task.add_done_callback(_memory_formation_shadow_done)
    return True


# ---------------------------------------------------------------------------
# app
# ---------------------------------------------------------------------------

def _request_worker_restart() -> None:
    os.kill(os.getpid(), signal.SIGTERM)


def _telegram_worker_done(task: asyncio.Task) -> None:
    if not DEPLOYMENT.render_telegram_mvp or getattr(app.state, "shutting_down", False):
        return
    if not task.cancelled():
        try:
            task.exception()
        except (asyncio.CancelledError, Exception):
            pass
    if getattr(app.state, "worker_restart_requested", False):
        return
    app.state.worker_restart_requested = True
    print("[telegram-worker] terminal task exit; requesting process restart", flush=True)
    _request_worker_restart()


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    print("[web-push] " + ("signer ready" if PUSH_KEY else "disabled"), flush=True)
    worker_task = None
    app.state.shutting_down = False
    app.state.worker_restart_requested = False
    app.state.telegram_worker_task = None
    app.state.memory_formation_shadow_task = None
    if TELEGRAM.enabled:
        worker = TelegramWorker(DB_PATH, TELEGRAM, dispatch_telegram_generation)
        app.state.telegram_worker = worker
        worker_task = asyncio.create_task(worker.run_forever())
        worker_task.add_done_callback(_telegram_worker_done)
        app.state.telegram_worker_task = worker_task
    from backend import postcard_worker, web_companion
    from types import SimpleNamespace
    reminder_task = asyncio.create_task(web_companion.reminders(SimpleNamespace(
        DB_PATH=DB_PATH, app_subs=app_subs, app_payload=app_payload, broadcast=broadcast,
        notification_from_message=notification_from_message, push_to_all=push_to_all)))
    post_notices = asyncio.create_task(postcard_worker.notifications(DB_PATH, push_to_all))
    try:
        yield
    finally:
        app.state.shutting_down = True
        post_notices.cancel()
        reminder_task.cancel()
        await asyncio.gather(post_notices, reminder_task, return_exceptions=True)
        await push_delivery.close()
        shadow_task = getattr(app.state, "memory_formation_shadow_task", None)
        if shadow_task is not None:
            shadow_task.cancel()
            try:
                await shadow_task
            except asyncio.CancelledError:
                pass
        app.state.memory_formation_shadow_task = None
        if worker_task:
            worker_task.cancel()
            try:
                await worker_task
            except asyncio.CancelledError:
                pass
        app.state.telegram_worker_task = None


app = FastAPI(
    lifespan=lifespan,
    docs_url=None if DEPLOYMENT.render_telegram_mvp else "/docs",
    redoc_url=None if DEPLOYMENT.render_telegram_mvp else "/redoc",
    openapi_url=None if DEPLOYMENT.render_telegram_mvp else "/openapi.json",
)


class OperitQueryRedactionMiddleware:
    """Discard query strings before routing and before Uvicorn formats its access line."""

    def __init__(self, wrapped_app):
        self.wrapped_app = wrapped_app

    async def __call__(self, scope, receive, send):
        if (
            scope.get("type") == "http"
            and scope.get("path") == "/v1/operit/share"
            and scope.get("query_string")
        ):
            # Uvicorn retains this same scope object until access logging. Mutating it
            # prevents a rejected ?token= value or shared URL from entering that log.
            scope["query_string"] = b""
        await self.wrapped_app(scope, receive, send)


app.add_middleware(OperitQueryRedactionMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOW_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/healthz")
async def healthz():
    return {"ok": True}


def _database_ready() -> bool:
    if CORE_STARTUP_ERROR:
        return False
    try:
        uri = Path(DB_PATH).resolve(strict=False).as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            channel_store.validate_core_schema_v1_v6(
                conn, require_relay_tables=True,
            )
            return True
    except (OSError, sqlite3.Error, ValueError):
        return False


async def _api_loop_ready() -> bool:
    if DEPLOYMENT.render_telegram_mvp and not API_LOOP_EXPECTED_NONCE:
        return False
    try:
        async with httpx.AsyncClient(timeout=0.5, trust_env=False) as client:
            response = await client.get(f"http://127.0.0.1:{DEPLOYMENT.loop_port}/healthz")
        if response.status_code < 200 or response.status_code >= 300:
            return False
        payload = response.json()
        expected = API_LOOP_EXPECTED_NONCE
        nonce_matches = (
            isinstance(payload, dict)
            and isinstance(payload.get("instance_nonce"), str)
            and (not DEPLOYMENT.render_telegram_mvp or hmac.compare_digest(payload["instance_nonce"], expected))
        )
        return bool(payload.get("ok") is True and payload.get("service") == "api_loop" and nonce_matches)
    except Exception:
        return False


def _persistent_paths_ready() -> bool:
    if not DEPLOYMENT.render_telegram_mvp:
        return True
    paths = (DEPLOYMENT.db_path, DEPLOYMENT.upload_dir, DEPLOYMENT.brain_file, DEPLOYMENT.loop_config)
    if not all(deployment_config.path_within_root(path, DEPLOYMENT.persistent_root) for path in paths):
        return False
    return (
        DEPLOYMENT.db_path.is_file()
        and DEPLOYMENT.upload_dir.is_dir()
        and DEPLOYMENT.brain_file.is_file()
        and DEPLOYMENT.loop_config.parent.is_dir()
        and DEPLOYMENT.db_path.parent.is_dir()
    )


@app.get("/readyz")
async def readyz():
    worker_task = getattr(app.state, "telegram_worker_task", None)
    checks = {
        "database": await asyncio.to_thread(_database_ready),
        "persistent_path": await asyncio.to_thread(_persistent_paths_ready),
        "brain_target": brain_target() == "loop",
        "telegram_config": TELEGRAM.requested and TELEGRAM.enabled,
        "telegram_worker": worker_task is not None and not worker_task.done(),
        "api_loop": await _api_loop_ready(),
    }
    if not checks["database"]:
        memory_ready, memory_error = False, ""
    elif MEMORY_STARTUP_ERROR:
        memory_ready, memory_error = False, MEMORY_STARTUP_ERROR
    else:
        memory_ready, memory_error = await asyncio.to_thread(MEMORY_SERVICE.readiness)
    checks["memory_core"] = memory_ready
    if DEPLOYMENT.memory.explicit_entry_enabled:
        checks["memory_explicit_entry"] = bool(
            MEMORY_EXPLICIT_ENTRY_SERVICES is not None
            and not MEMORY_EXPLICIT_ENTRY_ERROR
        )
    if DEPLOYMENT.memory.auto_candidate_persistence_enabled:
        checks["memory_auto_candidate_persistence"] = bool(
            memory_ready
            and MEMORY_PRIVILEGED_RUNTIME is not None
            and MEMORY_CANDIDATE_PERSISTENCE is not None
            and not MEMORY_CANDIDATE_PERSISTENCE_ERROR
        )
    candidate_review_ready = False
    candidate_review_error = ""
    if DEPLOYMENT.memory.candidate_review_enabled:
        if not checks["database"]:
            candidate_review_ready = False
            candidate_review_error = "candidate_review_schema_invalid"
        elif MEMORY_CANDIDATE_REVIEW_ERROR:
            candidate_review_ready = False
            candidate_review_error = _safe_candidate_review_category(
                MEMORY_CANDIDATE_REVIEW_ERROR
            )
        elif not memory_ready:
            candidate_review_ready = False
            candidate_review_error = (
                "candidate_review_schema_invalid"
                if MEMORY_STARTUP_ERROR
                else "candidate_review_unavailable"
            )
        elif MEMORY_CANDIDATE_REVIEW_SERVICE is None:
            candidate_review_ready = False
            candidate_review_error = "candidate_review_unavailable"
        else:
            candidate_review_ready, candidate_review_error = (
                await asyncio.to_thread(
                    MEMORY_CANDIDATE_REVIEW_SERVICE.readiness
                )
            )
            candidate_review_error = _safe_candidate_review_category(
                candidate_review_error,
                "candidate_review_unavailable",
            ) if not candidate_review_ready else ""
        checks["memory_candidate_review"] = bool(candidate_review_ready)
    candidate_decision_error = ""
    if DEPLOYMENT.memory.candidate_decisions_enabled:
        if not checks["database"] or MEMORY_STARTUP_ERROR:
            candidate_decision_ready = False
            candidate_decision_error = "candidate_decision_schema_invalid"
        elif MEMORY_CANDIDATE_DECISION_ERROR:
            candidate_decision_ready = False
            candidate_decision_error = _safe_candidate_decision_category(
                MEMORY_CANDIDATE_DECISION_ERROR
            )
        elif not memory_ready:
            candidate_decision_ready = False
            candidate_decision_error = (
                "candidate_decision_profile_mismatch"
                if memory_error == "memory_fingerprint_profile_mismatch"
                else "candidate_decision_configuration_invalid"
            )
        elif (
            MEMORY_PRIVILEGED_RUNTIME is None
            or MEMORY_CANDIDATE_DECISION_SERVICE is None
            or MEMORY_CANDIDATE_DECISION_OPERATOR is None
            or MEMORY_CANDIDATE_DECISION_MCP is None
        ):
            candidate_decision_ready = False
            candidate_decision_error = "runtime_authority_invalid"
        else:
            writer_ready, writer_error = (
                await asyncio.to_thread(
                    MEMORY_CANDIDATE_DECISION_SERVICE.readiness
                )
            )
            if not writer_ready:
                candidate_decision_ready = False
                candidate_decision_error = _safe_candidate_decision_category(
                    writer_error
                )
            elif (
                not candidate_review_ready
                or MEMORY_CANDIDATE_REVIEW_SERVICE is None
            ):
                candidate_decision_ready = False
                candidate_decision_error = {
                    "candidate_review_schema_invalid": (
                        "candidate_decision_schema_invalid"
                    ),
                    "candidate_review_profile_mismatch": (
                        "candidate_decision_profile_mismatch"
                    ),
                }.get(
                    candidate_review_error,
                    "candidate_decision_state_invalid",
                )
            else:
                candidate_decision_ready = True
                candidate_decision_error = ""
        checks["memory_candidate_decisions"] = bool(candidate_decision_ready)
    if DEPLOYMENT.kelivo.enabled:
        checks["kelivo"] = await asyncio.to_thread(
            kelivo_service.client_mapping_ready,
            DB_PATH,
            DEPLOYMENT.kelivo.client_id,
            DEPLOYMENT.kelivo.api_session,
        )
    if DEPLOYMENT.operit_share.enabled:
        checks["operit_share"] = await asyncio.to_thread(
            kelivo_service.client_mapping_ready,
            DB_PATH,
            DEPLOYMENT.operit_share.client_id,
            DEPLOYMENT.operit_share.api_session,
        )
    gating_checks = {
        name: value for name, value in checks.items()
        if name != "memory_core" or DEPLOYMENT.memory.enabled
    }
    ready = all(gating_checks.values())
    payload = {"ready": ready, "checks": checks, "status": "ready" if ready else "not_ready"}
    errors = {}
    if not checks["database"]:
        errors["database"] = "core_schema_invalid"
    if DEPLOYMENT.memory.enabled and memory_error:
        errors["memory_core"] = memory_error
    if (
        DEPLOYMENT.memory.explicit_entry_enabled
        and not checks["memory_explicit_entry"]
    ):
        errors["memory_explicit_entry"] = (
            MEMORY_EXPLICIT_ENTRY_ERROR or "memory_explicit_entry_invalid"
        )
    if (
        DEPLOYMENT.memory.auto_candidate_persistence_enabled
        and not checks["memory_auto_candidate_persistence"]
    ):
        errors["memory_auto_candidate_persistence"] = (
            MEMORY_CANDIDATE_PERSISTENCE_ERROR
            or _safe_memory_startup_category(
                memory_error,
                "memory_auto_candidate_persistence_unavailable",
            )
        )
    if (
        DEPLOYMENT.memory.candidate_review_enabled
        and not checks["memory_candidate_review"]
    ):
        errors["memory_candidate_review"] = (
            candidate_review_error or "candidate_review_unavailable"
        )
    if (
        DEPLOYMENT.memory.candidate_decisions_enabled
        and not checks["memory_candidate_decisions"]
    ):
        errors["memory_candidate_decisions"] = (
            candidate_decision_error or "candidate_decision_state_invalid"
        )
    if errors:
        payload["errors"] = errors
    return JSONResponse(payload, status_code=200 if ready else 503)


# ---- Kelivo OpenAI-compatible API ----------------------------------------

def _completion_error(
    channel: str, status_code: int, category: str, *, retry_after: int | None = None,
) -> JSONResponse:
    if channel == "operit_share":
        if status_code == 429:
            category = "rate_limit_error"
        elif category in {
            "idempotency_in_progress", "idempotency_conflict", "request_not_dispatchable",
            "automatic_identity_changed", "failed",
        }:
            category = "idempotency_conflict"
        elif "uncertain" in category or status_code == 504:
            category = "dispatch_uncertain"
        elif status_code >= 500:
            category = "service_unavailable"
    return kelivo_error(status_code, category, retry_after=retry_after)


async def _run_completion_state_machine(
    validated: kelivo_service.ValidatedCompletion,
    *, client_id: str, model_alias: str,
    provider_defaults: deployment_config.KelivoProviderDefaults,
    effective_temperature: float, effective_max_tokens: int,
    persona_source: str, idempotency_key: str = "",
    automatic_contract: kelivo_service.FrozenRequestContract | None = None,
    channel: str = "kelivo", source: str | None = None,
) -> JSONResponse:
    try:
        automatic_fingerprint = ""
        if automatic_contract is not None:
            automatic_fingerprint = (
                automatic_contract.automatic_fingerprint
                or automatic_contract.request_identity_hash
            )
        lock_key = automatic_fingerprint if automatic_contract is not None else idempotency_key
        async with KELIVO_KEY_LOCKS.hold(client_id, lock_key):
            if automatic_contract is not None:
                prepared = await asyncio.to_thread(
                    kelivo_service.lookup_automatic_request,
                    DB_PATH, client_id, automatic_fingerprint,
                )
            else:
                prepared = await asyncio.to_thread(
                    kelivo_service.lookup_request, DB_PATH, client_id,
                    idempotency_key, validated, KELIVO_PERSONA,
                    provider_defaults.provider_model, effective_temperature, effective_max_tokens,
                )
            if prepared is None:
                if automatic_contract is not None:
                    prepare_task = asyncio.create_task(asyncio.to_thread(
                        kelivo_service.prepare_automatic_request,
                        DB_PATH, client_id, automatic_fingerprint, validated, automatic_contract,
                        persona_source=persona_source,
                        provider_model=provider_defaults.provider_model,
                        effective_temperature=effective_temperature,
                        effective_max_tokens=effective_max_tokens,
                        replay_seconds=DEPLOYMENT.kelivo.auto_idempotency_replay_seconds,
                        rate_limit=DEPLOYMENT.kelivo.rate_limit_per_minute, rate_window_seconds=60,
                    ))
                else:
                    prepare_task = asyncio.create_task(asyncio.to_thread(
                        kelivo_service.prepare_request, DB_PATH, client_id,
                        idempotency_key, validated, persona_text=KELIVO_PERSONA,
                        persona_source=persona_source,
                        provider_model=provider_defaults.provider_model,
                        effective_temperature=effective_temperature,
                        effective_max_tokens=effective_max_tokens,
                        rate_limit=DEPLOYMENT.kelivo.rate_limit_per_minute, rate_window_seconds=60,
                    ))
                try:
                    prepared = await asyncio.shield(prepare_task)
                except asyncio.CancelledError:
                    prepared = await asyncio.shield(prepare_task)
                    if prepared.idempotency_key:
                        idempotency_key = prepared.idempotency_key
                    if prepared.action == "prepared":
                        await asyncio.to_thread(
                            kelivo_service.fail_request, DB_PATH, client_id,
                            idempotency_key, "request_cancelled_before_dispatch", False,
                        )
                    raise
            if prepared.idempotency_key:
                idempotency_key = prepared.idempotency_key
    except kelivo_service.KelivoError as exc:
        return _completion_error(
            channel, exc.status_code, exc.category, retry_after=exc.retry_after,
        )
    except (sqlite3.Error, OSError):
        return _completion_error(channel, 503, "temporarily_unavailable")
    if prepared.action == "replay":
        return JSONResponse(prepared.response)
    if prepared.action == "blocked":
        return _completion_error(
            channel, 409, prepared.error_category or "request_not_dispatchable",
        )

    lease = None
    try:
        lease = await KELIVO_ADMISSION.acquire(client_id)
        prepared = await asyncio.to_thread(
            kelivo_service.begin_dispatch, DB_PATH, client_id,
            idempotency_key, stale_seconds=DEPLOYMENT.kelivo.stale_dispatch_seconds,
        )
    except kelivo_service.KelivoError as exc:
        if lease:
            lease.release()
        try:
            await asyncio.to_thread(
                kelivo_service.fail_request, DB_PATH, client_id,
                idempotency_key, exc.category, False,
            )
        except Exception:
            pass
        return _completion_error(
            channel, exc.status_code, exc.category, retry_after=exc.retry_after,
        )
    except (sqlite3.Error, OSError):
        if lease:
            lease.release()
        try:
            await asyncio.to_thread(
                kelivo_service.fail_request, DB_PATH, client_id,
                idempotency_key, "dispatch_state_unavailable", False,
            )
        except Exception:
            pass
        return _completion_error(channel, 503, "temporarily_unavailable")
    except asyncio.CancelledError:
        if lease:
            lease.release()
        try:
            await asyncio.shield(asyncio.to_thread(
                kelivo_service.fail_request, DB_PATH, client_id,
                idempotency_key, "request_cancelled_before_dispatch", False,
            ))
        except Exception:
            pass
        raise
    if prepared.action == "replay":
        lease.release()
        return JSONResponse(prepared.response)
    if prepared.action == "blocked":
        lease.release()
        return _completion_error(
            channel, 409, prepared.error_category or "request_not_dispatchable",
        )

    dispatch_started = False
    try:
        provider_messages = prepared.messages
        dispatch_context = prepared.context_bundle or {}
        if (
            channel == "kelivo"
            and DEPLOYMENT.memory.context_injection_enabled
        ):
            transient_dispatch = await asyncio.to_thread(
                memory_context_integration.prepare_transient_memory_dispatch,
                MEMORY_SERVICE,
                prepared.messages,
                enabled=True,
                smart_retrieval_enabled=(
                    DEPLOYMENT.memory.smart_retrieval_enabled
                ),
                retrieval_v2_shadow_enabled=(
                    DEPLOYMENT.memory.retrieval_v2_shadow_enabled
                ),
                retrieval_v2_active_enabled=(
                    DEPLOYMENT.memory.retrieval_v2_active_enabled
                ),
            )
            if transient_dispatch.retrieval_v2_shadow_report is not None:
                try:
                    _log_memory_retrieval_v2_shadow(
                        transient_dispatch.retrieval_v2_shadow_report
                    )
                except BaseException:
                    pass
            if transient_dispatch.retrieval_v2_active_report is not None:
                try:
                    _log_memory_retrieval_v2_active(
                        transient_dispatch.retrieval_v2_active_report
                    )
                except BaseException:
                    pass
            provider_messages = transient_dispatch.provider_messages
            if transient_dispatch.memory_applied:
                dispatch_context = dict(dispatch_context)
                dispatch_context["transient_memory_dispatch"] = (
                    kelivo_service.TRANSIENT_MEMORY_DISPATCH_VERSION
                )
        if KELIVO_GENERATOR is None:
            raise kelivo_service.GenerationError("generation_service_unavailable", False)
        dispatch_started = True
        result = await KELIVO_GENERATOR(
            provider_messages,
            prepared.api_session,
            prepared.provider_model,
            prepared.temperature,
            prepared.max_tokens,
            dispatch_context,
        )
        completion_task = asyncio.create_task(asyncio.to_thread(
            kelivo_service.complete_request, DB_PATH, client_id,
            idempotency_key, model_alias, result, channel=channel, source=source,
        ))
        try:
            response = await asyncio.shield(completion_task)
        except asyncio.CancelledError:
            await asyncio.shield(completion_task)
            raise
    except memory_context_integration.MemoryContextIntegrationError:
        try:
            await asyncio.to_thread(
                kelivo_service.fail_request, DB_PATH, client_id,
                idempotency_key, "memory_context_unavailable", False,
            )
        except Exception:
            pass
        return _completion_error(channel, 503, "memory_context_unavailable")
    except kelivo_service.GenerationError as exc:
        try:
            await asyncio.to_thread(
                kelivo_service.fail_request, DB_PATH, client_id,
                idempotency_key, exc.category, exc.uncertain,
            )
        except Exception:
            pass
        return _completion_error(channel, 504 if exc.uncertain else 502, exc.category)
    except kelivo_service.KelivoError as exc:
        return _completion_error(
            channel, exc.status_code, exc.category, retry_after=exc.retry_after,
        )
    except asyncio.CancelledError:
        if dispatch_started:
            try:
                await asyncio.shield(asyncio.to_thread(
                    kelivo_service.fail_request, DB_PATH, client_id,
                    idempotency_key, "client_cancelled_after_dispatch", True,
                ))
            except Exception:
                pass
        else:
            try:
                await asyncio.shield(asyncio.to_thread(
                    kelivo_service.fail_request, DB_PATH, client_id,
                    idempotency_key, "request_cancelled_before_dispatch", False,
                ))
            except Exception:
                pass
        raise
    except Exception:
        try:
            await asyncio.to_thread(
                kelivo_service.fail_request, DB_PATH, client_id, idempotency_key,
                "unexpected_generation_error", True,
            )
        except Exception:
            pass
        return _completion_error(channel, 504, "unexpected_generation_error")
    finally:
        if lease:
            lease.release()
    if channel == "kelivo" and DEPLOYMENT.memory.auto_formation_enabled:
        try:
            _schedule_memory_formation_shadow(
                client_id=client_id,
                idempotency_key=idempotency_key,
                provider_model=prepared.provider_model,
                generation_callable=KELIVO_GENERATOR,
            )
        except Exception:
            _log_memory_formation_shadow(
                status="failed", category="scheduler_unavailable",
            )
    return JSONResponse(response)

@app.get("/v1/models")
async def kelivo_models(request: Request):
    try:
        check_kelivo_auth(request)
    except HTTPException as exc:
        return kelivo_error(exc.status_code, "unauthorized" if exc.status_code == 401 else "not_found")
    return {
        "object": "list",
        "data": [{
            "id": DEPLOYMENT.kelivo.model_alias,
            "object": "model",
            "created": 0,
            "owned_by": "ouou-home",
        }],
    }


@app.post("/v1/chat/completions")
async def kelivo_chat_completions(request: Request):
    try:
        check_kelivo_auth(request)
    except HTTPException as exc:
        return kelivo_error(exc.status_code, "unauthorized" if exc.status_code == 401 else "not_found")
    encoding = request.headers.get("content-encoding", "").strip().lower()
    if encoding not in {"", "identity"}:
        return kelivo_error(415, "content_encoding_not_supported")
    content_length = request.headers.get("content-length")
    try:
        if content_length and (
            not content_length.isascii() or not content_length.isdecimal()
        ):
            return kelivo_error(400, "invalid_content_length")
        if content_length and int(content_length) > kelivo_service.MAX_BODY_BYTES:
            return kelivo_error(413, "request_body_too_large")
    except ValueError:
        return kelivo_error(400, "invalid_content_length")
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > kelivo_service.MAX_BODY_BYTES:
            return kelivo_error(413, "request_body_too_large")
    try:
        payload = json.loads(
            bytes(raw), object_pairs_hook=_reject_duplicate_json_keys, parse_constant=_reject_json_constant
        )
        _validate_json_complexity(payload)
        validated = kelivo_service.validate_completion(payload, DEPLOYMENT.kelivo.model_alias)
        raw_idempotency_key = request.headers.get("idempotency-key")
        idempotency_mode = "explicit"
        if raw_idempotency_key is None and DEPLOYMENT.kelivo.auto_idempotency_enabled:
            idempotency_mode = "automatic"
            idempotency_key = ""
        else:
            # Present-but-empty/invalid values never fall through to compatibility mode.
            idempotency_key = kelivo_service.validate_idempotency_key(raw_idempotency_key)
        provider_defaults = await asyncio.to_thread(
            deployment_config.resolve_kelivo_provider_contract_defaults,
            os.environ, DEPLOYMENT.loop_config,
        )
        effective_temperature = (
            validated.temperature if validated.temperature is not None else provider_defaults.temperature
        )
        effective_max_tokens = (
            validated.max_tokens if validated.max_tokens is not None else provider_defaults.max_tokens
        )
        await asyncio.to_thread(
            kelivo_service.recover_dispatching_requests, DB_PATH,
            stale_seconds=DEPLOYMENT.kelivo.stale_dispatch_seconds,
            category="dispatch_expired",
        )
        automatic_contract = None
        if idempotency_mode == "automatic":
            automatic_contract = await asyncio.to_thread(
                kelivo_service.freeze_automatic_request,
                DB_PATH, DEPLOYMENT.kelivo.client_id, validated,
                persona_text=KELIVO_PERSONA, persona_source=KELIVO_PERSONA_SOURCE,
                provider_model=provider_defaults.provider_model,
                effective_temperature=effective_temperature, effective_max_tokens=effective_max_tokens,
            )
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError, RecursionError):
        return kelivo_error(400, "malformed_json")
    except MemoryError:
        return kelivo_error(413, "request_body_too_large")
    except kelivo_service.KelivoError as exc:
        return kelivo_error(exc.status_code, exc.category, retry_after=exc.retry_after)
    except deployment_config.DeploymentConfigError:
        return kelivo_error(503, "provider_contract_unavailable")
    except (sqlite3.Error, OSError):
        return kelivo_error(503, "temporarily_unavailable")
    return await _run_completion_state_machine(
        validated,
        client_id=DEPLOYMENT.kelivo.client_id,
        model_alias=DEPLOYMENT.kelivo.model_alias,
        provider_defaults=provider_defaults,
        effective_temperature=effective_temperature,
        effective_max_tokens=effective_max_tokens,
        persona_source=KELIVO_PERSONA_SOURCE,
        idempotency_key=idempotency_key,
        automatic_contract=automatic_contract,
    )


@app.post("/v1/operit/share")
async def operit_share(request: Request):
    try:
        check_operit_share_auth(request)
    except HTTPException as exc:
        category = "authentication_error" if exc.status_code == 401 else "endpoint_disabled"
        return kelivo_error(exc.status_code, category)

    encodings = request.headers.getlist("content-encoding")
    if len(encodings) > 1:
        return kelivo_error(422, "invalid_request_error")
    encoding = (encodings[0] if encodings else "").strip().lower()
    if encoding not in {"", "identity"}:
        return kelivo_error(422, "invalid_request_error")
    content_lengths = request.headers.getlist("content-length")
    if len(content_lengths) > 1:
        return kelivo_error(422, "invalid_request_error")
    content_length = content_lengths[0] if content_lengths else None
    if content_length and (
        len(content_length) > 20
        or not content_length.isascii()
        or not content_length.isdecimal()
    ):
        return kelivo_error(422, "invalid_request_error")
    if content_length and int(content_length) > kelivo_service.MAX_BODY_BYTES:
        return kelivo_error(413, "request_too_large")
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > kelivo_service.MAX_BODY_BYTES:
            return kelivo_error(413, "request_too_large")
    try:
        payload = json.loads(
            bytes(raw), object_pairs_hook=_reject_duplicate_json_keys,
            parse_constant=_reject_json_constant,
        )
        _validate_json_complexity(payload)
        validated = kelivo_service.validate_operit_share(
            payload, DEPLOYMENT.operit_share.model_alias,
        )
        provider_defaults = await asyncio.to_thread(
            deployment_config.resolve_kelivo_provider_contract_defaults,
            os.environ, DEPLOYMENT.loop_config,
        )
        effective_temperature = (
            validated.temperature
            if validated.temperature is not None else provider_defaults.temperature
        )
        effective_max_tokens = (
            validated.max_tokens
            if validated.max_tokens is not None else provider_defaults.max_tokens
        )
        await asyncio.to_thread(
            kelivo_service.recover_dispatching_requests, DB_PATH,
            stale_seconds=DEPLOYMENT.kelivo.stale_dispatch_seconds,
            category="dispatch_expired",
        )
        automatic_contract = await asyncio.to_thread(
            kelivo_service.freeze_automatic_request,
            DB_PATH, DEPLOYMENT.operit_share.client_id, validated,
            persona_text=KELIVO_PERSONA, persona_source=KELIVO_PERSONA_SOURCE,
            provider_model=provider_defaults.provider_model,
            effective_temperature=effective_temperature,
            effective_max_tokens=effective_max_tokens,
            identity_scope=kelivo_service.OPERIT_SHARE_IDENTITY_SCOPE,
            include_canonical_history=True,
        )
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError, RecursionError):
        return kelivo_error(422, "invalid_request_error")
    except MemoryError:
        return kelivo_error(413, "request_too_large")
    except kelivo_service.KelivoError as exc:
        category = "request_too_large" if exc.category.startswith("json_") else exc.category
        status_code = 413 if category == "request_too_large" else exc.status_code
        return kelivo_error(status_code, category, retry_after=exc.retry_after)
    except deployment_config.DeploymentConfigError:
        return kelivo_error(503, "service_unavailable")
    except (sqlite3.Error, OSError):
        return kelivo_error(503, "service_unavailable")
    return await _run_completion_state_machine(
        validated,
        client_id=DEPLOYMENT.operit_share.client_id,
        model_alias=DEPLOYMENT.operit_share.model_alias,
        provider_defaults=provider_defaults,
        effective_temperature=effective_temperature,
        effective_max_tokens=effective_max_tokens,
        persona_source=KELIVO_PERSONA_SOURCE,
        automatic_contract=automatic_contract,
        channel="operit_share",
        source="operit",
    )


# ---- AI side ---------------------------------------------------------------

@app.get("/channel/in")
async def channel_in(request: Request, since: int = 0, limit: int = 100):
    """SSE stream the plugin holds open. The human's messages get pushed down here."""
    check_auth(request)
    backlog = [plugin_payload(m) for m in inbound_history(since, min(limit, 500))]
    return StreamingResponse(sse_stream(plugin_subs, request, backlog), media_type="text/event-stream", headers=SSE_HEADERS)


@app.post("/channel/out")
async def channel_out(request: Request):
    """The AI's reply/react. Persist + fan out to the PWA."""
    check_auth(request)
    body = await request.json()
    kind = body.get("type", "reply")
    if kind in ("thinking_delta", "reply_delta"):
        return await handle_stream_delta(kind, body)
    if kind == "thinking":
        if (body.get("public_summary") is not True or not isinstance(body.get("text"), str)
                or not isinstance(body.get("api_session", ""), str)):
            return {"ok": True, "saved": False}
        body = {**_summary_meta(body), "text": body.get("text", "")}
    if kind == "react":
        # An emoji reaction attached to an existing message's meta.reactions; no new
        # message is created. An empty emoji clears that reaction.
        try:
            target_id = int(body.get("id"))
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="react: numeric id required")
        emoji = (body.get("emoji") or "").strip()
        reactions = set_reaction(target_id, "ai", emoji)
        if reactions is None:
            raise HTTPException(status_code=404, detail="react: message not found")
        await broadcast(app_subs, {"type": "reaction", "id": target_id, "reactions": reactions, "by": "ai"})
        # A react is also the AI "acting" once — clear the typing indicator so the
        # header doesn't stay stuck typing when no reply follows.
        await broadcast(app_subs, {"type": "typing", "active": False})
        return {"id": target_id, "reactions": reactions}
    text = body.get("text", "")
    meta = {k: v for k, v in body.items() if k not in ("type", "text")}
    completion = telegram_completion_for({"kind": kind, "text": text, "meta": meta})
    if completion:
        msg = completion["message"]
        if completion.get("duplicate"):
            return {"id": msg["id"], "duplicate": True}
    else:
        if meta.get("channel") == "telegram":
            raise HTTPException(status_code=409, detail="telegram correlation rejected")
        msg = save_message("out", kind, text, meta)
    # A completed summary can precede the actual answer by several seconds.
    if kind != "thinking":
        await broadcast(app_subs, {"type": "typing", "active": False})
    await broadcast(app_subs, app_payload(msg))
    # Only the final reply is eligible, never progress or reasoning.
    if kind == "reply":
        try:
            await push_to_all(notification_from_message(msg), message=msg)
        except Exception:
            pass  # a push failure must never affect persistence/fan-out
    return {"id": msg["id"]}


# ---- human side ------------------------------------------------------------

@app.post("/app/send")
async def app_send(request: Request):
    """Human types in the PWA. Persist, push to the AI (plugin), echo to other PWA tabs."""
    check_auth(request)
    body = await request.json()
    text = (body.get("text") or "").strip()
    attachments = body.get("attachments") if isinstance(body.get("attachments"), list) else []
    api_session = str(body.get("api_session") or body.get("session_id") or "").strip()
    if api_session:
        from backend import chat_choices
        if await asyncio.to_thread(chat_choices.muted, DB_PATH, api_session) and (
                attachments or "call" in body or "handoff" in body or not chat_choices.expressive(text)):
            raise HTTPException(409, detail="emoji_only")
    # Correlation only: a history receipt must never cause another dispatch.
    from backend.web_send_receipt import request_meta
    receipt_meta = request_meta(body)
    quotable = (api_session and bool(receipt_meta) and (text or attachments)
                and not any(k in body for k in ("call", "handoff", "song_gift", "night_pickup", "keepsake"))
                and brain_target() == "loop" and globals().get("_WEB_SESSION_CONTEXT_INSTALLED"))
    if quotable:
        receipt_meta["web_quote_enabled"] = True
    if "quote_id" in body:
        if not quotable or type(body["quote_id"]) is not int or body["quote_id"] <= 0:
            raise HTTPException(409, detail="quote_unavailable")
        receipt_meta["_quote_id"] = body["quote_id"]
    if "keepsake" in body:
        if (not request.headers.get("authorization", "").startswith("Bearer ") or request.query_params
                or not isinstance(body["keepsake"], dict) or not api_session or attachments or not receipt_meta
                or not text or any(k in body for k in ("call", "handoff", "chat_batch", "song_gift", "night_pickup"))
                or brain_target() != "loop" or not globals().get("_WEB_SESSION_CONTEXT_INSTALLED")):
            raise HTTPException(409, detail="citation_unavailable")
        receipt_meta["_keepsake"] = body["keepsake"]
    if "night_pickup" in body:
        if (not request.headers.get("authorization", "").startswith("Bearer ") or request.query_params
                or not isinstance(body["night_pickup"], str) or not api_session or attachments or not receipt_meta
                or not text or any(k in body for k in ("call","handoff","chat_batch","song_gift"))
                or brain_target() != "loop" or not globals().get("_WEB_SESSION_CONTEXT_INSTALLED")):
            raise HTTPException(409, detail="pickup_unavailable")
        receipt_meta["_night_pickup"] = body["night_pickup"]
    if "song_gift" in body:
        if (not request.headers.get("authorization", "").startswith("Bearer ") or request.query_params
                or not isinstance(body["song_gift"],dict) or not api_session or attachments or not receipt_meta
                or not text or any(k in body for k in ("call","handoff","chat_batch"))
                or brain_target() != "loop" or not globals().get("_WEB_SESSION_CONTEXT_INSTALLED")):
            raise HTTPException(409, detail="gift_unavailable")
        receipt_meta["_song_gift"] = body["song_gift"]
    if body.get("chat_batch") is True and api_session and receipt_meta and not attachments and (
            "call" not in body and "handoff" not in body and 1 <= text.count("|||") < 64):
        receipt_meta["chat_batch"] = True
    if "call" in body:
        if (not request.headers.get("authorization", "").startswith("Bearer ") or request.query_params
                or not isinstance(body["call"], dict) or "handoff" in body or not receipt_meta
                or not api_session or attachments or not text or len(text)>1200 or brain_target() != "loop"
                or not globals().get("_WEB_SESSION_CONTEXT_INSTALLED")):
            raise HTTPException(409, detail="call_unavailable")
        receipt_meta["_call"] = body["call"]
    if "handoff" in body:
        if (not isinstance(body["handoff"], dict) or not text or attachments or not api_session
                or not receipt_meta or brain_target() != "loop" or not globals().get("_WEB_SESSION_CONTEXT_INSTALLED")):
            raise HTTPException(409, detail="handoff_changed")
        receipt_meta["_gt_ticket"] = body["handoff"]
    if ("time_sense" in body and api_session and text and receipt_meta and not attachments
            and not any(k in body for k in ("call", "handoff", "song_gift"))
            and request.headers.get("authorization", "").startswith("Bearer ") and not request.query_params
            and brain_target() == "loop" and globals().get("_WEB_SESSION_CONTEXT_INSTALLED")):
        from backend.web_life_time import receipt
        timing = receipt(body["time_sense"], text.count("|||") + 1 if receipt_meta.get("chat_batch") else 1)
        if timing:
            receipt_meta["_time_request"] = timing
    if "pending_windows" in body:
        from backend.pending_thoughts import narrow
        receipt_meta["pending_eligible"] = await asyncio.to_thread(narrow, DB_PATH, api_session, body["pending_windows"])
    if (body.get("still_true") is True and api_session and text and receipt_meta.get("client_request_id")
            and not attachments and not any(k in body for k in ("night_pickup", "handoff", "song_gift"))
            and receipt_meta.get("pending_eligible") is not False
            and request.headers.get("authorization", "").startswith("Bearer ") and not request.query_params
            and brain_target() == "loop" and globals().get("_WEB_SESSION_CONTEXT_INSTALLED")):
        from backend.still_true.store import admit as still_admit
        receipt_meta["still_allowed"] = await asyncio.to_thread(still_admit, DB_PATH, api_session, body.get("pending_windows"))
    if not text and not attachments:
        raise HTTPException(status_code=400, detail="empty text")
    msg = await dispatch_human_message(
        text,
        attachments=attachments,
        api_session=api_session,
        extra_meta={"channel": "web", "source": "relay", **receipt_meta, **({"client_timezone": body["timezone"]} if isinstance(body.get("timezone"), str) else {})},
    )
    if text and DEPLOYMENT.memory.natural_ingress_formation_enabled:
        try:
            _schedule_natural_ingress_memory_formation_shadow(
                canonical_message_id=msg["id"],
                channel="web",
                source="relay",
                generation_callable=KELIVO_GENERATOR,
            )
        except Exception:
            _log_memory_formation_shadow(
                status="failed", category="scheduler_unavailable",
            )
    return {"id": msg["id"]}


@app.post("/integrations/telegram/webhook")
async def telegram_webhook(request: Request):
    if not TELEGRAM.enabled:
        raise HTTPException(status_code=404, detail="integration disabled")
    received = request.headers.get("x-telegram-bot-api-secret-token", "")
    if not received or not hmac.compare_digest(received, TELEGRAM.webhook_secret):
        raise HTTPException(status_code=401, detail="invalid webhook authentication")
    content_length = request.headers.get("content-length", "")
    try:
        if content_length and int(content_length) > TELEGRAM.webhook_max_body_bytes:
            return Response(content='{"ok":false,"error":"body_too_large"}', status_code=413, media_type="application/json")
    except ValueError:
        return Response(content='{"ok":false,"error":"malformed_request"}', status_code=400, media_type="application/json")
    raw_buffer = bytearray()
    async for chunk in request.stream():
        raw_buffer.extend(chunk)
        if len(raw_buffer) > TELEGRAM.webhook_max_body_bytes:
            return Response(content='{"ok":false,"error":"body_too_large"}', status_code=413, media_type="application/json")
    raw = bytes(raw_buffer)
    try:
        body = json.loads(raw)
    except Exception:
        return Response(content='{"ok":false,"error":"malformed_json"}', status_code=400, media_type="application/json")
    update, error = validate_update(TELEGRAM, body)
    if error:
        public_reason = {
            "unsupported_update": "unsupported_update", "not_allowed": "not_allowed",
            "private_chat_required": "not_private", "commands_not_supported": "command",
            "text_required": "empty_text", "text_too_long": "text_too_long",
            "bot_sender": "bot_sender", "malformed_update": "malformed_update",
        }.get(error, "unsupported_update")
        return {"ok": True, "ignored": True, "reason": public_reason}
    try:
        result = channel_store.enqueue_telegram_update(
            DB_PATH, account_id=TELEGRAM.account_id, update_id=update["update_id"],
            chat_id=update["chat_id"], user_id=update["user_id"],
            external_message_id=update["external_message_id"], text=update["text"],
            rate_limit=20, rate_window_seconds=60,
        )
    except (sqlite3.Error, OSError):
        return Response(content='{"ok":false,"error":"temporarily_unavailable"}', status_code=503, media_type="application/json")
    if result.get("rejected") == "rate_limited":
        return {"ok": True, "ignored": True, "reason": "rate_limited"}
    if result.get("duplicate"):
        response = {"ok": True, "duplicate": True}
        if result.get("ignored"):
            response.update({"ignored": True, "reason": result.get("reason") or "duplicate"})
        return response
    try:
        await dispatch_human_message(update["text"], api_session=result["api_session"],
                                     existing_message=result["message"], route=False)
    except Exception:
        print("[telegram] sse_broadcast_failed")
    if (
        DEPLOYMENT.memory.natural_ingress_formation_enabled
        and not _telegram_attachment_only_formation_source(
            result["message"].get("text"),
            result["message"].get("meta"),
            channel="telegram",
            source="telegram",
        )
    ):
        try:
            _schedule_natural_ingress_memory_formation_shadow(
                canonical_message_id=result["message"]["id"],
                channel="telegram",
                source="telegram",
                generation_callable=KELIVO_GENERATOR,
            )
        except Exception:
            _log_memory_formation_shadow(
                status="failed", category="scheduler_unavailable",
            )
    return {"ok": True, "queued": True}


@app.post("/app/upload")
async def app_upload(request: Request, name: str = "file"):
    check_auth(request)
    data = await request.body()
    if not data:
        raise HTTPException(status_code=400, detail="empty file")
    mime = request.headers.get("content-type", "application/octet-stream")
    return save_upload_bytes(data, name, mime, "att")


@app.get("/uploads/{name}")
async def uploads(request: Request, name: str):
    check_auth(request)
    safe = clean_filename(name)
    path = UPLOAD_DIR / safe
    if not path.exists() or not path.is_file():
        raise HTTPException(status_code=404, detail="not found")
    return FileResponse(path)


@app.post("/app/voice")
async def app_voice(request: Request):
    """Voice input from the PWA. Prefer the browser transcript; fall back to an audio attachment."""
    check_auth(request)
    ctype = request.headers.get("content-type", "")

    if ctype.startswith("application/json"):
        body = await request.json()
        transcript = (body.get("text") or body.get("transcript") or "").strip()
        if not transcript:
            raise HTTPException(status_code=400, detail="empty transcript")
        if not transcript.startswith("🎤"):
            transcript = "🎤 " + transcript
        meta = {"user": "human", "voice": True, "source": body.get("source") or "browser_speech"}
        msg = save_message("in", "voice", transcript, meta)
        await broadcast(plugin_subs, plugin_payload(msg))
        await broadcast(app_subs, app_payload(msg))
        await broadcast(app_subs, {"type": "typing", "active": True})
        return {"id": msg["id"], "text": transcript}

    data = await request.body()
    if not data:
        raise HTTPException(status_code=400, detail="empty audio")
    if len(data) > VOICE_MAX_BYTES:
        raise HTTPException(status_code=413, detail="voice too large")

    mime = ctype or "audio/webm"
    upload = save_upload_bytes(data, request.query_params.get("name", "voice.webm"), mime, "voice")
    stored = Path(upload["url"]).name
    local_audio = UPLOAD_DIR / stored
    transcript = transcribe_with_command(local_audio, mime)
    text = ("🎤 " + transcript) if transcript else f"🎤 [语音] {HUMAN_NAME}发来一段语音；当前 relay 未配置 ASR，音频已作为附件送达。"
    meta = {
        "user": "human",
        "voice": True,
        "source": "media_recorder",
        "attachments": [upload],
        "transcribed": bool(transcript),
    }
    msg = save_message("in", "voice", text, meta)
    await broadcast(plugin_subs, plugin_payload(msg))
    await broadcast(app_subs, app_payload(msg))
    await broadcast(app_subs, {"type": "typing", "active": True})
    return {"id": msg["id"], "text": transcript, "attachment": upload}


@app.post("/app/call")
async def app_call(request: Request):
    """Call lifecycle events from the PWA so the AI knows this is voice, not typing."""
    check_auth(request)
    body = await request.json()
    action = (body.get("action") or "").strip().lower()
    call_id = (body.get("call_id") or "").strip()
    if action not in {"start", "end"}:
        raise HTTPException(status_code=400, detail="invalid call action")
    if action == "start":
        text = f"📞 [call_start] {HUMAN_NAME}开启了语音通话。接下来带 🎤 的消息来自语音。请用适合朗读的短句回复。"
    else:
        text = f"📞 [call_end] {HUMAN_NAME}结束了语音通话。"
    msg = save_message("in", "call", text, {"user": "human", "call": action, "call_id": call_id})
    if action == "end":
        await broadcast(plugin_subs, plugin_payload(msg))
    if action == "start":
        await broadcast(app_subs, {"type": "typing", "active": True})
    return {"id": msg["id"]}


@app.post("/app/tts")
async def app_tts(request: Request):
    """Generate MiniMax speech for an AI reply. The frontend falls back if unavailable."""
    check_auth(request)
    body = await request.json()
    audio = minimax_tts_mp3(body.get("text") or "")
    return Response(
        content=audio,
        media_type="audio/mpeg",
        headers={"Cache-Control": "no-store"},
    )


# ---------------------------------------------------------------------------
# presence — the PWA POSTs /app/ping every ~60s; read /app/status to decide
# whether the human is around. In-memory only: a relay restart clears last_seen
# (state degrades to 'unknown') until the next ping.
# ---------------------------------------------------------------------------

_last_seen_ts = None


def _presence_state(now):
    if _last_seen_ts is None:
        return "unknown", None
    age = (now - _last_seen_ts).total_seconds()
    if age < PRESENCE_ONLINE_SEC:
        return "online", age
    if age < PRESENCE_RECENT_SEC:
        return "recent", age
    return "away", age


def latest_message():
    """Newest real conversational message (excludes 'thinking' stream)."""
    with db() as conn:
        row = conn.execute(
            "SELECT * FROM messages WHERE kind != 'thinking' AND json_extract(meta,'$.web_deleted') IS NULL ORDER BY id DESC LIMIT 1"
        ).fetchone()
    if not row:
        return None
    return rows_to_messages([row])[0]


@app.post("/app/ping")
async def app_ping(request: Request):
    """PWA foreground heartbeat."""
    check_auth(request)
    global _last_seen_ts
    _last_seen_ts = datetime.now(timezone.utc)
    return {"ok": True}


@app.get("/app/status")
async def app_status(request: Request):
    """Presence state + the time/direction of the most recent message. Metadata only, no message text."""
    check_auth(request)
    now = datetime.now(timezone.utc)
    state, seen_age = _presence_state(now)
    last_msg = latest_message()
    last_msg_ts = last_msg["ts"] if last_msg else None
    last_msg_dir = last_msg["direction"] if last_msg else None
    last_msg_age = None
    if last_msg_ts:
        try:
            mt = datetime.fromisoformat(last_msg_ts)
            if mt.tzinfo is None:
                mt = mt.replace(tzinfo=timezone.utc)
            last_msg_age = (now - mt).total_seconds()
        except Exception:
            last_msg_age = None
    return {
        "now": now.isoformat(),
        "last_seen": _last_seen_ts.isoformat() if _last_seen_ts else None,
        "seen_age_sec": seen_age,
        "online": state == "online",
        "state": state,
        "last_msg_ts": last_msg_ts,
        "last_msg_dir": last_msg_dir,
        "last_msg_age_sec": last_msg_age,
    }


@app.get("/app/history")
async def app_history(request: Request, since: int = 0, limit: int = 200, session_id: str = ""):
    check_auth(request)
    if not session_id.strip() or session_id.strip() == "__legacy__":
        rows = history_for_session(session_id, since, min(limit, 500))
        return {"messages": [app_payload(m) for m in rows]}
    from .web_message_deletion import state, VISIBLE
    sid = session_id.strip()
    # The history page and deletion revision must describe the same snapshot.
    with db() as conn:
        conn.execute("BEGIN")
        rows = rows_to_messages(conn.execute(
            f"""SELECT * FROM messages WHERE id>? AND json_extract(meta,'$.api_session')=?
                AND {VISIBLE} ORDER BY id ASC LIMIT ?""", (since, sid, min(limit, 500))
        ).fetchall())
        deletion = state(conn, sid)
        from .web_message_recall import ids as recalled_ids
        recalled = recalled_ids(conn, sid)
        from .web_message_correction import changes
        corrections = changes(conn, sid, since) if since else []
        from .chat_choices import history_status
        choices = history_status(conn, sid)
        from .web_public_process import trace_outcomes
        trace_outcomes(conn, sid, rows)
    return {"messages": [app_payload(m) for m in rows], **choices, **({"message_recalls": recalled} if recalled else {}),
            **({"message_corrections": corrections} if corrections else {}),
            **({"message_deletion": deletion} if deletion else {})}


@app.get("/app/stream")
async def app_stream(request: Request):
    """SSE stream the PWA holds open while foregrounded. The AI's messages arrive here."""
    check_auth(request)
    return StreamingResponse(sse_stream(app_subs, request), media_type="text/event-stream", headers=SSE_HEADERS)


# ---- web push subscription management --------------------------------------

@app.get("/app/vapid_public")
async def app_vapid_public(request: Request):
    """Public key the PWA needs to subscribe (not a secret — safe to expose)."""
    check_auth(request)
    return JSONResponse({"key": VAPID_PUBLIC_KEY if PUSH_KEY else ""}, headers={"Cache-Control": "no-store"})


@app.post("/app/subscribe")
async def app_subscribe(request: Request):
    """PWA turns on lock-screen notifications: store the subscription."""
    check_auth(request)
    if PUSH_KEY is None:
        raise HTTPException(status_code=503, detail="push_unavailable")
    body = await request.json()
    if not lockscreen.valid_subscription(body):
        raise HTTPException(status_code=400, detail="invalid_subscription")
    endpoint = body["endpoint"]
    p256dh, auth = body["keys"]["p256dh"], body["keys"]["auth"]
    ua = request.headers.get("user-agent", "")[:200]
    preview = body.get("preview")
    if preview is not None and preview not in push_privacy.MODES:
        raise HTTPException(status_code=400, detail="invalid_preview_mode")
    save_subscription(endpoint, p256dh, auth, ua, preview=preview)
    result = {"ok": True, "count": len(list_subscriptions()), "device": lockscreen.device_id(endpoint)}
    if preview is not None:
        result["preview"] = preview
    return result


@app.post("/app/unsubscribe")
async def app_unsubscribe(request: Request):
    """PWA turns off lock-screen notifications: drop the subscription."""
    check_auth(request)
    body = await request.json()
    endpoint = (body.get("endpoint") or "").strip()
    if endpoint:
        delete_subscription(endpoint)
    return {"ok": True}


@app.post("/app/homecoming")
async def app_homecoming(request: Request):
    result = await homecoming.route(sys.modules[__name__], request)
    return JSONResponse(result, headers={"Cache-Control": "private, no-store"})


@app.post("/app/push_receipt")
async def push_receipt(request: Request):
    """A visible device received a specific completed reply via SSE."""
    check_auth(request)
    body = await request.json()
    if not isinstance(body, dict) or type(body.get("id")) is not int or not isinstance(body.get("device"), str):
        raise HTTPException(status_code=400, detail="invalid_receipt")
    push_delivery.acknowledge(body["id"], body["device"])
    return {"ok": True}


@app.post("/app/push_device_test")
async def push_device_test(request: Request):
    """Authenticated, one device only. A status check never schedules a send."""
    check_auth(request)
    if PUSH_KEY is None:
        raise HTTPException(status_code=503, detail="push_unavailable")
    body = await request.json()
    if (not isinstance(body, dict) or set(body) != {"device", "action"}
            or not isinstance(body["device"], str) or body["action"] not in ("check", "send")):
        raise HTTPException(status_code=400, detail="invalid_device_test")
    device = body["device"]
    if device not in push_targets():
        return {"ok": False, "state": "expired"}
    state = push_delivery.test(device, body["action"] == "check", deliver_test)
    return {"ok": True, "state": state, "delay": lockscreen.TEST_DELAY}


@app.post("/app/push_test")
async def app_push_test(request: Request):
    """Self-test: push one test notification to every subscription."""
    check_auth(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    text = (body.get("text") if isinstance(body, dict) else None) or f"测试通知 · {AI_NAME}在这儿"
    res = await push_to_all({"title": AI_NAME, "body": text, "url": APP_PATH, "id": 0})
    return {"ok": True, **res}


# ---- optional API loop control --------------------------------------------

@app.get("/provider/status")
async def provider_status(request: Request):
    check_auth(request)
    result = provider_loop_json("/loop/provider/status")
    return {**result, "generation_provider": "api"}


@app.get("/provider/models")
async def provider_models(request: Request):
    check_auth(request)
    return provider_loop_json("/loop/provider/models")


@app.get("/provider/usage")
async def provider_usage(request: Request):
    check_auth(request)
    return provider_loop_json("/loop/provider/usage")


@app.post("/provider/login/start")
async def provider_login_start(request: Request):
    check_auth(request)
    return provider_loop_json("/loop/provider/login/start", method="POST")


@app.post("/provider/login/cancel")
async def provider_login_cancel(request: Request):
    check_auth(request)
    return provider_loop_json("/loop/provider/login/cancel", method="POST")


@app.post("/provider/logout")
async def provider_logout(request: Request):
    check_auth(request)
    return provider_loop_json("/loop/provider/logout", method="POST")


@app.get("/app/brain")
async def get_brain(request: Request):
    check_auth(request)
    return {"target": brain_target()}


@app.post("/app/brain")
async def set_brain(request: Request):
    check_auth(request)
    body = await request.json()
    raw_target = body.get("target") if isinstance(body, dict) else None
    if DEPLOYMENT.render_telegram_mvp:
        if not isinstance(raw_target, str) or raw_target != "loop":
            raise HTTPException(status_code=400, detail="brain_target_loop_required")
        target = raw_target
    else:
        target = str(raw_target or "").strip()
    if target not in ("desktop", "loop"):
        raise HTTPException(status_code=400, detail="target must be 'desktop' or 'loop'")
    deployment_config.atomic_write_text(BRAIN_FILE, target + "\n")
    return {"target": target}


@app.get("/app/loop_config")
async def get_loop_config(request: Request):
    check_auth(request)
    return loop_json("/loop/config")


@app.post("/app/loop_config")
async def set_loop_config(request: Request):
    check_auth(request)
    body = await request.json()
    try:
        deployment_config.validate_loop_config_update_request(
            body, render_mvp=DEPLOYMENT.render_telegram_mvp
        )
    except deployment_config.DeploymentConfigError as exc:
        raise HTTPException(status_code=400, detail=exc.category) from None
    return loop_json("/loop/config", method="POST", body=body)


@app.get("/app/sessions")
async def app_sessions(request: Request):
    check_auth(request)
    return loop_json("/loop/sessions")


@app.post("/app/sessions")
async def app_sessions_create(request: Request):
    check_auth(request)
    body = await request.json()
    if "since_id" not in body:
        try:
            with db() as conn:
                row = conn.execute("SELECT MAX(id) AS id FROM messages").fetchone()
                body["since_id"] = int(row["id"] or 0)
        except Exception:
            body["since_id"] = 0
    return loop_json("/loop/sessions", method="POST", body=body)


@app.patch("/app/sessions/{session_id}")
async def app_sessions_patch(session_id: str, request: Request):
    check_auth(request)
    return loop_json(f"/loop/sessions/{urllib.parse.quote(session_id)}", method="PATCH", body=await request.json())


from backend import provider_settings as _provider_settings
_provider_settings.install_relay(app, sys.modules[__name__])


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=PORT, access_log=False)
