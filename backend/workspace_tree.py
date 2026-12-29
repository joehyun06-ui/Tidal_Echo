"""A revisioned project tree. Paths are logical names, never resolved on the relay."""
import difflib
import hashlib
import io
import json
import re
import unicodedata
import zipfile

from . import web_workspace as d
from .web_worlds import check, number, keys, Error

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS desk_source(
       project TEXT REFERENCES desk_projects(id) ON DELETE CASCADE, path TEXT, body TEXT,
       digest TEXT, modified INTEGER, PRIMARY KEY(project,path))""",
    """CREATE TABLE IF NOT EXISTS desk_versions(
       rev INTEGER PRIMARY KEY AUTOINCREMENT, project TEXT REFERENCES desk_projects(id) ON DELETE CASCADE,
       path TEXT, body TEXT, digest TEXT, modified INTEGER)""",
    "CREATE INDEX IF NOT EXISTS desk_revisions ON desk_versions(project,path,rev)",
    """CREATE TABLE IF NOT EXISTS desk_tree_reply(
       project TEXT, path TEXT, version INTEGER, reply TEXT, PRIMARY KEY(project,path),
       FOREIGN KEY(project,path) REFERENCES desk_source(project,path) ON DELETE CASCADE)""",
    """CREATE TABLE IF NOT EXISTS desk_state(
       project TEXT REFERENCES desk_projects(id) ON DELETE CASCADE, path TEXT, version INTEGER, content TEXT,
       PRIMARY KEY(project,path))""",
)
FIELDS = "op", "id", "rev", "sid"
MAX_FILES = 128
MAX_BYTES = 2_000_000


def path(value):
    value = unicodedata.normalize("NFC", d.text(value, 220))
    parts = value.split("/")
    check(len(parts) <= 12 and all(
        re.fullmatch(r"[\w@][\w@.+ ()（）\-·]{0,89}", x) and x[-1] not in " ."
        and not re.fullmatch(r"con|prn|aux|nul|com\d|lpt\d", x.split(".")[0].strip(), re.I)
        for x in parts), "tree_path")
    return value


def digest(body):
    return hashlib.sha256(body.encode()).hexdigest()


def catalog(db, pid):
    return [dict(r) for r in db.execute("""SELECT path,digest,modified,length(cast(body AS blob)) size
            FROM desk_source WHERE project=? ORDER BY path""", (pid,))]


def snapshot(db, p):
    p["tree"] = catalog(db, p["id"])


def get(db, pid, name):
    return db.execute("SELECT * FROM desk_source WHERE project=? AND path=?", (pid, path(name))).fetchone()


def read(db, pid, name):
    r = get(db, pid, name)
    check(r, "missing", 404)
    return dict(r)


def change(db, pid, name, base, body):
    name = path(name)
    previous = get(db, pid, name)
    check((previous["digest"] if previous else "") == base, "tree_conflict", 409)
    if previous:
        db.execute("""INSERT INTO desk_versions(project,path,body,digest,modified)
                   SELECT * FROM desk_source WHERE project=? AND path=?""", (pid, name))
        db.execute("DELETE FROM desk_source WHERE project=? AND path=?", (pid, name))
        db.execute("""DELETE FROM desk_versions WHERE project=? AND rev NOT IN
            (SELECT rev FROM desk_versions WHERE project=? ORDER BY rev DESC LIMIT 48)""", (pid, pid))
    if body is None:
        check(previous, "missing", 404)
        db.execute("DELETE FROM desk_state WHERE project=? AND path=?", (pid, name))
    else:
        body = d.text(body, d.TEXT_LIMIT)
        check("\x00" not in body)
        entries = catalog(db, pid)
        norm = name.casefold()
        for row in entries:
            other = row["path"].casefold()
            check(norm != other and not norm.startswith(other+"/") and not other.startswith(norm+"/"),
                  "duplicate", 409)
        check(len(entries) < MAX_FILES and sum(r["size"] for r in entries)+len(body.encode()) <= MAX_BYTES,
              "full", 409)
        db.execute("INSERT INTO desk_source VALUES(?,?,?,?,?)", (pid, name, body, digest(body), d.now()))
        db.execute("DELETE FROM desk_state WHERE project=? AND path=?", (pid, name))
    d.touch(db, pid)


def diff(name, old, new):
    lines = difflib.unified_diff(old.splitlines(True), new.splitlines(True),
                                 fromfile="a/"+name, tofile="b/"+name)
    return "".join(s if s.endswith("\n") else s+"\n\\ No newline at end of file\n" for s in lines)


def patch(before, value):
    """Single-file unified hunks. Every context and removal must match exactly."""
    lines = before.splitlines(True)
    delta = d.text(value, 120000).splitlines(True)
    if len(delta) >= 2 and delta[0].startswith("--- ") and delta[1].startswith("+++ "):
        delta = delta[2:]
    check(delta and len(delta) <= 16000, "tree_patch")
    result, cursor, i = [], 0, 0
    while i < len(delta):
        header = re.fullmatch(r"@@ -(\d{1,7})(?:,(\d{1,7}))? \+(\d{1,7})(?:,(\d{1,7}))? @@[^\n]*\n?", delta[i])
        check(header, "tree_patch")
        start, removed, dest, added = map(int, header.groups("1"))
        pos = start - int(removed > 0)
        check(cursor <= pos <= len(lines), "tree_patch")
        result.extend(lines[cursor:pos])
        check(len(result) == dest-int(added > 0), "tree_patch")
        i += 1
        a = b = 0
        cursor = pos
        while i < len(delta) and not delta[i].startswith("@@ "):
            sign, content = delta[i][0], delta[i][1:]
            check(sign in "+- ", "tree_patch")
            i += 1
            if i < len(delta) and delta[i].rstrip("\n") == "\\ No newline at end of file":
                content = content.removesuffix("\n")
                i += 1
            if sign != "+":
                check(cursor < len(lines) and lines[cursor] == content, "tree_conflict", 409)
                cursor += 1
                a += 1
            if sign != "-":
                result.append(content)
                b += 1
        check((a, b) == (removed, added), "tree_patch")
    return d.text("".join(result+lines[cursor:]), d.TEXT_LIMIT)


def proposal(db, pid, op, args):
    name = path(args["path"])
    old = get(db, pid, name)
    base = old["digest"] if old else ""
    check(base == args["digest"], "tree_conflict", 409)
    before = old["body"] if old else ""
    if op == "ws_edit":
        match = d.text(args["match"], d.TEXT_LIMIT)
        check(match and before.count(match) == 1, "tree_match", 409)
        body = before.replace(match, d.text(args["replacement"], d.TEXT_LIMIT), 1)
    elif op == "ws_patch":
        body = patch(before, args["patch"])
    else:
        check(op == "ws_write")
        body = d.text(args["body"], d.TEXT_LIMIT)
    check(not old or body != before, "unchanged", 409)
    check(len(body) <= d.TEXT_LIMIT, "text_limit")
    return dict(action="change", path=name, digest=base, body=body, diff=diff(name, before, body))


def commit(db, pid, req):
    change(db, pid, req["path"], req["digest"], req["body"])


def allowed(db, pid, names):
    check(isinstance(names, list) and len(names) <= MAX_FILES and all(isinstance(n, str) for n in names))
    files = {r["path"]: r for r in catalog(db, pid)}
    check(len(set(names)) == len(names) and set(names) <= files.keys(), "tree_conflict", 409)
    return [files[n] for n in names]


def query(db, pid, action, args, names):
    if action == "ws_ls":
        return allowed(db, pid, names)
    if action == "ws_grep":
        word = d.text(args["query"], 240).casefold()
        check(word)
        matches = []
        for name in names:
            for i, line in enumerate(read(db, pid, name)["body"].splitlines()):
                if word in line.casefold():
                    matches.append([name, i+1, line[:240]])
                    if len(matches) >= 40:
                        return matches
        return matches
    name = path(args["path"])
    check(name in names, "tree_denied", 403)
    file = read(db, pid, name)
    if action == "ws_read":
        check(re.fullmatch("[0-9]{1,6}", args["offset"]))
        start = int(args["offset"])
        body = file["body"]
        return dict(path=name, digest=file["digest"], content=body[start:start+8000],
                    next=start+8000 if start+8000 < len(body) else None)
    check(action == "ws_diff")
    return proposal(db, pid, "ws_write", args)["diff"][:8000]


def owner(db, scope, p, data):
    pid, op = p["id"], data["op"]
    extra = {"tree_batch": ("files",), "tree_read": ("path",), "tree_versions": (), "tree_revision": ("version",),
             "tree_blob": ("path",), "tree_remove": ("path", "digest"),
             "tree_rename": ("path", "digest", "dest"), "tree_copy": ("path", "name"),
             "tree_import": ("file", "path"), "tree_bundle": (), "tree_find": ("query",),
             "tree_diff": ("method", "args"), "tree_write": ("path", "digest", "body"),
             "tree_open": ("path", "names"), "tree_state": ("path", "version", "value"),
             "tree_event": ("path", "body")}
    check(op in extra)
    keys(data, *FIELDS, *extra[op])
    if op == "tree_read":
        return read(db, pid, data["path"])
    if op == "tree_find":
        return {"matches": query(db, pid, "ws_grep", data, [r["path"] for r in catalog(db, pid)])}
    if op == "tree_blob":
        f = read(db, pid, data["path"])
        return f["path"].split("/")[-1], f["body"].encode()
    if op == "tree_bundle":
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for r in db.execute("SELECT path,body FROM desk_source WHERE project=? ORDER BY path", (pid,)):
                z.writestr(path(r["path"]), r["body"].encode())
        return "workspace-"+pid[:10]+".zip", buf.getvalue()
    if op == "tree_versions":
        return {"versions": [dict(r) for r in db.execute(
            "SELECT rev,path,modified FROM desk_versions WHERE project=? ORDER BY rev DESC", (pid,))]}
    if op == "tree_revision":
        f = db.execute("SELECT * FROM desk_versions WHERE project=? AND rev=?",
                       (pid, number(data["version"]))).fetchone()
        check(f, "missing", 404)
        old = get(db, pid, f["path"])
        return dict(path=f["path"], body=f["body"], digest=old["digest"] if old else "",
                    diff=diff(f["path"], old["body"] if old else "", f["body"]))
    if op == "tree_diff":
        check(isinstance(data["args"], dict))
        return proposal(db, pid, data["method"], data["args"])
    if op in ("tree_open", "tree_state", "tree_event"):
        f = read(db, pid, data["path"])
        name = f["path"]
        check(name.lower().endswith(".html"))
        r = db.execute("SELECT * FROM desk_state WHERE project=? AND path=?", (pid, name)).fetchone()
        version = r["version"] if r else 0
        if op == "tree_open":
            extra = []
            for ref in allowed(db, pid, data["names"]):
                filename = ref["path"]
                check(filename.lower().endswith((".js", ".css", ".mjs")))
                extra.append([filename, read(db, pid, filename)["body"]])
            saved = db.execute("SELECT reply FROM desk_tree_reply WHERE project=? AND path=? AND version=?",
                               (pid, name, version)).fetchone()
            return dict(html=f["body"], extra=extra, version=version, value=json.loads(r["content"]) if r else None,
                        reply=saved[0] if saved else "")
        if op == "tree_event":
            from . import workspace_agent
            workspace_agent.post(db, pid, "", name, "app", d.text(data["body"], 1000))
            return {"ok": True}
        check(number(data["version"]) == version, "changed", 409)
        content = json.dumps(data["value"], ensure_ascii=False, allow_nan=False)
        check(len(content.encode()) <= 16384, "full", 413)
        db.execute("INSERT OR REPLACE INTO desk_state VALUES(?,?,?,?)", (pid, name, version+1, content))
        return {"version": version+1}
    d.available(db, pid)
    if op == "tree_batch":
        batch = data["files"]
        check(isinstance(batch, list) and 1 <= len(batch) <= 32)
        for f in batch:
            check(isinstance(f, dict))
            keys(f, "path", "body")
            change(db, pid, f["path"], "", d.text(f["body"], d.TEXT_LIMIT))
    elif op == "tree_import":
        f = d.file(db, pid, data["file"])
        check(not f["name"].endswith(".zip"))
        change(db, pid, data["path"], "", f["body"].decode())
    elif op == "tree_copy":
        d.put(db, pid, d.filename(data["name"]), read(db, pid, data["path"])["body"].encode(), "workspace")
    elif op == "tree_write":
        change(db, pid, data["path"], data["digest"], d.text(data["body"], d.TEXT_LIMIT))
    else:
        f = read(db, pid, data["path"])
        change(db, pid, f["path"], data["digest"], None)
        if op == "tree_rename":
            change(db, pid, data["dest"], "", f["body"])
    return d.snapshot(db, scope, data["sid"], pid)
