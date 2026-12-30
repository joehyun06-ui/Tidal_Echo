"""Constrained per-conversation settings on the existing authenticated relay."""
import asyncio
import json
import sqlite3
from urllib.parse import quote

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from . import web_model_routing as routing
from . import codex_generation_store as jobs
from .codex_generation_protocol import CodexGenerationError
from .provider_settings import read_body
from .web_session_provider_authority import WebSessionProviderAuthorityError

HEADERS = {"Cache-Control": "private, no-store"}


def _current(legacy, integration, sid):
    row = integration.session_authority.row_for_session(sid)
    if not row or row.get("provider") not in ("api", "codex"):
        raise routing.RoutingError("model_session_unavailable", 404)
    if row["provider"] == "api":
        chain = legacy.main_chain()
        if len(chain) != 1 or not chain[0].get("key") or not chain[0].get("url"):
            from .api_stations import has_named
            if has_named(legacy):
                return "api", "未配置", None, None
            raise routing.RoutingError("model_connection_unavailable", 409)
        model, binding, effort = chain[0].get("model"), routing.endpoint(chain[0]), None
    else:
        runtime = integration.runtime
        pin = jobs.get_session(runtime.config.store_path, sid) if runtime.generation_enabled else None
        if not pin or pin["status"] != "active" or pin["provider"] != "codex":
            raise routing.RoutingError("model_session_unavailable", 409)
        model, binding, effort = pin["model"], routing.fingerprint("codex"), pin.get("reasoning_effort")
    if not routing.valid_model(model):
        raise routing.RoutingError("model_connection_unavailable", 409)
    return row["provider"], model, binding, effort


async def operation(legacy, integration, sid, body=None, *, write=False):
    try:
        with integration._session_lock:
            current = _current(legacy, integration, sid)
            provider, default, binding, effort = current
            view = routing.settings(legacy.RELAY_DB, sid, provider, default, binding, effort=effort)
        if not write:
            return view
        fields = {"basis", "revision", "root_id", "policy"}
        if provider == "api" and isinstance(body, dict) and "station_id" in body:
            fields.add("station_id")
        if (not isinstance(body, dict) or set(body) != fields or type(body["revision"]) is not int):
            raise routing.RoutingError()
        if any(body[k] != view[k] for k in ("revision", "root_id", "basis")):
            raise routing.RoutingError("model_route_changed", 409)
        chosen = routing.targets(routing.validate(body["policy"]))
        efforts = {}
        if provider == "codex" and chosen:
            foundation = integration.runtime.foundation
            # A historical pin can outlive the picker. Only new choices must be in the catalog.
            async with foundation.activity_gate.control():
                for model in sorted(chosen):
                    if model == default:
                        efforts[model] = effort
                    else:
                        option = await foundation.generation.qualify(model)
                        if option.model != model:
                            raise routing.RoutingError("model_unavailable", 409)
                        efforts[model] = option.reasoning_effort
        with integration._session_lock:
            if current != _current(legacy, integration, sid):
                raise routing.RoutingError("model_route_changed", 409)
            return routing.settings(legacy.RELAY_DB, sid, provider, default, binding,
                                    effort=effort, write=(body, efforts))
    except routing.RoutingError as err:
        raise HTTPException(err.status, err.code) from None
    except CodexGenerationError as err:
        raise HTTPException(409, "model_busy" if err.category == "codex_generation_busy" else "model_unavailable") from None
    except (jobs.CodexGenerationStoreError, WebSessionProviderAuthorityError, sqlite3.Error, OSError, ValueError):
        raise HTTPException(503, "model_settings_unavailable") from None


def install_loop(app, legacy, integration):
    @app.api_route("/loop/sessions/{session_id}/model-routing", methods=["GET", "PATCH"])
    async def routing_settings(session_id: str, request: Request):
        legacy.check_internal_auth(request)
        writing = request.method == "PATCH"
        body = await read_body(request) if writing else None
        value = await operation(legacy, integration, session_id, body, write=writing)
        return JSONResponse(value, headers=HEADERS)


def install_relay(relay):
    @relay.app.api_route("/app/sessions/{session_id}/model-routing", methods=["GET", "PATCH"])
    async def routing_settings(session_id: str, request: Request):
        relay.check_auth(request)
        path = f"/loop/sessions/{quote(session_id, safe='')}/model-routing"
        opts = dict(method="PATCH", body=await read_body(request)) if request.method == "PATCH" else {}
        try:
            value = await asyncio.to_thread(relay.loop_json, path, **opts)
        except HTTPException as err:
            detail = err.detail
            try:
                detail = json.loads(detail).get("detail")
            except (TypeError, ValueError, AttributeError):
                pass
            known = ("model_route_invalid", "model_route_changed", "model_session_unavailable",
                     "model_connection_unavailable", "model_busy", "model_unavailable")
            raise HTTPException(err.status_code, detail if detail in known else "model_settings_unavailable") from None
        return JSONResponse(value, headers=HEADERS)
