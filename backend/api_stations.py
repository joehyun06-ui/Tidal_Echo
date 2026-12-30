"""Named API connections live on the loop. The relay only sees opaque selections."""
from contextlib import closing
from decimal import Decimal, localcontext
import ipaddress
import json
import re
import sqlite3
from urllib.parse import urlsplit
import uuid

from cryptography.fernet import InvalidToken
from fastapi import HTTPException

from . import usage_ledger as ledger
from . import web_model_routing as routing
from .web_mcp_credentials import cipher
from .web_mcp_settings import SettingsError

DEFAULT = "default"
PREFIX = "station:"
LIMIT = 32


def _check(ok, code="provider_settings_invalid", status=400):
    if not ok:
        raise HTTPException(status, code)


def station_id(binding):
    if binding and binding.startswith(PREFIX):
        sid = binding[len(PREFIX):]
        if not re.fullmatch(r"st_[a-f0-9]{32}", sid):
            raise routing.RoutingError("model_route_changed", 409)
        return sid
    return DEFAULT


def _exists(db, table):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()


def _rows(db):
    if not _exists(db, "web_api_stations"):
        return {}
    return {row[0]: dict(zip(("id", "name", "url", "model", "revision", "prices"), row))
            for row in db.execute("SELECT id,name,url,model,revision,prices FROM web_api_stations ORDER BY rowid")}


def has_named(legacy):
    with closing(sqlite3.connect(legacy.RELAY_DB, timeout=4)) as db:
        return bool(_rows(db).keys() - {DEFAULT})


def choices(db, default_model, default_binding):
    """No keys or URLs in conversation settings, including the revision check."""
    rows = _rows(db)
    default = rows.pop(DEFAULT, {})
    return [dict(id=DEFAULT, name="默认站", model=default_model, revision=default.get("revision", 0),
                 available=bool(default_binding))] + [
        {k: row[k] for k in ("id", "name", "model", "revision")} for row in rows.values()]


def _address(url):
    from .provider_settings import base_url
    url = base_url(url)
    parsed = urlsplit(url)
    host = parsed.hostname.rstrip(".")
    _check(parsed.scheme == "https" and parsed.username is None and "%" not in parsed.netloc
           and not re.search(r"\s|[?#]", url))
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        _check("." in host and not host.endswith((".localhost", ".local", ".internal"))
               and not re.fullmatch(r"(?:0x[a-f0-9]+|\d+)(?:\.(?:0x[a-f0-9]+|\d+))*", host, re.I))
    else:
        _check(ip.is_global)
    return url


def preview(url, key):
    """An unsaved endpoint may only be tested with a newly typed credential."""
    from .provider_settings import text
    url = _address(url)
    _check(text(key, 8192).isascii() and key not in url)
    return {"url": url, "key": key}


def _prices(raw):
    from .relay_usage import MODES
    _check(isinstance(raw, list) and len(raw) <= 40)
    result = {}
    for item in raw:
        _check(isinstance(item, dict) and set(item) - {"input_mode"} == {"model", "currency", "rates"})
        mode = item.get("input_mode", "auto")
        _check(mode in MODES)
        model, rates = item["model"], item["rates"]
        _check(routing.valid_model(model) and model not in result and item["currency"] in ("USD", "CNY", "EUR"))
        _check(isinstance(rates, dict) and (set(rates) == {"per_call"} or not rates and mode != "auto"
               or {"input", "output"} <= set(rates) <= {"input", "output", "cache_read", "cache_write"}))
        _check(all(isinstance(n, str) and re.fullmatch(r"\d{1,12}(?:\.\d{1,12})?", n)
                   and ledger.number(n) is not None for n in rates.values()))
        result[model] = dict(currency=item["currency"], input_mode=mode, price_id="station")
        if "per_call" in rates:
            result[model].update(rates)
        else:
            result[model].update(per_million=rates, write_in_input_rate="cache_write" not in rates)
    return result


def _bound(db, sid):
    return db.execute("SELECT count(*) FROM web_model_routes WHERE binding=?", (PREFIX + sid,)).fetchone()[0] \
        if routing.exists(db) else 0


def _summary(db, sid):
    if not _exists(db, "web_station_usage"):
        return []
    return [json.loads(r[0]) for r in db.execute(
        "SELECT summary FROM web_station_usage WHERE station=? ORDER BY model", (sid,))]


