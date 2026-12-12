"""P3 public relay entrypoint with provider capability and safe session deletion.

The underlying relay remains the reviewed legacy Render relay. This wrapper adds
small authenticated P3 browser contracts but no generation authority. Codex-specific
relay integrations are still installed only by the alternate Codex relay entrypoint.
"""

from __future__ import annotations

import asyncio
import json
import os
import urllib.parse

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from backend import legacy_chat_bridge_app as bridge
from backend import (
    memory_formation_v2_authority,
    memory_formation_v2_runtime_patch,
    memory_hierarchy_live_refresh_shadow,
    memory_hierarchy_summary_runtime_shadow,
    memory_index_refresh_worker,
    memory_retrieval_hybrid_provider_wire,
    memory_retrieval_hybrid_runtime_active,
    memory_retrieval_hybrid_runtime_composition,
    memory_retrieval_hybrid_runtime_shadow,
    p3_provider_status,
    p3_session_retire,
    provider_chat_liveness_probe,
    provider_model_capability_probe,
    provider_model_migration,
    provider_route_classification_probe,
    session_lifecycle_http_global_config as _gm02_http,
    session_lifecycle_http_codex_retire as _gm02_retire,
    session_lifecycle_http_structural_sessions as _gm02_structural,
    session_lifecycle_http_versions as _gm02_versions,
    session_lifecycle_legacy_ingress_fence as _gm02_fence,
    web_provider_capabilities,
)


relay_app = bridge.relay_app
app = bridge.app
if not memory_formation_v2_authority.install(relay_app):
    memory_formation_v2_runtime_patch.install(relay_app)
memory_hierarchy_summary_runtime_shadow.install(relay_app)
memory_hierarchy_live_refresh_shadow.install(relay_app)
# C5's default-OFF worker owns index refresh, never retrieval authority. C6
# composes a read-only shadow consumer when both gates are ON; install the
# worker first so shadow can verify ownership. Active still conflicts.
memory_index_refresh_worker.install(relay_app)
# Active installs first so active+shadow=true fails before any shadow callable
# can be patched. With the active gate OFF both Active and provider-wire
# lifecycle accounting are exact no-ops apart from process-local markers.
memory_retrieval_hybrid_runtime_active.install(relay_app)
memory_retrieval_hybrid_provider_wire.install(relay_app)
hybrid_retrieval_shadow_runner = (
    memory_retrieval_hybrid_runtime_composition
    .compose_hybrid_retrieval_shadow_runner_v1(relay_app)
)
memory_retrieval_hybrid_runtime_shadow.install(
    relay_app,
    runner=hybrid_retrieval_shadow_runner,
)


def _fixed_status_error() -> JSONResponse:
    return JSONResponse(
        {"ok": False, "error": p3_provider_status.ERROR_CATEGORY},
        status_code=503,
    )


def _retire_error(error: p3_session_retire.P3SessionRetireError) -> JSONResponse:
    return JSONResponse(
        {"ok": False, "error": error.category},
        status_code=error.status_code,
    )


def _provider_model_error(
    error: provider_model_migration.ProviderModelMigrationError,
) -> JSONResponse:
    return JSONResponse(
        {"ok": False, "error": error.category},
        status_code=error.status_code,
    )


def _provider_chat_liveness_probe_error(
    error: provider_chat_liveness_probe.ProviderChatLivenessProbeError,
) -> JSONResponse:
    return JSONResponse(
        {"ok": False, "error": error.category},
        status_code=error.status_code,
    )


def _provider_model_probe_error(
    error: provider_model_capability_probe.ProviderModelCapabilityProbeError,
) -> JSONResponse:
    return JSONResponse(
        {"ok": False, "error": error.category},
        status_code=error.status_code,
    )


def _provider_route_classification_probe_error(
    error: provider_route_classification_probe.ProviderRouteClassificationProbeError,
) -> JSONResponse:
    return JSONResponse(
        {"ok": False, "error": error.category},
        status_code=error.status_code,
    )


