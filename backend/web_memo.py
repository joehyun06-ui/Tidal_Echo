"""Household notebook. Only explicit, authenticated edits reach the relay DB.

The API estimate is a separate, read-only projection of the usage ledger.
No chat, model calls, automatic payments, prompt injection or client cache.
"""
import asyncio
import json
import re
import sqlite3
from contextlib import closing
from datetime import date, datetime
from decimal import Decimal, localcontext
from zoneinfo import ZoneInfo

from fastapi import HTTPException, Request

from .web_session_context import _valid_text
from .web_world_routes import body_of, run
from .web_worlds import check, dump, ident, keys, number

LIMIT = 6 * 1024 * 1024
SCHEMA = """CREATE TABLE IF NOT EXISTS web_memo_items (
    id TEXT PRIMARY KEY, rev INTEGER NOT NULL, k INTEGER NOT NULL,
    details TEXT, reconciled TEXT UNIQUE)"""


def valid_day(value):
    check(isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value))
    try:
        check(1900 <= date.fromisoformat(value).year <= 2199)
    except ValueError:
        check(False)
    return value


def cents(value):
    check(number(value) <= 999999999)


def currency(value):
    check(isinstance(value, str) and re.fullmatch("[A-Z]{3}", value))


def validate(k, item):
    check(type(k) is int and k in (0, 1, 2))
    common = ["date", "body"]
    if k:
        common.extend(("name", "kind", "c", "cc"))
    keys(item, *common, *(("pin",) if k == 0 else
         ("nc", "effect", "paid", "paused", "memo", "col") if k == 1 else ()))
    check(_valid_text(item["body"], 2000))
    if k != 1 or item["date"] != "":
        valid_day(item["date"])
    if k == 0:
        check(item["body"].strip() and type(item["pin"]) is bool)
        return
    check(_valid_text(item["name"], 48) and item["name"].strip() and "\n" not in item["name"])
    currency(item["cc"])
    if k == 2:
        cents(item["c"])
        check(item["kind"] in ("manual", "checked", "reconciled"))
        if item["kind"] == "reconciled":
            return item["date"] + "/" + item["cc"]
        return
    check(item["kind"] in ("m", "y") and type(item["paused"]) is bool)
    check(number(item["col"]) < 5)
    valid_day(item["memo"])
    if item["c"] is not None:
        cents(item["c"])
    if item["nc"] is None:
        check(item["effect"] == "")
    else:
        cents(item["nc"])
        valid_day(item["effect"])
    check(isinstance(item["paid"], dict) and len(item["paid"]) <= 1200)
    for month, bill in item["paid"].items():
        keys(bill, "date", "c", "cc", "kind")
        check(valid_day(bill["date"])[:7] == month and bill["kind"] in ("m", "y"))
        cents(bill["c"])
        currency(bill["cc"])


def packed(row):
    return dict(id=row[0], rev=row[1], k=row[2], item=json.loads(row[3]))