def _list(db, legacy):
    chain = legacy.main_chain()
    default = chain[0] if len(chain) == 1 else {}
    rows = _rows(db)
    base = rows.pop(DEFAULT, dict(revision=0, prices="{}"))
    binding = routing.endpoint(default) if default.get("url") else ""
    if base.get("url") != binding:
        base["prices"] = "{}"
    base.update(id=DEFAULT, name="默认站", url=default.get("url", ""), model=default.get("model", ""),
                has_key=bool(default.get("key")), binding=binding)
    stations = [base, *rows.values()]
    from .cache_monitor import groups
    for row in stations:
        sid = row["id"]
        scope = binding if sid == DEFAULT else routing.endpoint(row)
        row["cache_groups"] = groups(db, sid, scope)
        row["prices"] = [dict(model=m, currency=p["currency"], input_mode=p.get("input_mode", "auto"),
                              rates={"per_call": p["per_call"]} if "per_call" in p else p["per_million"])
                         for m, p in json.loads(row["prices"]).items()]
        row.update(bound=_bound(db, sid), usage=_summary(db, sid))
    return dict(stations=stations, ok=True)


def manage(legacy, body=None):
    """Mutations use a write lock and revisions. Never echo a submitted key."""
    from .provider_settings import text
    path = legacy.RELAY_DB
    with closing(sqlite3.connect(path, timeout=5)) as db, db:
        db.execute("BEGIN IMMEDIATE" if body is not None else "BEGIN")
        if body is None:
            return _list(db, legacy)
        _check(isinstance(body, dict))
        op, sid = body.get("action"), body.get("id")
        _check(isinstance(sid, str) and type(body.get("revision")) is int)
        rows = _rows(db)
        old = rows.get(sid)
        _check((not sid or sid == DEFAULT or old) and body["revision"] == (old["revision"] if old else 0),
               "station_changed", 409)
        db.execute("""CREATE TABLE IF NOT EXISTS web_api_stations(
            id TEXT PRIMARY KEY, name TEXT NOT NULL, url TEXT NOT NULL, model TEXT NOT NULL,
            revision INTEGER NOT NULL, prices TEXT NOT NULL, credential BLOB)""")
        if op == "delete":
            _check(set(body) == {"action", "id", "revision"} and old and sid != DEFAULT)
            _check(not _bound(db, sid), "station_bound", 409)
            if _exists(db, "web_cache_groups"):
                db.execute("DELETE FROM web_cache_baselines WHERE group_id IN "
                           "(SELECT group_id FROM web_cache_groups WHERE station=?)", (sid,))
                db.execute("DELETE FROM web_cache_groups WHERE station=?", (sid,))
            for table in ("web_cache_charges", "web_cache_probes"):
                if _exists(db, table):
                    db.execute(f"DELETE FROM {table} WHERE station=?", (sid,))
            db.execute("DELETE FROM web_api_stations WHERE id=?", (sid,))
            return _list(db, legacy)
        _check(op == "save")
        prices = json.dumps(_prices(body.get("prices")))
        if sid == DEFAULT:
            _check(set(body) == {"action", "id", "revision", "prices", "binding"})
            chain = legacy.main_chain()
            _check(len(chain) == 1 and chain[0].get("url") and routing.endpoint(chain[0]) == body["binding"],
                   "station_changed", 409)
            name, url, model, blob = "默认站", body["binding"], "", None
        else:
            _check(set(body) == {"action", "id", "revision", "prices", "name", "url", "model", "key"})
            _check(old or len(rows.keys() - {DEFAULT}) < LIMIT, "station_limit", 409)
            sid = sid or "st_" + uuid.uuid4().hex
            name, url, model = text(body["name"], 36), _address(body["url"]), body["model"]
            _check(routing.valid_model(name) and routing.valid_model(model))
            _check(name != "默认站" and not any(r["name"].casefold() == name.casefold() and r["id"] != sid
                                          for r in rows.values()), "station_name_taken", 409)
            if old and old["url"] != url:
                _check(not _bound(db, sid), "station_bound", 409)
            key = body["key"]
            if key == "":
                _check(old and url == old["url"], "provider_key_required")
                blob = db.execute("SELECT credential FROM web_api_stations WHERE id=?", (sid,)).fetchone()[0]
            else:
                _check(text(key, 8192).isascii() and all(key not in value for value in (name, model, url, prices)))
                vault = cipher(str(path) + ".api-stations", create=True)
                blob = vault.encrypt(json.dumps([sid, url, key]).encode())
        db.execute("""INSERT INTO web_api_stations VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET name=excluded.name,url=excluded.url,model=excluded.model,
                revision=excluded.revision,prices=excluded.prices,credential=excluded.credential""",
                   (sid, name, url, model, body["revision"] + 1, prices, blob))
        return {**_list(db, legacy), "saved": sid}


