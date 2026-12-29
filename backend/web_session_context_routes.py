"""Authenticated P3 settings endpoints and trusted canonical snapshot admission."""
import asyncio
import sqlite3
from urllib.parse import quote
from fastapi import Request, HTTPException
from fastapi.responses import JSONResponse
from . import web_session_context as context, web_interaction_mode
from . import web_branch_map as branches
from .web_session_provider_authority import WebSessionProviderAuthorityError


def install_loop(app, legacy, integration, *, runtime=None, api=None):
    from . import web_model_routes, web_world_routes
    web_model_routes.install_loop(app, legacy, integration)
    web_world_routes.install_loop(app, legacy, integration, runtime=runtime, api=api)
    if getattr(legacy, "RELAY_DB", None):
        from . import postcard_worker
        postcard_worker.install_loop(app, legacy, integration, runtime, api)
        from . import marginalia_coach
        marginalia_coach.install_loop(app, legacy, integration, runtime, api)
        from . import dossier_research
        dossier_research.install_loop(app, legacy, integration, runtime, api)
        from . import workspace_worker
        workspace_worker.install_loop(app, legacy, integration, runtime, api)
    if runtime is not None and getattr(legacy, "RELAY_DB", None):
        from . import tasogare_worker
        tasogare_worker.install_loop(app, legacy, integration, runtime, api)
        from . import night_ferry_worker
        night_ferry_worker.install_loop(app, legacy, integration, runtime, api)
    from . import web_relationship_routes, web_moment_routes, web_private_room_routes
    web_relationship_routes.install_loop(app, legacy, integration)
    web_moment_routes.install_loop(app, legacy)
    web_private_room_routes.install_loop(app, legacy)

    def operation(sid, body=None, *, write=False, identity_only=False, branch_map=False, source=None, clock=False, tz=None, mode=False):
        try:
            with integration._session_lock:
                if not integration.session_authority.row_for_session(sid):
                    raise context.ContextError("context_session_unavailable", 404)
                if mode:
                    if write:
                        return web_interaction_mode.save(legacy.RELAY_DB, sid, body)
                    return web_interaction_mode.read(legacy.RELAY_DB, sid)
                if clock:
                    return context.clock_preview(legacy.RELAY_DB, sid, tz)
                if branch_map:
                    if write:
                        return branches.merge(legacy.RELAY_DB, integration.session_authority, sid, source, body)
                    return branches.read(legacy.RELAY_DB, integration.session_authority, sid, source)
                if identity_only:
                    return context.review_identity(legacy.RELAY_DB, sid)
                value = context.save(legacy.RELAY_DB, sid, body) if write else context.get(legacy.RELAY_DB, sid)
                return {**value, "capsule_version": 1, "config": context.compatible(value["config"])}
        except context.ContextError as error:
            return JSONResponse({"ok": False, "error": error.category}, status_code=error.status)
        except WebSessionProviderAuthorityError:
            return JSONResponse({"ok": False, "error": "context_session_unavailable"}, status_code=404)
        except (sqlite3.Error, OSError, ValueError):
            return JSONResponse({"ok": False, "error": "context_storage_unavailable"}, status_code=503)

    @app.get("/loop/sessions/{session_id}/context")
    async def read(session_id: str, request: Request):
        legacy.check_internal_auth(request)
        return operation(session_id)

    @app.patch("/loop/sessions/{session_id}/context")
    async def update(session_id: str, request: Request):
        legacy.check_internal_auth(request)
        return operation(session_id, await legacy.read_internal_json(request), write=True)

    @app.api_route("/loop/sessions/{session_id}/context/mode", methods=["GET", "PATCH"])
    async def interaction_mode(session_id: str, request: Request):
        legacy.check_internal_auth(request)
        write = request.method == "PATCH"
        body = await legacy.read_internal_json(request) if write else None
        return operation(session_id, body, write=write, mode=True)

    @app.get("/loop/sessions/{session_id}/context/clock")
    async def clock(session_id: str, request: Request):
        legacy.check_internal_auth(request)
        return operation(session_id, clock=True, tz=request.query_params.get("timezone"))

    @app.get("/loop/sessions/{session_id}/context/identity")
    async def identity(session_id: str, request: Request):
        legacy.check_internal_auth(request)
        return operation(session_id, identity_only=True)

    @app.get("/loop/sessions/{session_id}/branch-map")
    async def branch_map(session_id: str, request: Request):
        legacy.check_internal_auth(request)
        return operation(session_id, branch_map=True)

    @app.get("/loop/sessions/{session_id}/branch-merge/{source_id}")
    async def review_merge(session_id: str, source_id: str, request: Request):
        legacy.check_internal_auth(request)
        return operation(session_id, branch_map=True, source=source_id)

    @app.post("/loop/sessions/{session_id}/branch-merge/{source_id}")
    async def merge(session_id: str, source_id: str, request: Request):
        legacy.check_internal_auth(request)
        return operation(session_id, await legacy.read_internal_json(request),
                         write=True, branch_map=True, source=source_id)


