"""Session-scoped access to the existing workbench from ordinary chat.

A proposal is inert. Only the authenticated owner can consume it. The runner
never receives the relay's working directory, environment or other projects.
"""
import io
import json
import re
import sqlite3
import zipfile
from contextlib import closing

from . import web_workspace as d, workspace_tree as tree
from .web_worlds import check, ident, keys, number, bound, Error

TTL = 30 * 60_000
SCHEMA = (
    "CREATE TABLE IF NOT EXISTS desk_chat_scope(token TEXT PRIMARY KEY,paths TEXT)",
    """CREATE TABLE IF NOT EXISTS desk_chat_requests(
        ticket TEXT PRIMARY KEY, token TEXT, mid INTEGER, origin TEXT, created INTEGER,
        rev INTEGER, state TEXT, detail TEXT, UNIQUE(token, mid))""",
    # Some session-deletion paths use a connection with foreign keys off.
    """CREATE TRIGGER IF NOT EXISTS desk_chat_revoke BEFORE DELETE ON desk_access BEGIN
       UPDATE desk_flow SET memory='{}',pending='',wake=0 WHERE ticket IN
         (SELECT ticket FROM desk_chat_requests WHERE token=old.token);
       UPDATE desk_jobs SET state='cancelled',reason='',draft=NULL,unread=0 WHERE ticket IN
         (SELECT ticket FROM desk_chat_requests WHERE token=old.token)
         AND state IN ('queued','checking','running','saving','paused','pausing');
       DELETE FROM desk_chat_requests WHERE token=old.token;
       DELETE FROM desk_chat_scope WHERE token=old.token;
       END""",
)

READ = ("ws_ls", "ws_read", "ws_grep", "ws_diff")
WRITE = ("ws_write", "ws_edit", "ws_patch")
BASE = (*READ, *WRITE, "replace", "develop", "result")
RUN = ("vm", "shell_exec")
INTENT = re.compile(r"工作区|工作空间|项目|工作台|工程|开发|文件|脚本|运行|执行|代码|生成表格|分析数据|跑一下|"
                    r"数据分析|修改|覆盖|写入|测试|调试|运行结果|产物|workspace|python|bash|excel|pdf|word|"
                    r"\.(?:py|js|md|csv|txt|json|tsx?|html|xlsx|docx)\b", re.I)
NEGATIVE = re.compile(r"不要|禁止|不许|不用|不必|暂不|先别|别改|别跑|只读|仅查看|只看|don't|do not", re.I)


def extend(definition, runtime):
    schema = definition["parameters"]["properties"]
    schema["action"]["enum"].extend(BASE)
    schema.update({k: {"type": "string"} for k in
                   ("path", "query", "digest", "body", "match", "replacement", "patch", "prompt")})
    schema["tree"] = {"type": "array", "items": {"type": "string"}}
    schema["budget"] = {"type": "integer", "minimum": 2, "maximum": 8}
    definition["description"] += (
        " 用户要求处理文件、代码或项目时，先 inspect。read 返回 digest，replace 用 file、digest、text 提请覆盖文本。"
        "ws_ls 列已授权工程，ws_read 用 path、offset，ws_grep 用 query。ws_diff 预览或 ws_write 提交 path、digest、body，"
        "新建 digest 传空串。ws_edit 用 path、digest、match、replacement，ws_patch 用 path、digest、patch。"
        "develop 用 prompt、budget(2至8)、files(文本ID)、tree(工程路径)申请连续开发和验证。"
        "result 查看最近结果。只按用户要求提交一项申请，pending 只表示等待人确认，切勿声称已执行。"
    )
    if runtime:
        schema["action"]["enum"].extend(RUN)
        schema.update({k: {"type": "string"} for k in ("source", "packages", "script")})
        schema.update({k: {"type": "array", "items": {"type": "string"}} for k in ("outputs", "sync")})
        definition["description"] += (
            " shell_exec 用 script 申请隔离 Bash，vm 用 name(.py/.js)、source、packages(空串或精确版本)申请运行。"
            "两者均传 files、tree、outputs(需下载的相对路径)、sync(需另行确认写回的工程路径)，无则传空数组。"
            "默认断网，有依赖仅允许包源。工作目录 /tmp/work。"
        )
    return definition


