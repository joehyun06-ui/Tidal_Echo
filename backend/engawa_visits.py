"""Short entries for the seven read tools without a native Engawa reading record.

Keep these in the same capped, locked store as the four upstream record kinds.
The remember switch, expiry and deleting reads.json therefore cover everything.
Never persist a prompt, a session identifier, a URL from a listing or a tool payload.
"""

from __future__ import annotations

import os
import secrets

BROWSE = frozenset(
    {
        "shelf",
        "shelf_suggest",
        "rss_read",
        "hobby_corner",
        "sky_tonight",
        "arxiv_new",
        "on_this_day",
    }
)
PHASES = dict(
    zip(
        (
            "New Moon",
            "Waxing Crescent",
            "First Quarter",
            "Waxing Gibbous",
            "Full Moon",
            "Waning Gibbous",
            "Last Quarter",
            "Waning Crescent",
        ),
        ("新月", "蛾眉月", "上弦月", "盈凸月", "满月", "亏凸月", "下弦月", "残月"),
        strict=True,
    )
)
TAGS = {
    "architecture": "建筑",
    "longform": "长文",
    "wonder": "奇闻",
    "science": "科学",
    "ocean": "海洋",
    "hobby": "爱好",
}


def remember():
    from .vendor.engawa_mcp.config import remember_reads_from_env

    return remember_reads_from_env(os.getenv("ENGAWA_REMEMBER_READS"))


def clean(value, limit=180):
    if not isinstance(value, str):
        return ""
    return " ".join(value.encode("utf-8", "replace").decode().split())[:limit]


def _describe(action, args, data):
    if action == "sky_tonight":
        phase = PHASES.get(data.get("moon_phase"), "")
        return phase or "今夜的月相", []
    if action == "on_this_day":
        events = data.get("events", [])
        return "历史上的今天", [
            (str(e["year"]) + " 年 · " if type(e.get("year")) is int else "") + clean(e.get("text"))
            for e in events
            if e.get("text")
        ]
    if action == "arxiv_new":
        return "arXiv · " + args["category"], [p.get("title") for p in data.get("papers", [])]
    if action == "hobby_corner":
        return "爱好角", [
            item.get("title")
            for row in data.get("hobbies", [])
            if row.get("ok")
            for item in row.get("items", [])
        ]
    rows = data.get("entries", [])
    if action == "rss_read":
        return clean(data.get("feed_title")) or args["feed_url"], [x.get("title") for x in rows]
    label = "书架目录" if action == "shelf" else "推荐书架"
    tag = TAGS.get(args.get("tag"))
    return label + (" · " + tag if tag else ""), [x.get("title") or x.get("name") for x in rows]


def record(folder, action, args, data, *, waking=False):
    if action not in BROWSE or not remember() or data.get("ok") is not True:
        return
    title, rows = _describe(action, args, data)
    return write(
        folder,
        action,
        title,
        rows,
        data.get("truncated") is True,
        topic=args.get("feed_url") or args.get("category") or title,
        waking=waking,
    )


def write(folder, action, title, rows, partial, *, topic, waking, site=""):
    if not remember():
        return None
    from .vendor.engawa_mcp import reads, store

    titles = [value for x in rows if (value := clean(x))]
    entry = {
        "kind": action,
        "title": clean(title),
        "headlines": titles[:5],
        "partial": len(titles) > 5 or partial,
        "tide": True,
        "topic": clean(topic, 120),
        "site": site,
        "wake": bool(waking),
    }
    target = folder / "reads.json"
    if target.is_symlink():
        return
    journal = store.CappedStore(target, reads.MAX_ITEMS, reads.MAX_AGE_DAYS)
    key = "visit:" + secrets.token_hex(12)
    journal.put(key, entry)
    return key