async def _read_provider_model_request(request: Request) -> object:
    raw = await request.body()
    return provider_model_migration.decode_model_request_body(
        raw,
        content_length=request.headers.get("content-length"),
        content_encoding=request.headers.get("content-encoding", ""),
    )


def _install_hybrid_active_status_route() -> None:
    if getattr(relay_app, "_P3_HYBRID_ACTIVE_STATUS_INSTALLED", False):
        return

    @app.get("/app/memory/hybrid-active/status")
    async def app_memory_hybrid_active_status(request: Request):
        relay_app.check_auth(request)
        return memory_retrieval_hybrid_runtime_active.status_payload_v1(relay_app)

    relay_app._P3_HYBRID_ACTIVE_STATUS_INSTALLED = True


def _install_hybrid_shadow_status_route() -> None:
    if getattr(relay_app, "_P3_HYBRID_SHADOW_STATUS_INSTALLED", False):
        return

    @app.get("/app/memory/hybrid-shadow/status")
    async def app_memory_hybrid_shadow_status(request: Request):
        relay_app.check_auth(request)
        return memory_retrieval_hybrid_runtime_shadow.status_payload_v1(relay_app)

    relay_app._P3_HYBRID_SHADOW_STATUS_INSTALLED = True


def _install_index_refresh_status_route() -> None:
    if getattr(relay_app, "_P3_MEMORY_INDEX_REFRESH_STATUS_INSTALLED", False):
        return

    @app.get("/app/memory/index-refresh/status")
    async def app_memory_index_refresh_status(request: Request):
        relay_app.check_auth(request)
        return memory_index_refresh_worker.status_payload_v1(relay_app)

    relay_app._P3_MEMORY_INDEX_REFRESH_STATUS_INSTALLED = True


def _install_capability_route() -> None:
    if getattr(relay_app, "_P3_PROVIDER_CAPABILITY_INSTALLED", False):
        return

    @app.get("/app/provider/capabilities")
    async def app_provider_capabilities(request: Request):
        relay_app.check_auth(request)
        try:
            payload = web_provider_capabilities.public_capabilities()
            if getattr(relay_app, "_API_GENERATION_CONTROLS_INSTALLED", False):
                payload["web_sessions"]["providers"]["api"]["generation_controls"] = relay_app.brain_target() == "loop"
                payload["web_sessions"]["providers"]["api"]["steer"] = relay_app.brain_target() == "loop"
                payload["web_sessions"]["providers"]["api"]["message_delete"] = relay_app.brain_target() == "loop"
                payload["web_sessions"]["providers"]["api"]["message_rewrite"] = relay_app.brain_target() == "loop"
                payload["web_sessions"]["providers"]["api"]["message_image_versions"] = relay_app.brain_target() == "loop"
            if getattr(relay_app, "_CODEX_GENERATION_CONTROLS_INSTALLED", False):
                codex = payload["web_sessions"]["providers"]["codex"]
                codex["generation_controls"] = codex["create"]
                codex["steer"] = codex["create"] and relay_app.brain_target() == "loop"
                codex["message_delete"] = codex["steer"]
                codex["message_rewrite"] = codex["create"] and relay_app.brain_target() == "loop"
                codex["message_image_versions"] = codex["create"] and relay_app.brain_target() == "loop"
                codex["recorded_questions"] = codex["message_image_versions"]
                codex["message_voice_versions"] = codex["recorded_questions"]
                if codex["recorded_questions"]:
                    codex["recording_max_bytes"] = min(relay_app.VOICE_MAX_BYTES, relay_app.MAX_UPLOAD_BYTES)
                codex["image_branch_draft"] = codex["message_image_versions"]
                codex["image_input"] = codex["create"]
                codex["text_only"] = not codex["create"]
            payload["session_context"] = bool(getattr(relay_app, "_WEB_SESSION_CONTEXT_INSTALLED", False) and relay_app.brain_target() == "loop")
            return payload
        except web_provider_capabilities.WebProviderCapabilitiesError as error:
            return JSONResponse(
                {"ok": False, "error": error.category},
                status_code=503,
            )

    relay_app._P3_PROVIDER_CAPABILITY_INSTALLED = True


