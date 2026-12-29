"""Data-only notebook apps and owner-approved, versioned recipe copies."""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

from . import inline_cards as cards, web_workspace as d
from .web_worlds import Error, check, ident, keys, number

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS desk_app_state(
        file TEXT PRIMARY KEY REFERENCES desk_files(id) ON DELETE CASCADE, rev INTEGER, value TEXT)""",
    """CREATE TABLE IF NOT EXISTS desk_tools(
        id TEXT PRIMARY KEY,scope TEXT,name TEXT,folded TEXT,source BLOB,updated INTEGER,
        UNIQUE(scope,folded))""",
    """CREATE TABLE IF NOT EXISTS desk_reviews(
        ticket TEXT PRIMARY KEY REFERENCES desk_jobs(ticket) ON DELETE CASCADE,
        reviewer TEXT,provider TEXT,first BLOB)""",
)

GUIDE = {
    "html": {"suffix": ".html", "rules": "单文件内联 CSS 和 JS，离线运行。用 window.desk.read() 读状态，"
             "await desk.save(value) 存 JSON，await desk.send(text) 申请回传中庭，监听 desk-reply 事件的 detail。"},
    "app": {"suffix": ".app.json", "example": {"title": "小旅行", "pages": [
        {"title": "行李", "items": [{"kind": "multi", "label": "带上", "options": ["车票", "护照"]}]},
        {"title": "预算", "items": [{"kind": "range", "label": "天数", "min": 1, "max": 30, "start": 3},
                                  {"kind": "total", "label": "预计住宿", "unit": "元", "values": [280]}]}]},
        "rules": "1 到 6 页，每页最多 10 个控件。items 可用 note、single、multi、range、toggle、text、flip、"
                 "chart、table、total，与 guiting_card 字段一致。不要链接、代码、submit、open。"},
    "tool": {"suffix": ".tool.txt",
             "example": 'assert len(files) > 0\nrows = unique(lines(files[0]))\n'
                        'assert len(rows) > 0\nemit("去重.txt", join(rows, "\\n"))',
             "rules": "仅使用受限语法。files 是用户选择的文本列表。允许变量、平铺列表、整数、字符串、比较、"
                      "if、for、assert、索引、+ - * // %。只允许 len str int sum sorted unique strip lower upper "
                      "lines split(s,sep) join(list,sep) column(csv,n)。必须调用一次 emit(文件名,正文)。"
                      "禁止导入、对象方法、路径、联网、命令。最多 10000 字。"},
}


def app_spec(body):
    try:
        spec = json.loads(body)
        keys(spec, "title", "pages")
        cards.string(spec["title"], 60)
        defaults = []
        for page in cards.array(spec["pages"], 1, 6):
            keys(page, "title", "items")
            defaults.append(cards.validate(page))
            check(all(i["kind"] not in ("draw", "cat") for i in page["items"]))
        return spec, defaults
    except (TypeError, KeyError, ValueError, OverflowError, RecursionError):
        raise Error("app_format") from None


def validate_file(name, body):
    if name.endswith(".app.json"):
        app_spec(body)
    if name.endswith(".tool.txt"):
        check(0 < len(body.decode()) <= 10000, "tool_limit")


def app(db, p, data, common):
    saving = data["op"] == "app_save"
    keys(data, *common, "file", *(("version", "values") if saving else ()))
    f = d.file(db, p["id"], data["file"])
    check(f["name"].endswith(".app.json"))
    spec, initial = app_spec(f["body"])
    state = db.execute("SELECT * FROM desk_app_state WHERE file=?", (f["id"],)).fetchone()
    rev, values = (state["rev"], json.loads(state["value"])) if state else (0, initial)
    if saving:
        check(number(data["version"]) == rev, "app_changed", 409)
        values = cards.array(data["values"], len(initial), len(initial))
        for page, inputs in zip(spec["pages"], values):
            cards.validate_state(page, inputs)
        rev += 1
        db.execute("INSERT OR REPLACE INTO desk_app_state VALUES(?,?,?)", (f["id"], rev, cards.encode(values)))
    return {"spec": spec, "version": rev, "values": values}


def library(db, scope, p, data, common):
    pid = p["id"]
    op = data["op"]
    if op == "collect":
        keys(data, *common, "file")
        f = d.file(db, pid, data["file"])
        check(f["name"].endswith(".tool.txt"))
        check(db.execute("SELECT count(*) FROM desk_tools WHERE scope=?", (scope,)).fetchone()[0] < 32,
              "full", 409)
        check(not db.execute("SELECT 1 FROM desk_tools WHERE scope=? AND folded=?",
                             (scope, f["folded"])).fetchone(), "duplicate", 409)
        db.execute("INSERT INTO desk_tools VALUES(?,?,?,?,?,?)",
                   (d.new_id(), scope, f["name"], f["folded"], f["body"], d.now()))
    elif op in ("forget", "import"):
        keys(data, *common, "tool")
        tool = db.execute("SELECT * FROM desk_tools WHERE scope=? AND id=?", (scope, ident(data["tool"]))).fetchone()
        check(tool, "missing", 404)
        if op == "forget":
            db.execute("DELETE FROM desk_tools WHERE id=?", (tool["id"],))
        else:
            d.available(db, pid)
            d.put(db, pid, tool["name"], tool["source"], "library")
    else:
        keys(data, *common)
    return {"tools": [dict(row) for row in db.execute(
        "SELECT id,name,updated FROM desk_tools WHERE scope=? ORDER BY updated DESC", (scope,))]}


def inputs(db, pid, fid, selected):
    d.available(db, pid)
    program = d.file(db, pid, fid)
    check(program["name"].endswith(".tool.txt"))
    check(isinstance(selected, list) and len(selected) <= 16 and len(set(selected)) == len(selected)
          and fid not in selected)
    items = [d.file(db, pid, i) for i in selected]
    check(all(not i["name"].endswith((".zip", ".tool.txt", ".app.json")) for i in items))
    files = [i["body"].decode() for i in items]
    check(sum(map(len, files)) <= d.TEXT_LIMIT, "tool_limit")
    return {"source": program["body"].decode(), "files": files}


SLOTS = threading.BoundedSemaphore(1)


def execute(job):
    check(SLOTS.acquire(blocking=False), "sandbox_busy", 409)
    try:
        script = str(Path(__file__).with_name("workspace_sandbox.py").resolve())
        env = {k: os.environ[k] for k in ("SYSTEMROOT",) if k in os.environ}
        if sys.platform.startswith("linux"):
            env["LD_LIBRARY_PATH"] = str(Path(sys.base_prefix) / "lib")
        with tempfile.TemporaryDirectory() as tmp:
            proc = subprocess.run([sys.executable, "-I", "-S", "-B", script],
                                  cwd=tmp, env=env, close_fds=True, timeout=4, check=False,
                                  input=cards.encode(job).encode(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        check(proc.returncode == 0 and len(proc.stdout) <= 400000, "sandbox_limit")
        result = json.loads(proc.stdout)
        if not result["ok"]:
            return {"failure": result["error"], "line": result["line"]}
        name, value = result["output"]
        name = d.filename(name)
        check(not name.endswith((".tool.txt", ".app.json")), "filename")
        return {"name": name, "body": d.text(value, d.TEXT_LIMIT).encode(), "tests": result["tests"]}
    except (subprocess.TimeoutExpired, OSError, json.JSONDecodeError, UnicodeError):
        raise Error("sandbox_limit") from None
    finally:
        SLOTS.release()


def store(db, pid, output):
    name = output["name"]
    if db.execute("SELECT 1 FROM desk_files WHERE project=? AND folded=?", (pid, name.casefold())).fetchone():
        base, ext = name.rsplit(".", 1)
        name = d.filename(base[:42].rstrip(" .") + "-" + d.new_id()[:8] + "." + ext)
    fid = d.put(db, pid, name, output["body"], "sandbox")
    return {"file": fid, "name": name, "tests": output["tests"]}


def run(path, data):
    keys(data, "op", "sid", "id", "rev", "file", "files")
    pid = data["id"]
    with d.transaction(path) as (db, scope):
        p = d.project(db, scope, pid)
        check(number(data["rev"]) == p["rev"], "changed", 409)
        job = inputs(db, pid, data["file"], data["files"])
    result = execute(job)
    if "failure" in result:
        return result
    with d.transaction(path) as (db, owner):
        check(scope == owner and d.project(db, owner, pid)["rev"] == p["rev"], "changed", 409)
        d.available(db, pid)
        return store(db, pid, result)