def selected(db, token):
    r = db.execute("SELECT paths FROM desk_chat_scope WHERE token=?", (token,)).fetchone()
    return json.loads(r[0]) if r else None


def capabilities(db, token, pid):
    from . import workspace_cloud as cloud
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='desk_chat_scope'").fetchone():
        return False, False
    return selected(db, token) is not None, bool(cloud.version(db, pid, "render", False))


def latest(db, token):
    return db.execute("SELECT * FROM desk_chat_requests WHERE token=? ORDER BY rowid DESC LIMIT 1",
                      (token,)).fetchone()


def summary(db, link, p, full=False):
    token = link["token"]
    paths = selected(db, token)
    if paths is None:
        return {}
    info = dict(id=p["id"], title=p["title"], runtime=capabilities(db, token, p["id"])[1])
    if full:
        info["paths"] = paths
    r = latest(db, token)
    if not r:
        return info
    info.update(ticket=r["ticket"], state=r["state"])
    if r["state"] == "pending":
        if r["rev"] != p["rev"] or r["created"] + TTL < d.now():
            info["state"] = "expired"
        elif full:
            info["request"] = json.loads(r["detail"])
            info["expires"] = r["created"] + TTL
    elif r["state"] == "job":
        j = db.execute("""SELECT j.state,j.reason,j.output,f.pending FROM desk_jobs j JOIN desk_flow f
            ON f.ticket=j.ticket WHERE j.ticket=? AND j.project=?""", (r["ticket"], p["id"])).fetchone()
        if not j:
            return {**info, "state": "expired"}
        info.update(state=j["state"], reason=j["reason"], output=j["output"], approval=bool(j["pending"]))
        if j["state"] == "done" and r["detail"] and r["created"] + TTL >= d.now():
            info["sync"] = True
            if full:
                info["changes"] = json.loads(r["detail"])
                info["expires"] = r["created"] + TTL
        elif j["state"] == "done" and r["detail"]:
            info["syncExpired"] = True
    elif r["state"] == "saved" and r["detail"]:
        info.update(json.loads(r["detail"]))
    return info