def _install_provider_status_route() -> None:
    if getattr(relay_app, "_P3_PROVIDER_STATUS_INSTALLED", False):
        return

    @app.get("/app/provider/status")
    async def app_provider_status(request: Request):
        relay_app.check_auth(request)
        try:
            capabilities = web_provider_capabilities.public_capabilities()
            session_state = relay_app.loop_json("/loop/sessions")
            return p3_provider_status.project_provider_status(
                session_state,
                capabilities,
            )
        except (
            p3_provider_status.P3ProviderStatusError,
            web_provider_capabilities.WebProviderCapabilitiesError,
        ):
            return _fixed_status_error()
        except Exception:
            return _fixed_status_error()

    relay_app._P3_PROVIDER_STATUS_INSTALLED = True


def _install_provider_chat_liveness_probe_route() -> None:
    if getattr(relay_app, "_P3_PROVIDER_CHAT_LIVENESS_PROBE_INSTALLED", False):
        return

    @app.post("/app/provider/chat-liveness-probe")
    async def app_provider_chat_liveness_probe(request: Request):
        relay_app.check_auth(request)
        try:
            raw = await request.body()
            provider_chat_liveness_probe.validate_empty_probe_request(
                raw,
                content_length=request.headers.get("content-length"),
                content_encoding=request.headers.get("content-encoding", ""),
            )
            return await provider_chat_liveness_probe.probe_authoritative_chat_endpoint(
                relay_app.DEPLOYMENT.loop_config,
            )
        except provider_chat_liveness_probe.ProviderChatLivenessProbeError as error:
            return _provider_chat_liveness_probe_error(error)
        except Exception:
            return _provider_chat_liveness_probe_error(
                provider_chat_liveness_probe.ProviderChatLivenessProbeError(
                    provider_chat_liveness_probe.UNAVAILABLE
                )
            )

    relay_app._P3_PROVIDER_CHAT_LIVENESS_PROBE_INSTALLED = True


def _install_provider_model_capability_probe_route() -> None:
    if getattr(relay_app, "_P3_PROVIDER_MODEL_CAPABILITY_PROBE_INSTALLED", False):
        return

    @app.post("/app/provider/model-capability-probe")
    async def app_provider_model_capability_probe(request: Request):
        relay_app.check_auth(request)
        try:
            raw = await request.body()
            provider_model_capability_probe.validate_empty_probe_request(
                raw,
                content_length=request.headers.get("content-length"),
                content_encoding=request.headers.get("content-encoding", ""),
            )
            return await provider_model_capability_probe.probe_authoritative_primary_model(
                relay_app.DEPLOYMENT.loop_config,
            )
        except provider_model_capability_probe.ProviderModelCapabilityProbeError as error:
            return _provider_model_probe_error(error)
        except Exception:
            return _provider_model_probe_error(
                provider_model_capability_probe.ProviderModelCapabilityProbeError(
                    provider_model_capability_probe.UNAVAILABLE
                )
            )

    relay_app._P3_PROVIDER_MODEL_CAPABILITY_PROBE_INSTALLED = True


def _install_provider_gpt56_alias_visibility_probe_route() -> None:
    if getattr(relay_app, "_P3_PROVIDER_GPT56_ALIAS_VISIBILITY_PROBE_INSTALLED", False):
        return

    @app.post("/app/provider/gpt56-alias-visibility-probe")
    async def app_provider_gpt56_alias_visibility_probe(request: Request):
        relay_app.check_auth(request)
        try:
            raw = await request.body()
            provider_model_capability_probe.validate_empty_probe_request(
                raw,
                content_length=request.headers.get("content-length"),
                content_encoding=request.headers.get("content-encoding", ""),
            )
            return await provider_model_capability_probe.probe_gpt56_alias_visibility(
                relay_app.DEPLOYMENT.loop_config,
            )
        except provider_model_capability_probe.ProviderModelCapabilityProbeError as error:
            return _provider_model_probe_error(error)
        except Exception:
            return _provider_model_probe_error(
                provider_model_capability_probe.ProviderModelCapabilityProbeError(
                    provider_model_capability_probe.UNAVAILABLE
                )
            )

    relay_app._P3_PROVIDER_GPT56_ALIAS_VISIBILITY_PROBE_INSTALLED = True


