"""Time-travel mailbox for the authenticated household. Only an owner can break a seal."""

import asyncio
from contextlib import closing, contextmanager
import json
import secrets
import sqlite3
import time

from fastapi import Request
from fastapi.responses import Response

from . import web_relationship as rel, web_worlds as w
from .web_world_routes import body_of, run

HOUR = 3600000
# Limit stored image data independently of the chat uploads.
MAX_BYTES = 128 * 1024 * 1024
FIELDS = "id,created,sent,arrival,opened,phase,env"
ACTIVE = "phase IN ('queued','writing')"


def now():
    return time.time_ns() // 1000000


def schema(db, scope):
    db.execute("""CREATE TABLE IF NOT EXISTS gt_post_prefs(
      scope TEXT PRIMARY KEY, wander INTEGER DEFAULT 0, notify INTEGER DEFAULT 0,
      rev INTEGER DEFAULT 0, next_trip INTEGER DEFAULT 0)""")
    db.execute("INSERT OR IGNORE INTO gt_post_prefs(scope) VALUES(?)", (scope,))
    db.execute("""CREATE TABLE IF NOT EXISTS gt_post(
      id TEXT PRIMARY KEY, scope TEXT NOT NULL, request TEXT NOT NULL, sid TEXT NOT NULL,
      provider TEXT NOT NULL, origin TEXT NOT NULL, target TEXT NOT NULL, style TEXT NOT NULL,
      duration INTEGER NOT NULL, created INTEGER NOT NULL, phase TEXT NOT NULL, started INTEGER,
      sent INTEGER, arrival INTEGER, opened INTEGER, env TEXT, contents TEXT, art BLOB, thumb BLOB,
      notified INTEGER DEFAULT 0, error TEXT, UNIQUE(scope,request))""")
    db.execute("CREATE INDEX IF NOT EXISTS gt_post_phase ON gt_post(phase,created)")


