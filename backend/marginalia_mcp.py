"""User-triggered, one-way, unpublished word-list export only. No credentials in the browser."""
from contextlib import closing
import sqlite3

from . import web_mcp_chat as mcp, web_worlds as w
from .web_message_rewrite import reserve
from .web_session_fork import ForkError
from .web_marginalia import word


def available(path):
    catalog = mcp.settings.read(path)
    plugins = [p for p in catalog["plugins"] if mcp.eligible(p)
               and ("maimemo" in (p["name"] + " " + p["serverId"]).lower() or "墨墨" in p["name"])
               and mcp.permissions.included(p, "create_notepad")]
    return catalog["revision"], plugins


def transfer(path, b):
    rev, plugins = available(path)
    if b["op"] == "targets":
        w.keys(b, "op")
        return {"revision": rev, "targets": [{"id": p["id"], "name": p["name"],
                "host": mcp.permissions.target(p)} for p in plugins]}
    w.keys(b, "op", "revision", "plugin", "words", "request", "approved")
    w.check(b["op"] == "export" and b["approved"] is True and w.number(b["revision"]) == rev,
            "changed", 409)
    rid = "margin-mcp-" + w.ident(b["request"])
    plugin = next((p for p in plugins if p["id"] == b["plugin"]), None)
    w.check(plugin, "no_plugin", 409)
    words = b["words"]
    w.check(isinstance(words, list) and 0 < len(words) <= 100)
    args = {"title": "页边集 · 生词", "status": "UNPUBLISHED",
            "content": "#LIST\n" + "\n".join(word(x) for x in words)}
    w.check(mcp.wire.SLOTS.acquire(blocking=False), "busy", 409)
    sent = False
    try:
        auth, version = mcp.credentials.load_for_request(path, plugin, rev)
        discovery = mcp.wire.exchange(plugin, include_schemas=True, **auth)
        tool = next((t for t in discovery["tools"] if t["name"] == "create_notepad"), None)
        w.check(not discovery["truncated"] and tool and mcp.schema_ok(tool["inputSchema"]) and
                mcp.permissions.category(plugin, tool, args) == "write" and
                mcp.Draft202012Validator(tool["inputSchema"], registry=mcp.Registry()).is_valid(args),
                "no_plugin", 409)

        def claim():
            nonlocal sent
            _, now = mcp.credentials.load_for_request(path, plugin, rev)
            w.check(now == version, "changed", 409)
            with closing(sqlite3.connect(path, timeout=5)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                w.check(mcp.settings.result(db)["revision"] == rev, "changed", 409)
                reserve(db, rid)
            sent = True

        result = mcp.wire.exchange(plugin, include_schemas=True, **auth, call=(tool, args), before_call=claim)
        w.check(sent and isinstance(result, dict) and not result.get("isError")
                and (result.get("content") or result.get("structuredContent")), "unknown", 502)
        return {"count": len(words)}
    except ForkError:
        raise w.Error("unknown", 409) from None
    except w.Error:
        raise
    except Exception:
        raise w.Error("unknown" if sent else "no_plugin", 502) from None
    finally:
        mcp.wire.SLOTS.release()