def _install_provider_route_classification_probe_route() -> None:
    if getattr(relay_app, "_P3_PROVIDER_ROUTE_CLASSIFICATION_PROBE_INSTALLED", False):
        return

    @app.post("/app/provider/route-classification-probe")
    async def app_provider_route_classification_probe(request: Request):
        relay_app.check_auth(request)
        try:
            raw = await request.body()
            provider_route_classification_probe.validate_empty_probe_request(
                raw,
                content_length=request.headers.get("content-length"),
                content_encoding=request.headers.get("content-encoding", ""),
            )
            return provider_route_classification_probe.classify_authoritative_provider_route(
                relay_app.DEPLOYMENT.loop_config,
            )
        except provider_route_classification_probe.ProviderRouteClassificationProbeError as error:
            return _provider_route_classification_probe_error(error)
        except Exception:
            return _provider_route_classification_probe_error(
                provider_route_classification_probe.ProviderRouteClassificationProbeError(
                    provider_route_classification_probe.UNAVAILABLE
                )
            )

    relay_app._P3_PROVIDER_ROUTE_CLASSIFICATION_PROBE_INSTALLED = True


def install_gm02_model_http_candidate(*, adapter, principal, auth_context):
    app.state.gm02_model_http = _gm02_http.MigrationFixture(adapter, principal, auth_context)


def _install_provider_model_migration_route() -> None:
    if getattr(relay_app, "_P3_PROVIDER_MODEL_MIGRATION_INSTALLED", False):
        return

    @app.post("/app/provider/model")
    async def app_provider_model_migration(request: Request):
        if _gm02_http.PROTOCOL_HEADER in request.headers:
            try:
                _gm02_http.authenticate_outer(request, relay_app.check_auth)
                credentials = (relay_app.SECRET, relay_app.API_LOOP_INTERNAL_TOKEN)
                envelope = _gm02_http.candidate_request(request, credentials=credentials)
                fixture = getattr(app.state, "gm02_model_http", None)
                if fixture is None:
                    raise _gm02_http.CandidateError("unavailable")
                limit = provider_model_migration.MAX_REQUEST_BYTES if envelope.phase == "prepare" else 0
                raw = await _gm02_http.candidate_body(request, limit)
                result = await run_in_threadpool(_gm02_http.run_migration, fixture, envelope, raw,
                                                 credentials=credentials, config_path=relay_app.DEPLOYMENT.loop_config)
                return JSONResponse(result, headers={"Cache-Control": "no-store"})
            except Exception as error:
                return _gm02_http.candidate_error(error)
        relay_app.check_auth(request)
        if (blocked := _gm02_fence.rejection(request, _gm02_fence.Operation.PROVIDER_MODEL)) is not None:
            return blocked
        try:
            payload = await _read_provider_model_request(request)
            return provider_model_migration.migrate_primary_provider_model(
                relay_app.DEPLOYMENT.loop_config,
                payload,
            )
        except provider_model_migration.ProviderModelMigrationError as error:
            return _provider_model_error(error)
        except Exception:
            return _provider_model_error(
                provider_model_migration.ProviderModelMigrationError(
                    provider_model_migration.CONFIG_UNAVAILABLE
                )
            )

    relay_app._P3_PROVIDER_MODEL_MIGRATION_INSTALLED = True