def read(path):
    with closing(sqlite3.connect(path, timeout=5)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_memo_items'").fetchone():
            return {"items": []}
        rows = db.execute("SELECT id,rev,k,details FROM web_memo_items WHERE details IS NOT NULL ORDER BY rowid DESC")
        return {"items": [packed(r) for r in rows]}


def save(path, data):
    keys(data, "id", "rev", "k", "item")
    key, rev, k, item = ident(data["id"]), number(data["rev"]), data["k"], data["item"]
    check(type(k) is int and k in (0, 1, 2))
    marker = None
    if item is not None:
        marker = validate(k, item)
    else:
        check(rev > 0)
    details = dump(item) if item is not None else None
    with closing(sqlite3.connect(path, timeout=5)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(SCHEMA)
        old = db.execute("SELECT rev,k,details FROM web_memo_items WHERE id=?", (key,)).fetchone()
        # Retrying a timed-out save cannot duplicate an item or resurrect a deletion.
        if old and old[0] == rev+1 and old[1] == k and (
            (old[2] is None and item is None) or
            (old[2] is not None and json.loads(old[2]) == item)
        ):
            return {"id": key, "rev": rev+1}
        check((not old and not rev) or (old and old[:2] == (rev, k) and old[2] is not None), "changed", 409)
        if details is not None:
            used = db.execute("SELECT coalesce(sum(length(CAST(details AS BLOB))),0) FROM web_memo_items WHERE id<>?", (key,)).fetchone()[0]
            check(used + len(details.encode()) <= LIMIT, "full", 413)
        if marker:
            check(not db.execute("SELECT 1 FROM web_memo_items WHERE reconciled=? AND id<>?",
                                 (marker, key)).fetchone(), "duplicate", 409)
        db.execute("""INSERT INTO web_memo_items VALUES(?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET rev=excluded.rev,details=excluded.details,
            reconciled=excluded.reconciled""", (key, rev+1, k, details, marker))
        return {"id": key, "rev": rev+1}


def usage(ledger, month):
    """Group priced API tokens by ledger-local date and original currency.

    Only totals and counts cross the process boundary, never message, provider,
    model or session identifiers. Missing prices remain missing.
    """
    from .usage_ledger_journal import coverage
    valid_day(month + "-01")
    zone = ledger.settings("api")["policy"].get("timezone", "Asia/Shanghai")
    tz = ZoneInfo(zone)
    start = date.fromisoformat(month + "-01")
    end = date(start.year + (start.month == 12), start.month % 12 + 1, 1)
    buckets = {}
    with closing(ledger.connect()) as db, localcontext() as prec:
        prec.prec = 60
        db.execute("BEGIN")
        health = coverage(ledger, "api", conn=db)
        # Stored timestamps are normalized to UTC. Pad both limits for offsets.
        rows = db.execute("""SELECT at,json_extract(payload,'$.cost.currency'),
            json_extract(payload,'$.cost.amount') FROM usage_ledger
            WHERE mode='api' AND at>=? AND at<?""",
            (date.fromordinal(start.toordinal()-1).isoformat(),
             date.fromordinal(end.toordinal()+1).isoformat()))
        for at, cc, amount in rows:
            day = datetime.fromisoformat(at).astimezone(tz).date()
            if not start <= day < end:
                continue
            if cc is not None:
                currency(cc)
            bucket = buckets.setdefault((day.isoformat(), cc or ""), [Decimal(0), 0, 0])
            bucket[2] += 1
            if cc and amount is not None:
                bucket[0] += Decimal(amount)
                bucket[1] += 1
        return {"month": month, "zone": zone,
                "gaps": bool(health["has_observed_gaps"] or health["retention"]["records_removed"]),
                "rows": [{"date": d, "cc": cc, "amount": format(total, "f") if n else None,
                          "priced": n, "requests": count}
                         for (d, cc), (total, n, count) in sorted(buckets.items())]}


def install_usage(app, ledger, check_auth):
    @app.get("/loop/memo-usage/{month}")
    async def totals(month: str, request: Request):
        check_auth(request)
        return await run(lambda: asyncio.to_thread(usage, ledger, month))


def install(relay):
    @relay.app.api_route("/app/memo", methods=["GET", "POST"])
    async def memo(request: Request):
        relay.check_auth(request)

        async def operation():
            if request.method == "GET":
                return await asyncio.to_thread(read, relay.DB_PATH)
            return await asyncio.to_thread(save, relay.DB_PATH, await body_of(request, 128 * 1024))
        return await run(operation)

    @relay.app.get("/app/memo/usage/{month}")
    async def cost(month: str, request: Request):
        relay.check_auth(request)

        async def operation():
            valid_day(month + "-01")
            try:
                value = await asyncio.to_thread(relay.loop_json, "/loop/memo-usage/" + month)
            except HTTPException:
                value = None
            check(isinstance(value, dict) and value.get("ok") is True and
                  value.get("month") == month, "usage_unavailable", 503)
            return {k: value[k] for k in ("month", "zone", "gaps", "rows")}
        return await run(operation)
