"""Only a signed-in owner can turn an immutable preview into a single browser action."""

from __future__ import annotations

import secrets
import sqlite3
import time

from . import tide_reader as bridge
from .web_worlds import check

RESULTS = ("confirmed", "already", "unavailable", "uncertain")
LIVE = ("draft", "approved", "reserved", "running")


def setup(db):
    db.execute("""CREATE TABLE IF NOT EXISTS social_approvals(
        id TEXT PRIMARY KEY, action TEXT NOT NULL, url TEXT NOT NULL, label TEXT NOT NULL,
        comment TEXT NOT NULL, state TEXT NOT NULL, created INTEGER, deadline INTEGER)""")


def forget(db):
    setup(db)
    db.execute("DELETE FROM social_approvals")


def _expire(db, now):
    db.execute(
        "DELETE FROM social_approvals WHERE deadline<=? AND state NOT IN ('approved','reserved','running')",
        (now,),
    )
    db.execute(
        """UPDATE social_approvals SET state=CASE state WHEN 'running' THEN 'uncertain' ELSE 'expired' END,
               deadline=? WHERE deadline<=? AND state IN ('approved','reserved','running')""",
        (now + 86400, now),
    )


def propose(folder, action, url, label, comment):
    from .tide_link import _db

    if not bridge.valid_intent(action, url, comment):
        return None
    now = int(time.time())
    with _db(folder) as (db, row):
        if (
            not row["device"]
            or dict(row).get("visual") not in bridge.SOCIAL_VERSIONS
            or row["seen"] < now - 48
        ):
            return None
        setup(db)
        _expire(db, now)
        prior = db.execute(
            """SELECT state FROM social_approvals WHERE action=? AND url=? AND comment=?
            AND state NOT IN ('expired','unavailable') ORDER BY created DESC LIMIT 1""",
            (action, url, comment),
        ).fetchone()
        if prior:
            return prior["state"]
        db.execute(
            "INSERT INTO social_approvals VALUES(?,?,?,?,?,'draft',?,?)",
            (secrets.token_hex(16), action, url, bridge.prose(label, 130), comment, now, now + 86400),
        )
    return "draft"


def list_items(folder):
    from .tide_link import _db, _file

    if not _file(folder).is_file():
        return []
    try:
        with _db(folder) as (db, row):
            if not row["device"] or dict(row).get("visual") not in bridge.SOCIAL_VERSIONS:
                return []
            setup(db)
            _expire(db, int(time.time()))
            return [
                dict(r)
                for r in db.execute("""SELECT id,action,url,label,comment,state,created
                FROM social_approvals ORDER BY (state='draft') DESC,created DESC,rowid DESC""")
            ]
    except (OSError, sqlite3.Error):
        return None


def decide(folder, data):
    from .engawa import enabled
    from .tide_link import _db

    check(
        isinstance(data, dict)
        and set(data) == {"id", "decision"}
        and isinstance(data["id"], str)
        and data["decision"] in ("approve", "dismiss")
    )
    now = int(time.time())
    with _db(folder) as (db, row):
        check(row["device"] and dict(row).get("visual") in bridge.SOCIAL_VERSIONS, "offline", 409)
        setup(db)
        _expire(db, now)
        proposal = db.execute("SELECT * FROM social_approvals WHERE id=?", (data["id"],)).fetchone()
        check(proposal, "expired", 409)
        if data["decision"] == "dismiss":
            check(proposal["state"] not in ("running", "reserved"), "started", 409)
            db.execute("DELETE FROM social_approvals WHERE id=?", (data["id"],))
            return {"state": "dismissed"}
        check(enabled(), "disabled", 409)
        check(proposal["state"] == "draft", "already_decided", 409)
        check(row["seen"] > now - 48, "offline", 409)
        check(bridge.valid_intent(proposal["action"], proposal["url"], proposal["comment"]))
        db.execute(
            "UPDATE social_approvals SET state='approved',deadline=? WHERE id=?", (now + 120, data["id"])
        )
        return {"state": "approved"}


def reserve(db, now):
    item = db.execute(
        "SELECT id FROM social_approvals WHERE state='approved' AND deadline>? ORDER BY rowid LIMIT 1", (now,)
    ).fetchone()
    if item:
        db.execute(
            "UPDATE social_approvals SET state='reserved',deadline=? WHERE id=?", (now + 20, item["id"])
        )
        return {"id": item["id"], "action": "interaction"}


def exchange(db, data, now):
    check(isinstance(data.get("id"), str))
    if data["op"] == "begin":
        from .engawa import enabled

        check(enabled(), "disabled", 409)
        check(set(data) == {"op", "id"})
        item = db.execute(
            "SELECT * FROM social_approvals WHERE state='reserved' AND id=? AND deadline>?", (data["id"], now)
        ).fetchone()
        check(item, "expired", 409)
        db.execute(
            "UPDATE social_approvals SET state='running',deadline=? WHERE id=?", (now + 120, data["id"])
        )
        return {"intent": {k: item[k] for k in ("action", "url", "comment")}}
    check(set(data) == {"op", "id", "state"} and data["state"] in RESULTS)
    changed = db.execute(
        """UPDATE social_approvals SET state=?,deadline=? WHERE id=? AND state='running' AND deadline>?""",
        (data["state"], now + 86400, data["id"], now),
    ).rowcount
    check(changed == 1, "expired", 409)
    return {}
