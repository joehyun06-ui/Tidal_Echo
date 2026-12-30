#!/usr/bin/env python3
"""Compatibility launcher for canonical wake context and delivery.

The Supabase wake bridge remains responsible for phone-activity input, durable
wake-run bookkeeping, policy values, and the historical ntfy side channel.
GuiTing's real chat moved to the Render relay SQLite, so this launcher replaces
the stale Supabase recent-chat/idle fields with a read-only snapshot of a stable
relay session before each agent run. An explicitly selected Codex window uses
the native loop and a separate delivery receipt, never the API path.
Accepted wake messages are written into the selected session through a localhost
endpoint, which fans them out to GuiTing and deduplicates by wake run id.

ntfy failure stays non-fatal: the canonical relay is the user-visible source of
truth, not the ntfy side channel.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend import autonomous_wake_session_guard, codex_wake, wake_attention, wake_recall

import autonomous_wake_worker as worker


_original_bridge = worker._bridge
_run_min_idle_seconds: dict[str, int] = {}
_run_api_session: dict[str, str] = {}
_run_target = {}
_native = {}
_inflight = {}
_last_event = {}
_cooling = set()


def _relay_database_path() -> Path:
    raw = str(os.environ.get("RELAY_DB", "")).strip()
    path = Path(raw) if raw else worker.REPO_ROOT / "backend" / "relay.db"
    try:
        resolved = path.expanduser().resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        raise RuntimeError("canonical_relay_unavailable") from None
    if not resolved.is_file():
        raise RuntimeError("canonical_relay_unavailable")
    return resolved


def _parse_utc(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


def _active_api_session(version: str = "") -> str:
    """Resolve the configured API target or validate the last send's version."""
    try:
        from examples import api_loop

        return autonomous_wake_session_guard.select_wake_api_session(
            api_loop.session_rows(),
            {**os.environ, "AUTONOMOUS_WAKE_API_SESSION": version} if version else os.environ,
        )
    except autonomous_wake_session_guard.AutonomousWakeSessionError as error:
        raise RuntimeError(error.category) from None
    except Exception:
        raise RuntimeError("canonical_relay_unavailable") from None


