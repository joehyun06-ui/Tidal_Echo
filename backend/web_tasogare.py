"""Authenticated gateway to one existing Tasogare. Never mirror its book files."""
import asyncio
import base64
import json
import re
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from urllib.parse import parse_qsl, quote

import httpx
from fastapi import Request
from fastapi.responses import JSONResponse, Response
from starlette.exceptions import HTTPException

from . import night_ferry as shared, web_mcp_credentials as credentials, web_relationship
from .web_world_routes import body_of
from .web_worlds import check, keys, Error

ORIGIN = "https://tasogare.ouoalways.com/api"
AUTHOR = "晏川"
AI = (AUTHOR, "克先生")
ID = r"[A-Za-z0-9_-]{1,64}"
MAX = 150 * 1024 * 1024
CHUNK = 640 * 1024
ENDPOINTS = {
    "GET": rf"/(?:books|reading-status|books/{ID}(?:/(?:annotations|vocab|bookmarks|toc|search|pdf|(?:pages|pdf-pages|page-for)/[0-9]{{1,8}}))?)",
    "POST": rf"/books/{ID}/(?:annotations|vocab|bookmarks|reading-ping|bell)",
    "PUT": rf"/books/{ID}/(?:progress|title|vocab/{ID})",
    "DELETE": rf"/books/{ID}(?:/(?:annotations|vocab)/{ID})?",
}


