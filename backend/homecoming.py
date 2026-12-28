"""Per-subscription home invitations. Opaque handles, no reply text or URLs in tickets."""

import asyncio
import hashlib
import json
import re
import secrets
import sqlite3
import time

from fastapi import HTTPException

DELAY = 8
LIFETIME = 86400
NAME = "guiting_homecall"


def installed(db):
    return bool(
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='gt_home_device'"
        ).fetchone()
    )


def schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS gt_home_device(
        device TEXT PRIMARY KEY, quiet INTEGER NOT NULL, changed INTEGER NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS gt_home_pass(
        stamp TEXT PRIMARY KEY, device TEXT NOT NULL, sid TEXT NOT NULL, mid INTEGER NOT NULL,
        kind TEXT NOT NULL, created INTEGER NOT NULL, arrived INTEGER, state TEXT NOT NULL,
        FOREIGN KEY(device) REFERENCES gt_home_device(device) ON DELETE CASCADE)""")
    db.execute("""CREATE TABLE IF NOT EXISTS gt_home_request(
        sid TEXT NOT NULL, prompt INTEGER NOT NULL, device TEXT NOT NULL, created INTEGER NOT NULL,
        PRIMARY KEY(sid,prompt,device), FOREIGN KEY(device) REFERENCES gt_home_device(device) ON DELETE CASCADE)""")


def cleanup(db, now):
    db.execute("DELETE FROM gt_home_pass WHERE created<=?", (now - LIFETIME,))
    db.execute("DELETE FROM gt_home_request WHERE created<=?", (now - 900,))


def forget(db, device):
    if installed(db):
        db.execute("DELETE FROM gt_home_pass WHERE device=?", (device,))
        db.execute("DELETE FROM gt_home_request WHERE device=?", (device,))
        db.execute("DELETE FROM gt_home_device WHERE device=?", (device,))


def silent(quiet, now):
    # Match the household clock, independent of the hosting region.
    return bool(quiet and ((now // 3600 + 8) % 24 not in range(8, 23)))


def requested(db, message):
    meta = message.get("meta") or {}
    sid, prompt = meta.get("api_session"), str(meta.get("reply_to", ""))
    if (
        not installed(db)
        or not isinstance(sid, str)
        or not re.fullmatch(r"[1-9][0-9]{0,15}", prompt)
        or meta.get("channel") != "web"
        or meta.get("source") not in ("api_generation", "codex_generation")
        or meta.get("finish_reason") != "completed"
    ):
        return set()
    return {
        r[0]
        for r in db.execute(
            "SELECT device FROM gt_home_request WHERE sid=? AND prompt=? AND created>?",
            (sid, int(prompt), int(time.time()) - 900),
        )
    }


def fingerprint(ticket):
    return hashlib.sha256(ticket.encode()).hexdigest()


def record(db, device, sid, mid, kind, now):
    ticket = secrets.token_hex(16)
    db.execute(
        "INSERT INTO gt_home_pass VALUES(?,?,?,?,?,?,NULL,'pending')",
        (fingerprint(ticket), device, sid, mid, kind, now),
    )
    return ticket


def present(db, sid, mid):
    return (
        db.execute(
            """SELECT 1 FROM messages WHERE id=? AND direction='out' AND kind='reply'
        AND json_extract(meta,'$.api_session')=? AND json_extract(meta,'$.web_deleted') IS NULL""",
            (mid, sid),
        ).fetchone()
        is not None
    )


def envelope(db, device, data, message, explicit=False):
    """Upgrade the existing notification in place, never send a second copy."""
    if not installed(db):
        return None if explicit else data
    pref = db.execute(
        "SELECT quiet FROM gt_home_device WHERE device=?", (device,)
    ).fetchone()
    if not pref:
        return None if explicit else data
    meta = message.get("meta") or {}
    sid, mid = meta.get("api_session"), message.get("id")
    if (
        not isinstance(sid, str)
        or not sid
        or len(sid) > 160
        or meta.get("channel") == "telegram"
        or meta.get("web_deleted")
        or meta.get("version_copy")
        or meta.get("private_inline")
    ):
        return None if explicit else data
    now = int(time.time())
    wake = meta.get("autonomous") is True and meta.get("source") == "autonomous_wake"
    if wake and silent(pref[0], now):
        return None
    if not present(db, sid, mid):
        return None
    if explicit and device not in requested(db, message):
        return None
    cleanup(db, now)
    kind = "invite" if wake or explicit else "reply"
    ticket = record(db, device, sid, mid, kind, now)
    return json.dumps(
        {**json.loads(data), "home": ticket, "kind": kind},
        ensure_ascii=False,
        separators=(",", ":"),
    )


def require(ok, status=400):
    if not ok:
        raise HTTPException(status, "home_unavailable")


def exchange(db, device, body):
    op = body.get("op")
    now = int(time.time())
    if op == "configure":
        require(
            set(body) == {"op", "device", "enabled", "quiet"}
            and type(body["enabled"]) is bool
            and type(body["quiet"]) is bool
        )
        if not body["enabled"]:
            forget(db, device)
            return {"enabled": False, "quiet": False}
        schema(db)
        cleanup(db, now)
        db.execute(
            """INSERT INTO gt_home_device VALUES(?,?,?)
           ON CONFLICT(device) DO UPDATE SET quiet=excluded.quiet,changed=excluded.changed""",
            (device, int(body["quiet"]), now),
        )
        return {"enabled": True, "quiet": body["quiet"]}
    require(installed(db), 410)
    pref = db.execute(
        "SELECT quiet FROM gt_home_device WHERE device=?", (device,)
    ).fetchone()
    require(pref, 410)
    cleanup(db, now)
    if op == "trial":
        sid = body.get("sid")
        require(
            set(body) == {"op", "device", "sid"}
            and isinstance(sid, str)
            and 0 < len(sid) <= 160
        )
        require(
            db.execute(
                """SELECT 1 FROM messages WHERE json_extract(meta,'$.api_session')=?
                  AND json_extract(meta,'$.web_deleted') IS NULL LIMIT 1""",
                (sid,),
            ).fetchone(),
            404,
        )
        require(
            not db.execute(
                """SELECT 1 FROM gt_home_pass WHERE device=? AND kind='trial'
                    AND created>?""",
                (device, now - 15),
            ).fetchone(),
            429,
        )
        return {"ticket": record(db, device, sid, 0, "trial", now)}
    if op == "state":
        require(set(body) == {"op", "device"})
        last = db.execute(
            """SELECT state,arrived,created FROM gt_home_pass WHERE device=?
                  AND kind='trial' ORDER BY created DESC LIMIT 1""",
            (device,),
        ).fetchone()
        return {
            "enabled": True,
            "quiet": bool(pref[0]),
            "trial": (
                "arrived"
                if last[1]
                else "expired"
                if last[2] <= now - 600
                else "failed"
                if last[0] == "pending" and last[2] < now - 30
                else last[0]
            )
            if last
            else "none",
        }
    ticket = body.get("ticket")
    require(
        op in ("resolve", "arrive")
        and set(body) == {"op", "device", "ticket"}
        and isinstance(ticket, str)
        and re.fullmatch("[0-9a-f]{32}", ticket)
    )
    stamp = fingerprint(ticket)
    row = db.execute(
        """SELECT sid,mid,kind,created,arrived,state FROM gt_home_pass
                        WHERE stamp=? AND device=?""",
        (stamp, device),
    ).fetchone()
    require(row and row[5] != "failed", 410)
    sid, mid, kind, created, arrived, _ = row
    require(now - created < (600 if kind == "trial" else LIFETIME), 410)
    require(not mid or present(db, sid, mid), 410)
    if op == "resolve":
        require(not arrived, 410)
        if kind == "reply":
            # Plain reply notifications navigate once and never collect receipts.
            db.execute(
                "DELETE FROM gt_home_pass WHERE stamp=? AND device=?", (stamp, device)
            )
        return {"sid": sid, "mid": mid, "kind": kind}
    require(kind in ("invite", "trial"), 410)
    # Only the caller's own invitation is acknowledged. No chat message or wake.
    if not arrived:
        db.execute(
            "UPDATE gt_home_pass SET arrived=? WHERE stamp=? AND device=? AND arrived IS NULL",
            (now, stamp, device),
        )
    return {"arrived": True}


async def trial(relay, device, ticket):
    try:
        await asyncio.sleep(DELAY)
        with relay.db() as db:
            if not db.execute(
                "SELECT 1 FROM gt_home_pass WHERE device=? AND stamp=? AND state='pending'",
                (device, fingerprint(ticket)),
            ).fetchone():
                return
        state = await relay.deliver_test(
            device, json.dumps({"version": 1, "kind": "trial", "home": ticket})
        )
        with relay.db() as db:
            db.execute(
                "UPDATE gt_home_pass SET state=? WHERE stamp=? AND device=?",
                (state, fingerprint(ticket), device),
            )
    except (sqlite3.Error, OSError, ValueError):
        print("[homecoming] trial unavailable", flush=True)


async def route(relay, request):
    relay.check_auth(request)
    require(
        request.headers.get("authorization", "").startswith("Bearer ")
        and not request.query_params,
        401,
    )
    require(request.headers.get("content-type", "").split(";")[0] == "application/json")
    raw = bytearray()
    async for chunk in request.stream():
        require(len(raw) + len(chunk) <= 2048, 413)
        raw.extend(chunk)
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):
        raise HTTPException(400, "invalid") from None
    require(isinstance(body, dict) and isinstance(body.get("device"), str))
    device = body["device"]
    require(
        relay.PUSH_KEY
        and re.fullmatch("[a-f0-9]{64}", device)
        and device in relay.push_targets(),
        410,
    )
    with relay.db() as db:
        db.execute("BEGIN IMMEDIATE")
        result = exchange(db, device, body)
    if body["op"] == "trial":
        relay.push_delivery.spawn(trial(relay, device, result["ticket"]))
        return {"delay": DELAY}
    return result