def _install_session_retire_route() -> None:
    if getattr(relay_app, "_P3_SESSION_RETIRE_INSTALLED", False):
        return

    @app.get("/app/sessions/{session_id}/retire")
    async def app_sessions_retire_basis(session_id: str, request: Request):
        return await _gm02_retire.outer(request, relay_app, session_id, _gm02_retire.Origin.PUBLIC)

    @app.post("/app/sessions/{session_id}/retire")
    async def app_sessions_retire(session_id: str, request: Request):
        if _gm02_retire.PROTOCOL_HEADER in request.headers:
            return await _gm02_retire.outer(request, relay_app, session_id, _gm02_retire.Origin.PUBLIC)
        relay_app.check_auth(request)
        if (blocked := _gm02_retire.rejection(request)) is not None:
            return blocked
        try:
            sid = p3_session_retire.safe_session_id(session_id)
            before = relay_app.loop_json("/loop/sessions")
            p3_session_retire.require_codex_target(before, sid)
            encoded = urllib.parse.quote(sid, safe="")
            try:
                upstream = relay_app.loop_json(
                    f"/loop/provider/canary/{encoded}/retire",
                    method="POST",
                )
                if isinstance(upstream, JSONResponse):
                    return upstream
            except HTTPException as error:
                p3_session_retire.raise_loop_retire_error(
                    error.status_code,
                    error.detail,
                )
                raise AssertionError("unreachable")
            after = relay_app.loop_json("/loop/sessions")
            return p3_session_retire.project_retired(upstream, after, sid)
        except p3_session_retire.P3SessionRetireError as error:
            return _retire_error(error)
        except HTTPException:
            return _retire_error(
                p3_session_retire.P3SessionRetireError(
                    p3_session_retire.RETIRE_UNAVAILABLE
                )
            )
        except Exception:
            return _retire_error(
                p3_session_retire.P3SessionRetireError(
                    p3_session_retire.RETIRE_UNAVAILABLE
                )
            )

    relay_app._P3_SESSION_RETIRE_INSTALLED = True


def _install_session_delete_route() -> None:
    if getattr(relay_app, "_P3_SESSION_DELETE_INSTALLED", False):
        return

    @app.delete("/app/sessions/{session_id}")
    async def app_sessions_delete(session_id: str, request: Request):
        if _gm02_http.PROTOCOL_HEADER in request.headers:
            return await _gm02_structural.outer(request, "delete", session_id, relay=relay_app)
        relay_app.check_auth(request)
        if (blocked := _gm02_fence.relay_target_rejection(
            request, _gm02_fence.Operation.SESSION_DELETE, session_id, relay_app.loop_json,
        )) is not None:
            return blocked
        encoded = urllib.parse.quote(session_id, safe="")
        return relay_app.loop_json(
            f"/loop/sessions/{encoded}",
            method="DELETE",
        )

    relay_app._P3_SESSION_DELETE_INSTALLED = True


@app.post("/app/sessions/{session_id}/fork")
async def app_sessions_fork(session_id: str, request: Request):
    if _gm02_http.PROTOCOL_HEADER in request.headers:
        return await _gm02_structural.outer(request, "fork", session_id, relay=relay_app)
    relay_app.check_auth(request)
    if (blocked := _gm02_fence.relay_target_rejection(
        request, _gm02_fence.Operation.SESSION_FORK, session_id, relay_app.loop_json,
    )) is not None:
        return blocked
    encoded = urllib.parse.quote(session_id, safe="")
    return relay_app.loop_json(f"/loop/sessions/{encoded}/fork", method="POST", body=await request.json())

@app.get("/app/conversation-versions")
async def app_conversation_versions(request: Request):
    relay_app.check_auth(request)
    if _gm02_fence.current(request).enabled:
        return relay_app.loop_json("/loop/conversation-versions", read_only=True)
    return relay_app.loop_json("/loop/conversation-versions")

@app.post("/app/sessions/{session_id}/versions")
async def app_message_version(session_id: str, request: Request):
    if _gm02_http.PROTOCOL_HEADER in request.headers:
        return await _gm02_versions.outer(request, "create", session_id, relay=relay_app)
    relay_app.check_auth(request)
    if (blocked := _gm02_fence.relay_target_rejection(
        request, _gm02_fence.Operation.VERSION_CREATE, session_id, relay_app.loop_json,
    )) is not None:
        return blocked
    encoded = urllib.parse.quote(session_id, safe="")
    return relay_app.loop_json(f"/loop/sessions/{encoded}/versions", method="POST", body=await request.json())