@contextmanager
def transaction(path):
    with closing(sqlite3.connect(path, timeout=5)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        scope = rel.freeze(db)["relationship_id"]
        schema(db, scope)
        yield db, scope


def due(db, scope, t):
    # Only one active delivery per household. An arrived letter does not block a manual trip.
    return db.execute(
        "SELECT 1 FROM gt_post WHERE scope=? AND ("
        + ACTIVE
        + " OR (phase='sent' AND arrival>?)) LIMIT 1",
        (scope, t),
    ).fetchone()


def queue(
    db, scope, request, sid, provider, target="", style="choice", duration=6 * HOUR, origin="owner"
):
    w.check(isinstance(sid, str) and w.SID.fullmatch(sid) and provider in ("api", "codex"))
    w.check(w.context._valid_text(target, 160) and style in ("choice", "penwash", "crayon"))
    w.check(type(duration) is int and duration in (60000, HOUR, 6 * HOUR, 24 * HOUR))
    row = db.execute("SELECT id FROM gt_post WHERE scope=? AND request=?", (scope, request)).fetchone()
    if row:
        return row[0]
    t = now()
    w.check(not due(db, scope, t), "in_flight", 409)
    w.check(
        db.execute("SELECT coalesce(sum(length(art)+length(thumb)),0) FROM gt_post").fetchone()[0]
        < MAX_BYTES - 2000000,
        "full",
        413,
    )
    key = secrets.token_hex(16)
    db.execute(
        """INSERT INTO gt_post(id,scope,request,sid,provider,origin,target,style,
        duration,created,phase) VALUES(?,?,?,?,?,?,?,?,?,?,'queued')""",
        (key, scope, request, sid, provider, origin, target.strip(), style, duration, t),
    )
    db.execute(
        "UPDATE gt_post_prefs SET next_trip=? WHERE scope=?",
        (t + (48 + secrets.randbelow(73)) * HOUR, scope),
    )
    return key


def on_wake(db, sid, run_id, provider):
    """Called only in a real accepted wake transaction. Never raise into wake delivery."""
    if (
        not run_id
        or not db.execute("SELECT 1 FROM sqlite_master WHERE name='gt_post_prefs'").fetchone()
    ):
        return
    db.execute("SAVEPOINT postcard_wake")
    try:
        pref = db.execute(
            """SELECT p.scope FROM gt_post_prefs p JOIN web_relationship r
            ON r.relationship_id=p.scope WHERE r.singleton=1 AND p.wander=1 AND p.next_trip<=?""",
            (now(),),
        ).fetchone()
        if (
            pref
            and not db.execute(
                "SELECT 1 FROM gt_post WHERE scope=? AND opened IS NULL AND phase IN ('sent','failed')",
                (pref[0],),
            ).fetchone()
        ):
            return queue(db, pref[0], "wake:" + str(run_id), sid, provider, origin="wake")
    except Exception:
        db.execute("ROLLBACK TO postcard_wake")
    finally:
        db.execute("RELEASE postcard_wake")


def describe(db, scope, r, t):
    base = {"id": r["id"], "sent": r["sent"], "arrive": r["arrival"]}
    if r["phase"] in ("queued", "writing"):
        return {"id": r["id"], "state": "writing"}
    if r["phase"] == "failed":
        return {"id": r["id"], "state": "failed"}
    if r["arrival"] > t:
        return dict(base, state="transit")
    env = json.loads(r["env"])
    if not r["opened"]:
        return dict(base, state="arrived", env=env)
    f = json.loads(
        db.execute("SELECT contents FROM gt_post WHERE scope=? AND id=?", (scope, r["id"])).fetchone()[
            0
        ]
    )
    return dict(
        base,
        state="opened",
        env=env,
        art=r["id"] + "/thumb",
        stamp=r["id"] + "/thumb",
        **{k: f[k] for k in ("place", "year", "era", "time", "geo") if k in f},
    )


def box(db, scope):
    p = db.execute("SELECT * FROM gt_post_prefs WHERE scope=?", (scope,)).fetchone()
    t = now()
    rows = db.execute(
        "SELECT " + FIELDS + " FROM gt_post WHERE scope=? AND phase<>'cancelled' "
        "ORDER BY created DESC,rowid DESC",
        (scope,),
    ).fetchall()
    letters = [describe(db, scope, r, t) for r in rows]
    route = [
        {k: r[k] for k in ("id", "place", "year", "era", "geo") if k in r}
        for r in reversed(letters)
        if r["state"] == "opened"
    ]
    return {
        "letters": letters,
        "foot": route,
        "clock": t,
        "prefs": {"wander": bool(p["wander"]), "notify": bool(p["notify"]), "rev": p["rev"]},
    }


def read(db, scope, key, unseal=False):
    t = now()
    if unseal:
        db.execute(
            "UPDATE gt_post SET opened=?,notified=1 WHERE scope=? AND id=? AND phase='sent' "
            "AND arrival<=? AND opened IS NULL",
            (t, scope, key, t),
        )
    r = db.execute(
        "SELECT " + FIELDS + ",contents FROM gt_post WHERE scope=? AND id=? "
        "AND phase='sent' AND opened IS NOT NULL AND arrival<=?",
        (scope, key, t),
    ).fetchone()
    w.check(r, "sealed", 404)
    return {**describe(db, scope, r, t), **json.loads(r["contents"]), "art": key + "/art"}


def image(path, key, size):
    w.ident(key)
    w.check(size in ("art", "thumb"))
    with closing(sqlite3.connect(path, timeout=4)) as db:
        row = db.execute(
            "SELECT p." + size + " FROM gt_post p JOIN web_relationship r ON "
            "p.scope=r.relationship_id WHERE r.singleton=1 AND p.id=? AND "
            "p.phase='sent' AND p.opened IS NOT NULL AND p.arrival<=?",
            (key, now()),
        ).fetchone()
        w.check(row and row[0], "sealed", 404)
        return row[0]


def owner(path, b):
    op = b.get("op")
    with transaction(path) as (db, scope):
        if op == "box":
            w.keys(b, "op")
        elif op == "depart":
            w.keys(b, "op", "request", "sid", "provider", "target", "style", "duration")
            queue(
                db,
                scope,
                "user:" + w.ident(b["request"]),
                b["sid"],
                b["provider"],
                b["target"],
                b["style"],
                b["duration"],
            )
        elif op == "prefs":
            w.keys(b, "op", "rev", "wander", "notify")
            w.check(all(type(b[k]) is bool for k in ("wander", "notify")))
            w.check(
                db.execute(
                    "UPDATE gt_post_prefs SET wander=?,notify=?,rev=rev+1 WHERE scope=? AND rev=?",
                    (b["wander"], b["notify"], scope, w.number(b["rev"])),
                ).rowcount,
                "changed",
                409,
            )
            if not b["wander"]:
                db.execute(
                    "UPDATE gt_post SET phase='cancelled' WHERE scope=? AND origin='wake' AND "
                    + ACTIVE,
                    (scope,),
                )
            # Do not release a backlog of notifications when enabling them.
            if b["notify"]:
                db.execute("UPDATE gt_post SET notified=1 WHERE scope=? AND arrival<=?", (scope, now()))
        elif op in ("open", "letter", "early", "dismiss"):
            w.keys(b, "op", "id")
            key = w.ident(b["id"])
            if op in ("open", "letter"):
                return {"letter": read(db, scope, key, op == "open")}
            if op == "early":
                w.check(
                    db.execute(
                        "UPDATE gt_post SET arrival=min(arrival,?),notified=1 WHERE scope=? "
                        "AND id=? AND phase='sent' AND opened IS NULL",
                        (now(), scope, key),
                    ).rowcount,
                    "changed",
                    409,
                )
            else:
                w.check(
                    db.execute(
                        "UPDATE gt_post SET phase='cancelled' WHERE scope=? AND id=? AND phase='failed'",
                        (scope, key),
                    ).rowcount,
                    "changed",
                    409,
                )
        else:
            raise w.Error()
        return box(db, scope)


def install(relay):
    def check_owner(request):
        w.check(request.headers.get("authorization", "").startswith("Bearer "), "unauthorized", 401)
        relay.check_auth(request)
        w.check(not request.query_params)

    @relay.app.api_route("/app/postcards", methods=["GET", "POST"])
    async def post_office(request: Request):
        async def action():
            check_owner(request)
            b = {"op": "box"}
            if request.method == "POST":
                w.check(request.headers.get("content-type", "").split(";")[0] == "application/json")
                b = await body_of(request, 2048)
            return await asyncio.to_thread(owner, relay.DB_PATH, b)

        return await run(action)

    @relay.app.get("/app/postcards/{key}/{size}")
    async def art(request: Request, key: str, size: str):
        headers = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
        try:
            check_owner(request)
            data = await asyncio.to_thread(image, relay.DB_PATH, key, size)
            return Response(data, media_type="image/jpeg", headers=headers)
        except (w.Error, sqlite3.Error):
            return Response(status_code=404, headers=headers)
