"""Optional event receipts for the private room. Never used to construct prompts."""
import asyncio
import json
import os
import sqlite3
import time
from contextlib import closing, suppress
from pathlib import Path

from fastapi import Request
from . import web_private_room as room
from .web_worlds import check, keys, number
from .web_world_routes import body_of, run
from .web_mcp_credentials import cipher

TITLES = {
    "x_feed": "逛了 X 首页", "xhs_feed": "逛了小红书", "x_read": "读了 X 帖子",
    "xhs_read": "读了小红书笔记", "x_search": "在 X 看了一个话题", "xhs_search": "在小红书看了一个话题",
    "sky_tonight": "看了今夜的天空", "daily_art": "看了今日馆藏", "daily_poem": "读了今日诗词",
    "apod": "翻了天文图", "on_this_day": "读了历史上的今天", "arxiv_new": "翻了新论文目录",
    "hobby_corner": "翻了兴趣栏", "rss_read": "浏览了订阅", "web_read": "读了网页",
    "shelf": "翻了书架", "shelf_suggest": "看了书架推荐", "shelf_add": "收藏了订阅源",
    "shelf_remove": "移除了订阅源", "hobby_add": "记下了新兴趣", "hobby_remove": "移除了兴趣",
    "bubble": "珍藏了一颗泡泡", "comment": "回复了泡泡留言", "preface": "给泡泡写了前情",
    "note": "在信箱里留了东西", "return": "回来接着聊了",
}
LIMIT = 300


def exists(db, table):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()


def surf(db, data=None):
    rev, enabled = 0, 0
    if exists(db, "gt_surf"):
        rev, enabled = db.execute("SELECT rev,enabled FROM gt_surf WHERE singleton=1").fetchone()
    if data is not None:
        keys(data, "surf", "surf_rev")
        check(type(data["surf"]) is bool)
        check(number(data["surf_rev"]) == rev, "changed", 409)
        rev, enabled = rev + 1, data["surf"]
        db.execute("CREATE TABLE IF NOT EXISTS gt_surf(singleton INTEGER PRIMARY KEY CHECK(singleton=1), rev INTEGER, enabled INTEGER)")
        db.execute("INSERT OR REPLACE INTO gt_surf VALUES(1,?,?)", (rev, enabled))
    return dict(surf=bool(enabled), surf_rev=rev)


def grant(path):
    """An interrupted or re-enabled grant cannot resume an older wake."""
    try:
        with closing(sqlite3.connect(path, timeout=1)) as db:
            value = surf(db)
            return value["surf_rev"] if value["surf"] else None
    except (sqlite3.Error, OSError):
        return None


def ensure(db, scope):
    db.execute("CREATE TABLE IF NOT EXISTS gt_day_mode(scope TEXT PRIMARY KEY, enabled INTEGER, rev INTEGER)")
    db.execute("INSERT OR IGNORE INTO gt_day_mode VALUES(?,0,0)", (scope,))
    db.execute("""CREATE TABLE IF NOT EXISTS gt_day_events(
        id INTEGER PRIMARY KEY, scope TEXT NOT NULL, sealed BLOB NOT NULL)""")


def stop(db, scope, clear=False):
    if exists(db, "gt_day_mode"):
        db.execute("UPDATE gt_day_mode SET enabled=0,rev=rev+1 WHERE scope=?", (scope,))
        if clear:
            db.execute("DELETE FROM gt_day_events WHERE scope=?", (scope,))


def key(path, db):
    return cipher(str(path)+".day-events", create=not db.execute("SELECT 1 FROM gt_day_events LIMIT 1").fetchone())


def receipt(db, path, action, detail="", wake=False):
    # A journal failure must never roll back a successful chat action.
    with suppress(Exception):
        if not exists(db, "gt_day_mode") or action not in TITLES:
            return
        scope = room.rel.read(db)["relationship_id"]
        row = db.execute("""SELECT 1 FROM gt_day_mode m JOIN web_private_room r USING(scope)
                          WHERE scope=? AND m.enabled=1 AND r.enabled=1""", (scope,)).fetchone()
        if not row:
            return
        event = [scope, int(time.time()), action, " ".join(detail.split())[:110], bool(wake)]
        secret = key(path, db).encrypt(json.dumps(event, ensure_ascii=False).encode())
        db.execute("INSERT INTO gt_day_events(scope,sealed) VALUES(?,?)", (scope, secret))
        db.execute("""DELETE FROM gt_day_events WHERE scope=? AND id NOT IN
                   (SELECT id FROM gt_day_events WHERE scope=? ORDER BY id DESC LIMIT ?)""", (scope, scope, LIMIT))


def visited(action, data, wake, path=None):
    if data.get("ok") is not True or action not in TITLES:
        return
    if action.endswith(("_add", "_remove")) and data.get("saved") is not True:
        return
    path = path or os.environ.get("RELAY_DB")
    if not path or not Path(path).is_file():
        return
    # Only public reading labels, never request arguments, URLs, private speech or a page body.
    detail = ""
    if action in ("web_read", "daily_art", "daily_poem", "apod", "rss_read"):
        label = data.get("feed_title" if action == "rss_read" else "title")
        if isinstance(label, str) and "://" not in label:
            detail = label
    with room.transaction(path) as db:
        receipt(db, path, action, detail, wake)


def manage(path, data):
    with room.transaction(path) as db:
        scope = room.ensure(db)
        check(room.room(db, scope)["enabled"] and data.get("scope") == scope, "changed", 409)
        ensure(db, scope)
        op = data.get("op")
        if op == "list":
            keys(data, "scope", "op")
        else:
            keys(data, "scope", "op", "rev")
            check(op in ("start", "stop", "clear"))
            cur = db.execute("UPDATE gt_day_mode SET enabled=?,rev=rev+1 WHERE scope=? AND rev=?",
                             (op == "start", scope, number(data["rev"])))
            check(cur.rowcount == 1, "changed", 409)
            if op == "clear":
                db.execute("DELETE FROM gt_day_events WHERE scope=?", (scope,))
        enabled, rev = db.execute("SELECT enabled,rev FROM gt_day_mode WHERE scope=?", (scope,)).fetchone()
        entries = []
        rows = db.execute("SELECT sealed FROM gt_day_events WHERE scope=? ORDER BY id DESC LIMIT ?", (scope, LIMIT)).fetchall()
        if rows:
            try:
                k = key(path, db)
                for row in rows:
                    owner, at, action, detail, wake = json.loads(k.decrypt(row[0]))
                    check(owner == scope)
                    entries.append(dict(at=at, event=TITLES[action], detail=detail, wake=wake))
            except Exception:
                check(False, "storage", 503)
        return dict(enabled=bool(enabled), rev=rev, entries=entries)


def install(relay):
    @relay.app.post("/app/private-room/day")
    async def journal(request: Request):
        async def action():
            check(request.headers.get("authorization", "").startswith("Bearer "), "unauthorized", 401)
            relay.check_auth(request)
            check(not request.query_params and request.headers.get("content-type", "").split(";")[0] == "application/json")
            return await asyncio.to_thread(manage, relay.DB_PATH, await body_of(request, 1024))
        return await run(action)
