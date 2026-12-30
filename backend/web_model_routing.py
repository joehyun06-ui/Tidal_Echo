"""Web chat model preferences. Never move a conversation or accept a provider URL or key."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import re
import sqlite3
import unicodedata

from .web_session_context import finalize_documents, root_id

KEY = "web_model_route"
TASKS = ("image", "translate", "code", "write", "long")
DEFAULT = {"mode": "default", "locked": "", "rules": {}, "once": ""}
_CODE = re.compile(r"```|写(?:个|段)?代码|代码|编程|调试|报错|修复.{0,15}(?:错误|问题)|函数|脚本|正则表达式|\b(?:python|typescript|javascript|sql|debug|refactor|bug|traceback|code|pytest|git)\b", re.I)
_TRANSLATE = re.compile(r"翻译|译成|译为|译一下|中译英|英译中|用.{1,6}怎么说|\btranslate\b|\btranslation\b", re.I)
_WRITE = re.compile(r"写(?:一|个|封|篇|段|首|作|信|文|诗|小说|故事)|润色|续写|改写|扩写|文案|草拟|起草|\b(?:rewrite|draft|compose|write)\b", re.I)


class RoutingError(ValueError):
    def __init__(self, code="model_route_invalid", status=400):
        self.code, self.status = code, status
        super().__init__(code)


def valid_model(value):
    # Preserve real, bracketed provider IDs. Never accept a URL, control character or key.
    return (isinstance(value, str) and 0 < len(value) <= 256 and value == value.strip()
            and not re.search(r"://|[?#@\\]|(?:^|\s)(?:sk-|ghp_|bearer\b|api[_-]?key\s*=)", value, re.I)
            and all(not unicodedata.category(ch).startswith("C") for ch in value))


def validate(policy):
    if (not isinstance(policy, dict) or set(policy) != set(DEFAULT)
            or policy["mode"] not in ("default", "locked", "auto")
            or not isinstance(policy["rules"], dict) or set(policy["rules"]) - set(TASKS)
            or any(v != "" and not valid_model(v) for v in (policy["locked"], policy["once"]))
            or not all(valid_model(v) for v in policy["rules"].values())
            or bool(policy["locked"]) != (policy["mode"] == "locked")
            or bool(policy["rules"]) != (policy["mode"] == "auto")):
        raise RoutingError()
    return policy


def targets(policy):
    return set(filter(None, (policy["locked"], policy["once"], *policy["rules"].values())))


def classify(text, files):
    if any(isinstance(f, dict) and (f.get("kind") == "image" or str(f.get("mime", "")).startswith("image/"))
           for f in files or []):
        return "image"
    sample = text[:512]
    if _TRANSLATE.search(sample):
        return "translate"
    if _CODE.search(sample):
        return "code"
    if _WRITE.search(sample):
        return "write"
    if len(text) >= 2000:
        return "long"
    return "other"


def resolve(policy, text, files):
    if policy["once"]:
        return "once", policy["once"]
    if policy["mode"] == "locked":
        return "locked", policy["locked"]
    if policy["mode"] == "auto":
        task = classify(text, files)
        if task in policy["rules"]:
            return task, policy["rules"][task]
    return "default", None


def fingerprint(*values):
    return hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()


def endpoint(route):
    return fingerprint("api", route["url"].rstrip("/"))


def exists(conn):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_model_routes'").fetchone()


def delete(conn, sid):
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_cache_baselines'").fetchone():
        conn.execute("DELETE FROM web_cache_baselines WHERE session=?", (sid,))
    if exists(conn):
        conn.execute("DELETE FROM web_model_routes WHERE root_id=?", (sid,))


def _read(conn, sid):
    root = root_id(conn, sid)
    row = exists(conn) and conn.execute(
        "SELECT revision,policy,binding,efforts FROM web_model_routes WHERE root_id=?", (root,)).fetchone()
    if not row:
        return root, 0, DEFAULT, None, {}
    return root, row[0], validate(json.loads(row[1])), row[2], json.loads(row[3])


def settings(path, sid, provider, model, binding, *, effort=None, write=None):
    from . import api_stations
    with closing(sqlite3.connect(path, timeout=5)) as db, db:
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        root, rev, policy, old_binding, _ = _read(db, sid)
        stations = api_stations.choices(db, model, binding) if provider == "api" else []
        basis = fingerprint(sid, provider, binding, model, effort, stations)
        selected = api_stations.station_id(old_binding) if stations else None
        if write:
            body, efforts = write
            if stations:
                selected = body.get("station_id", selected)
            elif "station_id" in body:
                raise RoutingError()
        extra = {}
        if stations:
            option = next((v for v in stations if v["id"] == selected), None)
            if not option or (write and option.get("available") is False):
                raise RoutingError("model_route_changed", 409)
            if selected != api_stations.DEFAULT:
                model = option["model"]
                binding = api_stations.PREFIX + selected
            extra = dict(station_id=selected, stations=stations)
        if write:
            if body["basis"] != basis or body["revision"] != rev or body["root_id"] != root:
                raise RoutingError("model_route_changed", 409)
            policy = validate(body["policy"])
            rev += 1
            db.execute("""CREATE TABLE IF NOT EXISTS web_model_routes(
                root_id TEXT PRIMARY KEY,revision INTEGER NOT NULL,policy TEXT NOT NULL,
                binding TEXT NOT NULL,efforts TEXT NOT NULL)""")
            db.execute("INSERT OR REPLACE INTO web_model_routes VALUES(?,?,?,?,?)",
                       (root, rev, json.dumps(policy), binding, json.dumps(efforts)))
            old_binding = binding
        return dict(ok=True, contract_version=1, api_session=sid, root_id=root, provider=provider,
                    revision=rev, policy=policy, basis=basis, default_model=model,
                    stale=bool(targets(policy) and old_binding != binding), **extra)


def attach(conn, sid, text, meta, provider):
    """Claim a one-turn override in the same writer transaction that inserts its source."""
    # Shared admission point for API, Codex and voice, even without model overrides.
    if "_time_request" in meta:
        from .web_life_time import admit
        meta = admit(conn, sid, text, meta, provider)
    meta = finalize_documents(conn, sid, text, meta)
    if not exists(conn):
        return meta
    if not conn.in_transaction:
        raise RoutingError("model_route_transaction_required", 503)
    root, revision, policy, binding, efforts = _read(conn, sid)
    reason, model = resolve(policy, text, meta.get("attachments"))
    station = None
    if provider == "api":
        from .api_stations import snapshot
        station = snapshot(conn, binding)
        if station:
            model = model or station["model"]
    if not model:
        return meta
    if reason == "once":
        next_policy = {**policy, "once": ""}
        db_efforts = {k: v for k, v in efforts.items() if k in targets(next_policy)}
        changed = conn.execute("""UPDATE web_model_routes SET revision=revision+1,policy=?,efforts=?
             WHERE root_id=? AND revision=?""", (json.dumps(next_policy), json.dumps(db_efforts), root, revision))
        if changed.rowcount != 1:
            raise RoutingError("model_route_changed", 409)
    route = dict(provider=provider, model=model, reason=reason, revision=revision, binding=binding)
    if station:
        route.update(station_id=station["id"], station_revision=station["revision"])
    if provider == "codex":
        route["effort"] = efforts[model]
    return {**meta, KEY: route}


def release_recording(conn, sid, source):
    """Undo only a known rejected, unpublished recording. Respect a concurrent settings change."""
    choice = source.get(KEY)
    if not choice or choice["reason"] != "once":
        return
    root, revision, policy, binding, efforts = _read(conn, sid)
    if revision != choice["revision"] + 1 or policy["once"] or binding != choice["binding"]:
        return
    efforts[choice["model"]] = choice["effort"]
    conn.execute("""UPDATE web_model_routes SET revision=revision+1,policy=?,efforts=?
                    WHERE root_id=? AND revision=?""",
                 (json.dumps(dict(policy, once=choice["model"])), json.dumps(efforts), root, revision))


def selection(conn, sid, mid):
    row = conn.execute("""SELECT json_extract(meta,'$.web_model_route') FROM messages
        WHERE id=? AND direction='in' AND kind IN ('user','voice')
        AND json_extract(meta,'$.api_session')=? AND json_extract(meta,'$.source')='relay'
        AND json_extract(meta,'$.channel')='web' AND json_extract(meta,'$.branch_origin') IS NULL
        AND json_extract(meta,'$.version_copy') IS NULL""", (mid, sid)).fetchone()
    if not row or row[0] is None:
        return None
    route = json.loads(row[0])
    if (not isinstance(route, dict) or not valid_model(route.get("model"))
            or route.get("reason") not in (*TASKS, "once", "locked", "default")
            or (route.get("reason") == "default" and not route.get("station_id"))
            or route.get("provider") not in ("api", "codex")):
        raise RoutingError()
    return route


def job_choice(path, sid, mid):
    with closing(sqlite3.connect(path, timeout=3)) as conn:
        return selection(conn, sid, mid)


def api_route(legacy, sid, mid):
    choice = job_choice(legacy.RELAY_DB, sid, mid)
    if not choice:
        return None
    if choice.get("station_id"):
        from . import api_stations
        if (choice["provider"] != "api" or choice.get("binding") != api_stations.PREFIX + choice["station_id"]
                or type(choice.get("station_revision")) is not int):
            raise RoutingError("model_route_changed", 409)
        return api_stations.route_for(legacy, choice["station_id"], choice["station_revision"], choice["model"])
    chain = legacy.main_chain()
    if (choice["provider"] != "api" or len(chain) != 1 or not chain[0].get("key")
            or endpoint(chain[0]) != choice["binding"]):
        raise RoutingError("model_route_changed", 409)
    # A copy for this request only. Existing fallback and other sessions remain untouched.
    return {**chain[0], "model": choice["model"]}


def receipt(source):
    choice = source.get(KEY)
    return {k: choice[k] for k in ("model", "reason")} if choice else None
