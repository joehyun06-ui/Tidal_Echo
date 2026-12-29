"""Project-specific references to reviewed MCP tools. No copied bearer or OAuth tokens."""
import hashlib
import json
import re
from contextlib import contextmanager

from jsonschema import Draft202012Validator
from referencing import Registry

from . import web_workspace as d, workspace_github_app as gh, workspace_agent as agent
from . import web_mcp_settings as settings, web_mcp_credentials as vault
from . import web_mcp_inspection as wire, web_mcp_permissions as policy
from .web_worlds import Error, check, keys, number, ident

from . import project_capabilities as caps

SCHEMA = (
    caps.SCHEMA,
    """CREATE TABLE IF NOT EXISTS desk_mcp(
       project TEXT REFERENCES desk_projects(id) ON DELETE CASCADE, plugin TEXT, label TEXT,
       stamp TEXT, tools TEXT, PRIMARY KEY(project,plugin))""",
    """CREATE TABLE IF NOT EXISTS desk_mcp_review(
       project TEXT PRIMARY KEY REFERENCES desk_projects(id) ON DELETE CASCADE,
       nonce TEXT, rev INTEGER, expires INTEGER, proposal TEXT)""",
)
COMMON = ("op", "id", "rev", "sid")
GH_TOOLS = ("get_file_contents", "get_commit", "list_commits", "list_branches", "list_pull_requests",
            "pull_request_read", "actions_list", "actions_get", "get_job_logs")
EXPIRES = 600000
REDACT = re.compile(r"(?i)(?:github_pat_|gh[opusr]_|rnd_|sk-|xox[baprs]-)[a-zA-Z0-9._-]{8,}")


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def present(db, table):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()


def sources(db, pid):
    from .web_mcp_chat import eligible
    plugins = {}
    if present(db, "web_mcp_settings"):
        inventory = settings.result(db)
        for plugin in inventory["plugins"]:
            if not eligible(plugin):
                continue
            key = plugin["id"]
            row = vault.row_for(db, key) if present(db, "web_mcp_credentials") else None
            revision = row["revision"] if row else 0
            plugins[key] = (plugin, inventory["revision"], revision, fingerprint([plugin, revision]))
    linked = gh.bound(db, pid)
    if linked:
        key = gh.PLUGIN
        plugin = dict(id=key, name="GitHub · "+linked["target"], serverId="github",
                      transport="streamable-http", url="https://api.githubcopilot.com/mcp/",
                      options={"enabled_tools": list(GH_TOOLS)}, enabled=True)
        plugins[key] = (plugin, 0, linked["version"], fingerprint([plugin, linked["version"]]))
    return plugins


def rows(db, pid):
    return {r["plugin"]: r for r in db.execute(
        "SELECT * FROM desk_mcp WHERE project=? ORDER BY plugin", (pid,))}


def snapshot(db, p):
    selected = rows(db, p["id"])
    cap = caps.policy(db, p["id"])
    if cap:
        p["managedTools"] = bool(cap[0])
    p["mcp"] = []
    if selected:
        active = sources(db, p["id"])
        for key, row in selected.items():
            p["mcp"].append(dict(id=key, name=row["label"], count=len(json.loads(row["tools"])),
                                 stale=key not in active or active[key][-1] != row["stamp"]))


def category(plugin, tool, arguments=None):
    if plugin["id"] == gh.PLUGIN:
        # "get_commit" is a read despite the generic classifier matching "commit".
        # Only the fixed read tools on our read-only installation grant qualify.
        flags = tool.get("annotations") or {}
        if (tool["name"] in GH_TOOLS and not flags.get("destructiveHint")
                and flags.get("readOnlyHint") is not False
                and not any(op in ("delete", "write") for op in policy.operations(arguments))):
            return "read"
        return None
    return policy.category(plugin, tool, arguments)


