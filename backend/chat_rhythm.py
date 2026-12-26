"""Conversation-local pacing. Unsent input is represented by short-lived enums only."""

import hashlib
import os
import re
import sqlite3
import time
from contextlib import closing

from . import web_handoff as windows
from .web_worlds import check, keys, number

OPTIONS = ("split", "burst", "hesitation")
BUCKETS = ("一小句", "一句话", "挺长一段")
REASONS = {"clear": "后来清空了", "idle": "后来停下了", "leave": "后来离开了页面"}
WAIT = 40
LIMIT = 600


def state(db, sid):
    v = {"split": False, "burst": False, "hesitation": False, "rev": 0}
    if sid and windows.exists(db, "gt_rhythm"):
        row = db.execute(
            "SELECT split,burst,hesitation,rev FROM gt_rhythm WHERE sid=?", (sid,)
        ).fetchone()
        if row:
            v.update({key: bool(row[i]) for i, key in enumerate(OPTIONS)}, rev=row[3])
    return v


def change(db, sid, q):
    keys(q, "sid", "op", "value", "rev")
    v = state(db, sid)
    check(q["op"] in OPTIONS and type(q["value"]) is bool)
    check(number(q["rev"]) == v["rev"], "changed", 409)
    v[q["op"]] = q["value"]
    db.execute("""CREATE TABLE IF NOT EXISTS gt_rhythm(sid TEXT PRIMARY KEY,
               split INTEGER,burst INTEGER,hesitation INTEGER,rev INTEGER)""")
    db.execute(
        "INSERT OR REPLACE INTO gt_rhythm VALUES(?,?,?,?,?)",
        (sid, v["split"], v["burst"], v["hesitation"], v["rev"] + 1),
    )
    cancel(db, sid)


# Only interpret the delimiter outside verbatim spans, fenced blocks and images.
TOKEN = re.compile(
    r"(?ms)(?:^|(?<=\|\|\|)) {0,3}(?P<fence>`{3,}|~{3,})[^\n]*\n.*?(?:^ {0,3}(?P=fence)[ \t]*(?=$|\|\|\|)|\Z)"
    r"|(?P<tick>`+).*?(?P=tick)|!\[[^\]\n]*\]\([^\n)]*\)|\\\|\|\||\|\|\|"
)
BLOCK = re.compile(
    r"`|~~~|!\[|\[sticker:|<img\b|https?://|^ {0,3}(?:#{1,6}\s|>|[-*+]\s|\d+\.\s|\|)|\n\n",
    re.MULTILINE,
)


def paragraphs(text):
    from .chat_choices import expressive

    start = 0
    pieces = []
    for match in TOKEN.finditer(text):
        if match[0] == "|||":
            pieces.append(text[start : match.start()])
            start = match.end()
    if not pieces:
        return [text]
    pieces.append(text[start:])
    result = []
    simple = False
    for piece in pieces:
        line = piece.strip()
        if not line:
            continue
        plain = not BLOCK.search(line) and not (len(line) <= 26 and expressive(line))
        if plain and simple and len(result[-1].replace("\n", "")) + len(line) <= 26:
            result[-1] += "\n" + line
        else:
            result.append(line)
        simple = plain
    return result or [text]


def format_reply(db, sid, source, meta, text):
    if (
        "|||" not in text
        or meta.get("finish_reason") != "completed"
        or source.get("attachments")
        or source.get("_call")
        or source.get("handoff")
        or not windows.ordinary(source)
        or not state(db, sid)["split"]
    ):
        return text
    parts = paragraphs(text)
    result = "\n\n".join(parts)
    if (
        result != text
        and meta.get("provider") == "codex"
        and not meta.get("sticker_input_sha256")
    ):
        meta["rhythm_input_sha256"] = hashlib.sha256(text.encode()).hexdigest()
    # Preserve one canonical text, message id, version, and selection surface.
    if 1 < len(parts) <= 64:
        meta["chat_parts"] = [len(p) for p in parts]
    return result


def cancel(db, sid):
    if windows.exists(db, "gt_input_signal"):
        db.execute("DELETE FROM gt_input_signal WHERE sid=?", (sid,))


def latest(db, sid):
    row = db.execute(
        """SELECT id FROM messages WHERE kind IN ('user','reply','voice')
        AND json_extract(meta,'$.api_session')=? AND json_extract(meta,'$.web_deleted') IS NULL
        ORDER BY id DESC LIMIT 1""",
        (sid,),
    ).fetchone()
    return row[0] if row else 0


def destination(db):
    from .codex_wake import effective_selection
    from .wake_attention import api_sid

    p = effective_selection(db)
    if os.getenv("AUTONOMOUS_WAKE_ENABLED") != "true" or p["mode"] == "paused":
        return None, None
    return p["sid"] or api_sid(db), p["rev"]


