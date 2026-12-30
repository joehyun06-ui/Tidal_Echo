"""API chat observations. Never keep bodies, tool arguments, credentials, or prompt text."""
from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal, localcontext
import hashlib
import hmac
import json

from . import cache_window, usage_ledger as ledger
from .web_model_routing import endpoint, valid_model

_turn = ContextVar("cache_turn", default=None)
_request = ContextVar("cache_request", default=None)


@contextmanager
def capture(turn):
    token = _turn.set(turn)
    try:
        yield
    finally:
        _turn.reset(token)


@contextmanager
def request(route, protocol):
    turn = _turn.get()
    if turn is None:
        yield
        return
    # Only requests returning successfully count. Rejected tool routes and
    # interrupted attempts may be retried, but are never presumed billable.
    observation = Request(turn, route, protocol)
    token = _request.set(observation)
    try:
        yield
        turn.requests.append(observation)
    finally:
        _request.reset(token)


def observe(field, *args):
    item = _request.get()
    if item is not None:
        try:
            getattr(item, field)(*args)
        except Exception:
            # No monitoring failure may affect transport or cause another request.
            item.invalid = True


class Request:
    def __init__(self, turn, route, protocol):
        self.protocol = protocol
        self.turn = turn
        self.stream = None
        self.model = self.version = None
        self.invalid = False
        self.usage = self.prefix = self.bill = None
        self.billing_conflict = False
        self.scope = endpoint(route) if route.get("url") else ""
        self.price = route.get("station_price") or {}
        self.requested = route.get("model")
        self.salt = hmac.digest(str(route.get("key") or "").encode(), b"guiting/cache-observation/v1", "sha256")

    def body(self, body, responses):
        self.stream = body.get("stream")
        items = body.get("input" if responses else "messages") or []
        if self.turn.requests or not items:
            return

        def digest(value):
            raw = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
            return hmac.new(self.salt, raw, hashlib.sha256).hexdigest()[:32]

        n = int(items[0].get("role") == "system")
        start = n + int(self.turn.fixed)
        end = start + self.turn.history
        self.prefix = {
            "tools": digest(body.get("tools", [])),
            "persona": digest(items[:n]),
            "settings": digest(items[n:start]),
            "history": [digest(x) for x in items[start:min(end, start+256)]],
            "tail": digest(items[end:-1]),
        }

    def report(self, value, version):
        if valid_model(value):
            if self.model and self.model != value:
                self.invalid = True
            self.model = value
        if valid_model(version) and len(version) <= 100:
            if self.version and self.version != version:
                self.invalid = True
            self.version = version

    def counters(self, raw, envelope=None):
        if raw is not None:
            self.usage = normalize(raw, self.price)
        for value in (raw, envelope):
            bill = ledger.charge(value)
            if bill and not self.billing_conflict:
                if self.bill and self.bill != bill:
                    self.billing_conflict = True
                    self.bill = None
                else:
                    self.bill = bill


def normalize(raw, price=None):
    if not isinstance(raw, dict):
        raw = {}
    dialect = "openai_chat" if "prompt_tokens" in raw else "openai_responses"
    return ledger.normalize(raw, dialect, input_mode=(price or {}).get("input_mode", "auto"))