def catalog(db, pid, review=False):
    result = {}
    p = caps.policy(db, pid)
    if p and not p[0] and not review:
        return result
    bindings = rows(db, pid)
    if not bindings:
        return result
    plugins = sources(db, pid)
    for key, row in bindings.items():
        if key not in plugins or row["stamp"] != plugins[key][-1]:
            continue
        plugin = plugins[key][0]
        for tool in json.loads(row["tools"]):
            action = category(plugin, tool)
            if action:
                uid = fingerprint([key, tool["name"]])[:24]
                result[uid] = dict(plugin=key, label=row["label"], tool=tool, category=action,
                                   target=policy.target(plugin), stamp=row["stamp"], epoch=p[3] if p else "")
    return result


def describe(uid, item):
    tool = item["tool"]
    return dict(id=uid, pluginId=item["plugin"], plugin=item["label"], name=tool["name"], category=item["category"],
                target=item["target"], description=tool["description"][:500], schema=tool["inputSchema"])


def proposal(db, pid, uid, raw):
    item = catalog(db, pid).get(uid)
    check(item, "mcp_changed", 409)
    plugin = sources(db, pid)[item["plugin"]][0]
    tool = item["tool"]
    try:
        args = json.loads(d.text(raw, 16000))
        check(isinstance(args, dict) and len(agent.encode(args).encode()) <= 16000)
        check(not policy.sensitive(args) and not REDACT.search(agent.encode(args)), "mcp_secret")
        check(Draft202012Validator(tool["inputSchema"], registry=Registry()).is_valid(args))
    except Error as exc:
        raise Error("mcp_secret" if exc.code == "mcp_secret" else "mcp_args") from None
    except Exception:
        raise Error("mcp_args") from None
    action = category(plugin, tool, args)
    check(action, "mcp_denied", 403)
    if item["plugin"] == gh.PLUGIN:
        repo = gh.bound(db, pid)["target"]
        check((args.get("owner"), args.get("repo")) == tuple(repo.split("/"))
              and action == "read", "mcp_denied", 403)
    return dict(action="mcp", uid=uid, name=tool["name"], label=item["label"], target=item["target"],
                category=action, arguments=args, stamp=fingerprint(item), expires=d.now()+EXPIRES)


def verify(db, pid, req):
    check(req["expires"] > d.now(), "mcp_expired", 409)
    current = proposal(db, pid, req["uid"], agent.encode(req["arguments"]))
    check({**current, "expires": req["expires"]} == req, "mcp_changed", 409)
    return catalog(db, pid)[req["uid"]]


@contextmanager
def access(path, pid, key, expected):
    check(wire.SLOTS.acquire(blocking=False), "mcp_busy", 409)
    try:
        with d.transaction(path) as (db, scope):
            d.project(db, scope, pid)
            source = sources(db, pid).get(key)
            check(source and source[-1] == expected, "mcp_changed", 409)
            plugin, revision, auth_id, _ = source
            if key == gh.PLUGIN:
                app, repo = gh.app_row(db, scope), gh.bound(db, pid)["target"]
        if key == gh.PLUGIN:
            auth = dict(bearer_token=gh.issue(path, app, repo, "mcp"),
                        http_headers={"X-MCP-Tools": ",".join(GH_TOOLS)})
        else:
            auth, actual = vault.load_for_request(path, plugin, revision)
            check(actual == auth_id, "mcp_changed", 409)
        yield plugin, auth
    except Error:
        raise
    except Exception:
        raise Error("mcp_unavailable", 502) from None
    finally:
        wire.SLOTS.release()


def discover(path, pid, key, stamp):
    from .web_mcp_chat import schema_ok
    with access(path, pid, key, stamp) as (plugin, auth):
        result = wire.exchange(plugin, include_schemas=True, **auth)
        check(not result["truncated"], "mcp_limit", 409)
        tools = {}
        for tool in result["tools"]:
            if (not category(plugin, tool) or not schema_ok(tool["inputSchema"])
                    or vault.contains_secret(tool, auth) or REDACT.search(agent.encode(tool))):
                continue
            tools[tool["name"]] = tool
        return tools


