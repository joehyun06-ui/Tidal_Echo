#!/usr/bin/env python3
"""Alternate api-loop entrypoint for explicit provider-aware Web sessions."""

from __future__ import annotations

import os
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from backend import codex_generation_observability, codex_generation_store
from backend import memory_formation_v2_loopback
from backend import memory_hierarchy_refinement_loopback
from backend import memory_hierarchy_summary_loopback_v2
from backend import web_session_delete, web_session_provider_authority
from backend.api_web_generation_admission import VERSION as API_ADMISSION_VERSION
from backend.api_web_generation import ApiWebRuntime, ApiGenerationError
from backend.codex_canary_loop_integration import (
    CodexCanaryLoopIntegrationError,
    build_completion_callback,
)
from backend.codex_generation_live_reliability import FailClosedCodexCanaryLoopIntegration
from backend.codex_generation_streaming import StreamingCodexGenerationRuntime, build_progress_callback
from backend.codex_generation_routes import install_loop as install_generation_routes
from backend.codex_generation_runtime_config import load_generation_runtime_config
from backend.usage_ledger_entrypoint import load_loop as load_ledger_services
from backend import session_lifecycle_http_structural_sessions as _gm02_structural
from backend import session_lifecycle_http_codex_retire as _gm02_retire
from backend import session_lifecycle_legacy_ingress_fence as _gm02_fence
from examples import api_loop as legacy


PERSISTENT_ROOT = Path(os.environ.get("RENDER_PERSISTENT_ROOT", "/var/data"))
GENERATION_CONFIG = load_generation_runtime_config(
    os.environ,
    persistent_root=PERSISTENT_ROOT,
    relay_db=Path(legacy.RELAY_DB),
)
LEDGER_SERVICES = load_ledger_services(
    os.environ, persistent_root=PERSISTENT_ROOT,
    relay_db=legacy.RELAY_DB, native_db=GENERATION_CONFIG.store_path,
)
RUNTIME = StreamingCodexGenerationRuntime(
    control_config=legacy.CODEX_CONTROL_CONFIG,
    generation_config=GENERATION_CONFIG,
    relay_db=legacy.RELAY_DB,
    persona_loader=lambda: legacy.PERSONA,
    completion_callback=build_completion_callback(legacy),
    progress_callback=build_progress_callback(legacy),
    upload_dir=Path(os.environ.get("RELAY_UPLOAD_DIR") or Path(__file__).resolve().parents[1] / "backend" / "uploads"),
    **(dict(LEDGER_SERVICES.codex_runtime_kwargs(), compaction_collector=LEDGER_SERVICES.manual_compactions)
       if LEDGER_SERVICES is not None else {}),
)
INTEGRATION = FailClosedCodexCanaryLoopIntegration(legacy, RUNTIME)
INTEGRATION.install_legacy_globals()
if LEDGER_SERVICES is not None:
    LEDGER_SERVICES.bind_authority(INTEGRATION.session_authority, INTEGRATION._session_lock,
                                   create_session=INTEGRATION.create_web_session)
API_GENERATIONS = ApiWebRuntime(legacy, **(LEDGER_SERVICES.api_runtime_kwargs() if LEDGER_SERVICES is not None else {}))
INTEGRATION.api_generations = API_GENERATIONS


def install_codex_admission_candidate():
    """Install the default-off AG coordinator on this authenticated loop."""
    from backend.session_lifecycle_native_codex_admission import CodexGenerationAdmissionCoordinator, install

    coordinator = CodexGenerationAdmissionCoordinator(INTEGRATION)
    install(INTEGRATION, coordinator)
    return coordinator


def _upload_dir() -> Path | None:
    raw = str(os.environ.get("RELAY_UPLOAD_DIR", "")).strip()
    return Path(raw) if raw else None


def _public_sessions() -> dict:
    return web_session_delete.public_session_state(
        INTEGRATION.session_authority,
        relay_db=legacy.RELAY_DB,
        codex_store=GENERATION_CONFIG.store_path,
    )


@asynccontextmanager
async def lifespan(_app: FastAPI):
    async with legacy.lifespan(legacy.app):
        try:
            API_GENERATIONS.start()
            from backend.web_codex_message_cutover import recover as recover_message_cutovers
            if RUNTIME.generation_enabled:
                recover_message_cutovers(legacy.RELAY_DB, GENERATION_CONFIG.store_path)
            await RUNTIME.start()
            if RUNTIME.generation_enabled:
                codex_generation_observability.log_latest_job_snapshot(
                    GENERATION_CONFIG.store_path
                )
                codex_generation_observability.log_recent_ingress_receipt(
                    legacy.RELAY_DB,
                    GENERATION_CONFIG.store_path,
                )
            yield
        finally:
            await API_GENERATIONS.close()
            await RUNTIME.close()