@app.post("/app/sessions/{session_id}/version-selection")
async def app_version_selection(session_id: str, request: Request):
    if _gm02_http.PROTOCOL_HEADER in request.headers:
        return await _gm02_versions.outer(request, "selection", session_id, relay=relay_app)
    relay_app.check_auth(request)
    if (blocked := _gm02_fence.relay_target_rejection(
        request, _gm02_fence.Operation.VERSION_SELECTION, session_id, relay_app.loop_json,
    )) is not None:
        return blocked
    encoded = urllib.parse.quote(session_id, safe="")
    return relay_app.loop_json(f"/loop/sessions/{encoded}/version-selection", method="POST", body=await request.json())

@app.post("/app/sessions/{session_id}/rewrite/{operation}")
async def app_message_rewrite(session_id: str, operation: str, request: Request):
    relay_app.check_auth(request)
    if (operation not in {"preview", "versions"}
            or not getattr(relay_app, "_API_GENERATION_CONTROLS_INSTALLED", False)
            or relay_app.brain_target() != "loop"):
        raise HTTPException(status_code=404, detail="rewrite_unavailable")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 48 * 1024:
            raise HTTPException(status_code=413, detail="request too large")
        raw.extend(chunk)
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        raise HTTPException(status_code=400, detail="rewrite_invalid") from None
    encoded = urllib.parse.quote(session_id, safe="")
    return await asyncio.to_thread(relay_app.loop_json, f"/loop/sessions/{encoded}/rewrite/{operation}",
                                   method="POST", body=body)

_MESSAGE_DELETE_ERRORS = frozenset({
    "message_delete_invalid", "message_delete_unavailable", "message_delete_busy",
    "message_delete_source_not_found", "message_delete_changed", "message_delete_request_conflict",
    "message_delete_history_too_large", "message_delete_native_prompt_unavailable", "message_delete_attachment_unavailable",
    "codex_fork_history_unavailable", "web_session_not_found",
})


def _message_delete_path(session_id, message_id, request):
    from .codex_generation_progress import safe_id
    relay_app.check_auth(request)
    if not getattr(relay_app, "_API_GENERATION_CONTROLS_INSTALLED", False) or relay_app.brain_target() != "loop":
        raise HTTPException(status_code=404, detail="message_delete_unavailable")
    if not safe_id(session_id) or not 0 < message_id < 2**53:
        raise HTTPException(status_code=400, detail="message_delete_invalid")
    return f"/loop/sessions/{urllib.parse.quote(session_id, safe='')}/messages/{message_id}"


async def _message_delete_proxy(path, **kwargs):
    try:
        return await asyncio.to_thread(relay_app.loop_json, path, **kwargs)
    except HTTPException as error:
        try:
            category = json.loads(error.detail).get("error")
        except (AttributeError, TypeError, ValueError):
            category = None
        if isinstance(category, str) and category in _MESSAGE_DELETE_ERRORS:
            raise HTTPException(status_code=error.status_code, detail=category) from None
        raise HTTPException(status_code=503, detail="message_delete_unavailable") from None


@app.get("/app/sessions/{session_id}/messages/{message_id}/delete-plan")
async def app_message_delete_plan(session_id: str, message_id: int, request: Request):
    path = _message_delete_path(session_id, message_id, request)
    result = await _message_delete_proxy(f"{path}/delete-plan")
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@app.post("/app/sessions/{session_id}/messages/{message_id}/delete")
async def app_delete_message(session_id: str, message_id: int, request: Request):
    path = _message_delete_path(session_id, message_id, request)
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 1024:
            raise HTTPException(status_code=400, detail="message_delete_invalid")
        raw.extend(chunk)
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):
        raise HTTPException(status_code=400, detail="message_delete_invalid") from None
    result = await _message_delete_proxy(f"{path}/delete", method="POST", body=body)
    if not isinstance(result, dict) or result.get("ok") is not True or not isinstance(result.get("changes"), list):
        raise HTTPException(status_code=502, detail="message_delete_unavailable")
    for change in result["changes"]:
        await relay_app.broadcast(relay_app.app_subs, {"type": "message_deleted", **change})
    return result


