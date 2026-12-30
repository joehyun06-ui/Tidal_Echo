"""Last 30 real API replies per cache group. No samples, transaction IDs or prompts in responses."""
from decimal import Decimal, localcontext

from . import usage_ledger as ledger


def estimate_for_reply(api):
    cost = api.get("reply_cost") or {}
    if (cost.get("basis") != "estimated_price_snapshot" or cost.get("priced") != cost.get("requests")
            or cost.get("requests") != api["meter_v2"]["requests"] or len(cost.get("amounts", [])) != 1):
        return None
    if not api.get("usage_complete") and cost.get("scope") != "reply_calls":
        return None
    return cost["amounts"][0]


def money(amount):
    text = format(amount, "f")
    return (text.rstrip("0").rstrip(".") if "." in text else text) or "0"


def compare(bills, estimate):
    """Never extrapolate missing receipts or compare different currencies."""
    report = dict(covered=0, requests=len(bills))
    known = [bill for bill in bills if bill]
    report["covered"] = len(known)
    if not known or len(known) != len(bills):
        return report
    if len({v["key"] for v in known}) != len(known):
        return dict(report, conflict=True)
    unit = known[0]["currency"]
    if any(v["currency"] != unit for v in known):
        return dict(report, conflict=True)
    with localcontext() as ctx:
        ctx.prec = 60
        actual = sum(Decimal(v["amount"]) for v in known)
        report.update(currency=unit, actual=money(actual))
        if estimate and unit == estimate["currency"]:
            report.update(estimate=estimate["amount"], difference=money(actual - Decimal(estimate["amount"])))
    return report


def add(db, summary, api, turn):
    meter = api["meter_v2"]
    metrics = meter["metrics"]
    bills = [r.bill for r in turn.requests] or [ledger.charge(api.get("usage"))]
    duplicate = False
    if any(bills):
        db.execute("""CREATE TABLE IF NOT EXISTS web_cache_charges(
            station TEXT, endpoint TEXT, receipt TEXT, PRIMARY KEY(station,endpoint,receipt))""")
        for i, bill in enumerate(bills):
            if not bill:
                continue
            if not db.execute("INSERT OR IGNORE INTO web_cache_charges VALUES (?,?,?)",
                              (api["station_id"], turn.scope, bill["key"])).rowcount:
                duplicate = True
                bills[i] = None
    payment = compare(bills, estimate_for_reply(api))
    if duplicate or any(r.billing_conflict for r in turn.requests):
        payment["conflict"] = True
    meter["payment"] = payment
    sample = [meter["state"], metrics["input"], metrics["cache_read"], payment]
    summary["_recent"] = (summary.get("_recent", []) + [sample])[-30:]


def public(summary):
    rows = summary.pop("_recent", [])
    recent = dict(count=len(rows), hit=0, miss=0, missing=0, review=0, input=0, cached=0, fees={})
    with localcontext() as ctx:
        ctx.prec = 60
        for state, inputs, cached, payment in rows:
            recent[state] += 1
            if state in ("hit", "miss"):
                recent["input"] += inputs
                recent["cached"] += cached
            if "actual" in payment:
                part = recent["fees"].setdefault(payment["currency"], dict(
                    billed=0, actual="0", pairs=0, matched="0", estimate="0", difference="0"))
                part["billed"] += 1
                part["actual"] = money(Decimal(part["actual"]) + Decimal(payment["actual"]))
                if "difference" in payment:
                    part["pairs"] += 1
                    for dest, key in (("matched", "actual"), ("estimate", "estimate"), ("difference", "difference")):
                        part[dest] = money(Decimal(part[dest]) + Decimal(payment[key]))
    return dict(summary, recent=recent)