def status(path, data):
    keys(data, "op", "id", "sid")
    sid = d.sid_of(data["sid"])
    check(not data["id"])
    # A chat without an opt-in must not initialize project tables or take a write lock.
    from . import web_relationship
    with closing(sqlite3.connect(path, timeout=3)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='desk_chat_scope'").fetchone():
            return {}
        owner = web_relationship.read(db)
        if not owner:
            return {}
        scope = owner["relationship_id"]
        link = d.access(db, scope, sid)
        if not link or bound(db, sid):
            return {}
        return summary(db, link, d.project(db, scope, link["project"]))


def origin(turn):
    return tree.digest(turn[1]["client_request_id"] + "\n" + turn[2])


def available(db, token, mid, rev):
    old = latest(db, token)
    if old:
        check(old["mid"] != mid, "already_requested", 409)
        check(old["created"] + TTL < d.now() or not (
            (old["state"] == "pending" and old["rev"] == rev) or
            (old["state"] == "job" and old["detail"])), "approval", 409)


def record(db, pid, token, mid, rev, state, detail, source=""):
    db.execute("DELETE FROM desk_chat_requests WHERE token=? AND state!='job'", (token,))
    db.execute("UPDATE desk_chat_requests SET detail='' WHERE token=? AND detail!=''", (token,))
    db.execute("""DELETE FROM desk_chat_requests WHERE token=? AND ticket NOT IN
        (SELECT ticket FROM desk_jobs WHERE project=?)""", (token, pid))
    db.execute("INSERT INTO desk_chat_requests VALUES(?,?,?,?,?,?,?,?)",
               (d.new_id(), token, mid, source, d.now(), rev, state, json.dumps(detail, ensure_ascii=False)))


def request(db, b, link, ask, args, native):
    from . import workspace_agent as agent, workspace_cloud as cloud
    pid, token = link["project"], link["token"]
    grant = selected(db, token)
    check(grant is not None and INTENT.search(ask), "ask_first", 403)
    p = d.project(db, b.frozen["relationship_id"], pid)
    act = args["action"]
    names = [r["path"] for r in tree.catalog(db, pid) if r["path"] in grant]
    if act == "result":
        keys(args, "action")
        result = summary(db, link, p)
        ticket = result.pop("ticket", None)
        if ticket:
            messages = db.execute("""SELECT body FROM desk_board WHERE project=? AND ticket=?
                AND kind IN ('result','vm') ORDER BY seq DESC LIMIT 2""", (pid, ticket)).fetchall()
            result["recent"] = [m["body"][:1800] for m in messages[::-1]]
        if result.get("output"):
            r = db.execute("SELECT name,body FROM desk_files WHERE project=? AND id=?",
                           (pid, result["output"])).fetchone()
            if r:
                result["name"] = r["name"]
                if not r["name"].endswith(".zip"):
                    result["preview"] = r["body"].decode()[:2200]
            else:
                result.pop("output")
        return result
    if act in READ:
        keys(args, "action", *agent.ACTIONS[act][1])
        if act == "ws_read":
            args = dict(args, offset=str(number(args["offset"])))
        return {"data": tree.query(db, pid, act, args, names)}
    check(not NEGATIVE.search(ask), "ask_first", 403)
    d.available(db, pid)
    available(db, token, b.mid, p["rev"])
    if act == "replace":
        keys(args, "action", "file", "digest", "text")
        row = d.file(db, pid, args["file"])
        check(not row["name"].endswith(".zip"), "readonly", 403)
        before, body = row["body"].decode(), d.text(args["text"], d.TEXT_LIMIT)
        check(args["digest"] == tree.digest(before), "tree_conflict", 409)
        check(before != body, "unchanged", 409)
        from . import workspace_studio
        workspace_studio.validate_file(row["name"], body.encode())
        req = dict(action="replace", file=row["id"], name=row["name"], digest=args["digest"],
                   body=body, diff=tree.diff(row["name"], before, body))
    elif act in WRITE:
        keys(args, "action", *agent.ACTIONS[act][1])
        name = tree.path(args["path"])
        check(name in names or (act == "ws_write" and not tree.get(db, pid, name)), "tree_denied", 403)
        req = tree.proposal(db, pid, act, args)
    else:
        check(act in (*RUN, "develop"))
        fields = {"vm": ("name", "source", "packages", "outputs", "sync"),
                  "shell_exec": ("script", "outputs", "sync"), "develop": ("prompt", "budget")}
        keys(args, "action", "files", "tree", *fields[act])
        files = args["files"]
        check(isinstance(files, list) and len(files) <= 24 and len(set(files)) == len(files))
        docs = [d.file(db, pid, f) for f in files]
        check(all(not f["name"].endswith(".zip") for f in docs), "readonly", 403)
        entries = tree.allowed(db, pid, args["tree"])
        check(all(i["path"] in names for i in entries), "tree_denied", 403)
        inputs = [f["name"] for f in docs] + args["tree"]
        check(len(inputs) == len(set(n.casefold() for n in inputs)), "duplicate", 409)
        req = dict(action=act, files=files, tree=args["tree"], inputs=inputs)
        if act == "develop":
            prompt = d.text(args["prompt"], 2000).strip()
            check(prompt and 2 <= number(args["budget"]) <= 8)
            check(sum(len(f["body"].decode()) for f in docs) <= 24000, "materials", 413)
            req.update(provider="codex" if native else "api", prompt=prompt, budget=args["budget"])
        else:
            cloud.version(db, pid, "render")
            outputs, sync = args["outputs"], args["sync"]
            check(isinstance(outputs, list) and isinstance(sync, list) and len(outputs)+len(sync) <= 8)
            check(all(n in args["tree"] for n in sync), "tree_denied", 403)
            machine = cloud.shell(db, pid, args.get("script", "run"), args["tree"], outputs+sync)
            if act == "vm":
                machine.update(cloud.program(args["name"], args["source"], args["packages"]))
            check(all(n.split("/")[0].casefold() != machine["name"].casefold() for n in inputs), "duplicate", 409)
            req.update(machine={**machine, "sync": sync})
    turn = d.journal.current_input(db, b.sid, b.mid)
    record(db, pid, token, b.mid, p["rev"], "pending", req, origin(turn))
    return {"pending": True, "executed": False, "instruction": "申请已送到聊天页。等用户核对，未执行。"}


def owner(db, scope, p, data, common):
    from . import workspace_worker as worker, workspace_cloud as cloud
    pid, sid = p["id"], d.sid_of(data["sid"])
    if data["op"] == "chat_share":
        keys(data, *common, "token", "tree")
        tree.allowed(db, pid, data["tree"])
        d.grant(db, scope, pid, sid, data["token"], True)
        token = d.access(db, scope, sid)["token"]
        db.execute("INSERT INTO desk_chat_scope VALUES(?,?)", (token, json.dumps(data["tree"])))
        d.touch(db, pid)
        return
    keys(data, *common, "token", "ticket", "approved")
    link = d.access(db, scope, sid)
    check(link and link["project"] == pid and link["token"] == data["token"] and not bound(db, sid),
          "revoked", 403)
    r = latest(db, link["token"])
    check(r and r["ticket"] == ident(data["ticket"]) and type(data["approved"]) is bool, "changed", 409)
    ticket, token = r["ticket"], link["token"]
    sync = data["op"] == "chat_sync"
    check(r["state"] == ("job" if sync else "pending") and r["detail"], "changed", 409)
    req = json.loads(r["detail"])
    if not data["approved"]:
        db.execute("UPDATE desk_chat_requests SET state=?,detail='' WHERE ticket=?",
                   ("job" if sync else "declined", ticket))
        return
    check(d.now() <= r["created"] + TTL, "expired", 409)
    turn = d.journal.current_input(db, sid, r["mid"])
    check(turn and origin(turn) == r["origin"] and r["mid"] > link["after_mid"], "changed", 409)
    d.available(db, pid)
    if sync:
        for change in req:
            tree.commit(db, pid, change)
        db.execute("UPDATE desk_chat_requests SET detail='' WHERE ticket=?", (ticket,))
        return
    check(r["rev"] == p["rev"], "changed", 409)
    state, result = "saved", ""
    if req["action"] == "replace":
        f = d.file(db, pid, req["file"])
        check(f["name"] == req["name"] and tree.digest(f["body"].decode()) == req["digest"], "tree_conflict", 409)
        d.put(db, pid, f["name"], req["body"].encode(), "chat", f["id"])
        result = json.dumps(dict(output=f["id"], name=f["name"]))
    elif req["action"] == "change":
        tree.commit(db, pid, req)
        paths = selected(db, token)
        if req["path"] not in paths:
            paths.append(req["path"])
            db.execute("UPDATE desk_chat_scope SET paths=? WHERE token=?", (json.dumps(paths), token))
        result = json.dumps(dict(path=req["path"]))
    else:
        state = "job"
        job = dict(op="start", id=pid, sid=sid, rev=p["rev"], ticket=ticket, files=req["files"])
        if req["action"] == "develop":
            job.update(kind="agent", provider=req["provider"], budget=req["budget"], tree=req["tree"],
                       prompt=req["prompt"])
            worker.command(db, p, job, common)
        else:
            machine = req["machine"]
            job.update(kind="vm", provider="", budget=0, file="", packages="", prompt="聊天运行 · "+machine["name"])
            worker.command(db, p, job, common, approved_machine={
                **machine, "config": cloud.version(db, pid, "render")})
    db.execute("UPDATE desk_chat_requests SET state=?,detail=? WHERE ticket=?", (state, result, ticket))


def prepare_sync(db, pid, ticket, vm, archive):
    """Collect only explicitly selected text. A second atomic approval applies the diff."""
    if not vm.get("sync"):
        return
    changes = []
    digests = {e["path"]: e["digest"] for e in vm["entries"]}
    with zipfile.ZipFile(io.BytesIO(archive)) as z:
        for name in vm["sync"]:
            try:
                body = d.text(z.read("artifacts/"+name).decode(), d.TEXT_LIMIT)
            except (UnicodeError, KeyError, ValueError):
                raise Error("artifacts", 409) from None
            check("\x00" not in body, "artifacts", 409)
            if tree.digest(body) != digests[name]:
                changes.append(tree.proposal(db, pid, "ws_write",
                                             dict(path=name, digest=digests[name], body=body)))
    if changes:
        db.execute("UPDATE desk_chat_requests SET created=?,detail=? WHERE ticket=? AND state='job'",
                   (d.now(), json.dumps(changes, ensure_ascii=False), ticket))
