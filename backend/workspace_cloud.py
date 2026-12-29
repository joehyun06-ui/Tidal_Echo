"""Owner-only capabilities. Project code only runs inside a disposable remote VM.
GitHub writes require a single-use preview and cannot push to an existing branch.
"""
import asyncio
import base64
import difflib
import json
import io
import zipfile
import logging
import re
import shlex
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote

import httpx

from . import web_workspace as d, workspace_agent as a, workspace_tree as tree
from .web_worlds import check, Error, keys, number, ident

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS desk_connection(
       project TEXT REFERENCES desk_projects(id) ON DELETE CASCADE, kind TEXT, target TEXT,
       secret BLOB, version TEXT, PRIMARY KEY(project,kind))""",
    """CREATE TABLE IF NOT EXISTS desk_delivery(
       project TEXT PRIMARY KEY REFERENCES desk_projects(id) ON DELETE CASCADE,
       preview TEXT, receipt TEXT, claim TEXT)""",
)
REPO = r"[a-zA-Z0-9][a-zA-Z0-9-]{0,38}/[a-zA-Z0-9_.-]{1,100}"
RENDER = r"tea-[a-z0-9]{6,60}(?:/[a-zA-Z0-9-]{6,80})?"
SHA = r"[a-f0-9]{40}"


def delivery(db, pid):
    row = db.execute("SELECT * FROM desk_delivery WHERE project=?", (pid,)).fetchone()
    return dict(row) if row else dict(preview="", receipt="", claim="")


def snapshot(db, p):
    p["connections"] = {r["kind"]: r["target"] for r in db.execute(
        "SELECT kind,target FROM desk_connection WHERE project=?", (p["id"],))}
    saved = delivery(db, p["id"])
    p["delivery"] = json.loads(saved["receipt"] or "{}")
    p["claim"] = saved["claim"]


def connect(path, db, p, data, common):
    from .web_mcp_credentials import cipher
    keys(data, *common, "service", "target", "secret")
    pid = p["id"]
    d.available(db, pid)
    kind, target, secret = data["service"], data["target"], data["secret"]
    check(kind in ("render", "github") and isinstance(target, str) and isinstance(secret, str))
    if kind == "github":
        check(not delivery(db, pid)["claim"], "repo_pending", 409)
        from .workspace_github_app import PLUGIN
        db.execute("DELETE FROM desk_mcp WHERE project=? AND plugin=?", (pid, PLUGIN))
        db.execute("DELETE FROM desk_delivery WHERE project=?", (pid,))
    db.execute("DELETE FROM desk_connection WHERE project=? AND kind=?", (pid, kind))
    if target or secret:
        check(re.fullmatch(REPO if kind == "github" else RENDER, target) and ".." not in target and
              target.split("/")[-1] != "." and re.fullmatch("[A-Za-z0-9._-]{12,512}", secret), "credentials")
        try:
            blob = cipher(str(path)+".desk", create=True).encrypt(secret.encode())
        except Exception:
            raise Error("credentials", 503) from None
        db.execute("INSERT INTO desk_connection VALUES(?,?,?,?,?)", (pid, kind, target, blob, d.new_id()))
    d.touch(db, pid)


def version(db, pid, kind, required=True):
    row = db.execute("SELECT version FROM desk_connection WHERE project=? AND kind=?", (pid, kind)).fetchone()
    check(row or not required, "connect", 409)
    return row["version"] if row else ""


def credentials(path, db, pid, kind):
    from .web_mcp_credentials import cipher
    v = version(db, pid, kind)
    row = db.execute("SELECT target,secret FROM desk_connection WHERE project=? AND kind=?", (pid, kind)).fetchone()
    if kind == "github" and row["secret"] is None:
        return v, row["target"], None
    try:
        return v, row["target"], cipher(str(path)+".desk").decrypt(row["secret"]).decode()
    except Exception:
        raise Error("credentials", 409) from None


def program(name, source, packages):
    name = d.filename(name)
    check(name.endswith((".py", ".js", ".mjs")), "filename")
    source = d.text(source, d.TEXT_LIMIT)
    pins = d.text(packages, 500).split()
    pattern = (r"[A-Za-z0-9][\w.-]{0,60}==" if name.endswith(".py") else
               r"(?:@[a-z0-9][a-z0-9_-]{0,39}/)?[a-z0-9][a-z0-9_.-]{0,60}@")
    check(source.strip() and len(pins) <= 8 and all(re.fullmatch(pattern+r"\d+(?:\.\d+){1,3}", x, re.ASCII)
                                                   and ".." not in x for x in pins), "packages")
    return {"name": name, "source": source, "packages": " ".join(pins)}


def shell(db, pid, script, names, outputs):
    script = d.text(script, 12000).strip()
    check(script and isinstance(outputs, list) and len(outputs) <= 8)
    paths = [tree.path(name) for name in outputs]
    check(len(paths) == len(set(paths)))
    src = tree.allowed(db, pid, names)
    check(all(r["path"].split("/")[0].casefold() != "task.sh" for r in src), "duplicate", 409)
    return dict(name="task.sh", source=script, packages="", entries=src, outputs=paths)


def prepare(db, pid, data):
    if "shell" in data:
        check(not data["files"] and not data["file"] and not data["packages"])
        vm = shell(db, pid, data["shell"], data["tree"], data["outputs"])
        return {"vm": {**vm, "config": version(db, pid, "render")}}
    f = d.file(db, pid, data["file"])
    check(f["id"] not in data["files"] and not f["name"].endswith(".zip"))
    check(len(data["files"]) <= 24, "materials")
    vm = program(f["name"], f["body"].decode(), data["packages"])
    return {"vm": {**vm, "config": version(db, pid, "render")}}


def setup(path, owner, t):
    with d.transaction(path) as (db, scope):
        j, _ = a.valid(db, owner, scope, t)
        if j["state"] == "pausing":
            a.pause(db, t)
            return
        cfg, target, secret = credentials(path, db, j["project"], "render")
        check(t["machine"]["config"] == cfg, "config_changed", 409)
        if "entries" in t["machine"]:
            docs = [tree.read(db, j["project"], r["path"]) for r in t["machine"]["entries"]]
            check(all(r["digest"] == doc["digest"] for r, doc in zip(t["machine"]["entries"], docs)),
                  "tree_conflict", 409)
            return target, secret, docs
        return target, secret, []


# This reader is sent to the VM. No server-side file access or archive extraction.
COLLECT = """
import base64,json,sys
from pathlib import Path
out={}
for name in sys.argv[1:]:
 p=Path(name)
 if not p.is_file() or not p.resolve().is_relative_to(Path.cwd()):raise SystemExit(1)
 with p.open('rb') as stream: value=stream.read(262145)
 if len(value)>262144:raise SystemExit(1)
 out[name]=base64.b64encode(value).decode()
