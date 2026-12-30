"""Authenticated quote -> explicit acceptance -> read-only polling, with a durable single-flight guard."""
import asyncio
from contextlib import closing
import json
import secrets
import sqlite3
import time

from . import api_stations as stations, cache_probe, web_model_routing as routing
from .provider_settings import fail

TASKS = set()
QUOTE_TTL = 300
RUN_TTL = 150
RESULT_TTL = 600
ACTIONS = ("probe_quote", "probe_run", "probe_status")


def resolve(legacy, db, request):
    sid, revision, model = request["id"], request["revision"], request["model"]
    row = stations._rows(db).get(sid)
    if (not row or row["revision"] != revision) and not (not row and sid == "default" and revision == 0):
        fail("station_changed")
    if sid == "default":
        chain = legacy.main_chain()
        if len(chain) != 1 or not chain[0].get("url") or routing.endpoint(chain[0]) != request["binding"]:
            fail("station_changed")
        price = json.loads(row["prices"]).get(model) if row and row["url"] == request["binding"] else None
        route = dict(chain[0], model=model, station_price=price)
    else:
        if request["binding"] != "":
            fail("station_changed")
        route = stations.route_for(legacy, sid, revision, model)
    if not route.get("key"):
        fail("provider_key_required")
    if route["key"] in model:
        fail("provider_settings_invalid")
    responses = getattr(legacy, "_uses_responses_api", lambda _: False)(route)
    key = routing.fingerprint(sid, routing.endpoint(route), model)
    tag = routing.fingerprint(key, revision, route["key"], route["station_price"], responses)
    return route, responses, key, tag


def claim(legacy, request):
    action = request["action"]
    keys = {"action", "id", "revision", "model", "binding"}
    if action == "probe_run":
        keys |= {"ticket", "confirm"}
        if request.get("confirm") is not True or not isinstance(request.get("ticket"), str):
            fail("probe_expired")
    if (action not in ACTIONS or keys != set(request) or not isinstance(request["id"], str)
            or not request["id"] or type(request["revision"]) is not int
            or not routing.valid_model(request["model"])):
        fail("provider_settings_invalid")
    with closing(sqlite3.connect(legacy.RELAY_DB, timeout=5)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        route, responses, key, tag = resolve(legacy, db, request)
        db.execute("""CREATE TABLE IF NOT EXISTS web_cache_probes (
            scope TEXT PRIMARY KEY, station TEXT, tag TEXT, ticket TEXT,
            ts REAL, state TEXT, sent INTEGER, payload TEXT)""")
        now = time.time()
        db.execute("DELETE FROM web_cache_probes WHERE ts < ?", (now - RESULT_TTL,))
        row = db.execute("SELECT tag,ticket,ts,state,sent,payload FROM web_cache_probes WHERE scope=?",
                         (key,)).fetchone()
        if row:
            old, ticket, ts, state, sent, payload = row
            if state != "quoted":
                if state == "running" and now - ts > RUN_TTL:
                    state = "interrupted"
                if tag != old:
                    fail("probe_cooldown")
                return dict(state=state, sent=sent, at=int(ts), **json.loads(payload)), None
        if action == "probe_status":
            return dict(state="idle"), None
        preview = cache_probe.quote(route, responses)
        if action == "probe_quote":
            if "estimate" not in preview:
                fail("probe_price_required")
            if not row or old != tag or now - ts > QUOTE_TTL:
                ticket = secrets.token_hex(24)
                db.execute("INSERT OR REPLACE INTO web_cache_probes VALUES(?,?,?,?,?,?,?,?)",
                           (key, request["id"], tag, ticket, now, "quoted", 0, json.dumps(dict(quote=preview))))
            return dict(state="quoted", ticket=ticket, quote=preview), None
        if (not row or old != tag or now - ts > QUOTE_TTL or request["ticket"] != ticket
                or "estimate" not in preview or json.loads(payload)["quote"] != preview):
            fail("probe_expired")
        db.execute("UPDATE web_cache_probes SET state='running',ts=? WHERE scope=?", (now, key))
        return (dict(state="running", quote=preview, sent=0, at=int(now)),
                (request, key, ticket, tag, route, responses, preview))


def update(legacy, request, key, ticket, tag, *, sent=None, state=None, result=None):
    with closing(sqlite3.connect(legacy.RELAY_DB, timeout=4)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if sent is not None:
            # A change of account, model convention or price stops the remaining requests.
            if resolve(legacy, db, request)[3] != tag:
                return False
            return bool(db.execute("""UPDATE web_cache_probes SET sent=?
                WHERE scope=? AND ticket=? AND state='running' AND ts>=?""",
                (sent, key, ticket, time.time() - RUN_TTL)).rowcount)
        db.execute("""UPDATE web_cache_probes SET state=?,ts=?,payload=?
            WHERE scope=? AND ticket=? AND state='running'""",
            (state, time.time(), json.dumps(result), key, ticket))


async def execute(legacy, request, key, ticket, tag, route, responses, preview):
    async def progress(count):
        return await asyncio.to_thread(update, legacy, request, key, ticket, tag, sent=count)

    state, payload = "interrupted", dict(quote=preview)
    try:
        async with asyncio.timeout(RUN_TTL - 10):
            payload["result"] = await cache_probe.run(route, responses, secrets.token_hex(16), progress)
        state = "done"
    except Exception:
        # Never log the upstream text, URL, or credential. The gate survives task interruption.
        pass
    finally:
        try:
            await asyncio.to_thread(update, legacy, request, key, ticket, tag, state=state, result=payload)
        except sqlite3.Error:
            pass


async def operation(legacy, body):
    public, work = await asyncio.to_thread(claim, legacy, body)
    if work:
        task = asyncio.create_task(execute(legacy, *work))
        TASKS.add(task)
        task.add_done_callback(TASKS.discard)
    return dict(ok=True, **public)