def outcome(result, auth):
    # No embedded media, external resources, or alternate instructions are followed.
    parts = [v["text"] for v in result.get("content", [])
             if isinstance(v, dict) and v.get("type") == "text" and isinstance(v.get("text"), str)]
    if isinstance(result.get("structuredContent"), dict):
        parts.append(agent.encode(result["structuredContent"]))
    raw = REDACT.sub("[redacted]", vault.redact("\n".join(parts), auth))
    if policy.sensitive(raw):
        raw = "[插件结果包含疑似密钥，已隐藏]"
    return dict(status="error" if result.get("isError") else "completed",
                content=raw[:16000], truncated=len(raw) > 16000, untrusted_external_content=True)


def invoke(path, pid, req, authorize):
    with d.transaction(path) as (db, scope):
        d.project(db, scope, pid)
        item = verify(db, pid, req)
    sent = False

    def claim():
        nonlocal sent
        check(not sent, "mcp_unknown", 409)
        with d.transaction(path) as (db, current):
            check(current == scope, "changed", 409)
            verify(db, pid, req)
            authorize(db, current)
        sent = True

    try:
        with access(path, pid, item["plugin"], item["stamp"]) as (plugin, auth):
            check(not vault.contains_secret(req["arguments"], auth), "mcp_secret")
            result = wire.exchange(plugin, include_schemas=True, **auth,
                                   call=(item["tool"], req["arguments"]), before_call=claim)
            check(sent, "mcp_unavailable", 502)
            return outcome(result, auth)
    except Exception:
        if sent:
            raise Error("mcp_unknown", 502) from None
        raise


def execute_agent(worker, owner, task):
    path, pid, ticket = worker.path, task["project"], task["ticket"]
    req = task["mem"]["approved_mcp"]
    if not worker.verify(owner, task, True):
        return

    def claim(db, scope):
        j, f = agent.valid(db, owner, scope, task)
        mem = json.loads(f["memory"])
        check(j["state"] == "running" and mem.pop("approved_mcp", None) == req, "changed", 409)
        # Consume authorization BEFORE dispatch. A timeout or restart cannot replay a write.
        db.execute("UPDATE desk_flow SET memory=? WHERE ticket=?", (agent.encode(mem), ticket))
        agent.post(db, pid, ticket, "MCP", "mcp", req["name"]+" · 正在调用，若中断请核实结果")

    result = invoke(path, pid, req, claim)
    worker.verify(owner, task, False)
    with d.transaction(path) as (db, scope):
        j, f = agent.valid(db, owner, scope, task)
        verify(db, pid, req)
        mem = json.loads(f["memory"])
        mem["steps"].append(dict(action="mcp", tool=req["name"], **result))
        db.execute("UPDATE desk_flow SET memory=?,nonce=? WHERE ticket=?",
                   (agent.encode(mem), d.new_id(), ticket))
        db.execute("UPDATE desk_jobs SET state=?,updated=? WHERE ticket=?",
                   ("paused" if j["state"] == "pausing" else "queued", d.now(), ticket))
        agent.post(db, pid, ticket, "MCP", "mcp", req["name"]+(
            " · 已返回结果" if result["status"] == "completed" else " · 插件报告错误"))