def install_relay(relay):
    if getattr(relay, "_WEB_SESSION_CONTEXT_INSTALLED", False):
        return

    from . import web_model_routes, web_world_routes
    web_model_routes.install_relay(relay)
    web_world_routes.install_relay(relay)
    from . import web_relationship_routes, web_moment_routes, web_private_room_routes
    web_relationship_routes.install_relay(relay)
    web_moment_routes.install_relay(relay)
    web_private_room_routes.install_relay(relay)
    from . import web_nest, web_keepsakes, web_core_settings
    web_nest.install_relay(relay)
    web_keepsakes.install_relay(relay)
    web_core_settings.install_relay(relay)
    from . import web_album, web_listening
    if getattr(relay, "DB_PATH", None):
        web_album.install_relay(relay)
        from . import web_circle
        web_circle.install(relay)
        from . import web_bubbles
        web_bubbles.install(relay)
        from . import web_records
        web_records.install(relay)
        from . import web_watch
        web_watch.install(relay)
        from . import web_journal
        web_journal.install(relay)
        from . import inline_cards
        inline_cards.install(relay)
        from . import web_memo
        web_memo.install(relay)
        from . import web_companion
        web_companion.install(relay)
        from . import web_recovery
        web_recovery.install(relay)
        from . import web_postcards
        web_postcards.install(relay)
        from . import web_marginalia
        web_marginalia.install(relay)
        from . import web_kitchen
        web_kitchen.install(relay)
        from . import web_dossier
        web_dossier.install(relay)
        from . import web_workspace
        web_workspace.install(relay)
        from . import web_stopover
        web_stopover.install(relay)
        from . import web_wardrobe
        web_wardrobe.install(relay)
        from . import web_tasogare
        web_tasogare.install_relay(relay)
        from . import night_ferry
        night_ferry.install_relay(relay)
        from . import web_sticker_mask
        web_sticker_mask.install(relay)
        from . import web_handoff
        web_handoff.install(relay)
        from . import web_blackbox
        web_blackbox.install(relay)
        from . import web_engawa
        web_engawa.install(relay)
        from . import web_stickers
        web_stickers.install(relay)
    # Read-only projections can expose session routes without a local store.
    listening = web_listening.install_relay(relay) if getattr(relay, 'DB_PATH', None) else None

    @relay.app.get("/app/sessions/{session_id}/context")
    async def read(session_id: str, request: Request):
        relay.check_auth(request)
        payload = await asyncio.to_thread(relay.loop_json, f"/loop/sessions/{quote(session_id, safe='')}/context")
        return JSONResponse(payload, headers={"Cache-Control": "private, no-store"})

    @relay.app.patch("/app/sessions/{session_id}/context")
    async def update(session_id: str, request: Request):
        relay.check_auth(request)
        body = await request.json()
        payload = await asyncio.to_thread(relay.loop_json, f"/loop/sessions/{quote(session_id, safe='')}/context", method="PATCH", body=body)
        return JSONResponse(payload, headers={"Cache-Control": "private, no-store"})

    @relay.app.api_route("/app/sessions/{session_id}/context/mode", methods=["GET", "PATCH"])
    async def interaction_mode(session_id: str, request: Request):
        relay.check_auth(request)
        from .provider_settings import read_body
        path = f"/loop/sessions/{quote(session_id, safe='')}/context/mode"
        body = None
        if request.method == "PATCH":
            body = await read_body(request)
            try:
                web_interaction_mode.validate_patch(body)
            except context.ContextError as exc:
                raise HTTPException(status_code=exc.status, detail=exc.category) from None
        payload = await asyncio.to_thread(relay.loop_json, path, method=request.method, body=body)
        return JSONResponse(payload, headers={"Cache-Control": "private, no-store"})

    @relay.app.get("/app/sessions/{session_id}/context/clock")
    async def clock(session_id: str, request: Request):
        relay.check_auth(request)
        path = f"/loop/sessions/{quote(session_id, safe='')}/context/clock"
        tz = request.query_params.get("timezone", "")
        if tz and len(tz) <= 80:
            path += "?timezone=" + quote(tz, safe="")
        payload = await asyncio.to_thread(relay.loop_json, path)
        return JSONResponse(payload, headers={"Cache-Control": "private, no-store"})

    @relay.app.get("/app/sessions/{session_id}/context/identity")
    async def identity(session_id: str, request: Request):
        relay.check_auth(request)
        payload = await asyncio.to_thread(relay.loop_json, f"/loop/sessions/{quote(session_id, safe='')}/context/identity")
        return JSONResponse(payload, headers={"Cache-Control": "private, no-store"})

    @relay.app.get("/app/sessions/{session_id}/branch-map")
    async def branch_map(session_id: str, request: Request):
        relay.check_auth(request)
        path = f"/loop/sessions/{quote(session_id, safe='')}/branch-map"
        payload = await asyncio.to_thread(relay.loop_json, path)
        return JSONResponse(payload, headers={"Cache-Control": "private, no-store"})

    @relay.app.get("/app/sessions/{session_id}/branch-merge/{source_id}")
    @relay.app.post("/app/sessions/{session_id}/branch-merge/{source_id}")
    async def branch_merge(session_id: str, source_id: str, request: Request):
        relay.check_auth(request)
        path = f"/loop/sessions/{quote(session_id, safe='')}/branch-merge/{quote(source_id, safe='')}"
        body = await request.json() if request.method == "POST" else None
        payload = await asyncio.to_thread(relay.loop_json, path, method=request.method, body=body)
        return JSONResponse(payload, headers={"Cache-Control": "private, no-store"})

    original = relay.dispatch_human_message
    async def dispatch(text, *, attachments=None, api_session='', existing_message=None, route=True, extra_meta=None):
        grant = None
        if route and existing_message is None and api_session and relay.brain_target() == 'loop' and extra_meta and extra_meta.get('channel') == 'web' and extra_meta.get('source') == 'relay':
            try:
                private = extra_meta.get('private') or extra_meta.get('whisper')
                snapshot = context.snapshot(relay.DB_PATH, api_session, extra_meta.get('client_timezone'),
                                            text=None if private else text, defer_documents=True)
                if listening is not None and not private and not snapshot.get("world"):
                    if listening.controller.session==api_session:
                        grant = listening.revision
                    song = listening.capture(api_session)
                    if song:
                        snapshot['listening'] = song
                extra_meta = {**extra_meta, context.META_KEY: snapshot}
                extra_meta.pop('client_timezone', None)
            except (context.ContextError, sqlite3.Error, OSError):
                raise HTTPException(status_code=503, detail='context_storage_unavailable') from None
        message = await original(text, attachments=attachments, api_session=api_session, existing_message=existing_message, route=route, extra_meta=extra_meta)
        if grant and isinstance(message,dict):
            listening.controller.admit(api_session,message.get('id'),grant)
        if (route and existing_message is None and api_session and isinstance(message,dict)
                and extra_meta and extra_meta.get(context.META_KEY) and not extra_meta[context.META_KEY].get('world')
                and extra_meta.get('client_request_id')
                and not attachments and not extra_meta.get('_gt_ticket') and not extra_meta.get('_call')
                and getattr(relay,'DB_PATH',None)):
            web_journal.admit(relay.DB_PATH,api_session,message.get('id'),text)
        return message
    relay.dispatch_human_message = dispatch
    relay._WEB_SESSION_CONTEXT_INSTALLED = True