def snapshot(db, binding):
    sid = station_id(binding)
    if sid == DEFAULT:
        return None
    row = _rows(db).get(sid)
    if not row:
        raise routing.RoutingError("model_route_changed", 409)
    return row


def route_for(legacy, sid, revision, model=None):
    """Resolve exactly one credential. Stale requests cannot switch endpoints."""
    path = legacy.RELAY_DB
    try:
        with closing(sqlite3.connect(path, timeout=4)) as db:
            row = db.execute("SELECT url,credential,model,name,prices FROM web_api_stations WHERE id=? AND revision=?",
                             (sid, revision)).fetchone()
        if not row or sid == DEFAULT:
            raise ValueError
        url, blob, default, name, prices = row
        owner, original, key = json.loads(cipher(str(path) + ".api-stations").decrypt(blob))
        if owner != sid or original != url or not key:
            raise ValueError
        model = model or default
        return dict(url=url, model=model, key=key, station_id=sid, station_name=name,
                    station_revision=revision, station_price=json.loads(prices).get(model))
    except (ValueError, TypeError, SettingsError, InvalidToken, sqlite3.Error, OSError):
        raise routing.RoutingError("model_route_changed", 409) from None


def window_route(legacy, session, task=None):
    """Auxiliary actions use this window's station without consuming its next-message choice."""
    with closing(sqlite3.connect(legacy.RELAY_DB, timeout=4)) as db:
        _, _, policy, binding, _ = routing._read(db, session)
        row = snapshot(db, binding)
    if not row:
        return None
    model = policy["locked"] or policy["rules"].get(task) or row["model"]
    return route_for(legacy, row["id"], row["revision"], model)


def default_pricing(legacy, selected):
    """Keep the legacy route untouched unless the user priced this exact endpoint and model."""
    if selected and selected.get("station_id"):
        return selected
    with closing(sqlite3.connect(legacy.RELAY_DB, timeout=4)) as db:
        row = _rows(db).get(DEFAULT)
    if not row:
        return selected
    chain = [selected] if selected else legacy.main_chain()
    if len(chain) != 1 or not chain[0].get("url") or row["url"] != routing.endpoint(chain[0]):
        return selected
    price = json.loads(row["prices"]).get(chain[0]["model"])
    if not price:
        return selected
    return dict(chain[0], station_id=DEFAULT, station_name="默认站",
                station_revision=row["revision"], station_price=price)


def annotate(api, route, receipts, turn=None):
    from .cache_monitor import Turn
    try:
        (turn or Turn({})).annotate(api, route, receipts)
    except (ValueError, TypeError, ArithmeticError, RecursionError, ledger.LedgerError):
        api["meter_v2"] = dict(state="review", issues=["invalid_report"], metrics={})
        if api.get("reply_cost", {}).get("scope") != "reply_calls":
            api.pop("reply_cost", None)


def tally(db, api):
    """One aggregate update inside the canonical successful-reply transaction."""
    sid, model = api.get("station_id"), api.get("model")
    if not sid or not routing.valid_model(model):
        return
    db.execute("""CREATE TABLE IF NOT EXISTS web_station_usage(
        station TEXT NOT NULL,model TEXT NOT NULL,summary TEXT NOT NULL,PRIMARY KEY(station,model))""")
    row = db.execute("SELECT summary FROM web_station_usage WHERE station=? AND model=?", (sid, model)).fetchone()
    value = json.loads(row[0]) if row else dict(model=model, replies=0, counted=0, tokens=0, priced=0, costs={})
    value["replies"] += 1
    meter = api.get("meter_v2", {})
    total = meter.get("metrics", {}).get("total")
    if api.get("usage_complete") and total is not None and not meter.get("issues"):
        value["counted"] += 1
        value["tokens"] += total
    cost = api.get("reply_cost")
    if (isinstance(cost, dict) and cost.get("priced") and cost["priced"] == cost.get("requests")
            and (api.get("usage_complete") or cost.get("scope") == "reply_calls")):
        with localcontext() as ctx:
            ctx.prec = 60
            for item in cost["amounts"]:
                unit = item["currency"]
                value["costs"][unit] = format(Decimal(value["costs"].get(unit, "0")) + Decimal(item["amount"]), "f")
            value["priced"] += 1
    db.execute("INSERT OR REPLACE INTO web_station_usage VALUES(?,?,?)", (sid, model, json.dumps(value)))
