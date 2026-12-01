"""Authenticated internal routes for conversation version copies."""
from fastapi import Request
from fastapi.responses import JSONResponse
import sqlite3
import asyncio
import os
from . import session_lifecycle_http_structural_sessions as structural
from . import session_lifecycle_http_versions as version_http
from . import session_lifecycle_http_codex_retire as retire_http
from . import session_lifecycle_legacy_ingress_fence as ingress
from .web_session_fork import ForkError, fork_conversation
from . import web_message_versions as versions
from .web_session_provider_authority import WebSessionProviderAuthorityError
from .codex_generation_protocol import CodexGenerationError
from .codex_generation_store import CodexGenerationStoreError


def install(app, legacy, authority, lock, *, runtime=None, usage_ledger=None):
    fork_lock = asyncio.Lock()

    def version_fixture():
        return getattr(app.state, "gm02_version_http", None) if runtime is None else None

    async def perform(session_id, body, *, version=False):
        try:
            if version:
                with lock:
                    edge = versions.prepare(authority, session_id, body, relay_db=legacy.RELAY_DB)
            if runtime is not None and authority.provider_for_session(session_id) == "codex":
                from .web_codex_fork import fork_codex_conversation
                result = await fork_codex_conversation(
                    authority, session_id, body, relay_db=legacy.RELAY_DB,
                    runtime=runtime, lock=lock,
                )
            else:
                with lock:
                    result = fork_conversation(authority, session_id, body, relay_db=legacy.RELAY_DB)
            from .web_session_context import copy_branch
            with lock:
                copy_branch(legacy.RELAY_DB, session_id, result['created']['id'])
            if version:
                with lock:
                    versions.finish(authority, edge['version_id'], relay_db=legacy.RELAY_DB, select=True)
                result['version'] = edge
            return result
        except ForkError as error:
            return JSONResponse({"ok": False, "error": error.category}, status_code=error.status)
        except WebSessionProviderAuthorityError:
            return JSONResponse({"ok": False, "error": "fork_authority_unavailable"}, status_code=409)
        except (OSError, sqlite3.Error, ValueError, TypeError):
            return JSONResponse({"ok": False, "error": "fork_storage_unavailable"}, status_code=503)

    async def legacy_fork(request, session_id, *, version=False):
        legacy.check_internal_auth(request)
        body = await legacy.read_internal_json(request)
        operation = ingress.Operation.VERSION_CREATE if version else ingress.Operation.SESSION_FORK
        async with fork_lock:
            with lock:
                if (blocked := ingress.target_rejection(request, operation, authority, session_id)) is not None:
                    return blocked
            return await perform(session_id, body, version=version)

    @app.post("/loop/sessions/{session_id}/fork")
    async def fork_session(session_id: str, request: Request):
        if structural.PROTOCOL_HEADER in request.headers:
            return await structural.inner(
                request, "fork", session_id, legacy=legacy,
                get_fixture=lambda: getattr(app.state, "gm02_structural_http", None) if runtime is None else None,
            )
        return await legacy_fork(request, session_id)

    @app.post("/loop/sessions/{session_id}/versions")
    async def new_version(session_id: str, request: Request):
        if version_http.PROTOCOL_HEADER in request.headers:
            return await version_http.inner(request, "create", session_id, legacy=legacy, get_fixture=version_fixture)
        return await legacy_fork(request, session_id, version=True)

    def version_call(operation):
        try:
            with lock:
                return operation()
        except ForkError as error:
            return JSONResponse({"ok": False, "error": error.category}, status_code=error.status)
        except WebSessionProviderAuthorityError as error:
            return JSONResponse({"ok": False, "error": error.category}, status_code=409)
        except CodexGenerationStoreError:
            return JSONResponse({"ok": False, "error": "codex_session_unavailable"}, status_code=409)
        except (OSError, sqlite3.Error, ValueError, TypeError):
            return JSONResponse({"ok": False, "error": "version_storage_unavailable"}, status_code=503)

    @app.get("/loop/conversation-versions")
    async def list_versions(request: Request):
        read_only = ingress.authenticate_read(request, legacy.check_internal_auth, legacy.API_LOOP_INTERNAL_TOKEN)
        read_state = versions.public_state_readonly if read_only or ingress.current(request).enabled else versions.public_state
        return version_call(lambda: read_state(authority, relay_db=legacy.RELAY_DB))

    @app.post("/loop/sessions/{session_id}/version-selection")
    async def version_selection(session_id: str, request: Request):
        if version_http.PROTOCOL_HEADER in request.headers:
            return await version_http.inner(request, "selection", session_id, legacy=legacy, get_fixture=version_fixture)
        legacy.check_internal_auth(request)
        body = await legacy.read_internal_json(request)
        def operation():
            if (blocked := ingress.target_rejection(
                request, ingress.Operation.VERSION_SELECTION, authority, session_id,
            )) is not None:
                return blocked
            if ingress.current(request).enabled:
                return versions.select_version(authority, session_id, body, relay_db=legacy.RELAY_DB, readonly_state=True)
            return versions.select_version(authority, session_id, body, relay_db=legacy.RELAY_DB)

        return version_call(operation)

    @app.delete("/loop/conversations/{session_id}")
    async def delete_versions(session_id: str, request: Request):
        if version_http.PROTOCOL_HEADER in request.headers:
            return await version_http.inner(request, "group-delete", session_id, legacy=legacy, get_fixture=version_fixture)
        legacy.check_internal_auth(request)
        def operation():
            if (blocked := ingress.target_rejection(
                request, ingress.Operation.VERSION_GROUP_DELETE, authority, session_id,
            )) is not None:
                return blocked
            if ingress.current(request).enabled and versions.live_api_group_member(authority, session_id, relay_db=legacy.RELAY_DB):
                return ingress.unavailable()
            coordinator = getattr(getattr(runtime, "controller", None), "retire_coordinator", None)
            def require_retire_coordinator(root_id, member_id):
                raise ForkError("codex_generation_unavailable", 503)

            codex_retire = coordinator.retire_group if coordinator is not None else None
            if codex_retire is None and retire_http.fenced(request):
                codex_retire = require_retire_coordinator
            return versions.delete_versions(
                authority, session_id, relay_db=legacy.RELAY_DB,
                upload_dir=os.environ.get('RELAY_UPLOAD_DIR') or None,
                codex_store=runtime.config.store_path if runtime else None,
                **({'codex_retire': codex_retire} if codex_retire is not None else {}),
                **({'usage_ledger': usage_ledger} if usage_ledger is not None else {}),
            )

        async with fork_lock:
            if runtime is not None:
                try:
                    async with runtime.foundation.activity_gate.control():
                        return version_call(operation)
                except CodexGenerationError:
                    return JSONResponse({"ok": False, "error": "web_session_delete_job_active"}, status_code=409)
            return version_call(operation)
