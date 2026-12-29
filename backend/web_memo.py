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


def label(value, fallback):
    if (not isinstance(value, str) or not re.fullmatch(r"[\w. /:+()@\[\]-]{1,160}", value)
            or re.search(r"(?i)://|bearer|sk[-_]|gh[pousr]_|github_pat|api.?key|password|token|secret|[a-f0-9]{32}", value)):
        return fallback
    return value.strip() or fallback


def bill_from_record(stored, raw):
    # Older ledger rows can have a provider receipt but no derived bill field.
    if stored:
        return json.loads(stored)
    if raw and ("charge_id" in raw or "transaction_id" in raw):
        from .usage_ledger import charge
        return charge(json.loads(raw))


def usage(ledger, month, detailed=False):
    """One read snapshot, grouped in account time. No session, prompt or request identifiers."""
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
        lower = date.fromordinal(start.toordinal()-1).isoformat()
        rows = db.execute("""SELECT at,provider_id,json_extract(payload,'$.model'),
            json_extract(payload,'$.cost.currency'),json_extract(payload,'$.cost.amount'),
            json_extract(payload,'$.bill'),json_extract(payload,'$.raw_usage'),
            json_extract(payload,'$.retry_count'),json_extract(payload,'$.normalized.metrics.total')
            FROM usage_ledger WHERE mode='api' AND at>=? AND at<? ORDER BY at,rowid""",
            (lower, date.fromordinal(end.toordinal()+1).isoformat()))
        seen, groups = None, {}
        for at, provider, model, cc, amount, stored, raw, retry, tokens in rows:
            day = datetime.fromisoformat(at).astimezone(tz).date()
            bill = bill_from_record(stored, raw)
            if bill:
                if seen is None:
                    # Read earlier receipts once, even if this month has thousands of charges.
                    seen = set()
                    for who, old, source in db.execute("""SELECT provider_id,json_extract(payload,'$.bill'),
                            json_extract(payload,'$.raw_usage') FROM usage_ledger WHERE mode='api' AND at<?
                            AND (instr(payload,'"bill"') OR instr(payload,'"charge_id"')
                                 OR instr(payload,'"transaction_id"'))""", (lower,)):
                        previous = bill_from_record(old, source)
                        if previous:
                            seen.add((who, previous["key"]))
                key = (provider, bill["key"])
                if key in seen:
                    continue
                seen.add(key)
                cc, amount = bill["currency"], bill["amount"]
            if not start <= day < end:
                continue
            if cc is not None:
                currency(cc)
            d = day.isoformat()
            kind = "billed" if bill else "estimated" if cc and amount is not None else "unknown"
            bucket = buckets.setdefault((d, cc or ""), [Decimal(0), 0, 0])
            bucket[2] += 1
            if cc and amount is not None:
                bucket[0] += Decimal(amount)
                bucket[1] += 1
            if detailed:
                group = groups.setdefault((d, label(provider, "未标明供应商"), label(model, "未标明模型"),
                                           cc or "", kind), [Decimal(0), 0, 0, 0, 0])
                group[1] += 1
                if amount is not None:
                    group[0] += Decimal(amount)
                if retry:
                    group[2] += 1
                if isinstance(tokens, int):
                    group[3] += tokens
                    group[4] += 1
        result = {"month": month, "zone": zone,
                  "gaps": bool(health["has_observed_gaps"] or health["retention"]["records_removed"]),
                  "rows": [{"date": d, "cc": cc, "amount": format(total, "f") if n else None,
                            "priced": n, "requests": count}
                           for (d, cc), (total, n, count) in sorted(buckets.items())]}
        if detailed:
            result["breakdown"] = [dict(date=d, provider=p, model=m, cc=cc, kind=k, requests=n,
                amount=None if k == "unknown" else format(total, "f"), retries=r,
                tokens=tokens if t == n else None)
                for (d, p, m, cc, k), (total, n, r, tokens, t) in sorted(groups.items())]
        return result


def install_usage(app, ledger, check_auth):
    @app.get("/loop/memo-usage/{month}")
    async def totals(month: str, request: Request):
        check_auth(request)
        return await run(lambda: asyncio.to_thread(usage, ledger, month, request.query_params.get("details") == "1"))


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
                suffix = "?details=1" if request.query_params.get("details") == "1" else ""
                value = await asyncio.to_thread(relay.loop_json, "/loop/memo-usage/" + month + suffix)
            except HTTPException:
                value = None
            check(isinstance(value, dict) and value.get("ok") is True and
                  value.get("month") == month, "usage_unavailable", 503)
            out = {k: value[k] for k in ("month", "zone", "gaps", "rows")}
            if suffix and "breakdown" in value:
                out["breakdown"] = value["breakdown"]
            return out
        return await run(operation)