app = FastAPI(
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
install_generation_routes(app, legacy, INTEGRATION, RUNTIME, api_runtime=API_GENERATIONS)
from backend.web_session_context_routes import install_loop as install_context
install_context(app, legacy, INTEGRATION)
from backend.web_context_budget_routes import install_loop as install_budget
install_budget(app, legacy, INTEGRATION, RUNTIME)
from backend.web_context_actions_routes import install_loop as install_context_actions
install_context_actions(app, legacy, INTEGRATION, RUNTIME,
    **(LEDGER_SERVICES.action_kwargs() if LEDGER_SERVICES is not None else {}))
from backend.web_mcp_chat_routes import install_loop as install_mcp_chat
install_mcp_chat(app, legacy, INTEGRATION, RUNTIME)


def _error(exc: CodexCanaryLoopIntegrationError) -> JSONResponse:
    return JSONResponse(
        {
            "ok": False,
            "dispatch_uncertain": False,
            "error": exc.category,
        },
        status_code=exc.status_code,
    )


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
    if category in {
        "web_session_provider_immutable",
        "web_session_conflict",
        web_session_delete.DELETE_FORBIDDEN,
        web_session_delete.DELETE_REQUIRES_RETIREMENT,
        web_session_delete.DELETE_JOB_ACTIVE,
    }:
        return 409
    return 503


def _authority_error(
    exc: web_session_provider_authority.WebSessionProviderAuthorityError,
) -> JSONResponse:
    return JSONResponse(
        {"ok": False, "dispatch_uncertain": False, "error": exc.category},
        status_code=_authority_status(exc.category),
    )


def _valid_session_create_body(body) -> bool:
    if not isinstance(body, dict) or set(body) - {
        "title", "since_id", "activate", "provider"
    }:
        return False
    if "title" in body and (
        not isinstance(body["title"], str) or len(body["title"]) > 120
    ):
        return False
    if "since_id" in body and (
        isinstance(body["since_id"], bool)
        or not isinstance(body["since_id"], int)
        or body["since_id"] < 0
    ):
        return False
    if "activate" in body and not isinstance(body["activate"], bool):
        return False
    if "provider" in body and body["provider"] not in {"api", "codex"}:
        return False
    return True


@app.get("/loop/sessions")
async def loop_sessions(request: Request):
    if _gm02_structural.PROTOCOL_HEADER in request.headers:
        return await legacy._gm02_session_loop(request, "basis", None, allow_fixture=False)
    if _gm02_fence.authenticate_read(request, legacy.check_internal_auth, legacy.API_LOOP_INTERNAL_TOKEN):
        with INTEGRATION._session_lock:
            projection = _gm02_fence.provider_projection(INTEGRATION.session_authority)
            if isinstance(projection, dict):
                projection["api_runtime_admission"] = API_ADMISSION_VERSION
            return projection
    try:
        return _public_sessions()
    except web_session_provider_authority.WebSessionProviderAuthorityError as exc:
        return _authority_error(exc)


@app.post("/loop/sessions")
async def loop_sessions_create(request: Request):
    if _gm02_structural.PROTOCOL_HEADER in request.headers:
        return await legacy._gm02_session_loop(request, "create", None, allow_fixture=False)
    legacy.check_internal_auth(request)
    body = await legacy.read_internal_json(request)
    if (blocked := _gm02_fence.create_rejection(request, body)) is not None:
        return blocked
    if not _valid_session_create_body(body):
        return JSONResponse(
            {"ok": False, "error": "invalid_session_request"},
            status_code=400,
        )
    try:
        row = await INTEGRATION.create_web_session(
            provider=body.get("provider", "api"),
            title=body.get("title", "New chat"),
            since_id=body.get("since_id", 0),
            activate=body.get("activate", True),
        )
        public = _public_sessions()
    except CodexCanaryLoopIntegrationError as exc:
        return _error(exc)
    except web_session_provider_authority.WebSessionProviderAuthorityError as exc:
        return _authority_error(exc)
    return {**public, "created": row}


@app.patch("/loop/sessions/{session_id}")
async def loop_sessions_patch(session_id: str, request: Request):
    if _gm02_structural.PROTOCOL_HEADER in request.headers:
        return await legacy._gm02_session_loop(request, "patch", session_id, allow_fixture=False)
    legacy.check_internal_auth(request)
    body = await legacy.read_internal_json(request)
    try:
        with INTEGRATION._session_lock:
            if (blocked := _gm02_fence.target_rejection(
                request, _gm02_fence.Operation.SESSION_PATCH, INTEGRATION.session_authority, session_id,
            )) is not None:
                return blocked
            INTEGRATION.patch_web_session(session_id, body)
            return _public_sessions()
    except CodexCanaryLoopIntegrationError as exc:
        return _error(exc)
    except web_session_provider_authority.WebSessionProviderAuthorityError as exc:
        return _authority_error(exc)


@app.delete("/loop/sessions/{session_id}")
async def loop_sessions_delete(session_id: str, request: Request):
    if _gm02_structural.PROTOCOL_HEADER in request.headers:
        return await _gm02_structural.inner(
            request, "delete", session_id, legacy=legacy,
        )
    legacy.check_internal_auth(request)
    try:
        with INTEGRATION._session_lock:
            if (blocked := _gm02_fence.target_rejection(
                request, _gm02_fence.Operation.SESSION_DELETE, INTEGRATION.session_authority, session_id,
            )) is not None:
                return blocked
            return web_session_delete.delete_conversation(
                INTEGRATION.session_authority,
                session_id,
                relay_db=legacy.RELAY_DB,
                upload_dir=_upload_dir(),
                codex_store=GENERATION_CONFIG.store_path,
                **(LEDGER_SERVICES.deletion_kwargs() if LEDGER_SERVICES is not None else {}),
            )
    except web_session_provider_authority.WebSessionProviderAuthorityError as exc:
        return _authority_error(exc)
    except (OSError, sqlite3.Error, ValueError):
        if LEDGER_SERVICES is None:
            raise
        return JSONResponse({"ok": False, "error": "session_delete_unavailable", "deletion_unconfirmed": True},
                            status_code=503, headers={"Cache-Control": "private, no-store"})


@app.post("/loop/ingest")
async def loop_ingest(request: Request):
    legacy.check_internal_auth(request)
    body = await legacy.read_internal_json(request)
    try:
        result = await INTEGRATION.handle_ingest(body)
    except ApiGenerationError as exc:
        return _error(exc)
    except CodexCanaryLoopIntegrationError as exc:
        return _error(exc)
    if result.get("ok") is not True:
        return JSONResponse(
            result,
            status_code=504 if result.get("dispatch_uncertain") else 502,
        )
    return result


@app.post(memory_formation_v2_loopback.ENDPOINT)
async def loop_memory_formation_v2(request: Request):
    return await memory_formation_v2_loopback.handle_request(legacy, request)


@app.post(memory_hierarchy_refinement_loopback.ENDPOINT)
async def loop_memory_hierarchy_refinement(request: Request):
    return await memory_hierarchy_refinement_loopback.handle_request(legacy, request)


@app.post(memory_hierarchy_summary_loopback_v2.ENDPOINT)
async def loop_memory_hierarchy_summary_v2(request: Request):
    return await memory_hierarchy_summary_loopback_v2.handle_request(legacy, request)


@app.post("/loop/provider/canary/create")
async def create_canary(request: Request):
    legacy.check_internal_auth(request)
    body = await legacy.read_internal_json(request)
    if not isinstance(body, dict) or set(body) - {"title"}:
        return JSONResponse(
            {"ok": False, "error": "invalid_canary_request"}, status_code=400
        )
    title = body.get("title", "Codex canary")
    if not isinstance(title, str) or len(title) > 120:
        return JSONResponse(
            {"ok": False, "error": "invalid_canary_request"}, status_code=400
        )
    try:
        row = await INTEGRATION.create_canary_session(title=title)
    except CodexCanaryLoopIntegrationError as exc:
        return _error(exc)
    return {"ok": True, "provider": "codex", "created": row}


@app.get("/loop/provider/canary/{session_id}/status")
async def canary_status(session_id: str, request: Request):
    legacy.check_internal_auth(request)
    if not RUNTIME.generation_enabled:
        return _error(CodexCanaryLoopIntegrationError(
            "codex_generation_disabled", status_code=503
        ))
    try:
        row = codex_generation_store.get_session(
            GENERATION_CONFIG.store_path,
            session_id,
        )
    except codex_generation_store.CodexGenerationStoreError as exc:
        status = 400 if exc.category == "codex_generation_session_invalid" else 503
        return _error(CodexCanaryLoopIntegrationError(exc.category, status_code=status))
    if row is None:
        return _error(CodexCanaryLoopIntegrationError(
            "codex_canary_session_not_found", status_code=404
        ))
    return {
        "ok": True,
        "provider": "codex",
        "session": {
            "api_session": row["api_session"],
            "status": row["status"],
            "model": row["model"],
            "model_provider": row["model_provider"],
            "reasoning_effort": row["reasoning_effort"],
            "thread_bound": row["thread_id"] is not None,
        },
    }


def retire_canary(session_id: str):
    try:
        row = INTEGRATION.retire_canary_session(session_id)
    except CodexCanaryLoopIntegrationError as exc:
        return _error(exc)
    return {
        "ok": True,
        "provider": "api",
        "retired": {
            "api_session": row["api_session"],
            "status": row["status"],
        },
    }


_gm02_retire.install_loop(app, legacy, INTEGRATION, retire_canary)

from backend import codex_session_model
codex_session_model.install(app, legacy, RUNTIME, INTEGRATION)

from backend import web_session_fork_routes
web_session_fork_routes.install(app, legacy, INTEGRATION.session_authority, INTEGRATION._session_lock, runtime=RUNTIME,
    rewrite_runtime=API_GENERATIONS,
    **(LEDGER_SERVICES.deletion_kwargs() if LEDGER_SERVICES is not None else {}))

if LEDGER_SERVICES is not None:
    LEDGER_SERVICES.install_reader(app, check_auth=legacy.check_internal_auth, prefix='/loop')

# The shared POST uses the fence on the serving wrapper, including on direct internal requests.
app.add_api_route("/loop/config", legacy.loop_config_update, methods=["POST"])
from backend import provider_settings
provider_settings.install_loop_config_write(app, legacy)
app.mount("/", legacy.app)

