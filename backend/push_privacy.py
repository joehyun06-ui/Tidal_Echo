"""Opt-in display policy for Web Push. Never store PINs or chat content here."""
import json
import re

MODES = ("minimal", "hide", "full")
GENERIC = "你有一条新消息"
LIMIT = 3500


def installed(conn):
    return bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_push_preview'"
    ).fetchone())


def remember(conn, endpoint, mode):
    # Same transaction as the authenticated subscription. No boot migration.
    if mode is None:
        forget(conn, endpoint)
        return
    if mode not in MODES:
        raise ValueError("invalid_preview_mode")
    conn.execute("""CREATE TABLE IF NOT EXISTS web_push_preview (
        endpoint TEXT PRIMARY KEY REFERENCES push_subscriptions(endpoint) ON DELETE CASCADE,
        mode TEXT NOT NULL CHECK(mode IN ('minimal','hide','full'))
    )""")
    conn.execute("""INSERT INTO web_push_preview (endpoint,mode) VALUES (?,?)
        ON CONFLICT(endpoint) DO UPDATE SET mode=excluded.mode""", (endpoint, mode))


def forget(conn, endpoint):
    if installed(conn):
        conn.execute("DELETE FROM web_push_preview WHERE endpoint=?", (endpoint,))


def subscriptions(conn):
    if installed(conn):
        rows = conn.execute("""SELECT s.endpoint,s.p256dh,s.auth,p.mode
            FROM push_subscriptions s LEFT JOIN web_push_preview p ON p.endpoint=s.endpoint""")
    else:
        rows = conn.execute("SELECT endpoint,p256dh,auth,NULL FROM push_subscriptions")
    for endpoint, key, auth, mode in rows:
        yield {"endpoint": endpoint, "keys": {"p256dh": key, "auth": auth}}, mode


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def payload(legacy, mode, message):
    if mode is None:
        return json.dumps(legacy, ensure_ascii=False)
    generic = {"version": 1, "title": "归汀", "body": GENERIC, "id": legacy.get("id")}
    if mode not in ("full", "hide") or not message or message.get("kind") != "reply":
        return encode(generic)
    meta = message.get("meta") or {}
    sid = meta.get("api_session") if isinstance(meta, dict) else None
    if not isinstance(sid, str) or not sid.strip() or len(sid) > 160:
        return encode(generic)
    # The SW applies this device's sensitive-session policy before displaying.
    # Older clients keep their original bounded preview. Never include raw metadata.
    body = re.sub(r"<[^>]+>", "", message.get("text") or "").strip()
    if not body:
        return encode(generic)
    result = {**generic, "session": sid, "body": body}
    data = encode(result)
    if len(data.encode()) <= LIMIT:
        return data
    lo, hi = 0, min(len(body), LIMIT)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if len(encode({**result, "body": body[:mid] + "…"}).encode()) <= LIMIT:
            lo = mid
        else:
            hi = mid - 1
    return encode({**result, "body": body[:lo] + "…"}) if lo else encode(generic)
