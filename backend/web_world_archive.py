"""One immutable Notion child page per (AU, text version, world revision)."""
import json
import os
from uuid import UUID

import httpx

from . import web_worlds as worlds


def settings():
    key = os.environ.get("GUITING_AU_NOTION_TOKEN", "").strip()
    parent = os.environ.get("GUITING_AU_NOTION_PARENT_ID", "")
    try:
        return (key, str(UUID(parent))) if key and key.isascii() and key.isprintable() else None
    except ValueError:
        return None


def blocks(text):
    # Plain rich text prevents page mentions, links or markdown embedded in a story
    # from becoming instructions. Split on code points, counting UTF-16 units.
    result = []
    start = units = 0
    for i, ch in enumerate(text):
        size = 2 if ord(ch) > 65535 else 1
        if units + size > 1800:
            result.append(text[start:i])
            start, units = i, 0
        units += size
    if text[start:]:
        result.append(text[start:])
    return [{"object": "block", "type": "paragraph",
             "paragraph": {"rich_text": [{"type": "text", "text": {"content": chunk}}]}}
            for chunk in result]


def payload(value, parent):
    n = value["n"]
    tag = "V" + str(n) if n else "世界书"
    heading = value["title"] + " · " + tag + " · 设定 " + str(value["rev"])
    sections = ["归汀 AU · " + value["id"] + " · " + tag + " · 设定 " + str(value["rev"])]
    sections.extend(name + "\n" + value["fields"][k] for k, name in worlds.FIELDS.items() if value["fields"][k])
    if n:
        item = value["versions"][n-1]
        sections.append(item["title"] + (" · 源自 V" + str(item["parent"]) if item["parent"] else ""))
        sections.append(value["text"])
    data = {"parent": {"type": "page_id", "page_id": parent},
            "properties": {"title": {"type": "title", "title": [{"type": "text", "text": {"content": heading}}]}},
            "children": blocks("\n\n".join(sections))}
    raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
    worlds.check(len(data["children"]) <= 100 and len(raw) < 480000, "draft_limit")
    return raw


def archive(path, wid, body, *, transport=None):
    worlds.keys(body, "n", "rev", "destination")
    worlds.check(body["destination"] == "notion")
    n, rev = worlds.number(body["n"]), worlds.number(body["rev"])
    config = settings()
    key = (wid, n, rev)
    with worlds.db(path) as c:
        value = worlds.detail(c, wid, n)
        worlds.expect_rev(value, body)
        previous = c.execute("SELECT status FROM web_au_exports WHERE wid=? AND n=? AND rev=?", key).fetchone()
        if previous and previous[0] in ("saved", "pending", "unknown"):
            return value
        if not config:
            c.execute("INSERT OR REPLACE INTO web_au_exports VALUES(?,?,?,?,?,?)", (*key, "unconfigured", "", worlds.now()))
            return worlds.detail(c, wid, n)
        token, parent = config
        data = payload(value, parent)
        c.execute("INSERT OR REPLACE INTO web_au_exports VALUES(?,?,?,?,?,?)", (*key, "pending", "", worlds.now()))
    # Do not replay a write whose result was lost. Keep the local receipt even on
    # cancellation or a crash between the request and receipt persistence.
    status, page = "unknown", ""
    try:
        with httpx.Client(timeout=12, follow_redirects=False, trust_env=False, transport=transport) as client:
            res = client.post("https://api.notion.com/v1/pages", content=data, headers={
                "Authorization": "Bearer " + token, "Notion-Version": "2026-12-01", "Content-Type": "application/json"})
        if 200 <= res.status_code < 300:
            obj = res.json()
            if (obj.get("object") == "page" and UUID(obj["parent"]["page_id"]) == UUID(parent)
                    and UUID(obj["id"]).int):
                page = "https://www.notion.so/" + UUID(obj["id"]).hex
                status = "saved"
        elif res.status_code in (400, 401, 403, 404, 409, 429):
            status = "rejected"
    except (httpx.HTTPError, OSError, TypeError, AttributeError, ValueError, KeyError):
        pass
    with worlds.db(path) as c:
        c.execute("""UPDATE web_au_exports SET status=?,page=? WHERE wid=? AND n=? AND rev=?
            AND status='pending'""", (status, page, *key))
        return worlds.detail(c, wid, n)