@contextmanager
def session(path, binding=None, job=None):
    with closing(sqlite3.connect(path, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        db.execute("ATTACH DATABASE ? AS dusk", (str(path) + ".tasogare.sqlite3",))
        native = binding and hasattr(binding.store, "generation_path")
        if native:
            db.execute("ATTACH DATABASE ? AS codex", (str(binding.store.generation_path),))
        db.execute("BEGIN IMMEDIATE")
        scope = web_relationship.freeze(db)["relationship_id"]
        if binding:
            from .web_journal import current_input
            turn = current_input(db, binding.sid, binding.mid)
            cur = binding.store.current(db, binding.sid, binding.mid)
            check(turn and turn[0] == binding.frozen and cur and binding.frozen["relationship_id"] == scope,
                  "stale", 409)
            if native:
                check(job and all(cur[k] and cur[k] == job[k] for k in
                                  ("generation_id", "thread_id", "turn_id")), "stale", 409)
            else:
                check(job is None, "stale", 409)
        db.execute("""CREATE TABLE IF NOT EXISTS dusk.account(scope TEXT PRIMARY KEY, token BLOB,
                    rev INTEGER DEFAULT 0, provider TEXT DEFAULT '', sid TEXT DEFAULT '',
                    since TEXT DEFAULT '', attempted TEXT DEFAULT '', result TEXT DEFAULT '')""")
        db.execute("""CREATE TABLE IF NOT EXISTS dusk.receipts(scope TEXT, mid TEXT, fingerprint TEXT,
                    PRIMARY KEY(scope,mid,fingerprint))""")
        db.execute("INSERT OR IGNORE INTO dusk.account(scope) VALUES(?)", (scope,))
        yield db, db.execute("SELECT * FROM dusk.account WHERE scope=?", (scope,)).fetchone()
        db.commit()


def public(row):
    return {"connected": bool(row["token"]), "auto": bool(row["since"]), "rev": row["rev"],
            "provider": row["provider"], "result": row["result"]}


def credential(path, row):
    check(row["token"], "unpaired", 409)
    try:
        value = json.loads(credentials.cipher(path).decrypt(row["token"]))
        check(value["scope"] == row["scope"], "reauth", 409)
        return value["key"]
    except (ValueError, KeyError, credentials.InvalidToken, credentials.settings.SettingsError):
        raise Error("reauth", 409) from None


def current_scope(path, rev):
    with session(path) as (_, row):
        check(type(rev) is int and row["rev"] == rev, "changed", 409)
        return row["scope"]


def state(path, b, verified_scope=None):
    op = b["op"]
    with session(path) as (db, row):
        if op == "status":
            keys(b, "op")
            return public(row)
        scope = row["scope"]
        check(type(b["rev"]) is int and b["rev"] == row["rev"], "changed", 409)
        if op in ("connect", "disconnect"):
            token = None
            if op == "connect":
                check(scope == verified_scope, "changed", 409)
                token = credentials.cipher(path, create=True).encrypt(json.dumps(
                    {"scope": scope, "key": b["key"]}).encode())
            else:
                keys(b, "op", "rev")
            db.execute("""UPDATE dusk.account SET token=?,rev=rev+1,since='',provider='',sid='',result=''
                          WHERE scope=?""", (token, scope))
        elif op == "auto":
            keys(b, "op", "rev", "enabled", "sid", "provider")
            enabled = b["enabled"]
            check(type(enabled) is bool)
            if enabled:
                credential(path, row)
                shared.target(db, b["sid"], b["provider"])
            db.execute("""UPDATE dusk.account SET since=?,provider=?,sid=?,rev=rev+1,result=''
                          WHERE scope=?""", (shared.stamp() if enabled else "", b["provider"] if enabled else "",
                                             b["sid"] if enabled else "", scope))
        else:
            check(op in ("reader", "upload"))
            return (scope, credential(path, row))
        return public(db.execute("SELECT * FROM dusk.account WHERE scope=?", (scope,)).fetchone())


def multipart(name, mode, handle):
    # The original upload parser reads a bare filename as Latin-1. Supply its
    # extended form so a Chinese title survives without a second library write.
    boundary = "tasogare-" + shared.uid()
    ext = name.rsplit(".", 1)[1].lower()
    prefix = (f'--{boundary}\r\nContent-Disposition: form-data; name="mode"\r\n\r\n{mode}\r\n'
              f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="book.{ext}"; '
              f"filename*=UTF-8''{quote(name, safe='')}\r\nContent-Type: application/octet-stream\r\n\r\n").encode()
    suffix = f"\r\n--{boundary}--\r\n".encode()
    size = handle.seek(0, 2)
    handle.seek(0)

    async def stream():
        yield prefix
        while block := await asyncio.to_thread(handle.read, 256 * 1024):
            yield block
        yield suffix

    return {"Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(size + len(prefix) + len(suffix))}, stream()


async def request(key, path, method="GET", body=None, *, upload=None, offset=None):
    """Only call with fixed routes or validated IDs. Never relay cookies, redirects or upstream errors."""
    headers = {"Authorization": "Bearer " + key}
    content = None
    if upload:
        meta, content = multipart(*upload)
        headers.update(meta)
    if offset is not None:
        check(type(offset) is int and 0 <= offset < MAX and path.endswith("/pdf"))
        headers["Range"] = f"bytes={offset}-{offset+2097151}"
    try:
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=135 if upload else 25) as client:
            async with client.stream(method, ORIGIN + path, headers=headers, json=body, content=content) as res:
                check(res.status_code not in (401, 403), "reauth", 409)
                check(res.status_code in (200, 201, 206), "book_unavailable", 422)
                data = bytearray()
                async for chunk in res.aiter_bytes():
                    data.extend(chunk)
                    check(len(data) <= (2097152 if offset is not None else 24*1024*1024), "too_large", 413)
                if offset is not None:
                    if res.status_code == 200:
                        check(not offset and data, "pdf", 502)
                        return bytes(data), len(data)
                    bounds = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", res.headers.get("content-range", ""))
                    check(bounds and int(bounds[1]) == offset and int(bounds[2])+1 == offset+len(data)
                          and data and offset + len(data) <= int(bounds[3]) <= MAX, "pdf", 502)
                    return bytes(data), int(bounds[3])
                check("application/json" in res.headers.get("content-type", ""), "upstream", 502)
                return json.loads(data)
    except Error:
        raise
    except (httpx.HTTPError, OSError, ValueError, RecursionError):
        raise Error("upstream", 502) from None


async def reader(key, b):
    keys(b, "op", "rev", "method", "path", "body", "offset")
    method, url, body = b["method"], b["path"], b["body"]
    check(isinstance(url, str) and len(url) <= 4096 and isinstance(method, str))
    path, _, query = url.partition("?")
    check(method in ENDPOINTS and re.fullmatch(ENDPOINTS[method], path))
    if query or path.endswith("/search"):
        pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=True, max_num_fields=1)
        check(path.endswith("/search") and len(pairs) == 1 and pairs[0][0] == "q" and len(pairs[0][1]) <= 512)
        url = path + "?" + str(httpx.QueryParams(pairs))
    if method in ("GET", "DELETE"):
        check(body is None)
    else:
        check(isinstance(body, dict) and "author" not in body)
    check((b["offset"] is not None) == path.endswith("/pdf"))
    return await request(key, url, method, body, offset=b["offset"])


class Transfers:
    """Bounded relay-local, unlinked temporary files. No persistent upload or client-chosen path."""
    def __init__(self):
        self.pending = {}

    def drop(self, uid):
        item = self.pending.pop(uid, None)
        if item:
            item[-1].close()

    async def send(self, scope, key, b):
        keys(b, "op", "rev", "name", "mode", "size", "upload", "offset", "chunk")
        name, mode, size, offset = b["name"], b["mode"], b["size"], b["offset"]
        check(isinstance(name, str) and re.fullmatch(r'[^"\\/\x00-\x1f]{1,250}\.(?:epub|pdf|txt)', name, re.I))
        check(mode == "reflow" or (mode == "fidelity" and name.lower().endswith(".pdf")))
        check(type(size) is int and 0 < size <= MAX and type(offset) is int and 0 <= offset < size)
        data = base64.b64decode(b["chunk"], validate=True)
        check(len(data) == min(CHUNK, size-offset))
        uid, identity = b["upload"], (scope, b["rev"], name, mode, size)
        if not offset:
            check(uid == "" and len(self.pending) < 3, "busy", 409)
            uid = shared.uid()
            self.pending[uid] = (identity, tempfile.TemporaryFile())
            asyncio.get_running_loop().call_later(1800, self.drop, uid)
        check(uid in self.pending and self.pending[uid][0] == identity, "expired", 409)
        handle = self.pending[uid][-1]
        check(handle.tell() == offset, "expired", 409)
        handle.write(data)
        if handle.tell() < size:
            return {"upload": uid, "offset": handle.tell()}
        self.pending.pop(uid)
        with handle:
            return await request(key, "/upload-book", "POST", upload=(name, mode, handle))


def install_relay(relay):
    transfers = Transfers()

    @relay.app.post("/app/tasogare")
    async def route(request_in: Request):
        def reply(data, code=200):
            return JSONResponse({"ok": code == 200, "contract_version": 1, **data},
                                status_code=code, headers=shared.HEADERS)
        try:
            check(request_in.headers.get("authorization", "").startswith("Bearer "), "unauthorized", 401)
            relay.check_auth(request_in)
            check(not request_in.query_params and
                  request_in.headers.get("content-type", "").split(";")[0] == "application/json")
            b = await body_of(request_in, 910000)
            path, op = relay.DB_PATH, b["op"]
            if op == "connect":
                keys(b, "op", "key", "rev")
                check(isinstance(b["key"], str) and re.fullmatch(r"[!-~]{1,2048}", b["key"]) and "://" not in b["key"])
                scope = await asyncio.to_thread(current_scope, path, b["rev"])
                check(isinstance(await request(b["key"], "/books"), list), "upstream", 502)
                return reply(await asyncio.to_thread(state, path, b, scope))
            data = await asyncio.to_thread(state, path, b)
            if op in ("reader", "upload"):
                scope, key = data
                result = await reader(key, b) if op == "reader" else await transfers.send(scope, key, b)
                if isinstance(result, tuple):
                    return Response(result[0], media_type="application/pdf",
                                    headers={**shared.HEADERS, "X-Book-Size": str(result[1])})
                return reply({"data": result})
            return reply(data)
        except Error as exc:
            return reply({"error": exc.code}, exc.status)
        except HTTPException as exc:
            return reply({"error": "unauthorized"}, exc.status_code)
        except (ValueError, KeyError, TypeError, OverflowError, shared.ctx.ContextError):
            return reply({"error": "invalid"}, 400)
        except (OSError, sqlite3.Error, credentials.settings.SettingsError):
            return reply({"error": "storage"}, 503)