class Turn:
    def __init__(self, evidence):
        self.fixed = bool(evidence.get("fixed_block"))
        self.history = evidence.get("history_messages", 0)
        self.requests = []
        self.prefix = None
        self.scope = ""

    def annotate(self, api, route, receipts):
        """Combine only corresponding, validated per-request counters, before rounding."""
        route = route or {}
        price = route.get("station_price") or {}
        api.update(station_id=route.get("station_id", "default"), station_name=route.get("station_name", "默认站"))
        calls = self.requests
        first = calls[0] if calls else None
        if first:
            self.prefix, self.scope = first.prefix, first.scope
            if first.model:
                api.setdefault("reported_model", first.model)
        elif route.get("url"):
            self.scope = endpoint(route)
        reports = [r.usage or normalize(None) for r in calls] or [normalize(api.get("usage"), price)]
        variants = {(r.model, r.version, r.protocol, r.stream, r.scope) for r in calls}
        issues = sorted({code for row in reports for code in row["issues"]})
        if any(r.invalid for r in calls):
            issues.append("invalid_report")
        if len(variants) > 1:
            issues.append("mixed_versions")
        metrics = {k: ledger.add(*(row["metrics"][k] for row in reports)) for k in ledger.METRICS}
        if any(metrics[k] is None and all(r["metrics"][k] is not None for r in reports) for k in metrics):
            issues.append("counter_overflow")
        modes = {r["paths"].get("input_mode") for r in reports}
        complete = bool(api.get("usage_complete")) and api.get("cache_complete") is not False
        state = "review" if issues else "missing"
        if not issues and complete and metrics["input"] and metrics["cache_read"] is not None:
            state = "hit" if metrics["cache_read"] else "miss"
        meter = dict(state=state, issues=issues, metrics=metrics, requests=len(reports),
                     input_mode=next(iter(modes)) if len(modes) == 1 else "mixed",
                     protocol=first.protocol if first else None, stream=first.stream if first else None,
                     version=first.version if first else None)
        api["meter_v2"] = meter
        if issues and api.get("reply_cost", {}).get("scope") != "reply_calls":
            api.pop("reply_cost", None)
        # An installed ledger is authoritative, including any partial receipt.
        if not price or receipts or api.get("reply_cost"):
            return
        fixed = "per_call" in price
        if not fixed and (issues or not api.get("usage_complete")
                or api.get("reported_model", api.get("model")) != route.get("model")
                or not complete and any(k.startswith("cache_") for k in price.get("per_million", {}))):
            return
        charges = [ledger.estimate(r, price)["amount"] for r in reports]
        if None in charges:
            return
        with localcontext() as ctx:
            ctx.prec = 60
            amount = format(sum(Decimal(c) for c in charges), "f")
        api["reply_cost"] = dict(basis="estimated_price_snapshot", scope="reply_calls" if fixed else "reply_tokens",
                                 requests=len(reports), priced=len(reports),
                                 amounts=[dict(currency=price["currency"], amount=amount)])

def changes(before, after):
    if not before or not after:
        return []
    result = [k for k in ("tools", "persona", "settings") if before.get(k) != after.get(k)]
    previous = before["history"]
    if previous != after["history"][:len(previous)]:
        result.append("history")
    if before["tail"] != after["tail"]:
        result.append("tail")
    return result


def record(db, api, turn, session):
    """Store baselines per window and totals per endpoint, exact model, version and transport."""
    meter = api.get("meter_v2")
    if not meter or not turn or not turn.scope:
        return
    station, model = api["station_id"], api.get("model")
    if not valid_model(model):
        return
    reported = api.get("reported_model")
    labels = dict(model=model, reported=reported if valid_model(reported) else None, version=meter["version"],
                  protocol=meter["protocol"], stream=meter["stream"], mixed="mixed_versions" in meter["issues"])
    key = hashlib.sha256(json.dumps([station, turn.scope, labels], sort_keys=True).encode()).hexdigest()
    db.execute("""CREATE TABLE IF NOT EXISTS web_cache_groups(
        group_id TEXT PRIMARY KEY, station TEXT NOT NULL, endpoint TEXT NOT NULL, summary TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS web_cache_baselines(
        group_id TEXT NOT NULL, session TEXT NOT NULL, fingerprints TEXT NOT NULL, PRIMARY KEY(group_id,session))""")
    row = db.execute("SELECT summary FROM web_cache_groups WHERE group_id=?", (key,)).fetchone()
    summary = json.loads(row[0]) if row else dict(**labels, hit=0, miss=0, missing=0, review=0,
                                              input=0, cached=0, comparisons=0, changes={})
    cache_window.add(db, summary, api, turn)
    state = meter["state"]
    summary[state] += 1
    if state in ("hit", "miss"):
        summary["input"] += meter["metrics"]["input"]
        summary["cached"] += meter["metrics"]["cache_read"]
    if turn.prefix and not labels["mixed"]:
        previous = db.execute("SELECT fingerprints FROM web_cache_baselines WHERE group_id=? AND session=?",
                              (key, session)).fetchone()
        changed = changes(json.loads(previous[0]) if previous else None, turn.prefix)
        meter["prefix_changes"] = changed if previous else None
        if previous:
            summary["comparisons"] += 1
            for section in changed:
                summary["changes"][section] = summary["changes"].get(section, 0) + 1
        db.execute("INSERT OR REPLACE INTO web_cache_baselines VALUES(?,?,?)",
                   (key, session, json.dumps(turn.prefix)))
    db.execute("INSERT OR REPLACE INTO web_cache_groups VALUES(?,?,?,?)",
               (key, station, turn.scope, json.dumps(summary)))


def groups(db, station, scope):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_cache_groups'").fetchone():
        return []
    return [cache_window.public(json.loads(row[0])) for row in db.execute(
        "SELECT summary FROM web_cache_groups WHERE station=? AND endpoint=? ORDER BY rowid DESC LIMIT 100",
        (station, scope))]