@app.delete("/app/conversations/{session_id}")
async def app_conversation_delete(session_id: str, request: Request):
    if _gm02_http.PROTOCOL_HEADER in request.headers:
        return await _gm02_versions.outer(request, "group-delete", session_id, relay=relay_app)
    relay_app.check_auth(request)
    if (blocked := _gm02_fence.relay_target_rejection(
        request, _gm02_fence.Operation.VERSION_GROUP_DELETE, session_id, relay_app.loop_json,
    )) is not None:
        return blocked
    encoded = urllib.parse.quote(session_id, safe="")
    return relay_app.loop_json(f"/loop/conversations/{encoded}", method="DELETE")

def _install_memory_evidence_readonly_route() -> None:
    if getattr(relay_app, "_P3_MEMORY_EVIDENCE_READONLY_ROUTE", False):
        return

    @app.get("/app/sessions/{session_id}/memory/evidence")
    async def app_session_memory_evidence(session_id: str, request: Request):
        relay_app.check_auth(request)
        if (
            os.environ.get("MEMORY_EVIDENCE_UI_READONLY_ENABLED") != "true"
            or os.environ.get("MEMORY_CORE_ENABLED") != "true"
        ):
            raise HTTPException(status_code=404, detail="not_found")
        encoded = urllib.parse.quote(session_id, safe="")
        value = relay_app.loop_json(
            f"/loop/sessions/{encoded}/memory/evidence",
        )
        return JSONResponse(value, headers={"Cache-Control": "private, no-store"})

    relay_app._P3_MEMORY_EVIDENCE_READONLY_ROUTE = True



def _install_memory_session_write_preflight_route() -> None:
    """No write endpoint: review the session trust boundary only."""
    if getattr(relay_app, "_P3_SESSION_WRITE_PREFLIGHT_ROUTE", False):
        return

    @app.get("/app/memory/session-write/preflight")
    async def app_memory_session_write_preflight(request: Request):
        # check_auth accepts ?token for legacy EventSource. Do NOT allow
        # credentials in a URL on this new memory-control surface.
        credentials = request.headers.getlist("authorization")
        if (
            len(credentials) != 1
            or not credentials[0].startswith("Bearer ")
            or bool(request.query_params)
        ):
            raise HTTPException(status_code=401, detail="unauthorized")
        relay_app.check_auth(request)
        if (
            os.environ.get("MEMORY_SESSION_WRITE_PREFLIGHT_ENABLED") != "true"
            or os.environ.get("MEMORY_CORE_ENABLED") != "true"
        ):
            raise HTTPException(status_code=404, detail="not_found")
        payload = relay_app.loop_json("/loop/memory/session-write/preflight")
        # The loop service must never return memory, sessions or a writable
        # capability from this path. Fail closed on contract drift.
        expected = {
            "schema": "guitting-session-write-preflight-v1",
            "mode": "dry_run",
            "active_session_verified": True,
            "would_write": False,
        }
        if type(payload) is not dict or payload != expected:
            raise HTTPException(status_code=502, detail="preflight_contract_invalid")
        return JSONResponse(expected, headers={"Cache-Control": "private, no-store"})

    relay_app._P3_SESSION_WRITE_PREFLIGHT_ROUTE = True


_install_hybrid_active_status_route()
_install_hybrid_shadow_status_route()
_install_index_refresh_status_route()
_install_capability_route()
_install_provider_status_route()
_install_provider_chat_liveness_probe_route()
_install_provider_model_capability_probe_route()
_install_provider_gpt56_alias_visibility_probe_route()
_install_provider_route_classification_probe_route()
_install_provider_model_migration_route()
_install_session_retire_route()
_install_session_delete_route()
_install_memory_evidence_readonly_route()
_install_memory_session_write_preflight_route()