def execute(path, data):
    op, pid = data["op"], data["id"]
    extra = {"mcp_policy": ("enabled", "short", "skills"), "mcp_list": (), "mcp_inspect": ("plugin",), "mcp_set": ("plugin", "stamp", "tools"),
             "mcp_preview": ("uid", "arguments"), "mcp_call": ("nonce",)}
    check(op in extra)
    keys(data, *COMMON, *extra[op])
    rev = number(data["rev"])

    def project(db, scope):
        check(d.project(db, scope, pid)["rev"] == rev, "changed", 409)
        d.available(db, pid)

    with d.transaction(path) as (db, scope):
        project(db, scope)
        sources_now, selected = sources(db, pid), rows(db, pid)
        if op == "mcp_list":
            plugins = [dict(id=k, name=v[0]["name"], target=policy.target(v[0]), saved=k in selected,
                            stale=k in selected and selected[k]["stamp"] != v[-1])
                       for k, v in sources_now.items()]
            plugins += [dict(id=k, name=v["label"], target="", saved=True, stale=True)
                        for k, v in selected.items() if k not in sources_now]
            return dict(plugins=plugins, capabilities=caps.view(db, pid),
                        tools=[describe(k, v) for k, v in catalog(db, pid, review=True).items()])
        if op == "mcp_policy":
            caps.save(db, pid, data)
            return d.snapshot(db, scope, data["sid"], pid)
        if op == "mcp_preview":
            db.execute("DELETE FROM desk_mcp_review WHERE expires<=?", (d.now(),))
            req = proposal(db, pid, data["uid"], data["arguments"])
            nonce = d.new_id()
            db.execute("INSERT OR REPLACE INTO desk_mcp_review VALUES(?,?,?,?,?)",
                       (pid, nonce, rev, req["expires"], agent.encode(req)))
            return {**req, "nonce": nonce}
        if op == "mcp_call":
            row = db.execute("SELECT * FROM desk_mcp_review WHERE project=? AND nonce=? AND rev=?",
                             (pid, ident(data["nonce"]), rev)).fetchone()
            check(row, "changed", 409)
            req = json.loads(row["proposal"])
            db.execute("DELETE FROM desk_mcp_review WHERE project=?", (pid,))
        else:
            key = data["plugin"]
            check(isinstance(key, str))
            if op == "mcp_set" and data["tools"] == []:
                check(key in selected, "changed", 409)
                db.execute("DELETE FROM desk_mcp WHERE project=? AND plugin=?", (pid, key))
                caps.rotate(db, pid)
                d.touch(db, pid)
                return d.snapshot(db, scope, data["sid"], pid)
            check(key in sources_now, "mcp_changed", 409)
            plugin, _, _, stamp = sources_now[key]
    if op == "mcp_call":
        def claim(db, current):
            project(db, current)
            d.touch(db, pid)
            agent.post(db, pid, "", "MCP", "mcp", "开发台调用 · "+req["name"])
        result = invoke(path, pid, req, claim)
        with d.transaction(path) as (db, current):
            check(current == scope, "changed", 409)
            d.project(db, current, pid)
            verify(db, pid, req)
            agent.post(db, pid, "", "MCP", "mcp", req["name"]+(
                " · 已完成" if result["status"] == "completed" else " · 插件报告错误"))
            return {**result, "snapshot": d.snapshot(db, current, data["sid"], pid)}
    tools = discover(path, pid, key, stamp)
    stamp_view = fingerprint([stamp, tools])
    with d.transaction(path) as (db, current):
        project(db, current)
        check(current == scope and sources(db, pid).get(key) == sources_now[key], "mcp_changed", 409)
        if op == "mcp_inspect":
            previous = json.loads(selected[key]["tools"]) if key in selected and selected[key]["stamp"] == stamp else []
            return dict(stamp=stamp_view, tools=[dict(name=t["name"], category=category(plugin, t),
                        description=t["description"][:240], checked=t in previous) for t in tools.values()])
        names = data["tools"]
        check(stamp_view == data["stamp"] and isinstance(names, list) and all(isinstance(n, str) for n in names)
              and len(names) == len(set(names))
              and all(name in tools for name in names), "mcp_changed", 409)
        chosen = agent.encode([tools[name] for name in names])
        db.execute("INSERT OR REPLACE INTO desk_mcp VALUES(?,?,?,?,?)", (pid, key, plugin["name"], stamp, chosen))
        caps.rotate(db, pid)
        total = db.execute("SELECT sum(json_array_length(tools)),sum(length(tools)) FROM desk_mcp WHERE project=?",
                           (pid,)).fetchone()
        check(total[0] <= 32 and total[1] <= 64000, "mcp_limit", 409)
        d.touch(db, pid)
        return d.snapshot(db, current, data["sid"], pid)
