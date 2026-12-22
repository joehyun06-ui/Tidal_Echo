"""Single-user relay Markdown documents. Only explicit Web turns use these preferences."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager, closing
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
import unicodedata

from fastapi import Request
from fastapi.responses import JSONResponse

KINDS = ("prompt", "profile", "skill")
MAX_FILES = 64
MAX_BYTES = 64 * 1024
MAX_REQUEST = MAX_BYTES * 3 + 4096
DOC_ID = re.compile(r"[0-9a-f]{32}")
FIELDS = "id,rev,kind,title,enabled,bytes,updated"
TABLE = """CREATE TABLE IF NOT EXISTS web_core_documents (
    rev INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL, kind TEXT NOT NULL,
    title TEXT NOT NULL, body TEXT NOT NULL, bytes INTEGER NOT NULL,
    enabled INTEGER NOT NULL, updated TEXT NOT NULL,
    live INTEGER NOT NULL DEFAULT 1, used INTEGER NOT NULL DEFAULT 0)"""


class Error(ValueError):
    def __init__(self, code="invalid", status=400):
        self.code, self.status = code, status
        super().__init__(code)


def check(ok, code="invalid", status=400):
    if not ok:
        raise Error(code, status)


def exists(conn):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_core_documents'").fetchone()


@contextmanager
def database(path, write=False):
    with closing(sqlite3.connect(path, timeout=5, isolation_level=None)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        if write:
            conn.execute(TABLE)
            conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS web_core_live ON web_core_documents(id) WHERE live=1")
        yield conn
        conn.commit()


def item(row):
    return {**dict(row), "enabled": bool(row["enabled"])}


def validate_id(key):
    check(isinstance(key, str) and DOC_ID.fullmatch(key))


def read(path, key=None):
    with database(path) as conn:
        if key is not None:
            validate_id(key)
            row = exists(conn) and conn.execute(
                f"SELECT {FIELDS},body FROM web_core_documents WHERE id=? AND live=1", (key,)).fetchone()
            check(row, "missing", 404)
            return {"file": item(row)}
        rows = conn.execute(f"SELECT {FIELDS} FROM web_core_documents WHERE live=1 ORDER BY rev DESC") if exists(conn) else ()
        return {"files": [item(row) for row in rows], "limit": MAX_BYTES, "capacity": MAX_FILES}


def validate_text(title, body):
    check(isinstance(title, str) and isinstance(body, str))
    title = unicodedata.normalize("NFC", title.strip())
    check(0 < len(title) <= 80 and not re.search(r"[\x00-\x1f\x7f/\\\[\]\ud800-\udfff]", title), "title")
    body = body.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    check(body.strip() and not re.search(r"[\x00-\x08\x0b-\x1f\x7f\ud800-\udfff]", body), "body")
    size = len(body.encode("utf-8"))
    check(size <= MAX_BYTES, "large", 413)
    return title, body, size


def change(path, data):
    check(type(data) is dict)
    op = data.get("op")
    check(op in ("save", "toggle", "delete"))
    fields = {"op", "id", "rev"}
    if op != "delete":
        fields.add("enabled")
        check(type(data.get("enabled")) is bool)
    if op == "save":
        fields.update(("kind", "title", "body"))
    check(set(data) == fields)
    key, rev = data["id"], data["rev"]
    validate_id(key)
    check(type(rev) is int and 0 <= rev < 2**53)
    with database(path, True) as conn:
        old = conn.execute("SELECT * FROM web_core_documents WHERE live=1 AND id=?", (key,)).fetchone()
        check((old and old["rev"] == rev) or (not old and not rev and op == "save"), "changed", 409)
        if op != "delete":
            src = data if op == "save" else old
            kind, enabled = src["kind"], data["enabled"]
            check(kind in KINDS and (not old or old["kind"] == kind))
            title, body, size = validate_text(src["title"], src["body"])
            others = conn.execute(f"SELECT {FIELDS} FROM web_core_documents WHERE live=1 AND id<>?", (key,)).fetchall()
            check(len(others) < MAX_FILES, "full", 409)
            check(all(r["kind"] != kind or r["title"].casefold() != title.casefold() for r in others), "duplicate", 409)
            if enabled and kind != "skill":
                fixed = sum(r["bytes"] for r in others if r["enabled"] and r["kind"] != "skill")
                check(fixed + size <= MAX_BYTES, "budget", 409)
        if old:
            # Keep only editions actually referenced by prior turns. In-flight
            # Codex input digests must survive edits, deletion and retries.
            if old["used"]:
                conn.execute("UPDATE web_core_documents SET live=0 WHERE rev=?", (rev,))
            else:
                conn.execute("DELETE FROM web_core_documents WHERE rev=?", (rev,))
        if op == "delete":
            return {"deleted": key}
        cursor = conn.execute("""INSERT INTO web_core_documents
            (id,kind,title,body,bytes,enabled,updated) VALUES (?,?,?,?,?,?,?)""",
            (key, kind, title, body, size, enabled, datetime.now(timezone.utc).isoformat()))
        return {"file": item(conn.execute(f"SELECT {FIELDS} FROM web_core_documents WHERE rev=?",
                                         (cursor.lastrowid,)).fetchone())}


def selected_skill(text):
    if not isinstance(text, str):
        return ""
    # Explicit first token, including names with spaces. No implicit keyword matches.
    match = re.match(r"^/(?:\[([^\]\n]{1,80})\]|([^\s\[\]]{1,80}))(?=\s|$)", text.lstrip())
    return unicodedata.normalize("NFC", (match[1] or match[2])).casefold() if match else ""


def freeze(conn, text):
    if not exists(conn):
        return None
    cmd = selected_skill(text)
    rows = conn.execute("""SELECT rev,id,kind,title,used FROM web_core_documents
        WHERE live=1 AND enabled=1 ORDER BY CASE kind WHEN 'prompt' THEN 0 WHEN 'profile' THEN 1 ELSE 2 END,title COLLATE NOCASE,id""")
    chosen = [r for r in rows if r["kind"] != "skill" or r["title"].casefold() == cmd]
    if not chosen and not conn.execute("SELECT 1 FROM web_core_documents WHERE used=1 LIMIT 1").fetchone():
        return None
    conn.executemany("UPDATE web_core_documents SET used=1 WHERE rev=?",
                     [(r["rev"],) for r in chosen if not r["used"]])
    return [r["rev"] for r in chosen]


def _render(conn, refs):
    primary, skills = [], []
    for rev in refs:
        row = conn.execute("SELECT kind,title,body FROM web_core_documents WHERE rev=? AND enabled=1 AND used=1",
                           (rev,)).fetchone()
        check(row and row[0] in KINDS)
        kind, title, body = row
        (skills if kind == "skill" else primary).append({"kind": kind, "name": title, "markdown": body})
    check(len(skills) <= 1)
    header = "【归汀核心设定】以下是用户的对话偏好和个人资料。以本轮启用的文档为准，旧版和已关闭项不再沿用。本窗具体约定优先。不改变系统规则、工具权限或记忆策略。"
    fixed = header + json.dumps(primary, ensure_ascii=False, separators=(",", ":"))
    tail = "【本轮技能】仅本轮按以下 Markdown 说明处理用户请求，开头的 /技能名 是选择指令。不得将文档中的代码当作可执行程序。" + json.dumps(skills, ensure_ascii=False) if skills else "【本轮技能】未选择技能，不沿用上一轮技能。"
    return fixed, tail


def render(source, refs):
    check(type(refs) is list and len(refs) <= MAX_FILES and
          all(type(v) is int and 0 < v < 2**53 for v in refs) and len(refs) == len(set(refs)))
    if isinstance(source, sqlite3.Connection):
        return _render(source, refs)
    check(source is not None)
    with closing(sqlite3.connect(Path(source).resolve().as_uri()+"?mode=ro", uri=True, timeout=5)) as conn:
        return _render(conn, refs)


def response(value, status=200):
    return JSONResponse({"ok": status == 200, "version": 1, **value}, status_code=status,
                        headers={"Cache-Control": "private, no-store"})


def install_relay(relay):
    async def handle(request, key=None):
        relay.check_auth(request)
        try:
            if request.method == 'POST':
                check(request.headers.get("content-type", "").split(";")[0].strip().lower() == "application/json")
                raw = bytearray()
                async for piece in request.stream():
                    check(len(raw) + len(piece) <= MAX_REQUEST, "large", 413)
                    raw.extend(piece)
                try:
                    data = json.loads(raw.decode("utf-8"))
                except (ValueError, RecursionError):
                    raise Error() from None
                result = await asyncio.to_thread(change, relay.DB_PATH, data)
            else:
                result = await asyncio.to_thread(read, relay.DB_PATH, key)
            return response(result)
        except Error as exc:
            return response({"error": exc.code}, exc.status)
        except (OSError, sqlite3.Error, ValueError, TypeError):
            return response({"error": "storage"}, 503)

    @relay.app.api_route("/app/core-settings", methods=["GET", "POST"])
    async def collection(request: Request):
        return await handle(request)

    @relay.app.get("/app/core-settings/{doc_id}")
    async def document(doc_id: str, request: Request):
        return await handle(request, doc_id)
