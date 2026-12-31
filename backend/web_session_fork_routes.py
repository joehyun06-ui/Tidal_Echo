"""Authenticated internal routes for conversation version copies."""
from fastapi import Request
from fastapi.responses import JSONResponse
import sqlite3
import logging
import asyncio
import os
from contextlib import closing
from pathlib import Path
from .web_session_fork import ForkError, fork_conversation
from . import web_message_versions as versions
from .web_session_provider_authority import WebSessionProviderAuthorityError
from .codex_generation_protocol import CodexGenerationError
from .codex_generation_store import CodexGenerationStoreError


def install(app, legacy, authority, lock, *, runtime=None, usage_ledger=None, rewrite_runtime=None):
    fork_lock = asyncio.Lock()
    async def perform(session_id, body, *, version=False):
        try:
            async with fork_lock:
                if version:
                    with lock:
                        edge = versions.prepare(authority, session_id, body, relay_db=legacy.RELAY_DB)
                if runtime is not None and authority.provider_for_session(session_id) == "codex":
                    from .web_codex_fork import fork_codex_conversation
                    result = await fork_codex_conversation(
                        authority, session_id, body, relay_db=legacy.RELAY_DB,
                        runtime=runtime, lock=lock, message_version=version,
                    )
                else:
                    upload_dir = Path(os.environ.get('RELAY_UPLOAD_DIR') or Path(__file__).parent / 'uploads')
                    with lock:
                        result = fork_conversation(authority, session_id, body, relay_db=legacy.RELAY_DB, upload_dir=upload_dir)
                from .web_session_context import copy_branch
                with lock:
                    copy_branch(legacy.RELAY_DB, session_id, result['created']['id'])
                if version:
                    with lock:
                        versions.finish(authority, edge['version_id'], relay_db=legacy.RELAY_DB, select=True)
                    result['version'] = edge
                return result
        except ForkError as error:
            if version:
                logging.getLogger(__name__).warning("web_version_rejected category=%s", error.category)
            return JSONResponse({"ok": False, "error": error.category}, status_code=error.status)
        except WebSessionProviderAuthorityError:
            return JSONResponse({"ok": False, "error": "fork_authority_unavailable"}, status_code=409)
        except (OSError, sqlite3.Error, ValueError, TypeError):
            return JSONResponse({"ok": False, "error": "fork_storage_unavailable"}, status_code=503)

    @app.post("/loop/sessions/{session_id}/fork")
    async def fork_session(session_id: str, request: Request):
        legacy.check_internal_auth(request)
        return await perform(session_id, await legacy.read_internal_json(request))

    @app.post("/loop/sessions/{session_id}/versions")
    async def new_version(session_id: str, request: Request):
        legacy.check_internal_auth(request)
        return await perform(session_id, await legacy.read_internal_json(request), version=True)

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

    if rewrite_runtime is not None:
        from . import web_message_rewrite as rewrite
        from . import web_sticker_vision
        web_sticker_vision.install_loop(app, legacy, authority, lock, runtime, rewrite_runtime)

        @app.post("/loop/sessions/{session_id}/rewrite/preview")
        async def preview_rewrite(session_id: str, request: Request):
            legacy.check_internal_auth(request)
            body = await legacy.read_internal_json(request)
            try:
                return await rewrite.preview(legacy, authority, lock, session_id, body,
                                             collector=rewrite_runtime.usage_collector,
                                             native=runtime if authority.provider_for_session(session_id) == "codex" else None)
            except CodexGenerationError as error:
                return JSONResponse({"ok": False, "error": error.category}, status_code=409)
            except ForkError as error:
                return JSONResponse({"ok": False, "error": error.category}, status_code=error.status)
            except WebSessionProviderAuthorityError as error:
                return JSONResponse({"ok": False, "error": error.category}, status_code=409)
            except (OSError, sqlite3.Error, ValueError, TypeError):
                return JSONResponse({"ok": False, "error": "rewrite_storage_unavailable"}, status_code=503)

        @app.post("/loop/sessions/{session_id}/rewrite/versions")
        async def save_rewrite(session_id: str, request: Request):
            legacy.check_internal_auth(request)
            body = await legacy.read_internal_json(request)
            async with fork_lock:
                provider = version_call(lambda: authority.provider_for_session(session_id))
                if isinstance(provider, JSONResponse):
                    return provider
                if runtime is not None and provider == "codex":
                    from .web_codex_fork import fork_codex_conversation
                    prepared = version_call(lambda: rewrite.prepare_save(authority, session_id, body,
                                                relay_db=legacy.RELAY_DB, provider="codex"))
                    if isinstance(prepared, JSONResponse):
                        return prepared
                    command, edge, rewritten = prepared
                    try:
                        result = await fork_codex_conversation(authority, session_id, {**command, "mode": "branch"},
                                    relay_db=legacy.RELAY_DB, runtime=runtime, lock=lock, rewritten=rewritten)
                    except ForkError as error:
                        return JSONResponse({"ok": False, "error": error.category}, status_code=error.status)
                    except WebSessionProviderAuthorityError as error:
                        return JSONResponse({"ok": False, "error": error.category}, status_code=409)
                    except (OSError, sqlite3.Error, ValueError, TypeError):
                        return JSONResponse({"ok": False, "error": "version_storage_unavailable"}, status_code=503)
                    finished = version_call(lambda: versions.finish(authority, edge["version_id"], relay_db=legacy.RELAY_DB))
                    return finished if isinstance(finished, JSONResponse) else {**result, "version": edge}
                return version_call(lambda: rewrite.save(authority, session_id, body, relay_db=legacy.RELAY_DB))

    if rewrite_runtime is not None:
        from . import web_message_deletion as deletion

        @app.post("/loop/sessions/{session_id}/messages/{message_id}/correct")
        async def correct_message(session_id: str, message_id: int, request: Request):
            from .web_message_correction import correct
            legacy.check_internal_auth(request)
            body = await legacy.read_internal_json(request)
            async with fork_lock:
                provider = version_call(lambda: authority.provider_for_session(session_id))
                if isinstance(provider, JSONResponse):
                    return provider
                def save():
                    return correct(authority, legacy.RELAY_DB, session_id, message_id, body, provider, runtime)
                if provider != "codex" or runtime is None or not runtime.generation_enabled:
                    return version_call(save)
                try:
                    async with runtime.foundation.activity_gate.control():
                        return version_call(save)
                except CodexGenerationError:
                    return JSONResponse({"ok": False, "error": "message_delete_busy"}, status_code=409)

        @app.post("/loop/sessions/{session_id}/messages/{message_id}/recall")
        async def recall_message(session_id: str, message_id: int, request: Request):
            from .web_message_recall import recall, recall_codex
            legacy.check_internal_auth(request)
            body = await legacy.read_internal_json(request)
            async with fork_lock:
                provider = version_call(lambda: authority.provider_for_session(session_id))
                if isinstance(provider, JSONResponse):
                    return provider
                args = authority, legacy.RELAY_DB, session_id, message_id, body
                if provider != "codex":
                    return version_call(lambda: recall(*args))
                try:
                    return await recall_codex(*args, runtime=runtime, lock=lock)
                except (ForkError, CodexGenerationError) as error:
                    if error.category == "codex_generation_busy":
                        return JSONResponse({"ok": False, "error": "message_delete_busy"}, status_code=409)
                    if error.category in {"fork_history_attachment_unavailable", "rewrite_voice_recording_unavailable",
                                          "rewrite_voice_transcript_unavailable"}:
                        return JSONResponse({"ok": False, "error": "message_delete_attachment_unavailable"}, status_code=409)
                    if isinstance(error, ForkError):
                        return JSONResponse({"ok": False, "error": error.category}, status_code=error.status)
                    return JSONResponse({"ok": False, "error": "message_delete_native_unavailable"}, status_code=503)
                except (CodexGenerationStoreError, WebSessionProviderAuthorityError, OSError, sqlite3.Error, ValueError, TypeError):
                    return JSONResponse({"ok": False, "error": "message_delete_unavailable"}, status_code=503)

        @app.get("/loop/sessions/{session_id}/messages/{message_id}/delete-plan")
        async def deletion_plan(session_id: str, message_id: int, request: Request):
            legacy.check_internal_auth(request)
            return version_call(lambda: deletion.preview(authority, legacy.RELAY_DB, session_id, message_id))

        @app.post("/loop/sessions/{session_id}/messages/{message_id}/delete")
        async def delete_message(session_id: str, message_id: int, request: Request):
            legacy.check_internal_auth(request)
            body = await legacy.read_internal_json(request)
            try:
                rid, digest = deletion.parse(body)
                async with fork_lock:
                    with lock:
                        replay = deletion.check_replay(legacy.RELAY_DB, session_id, message_id, rid, digest)
                    if replay:
                        if runtime is not None:
                            from .web_codex_message_cutover import recover
                            recover(legacy.RELAY_DB, runtime.config.store_path, rid)
                        return replay
                    with lock, closing(versions.connect(legacy.RELAY_DB)) as conn:
                        conn.execute("BEGIN")
                        preview, provider, cuts = deletion.plan(conn, authority, session_id, message_id)
                    if preview["plan"] != digest:
                        raise ForkError("message_delete_changed")
                    if provider == "api":
                        with lock:
                            return deletion.commit(authority, legacy.RELAY_DB, session_id, message_id, rid, digest)
                    if runtime is None or not runtime.generation_enabled:
                        raise ForkError("codex_generation_unavailable", 503)
                    from . import web_codex_message_cutover as cutover
                    async with runtime.foundation.activity_gate.control():
                        async with asyncio.timeout(28):
                            prepared = await cutover.prepare(runtime, legacy.RELAY_DB, cuts, rid)
                        cutover.fence(runtime.config.store_path, rid, prepared)
                        try:
                            with lock:
                                return deletion.commit(authority, legacy.RELAY_DB, session_id, message_id, rid,
                                                       digest, native=prepared)
                        finally:
                            cutover.recover(legacy.RELAY_DB, runtime.config.store_path, rid)
            except ForkError as error:
                return JSONResponse({"ok": False, "error": error.category}, status_code=error.status)
            except CodexGenerationError as error:
                busy = error.category == "codex_generation_busy"
                return JSONResponse({"ok": False, "error": "message_delete_busy" if busy else "message_delete_native_unavailable"},
                                    status_code=409 if busy else 503)
            except (CodexGenerationStoreError, WebSessionProviderAuthorityError, OSError, sqlite3.Error, ValueError, TypeError):
                return JSONResponse({"ok": False, "error": "message_delete_unavailable"}, status_code=503)

    @app.get("/loop/conversation-versions")
    async def list_versions(request: Request):
        legacy.check_internal_auth(request)
        return version_call(lambda: versions.public_state(authority, relay_db=legacy.RELAY_DB))

    @app.post("/loop/sessions/{session_id}/version-selection")
    async def version_selection(session_id: str, request: Request):
        legacy.check_internal_auth(request)
        body = await legacy.read_internal_json(request)
        return version_call(lambda: versions.select_version(authority, session_id, body, relay_db=legacy.RELAY_DB))

    @app.delete("/loop/conversations/{session_id}")
    async def delete_versions(session_id: str, request: Request):
        legacy.check_internal_auth(request)
        operation = lambda: versions.delete_versions(authority, session_id, relay_db=legacy.RELAY_DB,
            upload_dir=os.environ.get('RELAY_UPLOAD_DIR') or None,
            codex_store=runtime.config.store_path if runtime else None,**({'usage_ledger':usage_ledger} if usage_ledger is not None else {}))
        async with fork_lock:
            if runtime is not None:
                try:
                    async with runtime.foundation.activity_gate.control():
                        return version_call(operation)
                except CodexGenerationError:
                    return JSONResponse({"ok": False, "error": "web_session_delete_job_active"}, status_code=409)
            return version_call(operation)