def _canonical_context() -> dict[str, Any]:
    path = _relay_database_path()
    active_session = _active_api_session()
    conn = None
    try:
        conn = sqlite3.connect(
            f"{path.as_uri()}?mode=ro",
            uri=True,
            timeout=5.0,
            isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("BEGIN")
        if active_session:
            chosen = autonomous_wake_session_guard.selected_wake_version(conn, active_session)
            if chosen != active_session:
                active_session = _active_api_session(chosen)
            rows = conn.execute(
                """SELECT id,ts,direction,kind,text,meta
                   FROM messages
                   WHERE direction IN ('in','out')
                     AND json_extract(meta, '$.api_session') = ?
                     AND json_extract(meta, '$.web_deleted') IS NULL
                   ORDER BY id DESC LIMIT 120""",
                (active_session,),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT id,ts,direction,kind,text,meta
                   FROM messages
                   WHERE direction IN ('in','out')
                     AND (json_extract(meta, '$.api_session') IS NULL
                          OR json_extract(meta, '$.api_session') = '')
                   ORDER BY id DESC LIMIT 120"""
            ).fetchall()
    except (OSError, sqlite3.Error):
        raise RuntimeError("canonical_relay_unavailable") from None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    recent: list[dict[str, str]] = []
    latest_user_at: datetime | None = None
    zone = ""
    for row in rows:
        if len(recent) >= 24:
            break
        text = str(row["text"] or "").strip()
        kind = str(row["kind"] or "")
        if kind in {"thinking", "thinking_delta", "reply_delta", "act"}:
            continue
        try:
            meta = json.loads(row["meta"])
            public = (all(meta.get(k) is None for k in ("private","sensitive","ephemeral","whisper","web_deleted"))
                      and not meta.get("attachments") and not (meta.get("web_context_v1") or {}).get("world"))
        except (TypeError, AttributeError, ValueError):
            public = False
        # Stop at a private boundary, including the reply associated with it.
        if not public:
            if recent and recent[-1]["role"] == "assistant":
                recent.pop()
            break
        if latest_user_at is None and row["direction"] == "in" and kind in ("user","voice"):
            latest_user_at = _parse_utc(row["ts"])
            zone = wake_attention.timezone_of(meta)
        if not text:
            continue
        recent.append({
            "role": "user" if row["direction"] == "in" else "assistant",
            "content": text[:8000],
            "created_at": str(row["ts"] or ""),
        })

    recent.reverse()
    idle_seconds = 0
    if latest_user_at is not None:
        idle_seconds = max(
            0,
            int((datetime.now(timezone.utc) - latest_user_at).total_seconds()),
        )
    return {
        "api_session": active_session,
        "has_user_context": latest_user_at is not None,
        "idle_seconds": idle_seconds,
        "recent_messages": recent,
        "shareable": bool(recent and recent[-1]["role"] == "assistant"),
        "zone": zone,
        "last_event": rows[0]["id"] if rows else None,
    }


def _relay_endpoint() -> tuple[str, str]:
    token = str(os.environ.get("API_LOOP_INTERNAL_TOKEN", "")).strip()
    raw_port = str(os.environ.get("RELAY_PORT", "")).strip()
    if len(token) < 32:
        raise RuntimeError("canonical_relay_unavailable")
    try:
        port = int(raw_port)
    except (TypeError, ValueError):
        raise RuntimeError("canonical_relay_unavailable") from None
    if not 1 <= port <= 65535:
        raise RuntimeError("canonical_relay_unavailable")
    return f"http://127.0.0.1:{port}/internal/autonomous-wake/out", token


async def _deliver_canonical_relay(
    client,
    *,
    run_id: str,
    message: str,
    model: str,
    api_session: str,
    native: bool = False,
) -> dict[str, Any]:
    url, token = _relay_endpoint()
    if native:
        url = url.removesuffix("/out") + "/codex/out"
    payload = {
        "run_id": run_id,
        "message": message,
        "model": model,
        "api_session": api_session,
    }
    last_error: Exception | None = None
    for attempt in range(3):
        try:
            response = await client.post(
                url,
                headers={"X-Internal-Token": token, "Content-Type": "application/json"},
                json=payload,
            )
            raw = await response.aread()
            if len(raw) > 64 * 1024:
                raise RuntimeError("canonical_relay_unavailable")
            try:
                data = json.loads(raw)
            except (json.JSONDecodeError, UnicodeError):
                raise RuntimeError("canonical_relay_unavailable") from None
            if (
                response.status_code < 200
                or response.status_code >= 300
                or not isinstance(data, dict)
                or data.get("status") != "delivered"
            ):
                raise RuntimeError("canonical_relay_unavailable")
            return data
        except Exception as error:
            last_error = error
            if attempt < 2:
                await asyncio.sleep(0.25 * (attempt + 1))
    raise RuntimeError("canonical_relay_unavailable") from last_error


async def _original_delivery_bridge(config, body: dict[str, Any]) -> dict[str, Any]:
    """Let the Supabase delivery bridge finish even when ntfy retries are slow.

    The worker's normal 20-second client timeout is appropriate for prepare and
    local relay traffic, but the historical Supabase deliver operation can spend
    substantially longer retrying the optional ntfy side channel after the
    durable message write. If that client times out first, the wrapper never
    reaches the canonical relay write even though Supabase later marks the run
    delivered. Use a delivery-only client with a wider read timeout so canonical
    delivery can follow the bridge's final accepted result.
    """
    timeout = httpx.Timeout(120.0, connect=10.0)
    async with httpx.AsyncClient(timeout=timeout, trust_env=False) as delivery_client:
        return await _original_bridge(delivery_client, config, body)


async def _mark_bridge_failed(client, config, run_id: str, category: str) -> None:
    try:
        await _original_bridge(
            client,
            config,
            {"op": "fail", "run_id": run_id, "category": category},
        )
    except Exception:
        pass


def _clear_run(run_id: str) -> None:
    _run_min_idle_seconds.pop(run_id, None)
    _run_api_session.pop(run_id, None)
    _run_target.pop(run_id, None)
    _native.pop(run_id, None)
    _inflight.pop(run_id, None)
    _last_event.pop(run_id, None)
    _cooling.discard(run_id)


async def _still_idle(run_id):
    t = _inflight.get(run_id)
    path = _relay_database_path()
    from backend import chat_rhythm
    sid = _run_api_session.get(run_id) or (_run_target.get(run_id) or {}).get("sid")
    if sid and not await asyncio.to_thread(chat_rhythm.current, path, sid, run_id):
        return False
    if run_id in _last_event:
        latest = await asyncio.to_thread(_canonical_context)
        if (latest["api_session"],latest.get("last_event")) != _last_event[run_id]:
            return False
    return (not await asyncio.to_thread(wake_attention.foreground, path)
            and (not t or await asyncio.to_thread(wake_attention.current, t))
            and _run_target.get(run_id) == codex_wake.target(path))


async def _canonical_delivery_bridge(client, config, body: dict[str, Any]):
    op = body.get("op")
    run_id = str(body.get("run_id") or "")

    if op == "prepare":
        path = _relay_database_path()
        pref = codex_wake.target(path)
        from backend import chat_choices
        if pref["mode"] == "paused" or (pref["mode"] == "codex" and
                not await asyncio.to_thread(chat_choices.ready, path, pref["sid"], run_id)):
            return {"status": "silent"}
        if await asyncio.to_thread(wake_attention.foreground, path):
            return {"status":"busy"}
        result = await _original_bridge(client, config, body)
        if result.get("status") != "ready" or result.get("duplicate") is True:
            return result
        for field in ("_attention", "_open_native", "_native", "_native_surf", "_zone", "_current"):
            result.pop(field,None)
        # Never accept recall or a previous provider's free-form summary from the bridge.
        result["_wake_recall"] = ""
        result.pop("_life_hint", None)
        result.pop("_input_hint", None)
        result.pop("_follow", None)
        result.pop("_nest_save", None)
        result.pop("_codex_decide", None)
        result.pop("_engawa_active", None)
        result.pop("_station_sid", None)
        if pref["mode"] == "codex":
            try:
                floor = int(result.get("min_contact_idle_seconds") or 0)
                t = await asyncio.to_thread(codex_wake.ticket, path, pref, floor, run_id)
            except Exception:
                await _mark_bridge_failed(client,config,run_id,"no_canonical_user_context")
                return {"status":"silent"}
            # Only policy and phone activity go to the native owner. It reads
            # the selected window itself and independently verifies the ticket.
            from backend import web_nest_gifts
            if not worker._contact_required(result):
                offer = await asyncio.to_thread(web_nest_gifts.offer, path, pref["sid"],
                                                run_id=run_id, last_event=t["last"], provider="codex")
                if offer:
                    result["_nest_save"] = lambda item: codex_wake.save_note(path,t,offer,item)
            attention = await asyncio.to_thread(wake_attention.offer,path,pref["sid"],"codex",last=t["last"])
            if attention:
                attention.receipt_run = run_id
                result["_attention"] = attention
                _inflight[run_id] = attention
            result["_codex_decide"] = lambda state: codex_wake.request_decision(client,t,state,result,worker)
            _native[run_id] = t
            _run_target[run_id] = pref
            return result
        context = await asyncio.to_thread(_canonical_context)
        if not context["has_user_context"]:
            await _mark_bridge_failed(client, config, run_id, "no_canonical_user_context")
            return {"ok": True, "status": "silent", "reason": "no_canonical_user_context"}
        active_sid = context.get("api_session")
        result["_station_sid"] = active_sid
        if active_sid and context.get("recent_messages") and context["recent_messages"][-1]["role"] == "user":
            await _mark_bridge_failed(client, config, run_id, "recent_user_activity")
            return {"status":"busy"}
        if active_sid and not await asyncio.to_thread(chat_choices.ready, path, active_sid, run_id):
            await _mark_bridge_failed(client, config, run_id, "recent_user_activity")
            return {"status":"silent"}
        if active_sid and context.get("shareable"):
            result["_wake_recall"] = await asyncio.to_thread(
                wake_recall.recall, path, active_sid, "api", last=context.get("last_event"),
                recent=context["recent_messages"][-16:], zone=context.get("zone"))
            result["_life_hint"] = await asyncio.to_thread(chat_choices.clocks.wake, path, active_sid, "api", run_id)
            result["_input_hint"] = await asyncio.to_thread(chat_choices.rhythm.hint, path, active_sid, run_id)
            result["_follow"] = await asyncio.to_thread(chat_choices.plan, path, active_sid, context.get("last_event"), run_id)
        result["recent_messages"] = context["recent_messages"]
        result["_zone"] = context.get("zone")
        result.pop("_gentle_longing", None)
        if context.get("shareable") and not worker._contact_required(result):
            from backend import web_blackbox
            result["_gentle_longing"] = await asyncio.to_thread(web_blackbox.wake, path,
                context.get("api_session"), "api", context.get("last_event"))
        if os.environ.get("GUITING_TRACE_ENGINE")=="full":
            from backend.trace_journal import wake_hint
            import time
            try:
                hint=await asyncio.to_thread(wake_hint,_relay_database_path(),context["api_session"],time.time())
                if hint:
                    result["role_outlet"]=hint
            except (RuntimeError,sqlite3.Error,ValueError,OSError):
                pass
        result["idle_seconds"] = context["idle_seconds"]
        try:
            min_idle = int(result.get("min_contact_idle_seconds") or 0)
        except (TypeError, ValueError):
            min_idle = 0
        _run_min_idle_seconds[run_id] = max(0, min(min_idle, 86400))
        _run_api_session[run_id] = str(context["api_session"] or "")
        _run_target[run_id] = pref
        _last_event[run_id] = (active_sid,context.get("last_event"))
        result["_current"] = lambda: _still_idle(run_id)
        if int(result.get("contact_cooldown_remaining_seconds") or 0) > 0:
            _cooling.add(run_id)
        # Only this local launcher can grant note creation. A remote JSON value cannot.
        floor = _run_min_idle_seconds[run_id]
        if active_sid and context.get("shareable") and context["idle_seconds"] >= floor:
            attention = await asyncio.to_thread(wake_attention.offer,path,active_sid,"api",last=context["last_event"])
            if attention:
                attention.receipt_run = run_id
                result["_attention"] = attention
                _inflight[run_id] = attention
        from backend import engawa, daybook
        grant = await asyncio.to_thread(daybook.grant, path) if engawa.enabled() else None
        if grant and context.get("shareable") and context.get("api_session"):
            def current():
                now = _canonical_context()
                return (engawa.enabled() and not wake_attention.foreground(path)
                        and ("_attention" not in result or wake_attention.current(result["_attention"]))
                        and daybook.grant(path) == grant and _run_target.get(run_id) == pref and codex_wake.target(path) == pref
                        and now.get("shareable") and now["api_session"] == context["api_session"]
                        and now.get("last_event") == context["last_event"])
            result["_engawa_active"] = wake_recall.Visit(
                current, path, active_sid, "api", run_id, context["last_event"], grant)
        if (context.get("shareable") and context.get("api_session") and context["idle_seconds"] >= floor
                and not worker._contact_required(result)):
            from backend import web_nest_gifts
            try:
                ticket = await asyncio.to_thread(web_nest_gifts.offer, _relay_database_path(),
                                                 context["api_session"], run_id=run_id,
                                                 last_event=context["last_event"])
            except (OSError, RuntimeError, KeyError):
                ticket = None
            if ticket:
                def save_note(item):
                    latest = _canonical_context()
                    if (codex_wake.target(path) == pref and latest["shareable"] and latest["api_session"] == ticket.sid
                            and latest["last_event"] == context["last_event"] and latest["idle_seconds"] >= floor):
                        return web_nest_gifts.commit(ticket, item)
                    return False
                result["_nest_save"] = save_note
        return result

    if op in {"silent", "fail"}:
        try:
            if op == "silent" and not await _still_idle(run_id):
                await _mark_bridge_failed(client,config,run_id,"recent_user_activity")
                raise RuntimeError("recent_user_activity")
            path = _relay_database_path() if op == "silent" else None
            ack = await _original_bridge(client, config, body)
            if (path and isinstance(ack, dict) and ack.get("ok") is True and not ack.get("duplicate")
                    and ack.get("status") in (None,"silent")):
                t = _native.get(run_id)
                sid, anchor = ((t["pref"]["sid"],t["last"]) if t else _last_event.get(run_id,(None,None)))
                if sid:
                    await asyncio.to_thread(wake_recall.completed, path, sid,
                                            "codex" if t else "api", run_id, anchor, "quiet")
            return ack
        finally:
            _clear_run(run_id)

    if op != "deliver":
        return await _original_bridge(client, config, body)

    try:
        path = _relay_database_path()
        pref = _run_target.get(run_id)
        if not pref or codex_wake.target(path) != pref:
            await _mark_bridge_failed(client, config, run_id, "active_session_changed")
            raise RuntimeError("active_session_changed")
        native = pref["mode"] == "codex"
        if native:
            prepared_session = pref["sid"]
            try:
                await asyncio.to_thread(codex_wake.ready_to_send, path, _native[run_id],
                                        body["model"], body["message"])
            except Exception:
                await _mark_bridge_failed(client, config, run_id, "active_session_changed")
                raise RuntimeError("active_session_changed") from None
        else:
            context = _canonical_context()
            min_idle = _run_min_idle_seconds[run_id]
            prepared_session = _run_api_session[run_id]
            if str(context["api_session"] or "") != prepared_session:
                await _mark_bridge_failed(client, config, run_id, "active_session_changed")
                raise RuntimeError("active_session_changed")
            if not context["has_user_context"] or int(context["idle_seconds"]) < min_idle:
                await _mark_bridge_failed(client, config, run_id, "recent_user_activity")
                raise RuntimeError("recent_user_activity")

        from backend import chat_choices
        if (run_id in _cooling or not await _still_idle(run_id)
                or not await asyncio.to_thread(chat_choices.ready, path, prepared_session, run_id)):
            await _mark_bridge_failed(client, config, run_id, "recent_user_activity")
            raise RuntimeError("recent_user_activity")
        if run_id in _inflight:
            await asyncio.to_thread(wake_attention.arm_delivery, _inflight[run_id], run_id)
        notification_failed = False
        try:
            result = await _original_delivery_bridge(config, body)
        except RuntimeError as error:
            if str(error) != "notification_failed":
                raise
            notification_failed = True
            worker._safe_log("notification_failed")
            result = {
                "ok": True,
                "status": "delivered",
                "notification_failed": True,
            }

        if native and (result.get("duplicate") or result.get("ok") is False):
            raise RuntimeError("delivery_not_accepted")
        if result.get("status") != "delivered":
            return result

        await _deliver_canonical_relay(
            client,
            run_id=run_id,
            message=str(body.get("message") or ""),
            model=str(body.get("model") or ""),
            api_session=prepared_session,
            native=native,
        )
        if notification_failed:
            result["notification_failed"] = True
        result["canonical_relay"] = "delivered"
        return result
    finally:
        _clear_run(run_id)


worker._bridge = _canonical_delivery_bridge


if __name__ == "__main__":
    raise SystemExit(worker.main())
