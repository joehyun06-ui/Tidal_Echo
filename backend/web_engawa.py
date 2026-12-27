"""Read the signed-in household's existing Engawa files without invoking MCP."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from . import engawa, engawa_collection, tide_interactions, tide_link, tide_surf
from .engawa_visits import BROWSE, clean, remember

HEADERS = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
PAGE = 36
HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")


def _link(url):
    """Only link to a public HTTPS page on demand. Drop query, fragment and credentials."""
    if not isinstance(url, str) or len(url) > 1536 or re.search(r"[\s\\\x00-\x1f\x7f]", url):
        return ""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if (
            parts.scheme != "https"
            or parts.username is not None
            or parts.port not in (None, 443)
            or not HOST.fullmatch(host)
            or host.endswith((".local", ".internal", ".localhost", ".lan"))
        ):
            return ""
        return "https://" + host + (parts.path or "/")
    except ValueError:
        return ""


def _site(url):
    return (urlsplit(_link(url)).hostname or "").removeprefix("www.")


def _source(name, item):
    return {
        "title": clean(item.get("title")) or name,
        "site": _site(item.get("url")),
        "tags": item.get("tags", [])[:6],
    }


def _interest(item):
    try:
        day = date.fromisoformat(item.get("added", "")).isoformat()
    except ValueError:
        day = ""
    return {"topic": clean(item["topic"], 40), "added": day}


def _owned(folder, sources, builtin):
    # A damaged file is different from a shelf with no personal selections.
    try:
        entries = engawa_collection._snapshot(folder, sources)[3]
        return [
            _source(key, row) if sources else _interest(row)
            for key, row in reversed(entries.items())
            if row.get("picked_by") == engawa_collection.OWNER and (not sources or key not in builtin)
        ]
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return None


def _item(row):
    kind = row.get("kind")
    title = clean(row.get("title"), 200)
    if kind == "article":
        url = _link(row.get("final_url")) or _link(row.get("url"))
        return {
            "kind": kind,
            "title": title or _site(url) or "文章",
            "site": _site(url),
            "url": url,
        }
    if kind in ("art", "apod"):
        return {
            "kind": kind,
            "title": title or ("每日一画" if kind == "art" else "每日天文图"),
            "url": _link(row.get("page_url")),
        }
    if kind == "poem" and clean(row.get("sentence")):
        return {
            "kind": kind,
            "title": title,
            "author": clean(row.get("author"), 80),
            "sentence": clean(row["sentence"], 240),
        }
    if (kind in BROWSE or kind in tide_surf.SOCIAL) and title:
        lines = row.get("headlines")
        return {
            "kind": kind,
            "title": title,
            "partial": row.get("partial") is True,
            **({"note": clean(row["note"], 400)} if row.get("note") else {}),
            "headlines": [value for t in lines[:5] if (value := clean(t))] if isinstance(lines, list) else [],
        }
    return None


def _history(folder, before):
    from .vendor.engawa_mcp import reads, store

    path = folder / "reads.json"
    try:
        if path.is_symlink() or path.stat().st_size > 24 * 1024 * 1024:
            return None, ""
        records = json.loads(path.read_bytes())
        if not isinstance(records, dict):
            return None, ""
    except FileNotFoundError:
        return [], ""
    except (OSError, ValueError, RecursionError):
        return None, ""
    cutoff = datetime.now(UTC) - timedelta(days=reads.MAX_AGE_DAYS)
    ordered = []
    for row in records.values():
        if not isinstance(row, dict) or not isinstance(row.get("kind"), str):
            continue
        stamp = store._parse_at(row.get(store.AT))
        if stamp and stamp >= cutoff:
            ordered.append((stamp, row))
    ordered.sort(key=lambda pair: pair[0], reverse=True)
    result, seen = [], set()
    last = 0
    for stamp, row in ordered[: reads.MAX_ITEMS]:
        # Upstream records the same article under both original and redirected
        # keys with slightly different timestamps. Deduplicate before paging.
        if row["kind"] == "article":
            identity = row.get("final_url") or row.get("url")
            if not isinstance(identity, str) or not identity or identity in seen:
                continue
            seen.add(identity)
        tick = int(stamp.timestamp() * 1_000_000)
        # Even on clocks with coarse precision, adjacent entries have distinct cursors.
        if last:
            tick = min(tick, last - 1)
        if before and tick >= before:
            last = tick
            continue
        item = _item(row)
        if item is None:
            continue
        if len(result) >= PAGE:
            return result, str(last)
        result.append({**item, "at": stamp.isoformat()})
        last = tick
    return result, ""


def overview(db_path, before=0):
    from .vendor.engawa_mcp.shelf import BUILTIN

    folder = Path(db_path).resolve().parent / "engawa"
    history_on = remember()
    history, cursor = _history(folder, before) if history_on else ([], "")
    result = {
        "ok": True,
        "contract_version": 1,
        "enabled": engawa.enabled(),
        "remember": history_on,
        "history": history,
        "next": cursor,
    }
    if not before:
        result.update(
            social=tide_link.status(folder),
            interactions=tide_interactions.list_items(folder),
            subscriptions=_owned(folder, True, BUILTIN),
            hobbies=_owned(folder, False, BUILTIN),
            builtins=[_source(k, row) for k, row in BUILTIN.items()],
        )
    return result


def install(relay):
    tide_link.install(relay)

    @relay.app.get("/app/engawa")
    async def read(request: Request):
        try:
            if not request.headers.get("authorization", "").startswith("Bearer "):
                raise HTTPException(status_code=401)
            relay.check_auth(request)
            params = request.query_params
            if params and (
                list(params.keys()) != ["before"]
                or len(params.getlist("before")) != 1
                or not re.fullmatch(r"[1-9][0-9]{0,17}", params["before"])
            ):
                raise HTTPException(status_code=400)
            value = await asyncio.to_thread(overview, relay.DB_PATH, int(params.get("before", "0")))
            return JSONResponse(value, headers=HEADERS)
        except HTTPException as exc:
            status = exc.status_code
        except (
            OSError,
            ValueError,
            TypeError,
            RuntimeError,
            ImportError,
            OverflowError,
        ):
            status = 503
        return JSONResponse(
            {"ok": False, "error": "engawa_unavailable"},
            status_code=status,
            headers=HEADERS,
        )