print(json.dumps(out))
"""


async def collect(sdk, box, names, output):
    from render.sandbox import SandboxExecOutput, SandboxExecExit
    cmd = "cd /tmp/work && timeout 10 python3 -I -S -c "+shlex.quote(COLLECT)+" "+shlex.join(names)
    raw, rc = "", None
    async for event in sdk.exec(box, cmd):
        if isinstance(event, SandboxExecOutput):
            raw += event.data
            check(len(raw) <= 3_000_000, "output_limit")
        if isinstance(event, SandboxExecExit):
            rc = event.exit_code
    check(rc == 0, "artifacts")
    data = json.loads(raw)
    check(isinstance(data, dict) and set(data) == set(names), "artifacts")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("run.log", output.encode())
        for name in names:
            value = base64.b64decode(data[name], validate=True)
            check(len(value) <= 262144, "output_limit")
            z.writestr("artifacts/"+tree.path(name), value)
    return buf.getvalue()


async def sandbox(target, secret, vm, items):
    from render import RenderAsync
    from render.sandbox import NetworkPolicy, EgressRule, SandboxExecOutput, SandboxExecExit
    name, source, packages = vm["name"], vm["source"], vm["packages"]
    shell_mode = "entries" in vm and name == "task.sh"
    check(len(items) <= (tree.MAX_FILES+24 if "entries" in vm else 24)
          and all(f["name"].casefold() != name.casefold() for f in items), "materials")
    check(len({f["name"].casefold() for f in items}) == len(items), "duplicate", 409)
    py = name.endswith(".py")
    registries = ("pypi.org", "files.pythonhosted.org") if py else ("registry.npmjs.org",)
    policy = "deny-all"
    install = ""
    if packages:
        policy = NetworkPolicy(type="allow-list", rules=[EgressRule(domain=x) for x in registries])
        install = ("python3 -m pip --isolated install --disable-pip-version-check --target .deps --only-binary=:all: "
                   if py else "npm install --prefix .deps --ignore-scripts --no-audit --no-fund --no-save ")
        install = "timeout -k 2 35 " + install + shlex.join(packages.split()) + " && "
    interpreter = "PYTHONPATH=.deps" if py else "NODE_PATH=$PWD/.deps/node_modules"
    command = ("cd /tmp/work && " + install + interpreter + " timeout -k 2 40 "
               + ("python3 " if py else "node ") + shlex.quote("./"+name))
    if shell_mode:
        check(not packages and policy == "deny-all")
        command = "cd /tmp/work && timeout -k 2 40 bash --noprofile --norc ./task.sh"
    workspace, _, build = target.partition("/")
    sdk = RenderAsync(token=secret, owner_id=workspace).sandboxes
    opts = {"build_id": build} if build else {}
    box = await sdk.create(timeout_seconds=180, network_policy=policy, **opts)
    try:
        await sdk.wait_until_running(box.id, timeout_seconds=45)
        # Only explicit inputs go into the upload, never the relay's cwd or env.
        with TemporaryDirectory() as tmp:
            for item in [*items, {"name": name, "text": source}]:
                dest = Path(tmp)/(tree.path(item["name"]) if "entries" in vm else d.filename(item["name"]))
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(item["text"].encode())
            await sdk.copy_to(box.id, tmp, "/tmp/work")
        output, code = "", None
        async for event in sdk.exec(box.id, command):
            if isinstance(event, SandboxExecOutput):
                output += event.data
                check(len(output) <= 32000, "output_limit")
            elif isinstance(event, SandboxExecExit):
                code = event.exit_code
        check(type(code) is int, "sandbox")
        log = re.sub(r"[\x00-\x08\x0b-\x1f]", "", output.replace("\r", "\n"))
        if code == 0 and vm.get("outputs"):
            return code, log, await collect(sdk, box.id, vm["outputs"], log)
        return code, log
    finally:
        try:
            await asyncio.wait_for(sdk.terminate(box.id), 12)
        except Exception:
            logging.getLogger(__name__).warning("Sandbox termination pending for %s (hard timeout 180s)", box.id)


def record_vm(path, owner, t, code, output, archive=None):
    from .workspace_worker import finish
    with d.transaction(path) as (db, scope):
        j, _ = a.valid(db, owner, scope, t)
        pid, ticket, mem = j["project"], j["ticket"], t["mem"]
        vm = mem.pop("vm")
        label = "退出码 %d · %s" % (code, vm["name"])
        a.post(db, pid, ticket, "sandbox", "vm", label+"\n"+output[:1200])
        if j["kind"] == "vm":
            if archive is not None:
                from . import workspace_chat
                workspace_chat.prepare_sync(db, pid, ticket, vm, archive)
                fid = d.put(db, pid, "运行-"+ticket[:12]+".zip", archive, "sandbox")
            else:
                fid = d.put(db, pid, "运行-"+ticket[:12]+".txt", (label+"\n"+output).encode(), "sandbox")
            finish(db, j, "failed" if code else "done", "exit" if code else "", fid=fid)
        else:
            mem["steps"].append({"action": "vm", "exit": code, "output": output[:2000], "name": vm["name"]})
            mem["candidate"] = vm["source"]
            db.execute("UPDATE desk_flow SET memory=? WHERE ticket=?", (a.encode(mem), ticket))
            db.execute("UPDATE desk_jobs SET state=?,updated=? WHERE ticket=?",
                       ("paused" if j["state"] == "pausing" else "queued", d.now(), ticket))


async def execute(worker, owner, t, payload):
    if t["sid"] and not await asyncio.to_thread(worker.verify, owner, t, True):
        return
    config = await asyncio.to_thread(setup, worker.path, owner, t)
    if not config:
        return
    try:
        async with asyncio.timeout(130):
            target, secret, docs = config
            if "flat" in t["machine"]:
                review = [(e["path"], e["digest"]) for e in t["machine"]["flat"]]
                check([(f["name"], tree.digest(f["text"])) for f in payload["files"]] == review,
                      "tree_conflict", 409)
            files = payload["files"]+[dict(name=r["path"], text=r["body"]) for r in docs]
            result = await sandbox(target, secret, t["machine"], files)
    except (TimeoutError, Error):
        raise
    except Exception:
        raise Error("sandbox", 502) from None
    if t["sid"]:
        await asyncio.to_thread(worker.verify, owner, t, False)
    await asyncio.to_thread(record_vm, worker.path, owner, t, *result)


# Only regular source files. Never stage repository automation or hidden configuration.
def repo_path(value):
    value = d.text(value, 200)
    parts = value.split("/")
    for part in parts:
        check(re.fullmatch(r"[\w][\w .()（）·-]{0,59}", part) and ".." not in part and
              not part.endswith((".", " ")) and not re.search(
                  r"credential|secret|passwd|password|private.?key|token|^env[.]|^id_rsa", part, re.I), "filename")
    d.filename(parts[-1])
    return value


def request(client, route, body=None, *, missing=False):
    with client.stream("GET" if body is None else "POST", route, json=body) as r:
        if missing and r.status_code == 404:
            return None
        if r.status_code == 403 and "/check-runs?" in route and not r.headers.get("retry-after") and r.headers.get("x-ratelimit-remaining") != "0":
            raise Error("checks_access", 403)
        check(200 <= r.status_code < 300, "repo_access", 502)
        data = bytearray()
        for chunk in r.iter_bytes():
            data.extend(chunk)
            check(len(data) <= 2_000_000, "repo_large", 413)
        obj = json.loads(data)
        check(isinstance(obj, dict), "repo_data", 502)
        return obj


def sha(value):
    check(isinstance(value, str) and re.fullmatch(SHA, value), "repo_data", 502)
    return value


def head(client):
    branch = request(client, "")["default_branch"]
    check(re.fullmatch(r"[\w/-][\w./-]{0,160}", branch) and ".." not in branch, "repo_data", 502)
    commit = request(client, "commits/"+quote(branch, safe=""))
    return branch, sha(commit["sha"]), sha(commit["commit"]["tree"]["sha"])


def read(client, ref, path):
    # Traverse one tree at a time so a symlink cannot silently resolve as a regular file.
    tree = ref
    parts = path.split("/")
    for n, part in enumerate(parts):
        listing = request(client, "git/trees/"+tree)
        check(not listing["truncated"], "repo_large", 413)
        entry = next((x for x in listing["tree"] if x["path"] == part), None)
        if not entry:
            return "", "100644", False
        tree = sha(entry["sha"])
        if n+1 < len(parts):
            check(entry["type"] == "tree", "filename")
    check(entry["type"] == "blob" and entry["mode"] in ("100644", "100755"), "filename")
    check(number(entry["size"]) <= 240000, "repo_large", 413)
    blob = request(client, "git/blobs/"+tree)
    check(blob["encoding"] == "base64")
    raw = base64.b64decode(blob["content"])
    return d.text(raw.decode(), d.TEXT_LIMIT), entry["mode"], True


def push(client, draft, text):
    branch, base, tree = head(client)
    check(base == draft["base"] and branch == draft["branch"], "changed", 409)
    changes = [{"path": f["path"], "mode": f["mode"], "type": "blob", "content": text[f["path"]]}
               for f in draft["entries"]] if "entries" in draft else [
                   {"path": draft["path"], "type": "blob", "mode": draft["mode"], "content": text}]
    tree = sha(request(client, "git/trees", {"base_tree": tree, "tree": changes})["sha"])
    title = "Workspace · "+draft["path"]
    commit = sha(request(client, "git/commits", {"message": title, "parents": [base], "tree": tree})["sha"])
    name = "workspace/"+draft["nonce"]
    request(client, "git/refs", {"ref": "refs/heads/"+name, "sha": commit})
    pr = request(client, "pulls", {"title": title, "head": name, "base": branch,
                                  "body": "Reviewed in Guiting workspace. Awaiting repository checks."})
    check(pr["head"]["sha"] == commit and pr["base"]["sha"] == base, "changed", 409)
    return {"number": number(pr["number"]), "head": commit, "base": branch, "tree": tree}


def checks(client, ref):
    prefix = "commits/"+sha(ref)
    try:
        runs = request(client, prefix+"/check-runs?per_page=100&filter=latest")
    except Error as exc:
        if exc.code != "checks_access":
            raise
        # Fine-grained PATs cannot read Checks. Actions is partial evidence only.
        labels = [["Checks", "权限不足 · 连接 GitHub App 查看完整检查"]]
        try:
            jobs = request(client, "actions/runs?head_sha="+ref+"&per_page=100")["workflow_runs"]
            labels += [["Actions · "+str(x["name"])[:100], x["conclusion"] or x["status"]]
                       for x in jobs if x["head_sha"] == ref]
        except Error:
            labels.append(["Actions", "无法读取工作流"])
        try:
            states = request(client, prefix+"/status?per_page=100")["statuses"]
            labels += [[str(x["context"])[:100], x["state"]] for x in states]
        except Error:
            labels.append(["提交状态", "无法读取"])
        return labels, False
    statuses = request(client, prefix+"/status?per_page=100")
    jobs = runs["check_runs"]
    states = statuses["statuses"]
    complete = (len(jobs) == runs["total_count"] and len(states) == statuses["total_count"] and
                all(x["head_sha"] == ref and x["status"] == "completed" and x["conclusion"] == "success"
                    for x in jobs) and all(x["state"] == "success" for x in states))
    labels = [[str(x["name"])[:100], x["conclusion"] or x["status"]] for x in jobs]
    labels += [[str(x["context"])[:100], x["state"]] for x in states]
    return labels, bool(jobs and complete)


def status(client, saved):
    pr = request(client, "pulls/"+str(number(saved["number"])))
    check(pr["head"]["sha"] == saved["head"] and pr["base"]["ref"] == saved["base"], "changed", 409)
    labels, green = checks(client, saved["head"])
    result = {"checks": labels, "merged": pr["merged"], "ready": False}
    if green and pr["merged"] and not saved.get("deployment"):
        branch, ref, tree = head(client)
        if branch == saved["base"] and ref == pr["merge_commit_sha"] and tree == saved["tree"]:
            if ref != saved["head"]:
                others, green = checks(client, ref)
                result["checks"] += [["合并后 · "+k, v] for k, v in others]
            if green:
                result.update(ready=True, ref=ref)
    return result


def github(path, data):
    try:
        return delivery_op(path, data)
    except Error:
        raise
    except Exception:
        raise Error("repo_data", 502) from None


def delivery_op(path, data):
    pid, op = ident(data["id"]), data["op"]
    extra = {"repo_pull": ("paths",), "repo_compare": ("paths",), "repo_import": ("path",), "repo_diff": ("path", "file"), "repo_submit": ("nonce",),
             "repo_status": (), "repo_deploy": ("ref",), "repo_ack": ("claim",)}
    check(op in extra)
    keys(data, "id", "op", "sid", "rev", *extra[op])
    rev = number(data["rev"])
    if data["sid"]:
        d.sid_of(data["sid"])
    claim, app = "", None
    with d.transaction(path) as (db, scope):
        check(d.project(db, scope, pid)["rev"] == rev, "changed", 409)
        shelf = db.execute("SELECT archived FROM desk_views WHERE project=?", (pid,)).fetchone()
        check(not shelf or not shelf[0], "archived", 409)
        version_id, repo, secret = credentials(path, db, pid, "github")
        if secret is None:
            from . import workspace_github_app as gh
            app = gh.app_row(db, scope)
            check(app, "github_app", 409)
        saved = delivery(db, pid)
        pr = json.loads(saved["receipt"] or "{}")
        if op == "repo_ack":
            check(saved["claim"] == ident(data["claim"]), "changed", 409)
            db.execute("UPDATE desk_delivery SET claim='',preview='' WHERE project=?", (pid,))
            d.touch(db, pid)
            return d.snapshot(db, scope, data["sid"], pid)
        check(not saved["claim"], "repo_pending", 409)
        if op in ("repo_status", "repo_deploy"):
            check(pr, "missing", 404)
        if op in ("repo_submit", "repo_deploy"):
            if op == "repo_submit":
                draft = json.loads(saved["preview"] or "{}")
                check(draft and draft["nonce"] == ident(data["nonce"]) and draft["rev"] == rev, "changed", 409)
                if "entries" in draft:
                    content = {r["path"]: tree.read(db, pid, r["path"])["body"] for r in draft["entries"]}
                    check(all(tree.digest(content[r["path"]]) == r["digest"] for r in draft["entries"]),
                          "tree_conflict", 409)
                else:
                    content = d.file(db, pid, draft["file"])["body"].decode()
            else:
                check(not pr.get("deployment") and sha(data["ref"]), "changed", 409)
            claim = d.new_id()
            db.execute("UPDATE desk_delivery SET claim=?,preview='' WHERE project=?", (claim, pid))
        if op in ("repo_pull", "repo_compare"):
            d.available(db, pid)
            paths = data["paths"]
            check(isinstance(paths, list) and 1 <= len(paths) <= 8 and len(set(paths)) == len(paths))
            paths = [tree.path(repo_path(k)) for k in paths]
            check(sum(k.count("/")+2 for k in paths) <= 40, "repo_large", 413)
            if op == "repo_compare":
                content = {k: tree.read(db, pid, k)["body"] for k in paths}
            else:
                check(all(not tree.get(db, pid, k) for k in paths), "duplicate", 409)
        if op in ("repo_diff", "repo_import"):
            dest = repo_path(data["path"])
            if op == "repo_diff":
                item = d.file(db, pid, data["file"])
                check(not item["name"].endswith(".zip"))
                content = item["body"].decode()
            else:
                d.available(db, pid)
    if secret is None:
        try:
            secret = gh.issue(path, app, repo, op)
        except Error:
            if claim:
                with d.transaction(path) as (db, scope):
                    db.execute("UPDATE desk_delivery SET claim='' WHERE project=? AND claim=?", (pid, claim))
            raise
        with d.transaction(path) as (db, scope):
            check(version(db, pid, "github") == version_id and delivery(db, pid)["claim"] == claim,
                  "changed", 409)
    # Never hold an SQLite lock across network calls or follow redirects with credentials.
    with httpx.Client(base_url="https://api.github.com/repos/"+repo+"/", follow_redirects=False,
                      headers={"Authorization": "Bearer "+secret, "Accept": "application/vnd.github+json"},
                      timeout=12, trust_env=False) as client:
        if op == "repo_status":
            state = status(client, pr)
            if app and not app["deploy"]:
                state.update(can_deploy=False)
            return state
        if op == "repo_deploy":
            current = status(client, pr)
            check(current["ready"] and current["ref"] == data["ref"], "repo_checks", 409)
            deployment = request(client, "deployments", {"ref": current["ref"], "environment": "production",
                                 "auto_merge": False, "description": "Guiting workspace PR #"+str(pr["number"])})
            pr["deployment"] = number(deployment["id"])
        elif op == "repo_submit":
            pr = push(client, draft, content)
        else:
            branch, base, ref = head(client)
            if op in ("repo_pull", "repo_compare"):
                remote = {k: read(client, ref, k) for k in paths}
            else:
                before, mode, exists = read(client, ref, dest)
    with d.transaction(path) as (db, scope):
        p = d.project(db, scope, pid)
        check(version(db, pid, "github") == version_id and delivery(db, pid)["claim"] == claim, "changed", 409)
        if claim:
            db.execute("UPDATE desk_delivery SET claim='',receipt=? WHERE project=?", (a.encode(pr), pid))
            a.post(db, pid, "", "GitHub", "delivery", ("提交 PR #" if op == "repo_submit" else "申请部署 PR #")
                   +str(pr["number"]))
            d.touch(db, pid)
        else:
            check(p["rev"] == rev, "changed", 409)
            if op == "repo_pull":
                d.available(db, pid)
                for k, (before, mode, exists) in remote.items():
                    check(exists, "missing", 404)
                    tree.change(db, pid, k, "", before)
                return d.snapshot(db, scope, data["sid"], pid)
            if op == "repo_compare":
                entries, diffs = [], []
                for k, (before, mode, exists) in remote.items():
                    if exists and before == content[k]:
                        continue
                    diffs.append(tree.diff(k, before, content[k]) or ("新建空文件 · "+k+"\n"))
                    entries.append(dict(path=k, mode=mode, digest=tree.digest(content[k])))
                check(entries, "unchanged", 409)
                view = dict(nonce=d.new_id(), base=base, branch=branch, rev=rev, entries=entries,
                            path="%s files" % len(entries))
                db.execute("""INSERT INTO desk_delivery VALUES(?,?,'','')
                        ON CONFLICT(project) DO UPDATE SET preview=excluded.preview""", (pid, a.encode(view)))
                return {**view, "diff": "".join(diffs)}
            if op == "repo_diff":
                check(not exists or before != content, "unchanged", 409)
                diff = "".join(line if line.endswith("\n") else line+"\n\\ No newline at end of file\n"
                               for line in difflib.unified_diff(before.splitlines(True), content.splitlines(True),
                                                                fromfile="a/"+dest, tofile="b/"+dest))
                view = dict(nonce=d.new_id(), base=base, branch=branch, rev=rev, file=item["id"], path=dest, mode=mode)
                db.execute("""INSERT INTO desk_delivery VALUES(?,?,'','')
                            ON CONFLICT(project) DO UPDATE SET preview=excluded.preview""", (pid, a.encode(view)))
                return {**view, "diff": diff, "new": not exists}
            check(exists, "missing", 404)
            d.available(db, pid)
            d.put(db, pid, dest.split("/")[-1], before.encode(), "github")
        return d.snapshot(db, scope, data["sid"], pid)