def signal(db, sid, q):
    from .chat_choices import state as choices

    keys(q, "op", "sid", "rev", "stamp", "anchor", "kind", "size")
    stamp, anchor = number(q["stamp"]), number(q["anchor"])
    kind, size = q["kind"], q["size"]
    check(
        isinstance(kind, str)
        and (
            kind in REASONS
            and size in BUCKETS
            or kind in ("typing", "cancel")
            and size == ""
        )
    )
    v = state(db, sid)
    check(v["hesitation"] and v["rev"] == number(q["rev"]), "changed", 409)
    now = time.time()
    target, version = destination(db)
    if (
        target != sid
        or choices(db, sid)["muted"]
        or not anchor
        or anchor != latest(db, sid)
    ):
        return {"ok": False}
    # A cancellation tombstone also rejects out-of-order keepalive requests.
    db.execute("""CREATE TABLE IF NOT EXISTS gt_input_signal(sid TEXT PRIMARY KEY,
        stamp INTEGER,anchor INTEGER,version INTEGER,kind TEXT,size TEXT,due REAL,expires REAL)""")
    db.execute(
        """INSERT INTO gt_input_signal VALUES(?,?,?,?,?,?,?,?)
        ON CONFLICT(sid) DO UPDATE SET stamp=excluded.stamp,anchor=excluded.anchor,
        version=excluded.version,kind=excluded.kind,size=excluded.size,due=excluded.due,expires=excluded.expires
        WHERE excluded.stamp>gt_input_signal.stamp""",
        (sid, stamp, anchor, version, kind, size, now + WAIT, now + 130),
    )
    return {"ok": True}


def active(db, sid, now):
    if not sid or not windows.exists(db, "gt_input_signal"):
        return
    row = db.execute(
        """SELECT stamp,anchor,version,kind,size,due FROM gt_input_signal
        WHERE sid=? AND kind!='cancel' AND expires>?""",
        (sid, now),
    ).fetchone()
    if (
        row
        and state(db, sid)["hesitation"]
        and windows.selected(db, sid)
        and row[1] == latest(db, sid)
    ):
        return row


def poll(path, now, run):
    """True advances the usual wake, False lets it run normally, None defers while typing."""
    from . import chat_choices, wake_attention

    if not path or not os.path.isfile(path):
        return False
    with closing(sqlite3.connect(path, timeout=1)) as db, db:
        db.row_factory = sqlite3.Row
        if (
            not windows.exists(db, "gt_input_signal")
            or not db.execute("SELECT 1 FROM gt_input_signal").fetchone()
        ):
            return False
        if db.execute(
            "SELECT 1 FROM gt_input_signal WHERE expires<=?", (now,)
        ).fetchone():
            db.execute("DELETE FROM gt_input_signal WHERE expires<=?", (now,))
            db.commit()
        sid, version = destination(db)
        row = active(db, sid, now)
        if not row or row[2] != version or chat_choices.state(db, sid)["muted"]:
            return False
        if row[3] == "typing" or now < row[5] or wake_attention.foreground(path):
            return None
        db.execute("BEGIN IMMEDIATE")
        fresh = active(db, sid, now)
        if not fresh or tuple(fresh) != tuple(row) or destination(db) != (sid, version):
            return None
        db.execute("""CREATE TABLE IF NOT EXISTS gt_input_runs(
                    run TEXT PRIMARY KEY,sid TEXT,stamp INTEGER,started REAL)""")
        # Throttle across windows, devices, workers and restarts. Never queue for later.
        if db.execute(
            "SELECT 1 FROM gt_input_runs WHERE started>?", (now - LIMIT,)
        ).fetchone():
            return False
        db.execute("DELETE FROM gt_input_runs WHERE started<=?", (now - 86400,))
        db.execute("INSERT INTO gt_input_runs VALUES(?,?,?,?)", (run, sid, row[0], now))
        return True


def valid(db, sid, run):
    """Revalidate both on the worker and in the final delivery transaction."""
    now = time.time()
    row = active(db, sid, now)
    claim = None
    if windows.exists(db, "gt_input_runs"):
        claim = db.execute(
            "SELECT sid,stamp,started FROM gt_input_runs WHERE run=?", (run,)
        ).fetchone()
    if claim:
        return bool(
            row
            and claim[0] == sid
            and claim[1] == row[0]
            and claim[2] + 90 > now
            and row[3] in REASONS
            and now >= row[5]
        )
    return not row or (row[3] != "typing" and now >= row[5])


def hint(path, sid, run):
    if not path or not os.path.isfile(path):
        return ""
    with closing(sqlite3.connect(path, timeout=1)) as db:
        db.row_factory = sqlite3.Row
        if (
            not windows.exists(db, "gt_input_runs")
            or not db.execute(
                "SELECT 1 FROM gt_input_runs WHERE sid=? AND run=?", (sid, run)
            ).fetchone()
        ):
            return ""
        row = active(db, sid, time.time())
        if row and valid(db, sid, run) and destination(db) == (sid, row[2]):
            return (
                f"对方刚刚打了{row[4]}，{REASONS[row[3]]}，没有发出。你不知道具体内容。"
                "若联系，轻轻接住就好，让对方知道愿意说时可以慢慢说。别提输入、删除或离开，"
                "不猜内容、动机或情绪，不追问，不当作已读不回，不写进记录、字条或工具参数。"
            )
    return ""


def current(path, sid, run):
    with closing(sqlite3.connect(path, timeout=1)) as db:
        return valid(db, sid, run)
