"""Reversible per-relationship heads over delivered Web turns, never a model-authored file."""
from datetime import datetime, timedelta
import hashlib
import sqlite3

from .. import web_handoff as windows, web_relationship as rel, web_private_room as room
from .. import web_session_context, web_worlds
from ..web_worlds import check, keys
from . import rules, rhythm


def ensure(db, scope):
    db.execute("""CREATE TABLE IF NOT EXISTS gt_still_state(
        scope TEXT PRIMARY KEY, enabled INTEGER DEFAULT 1, rev INTEGER DEFAULT 0, epoch INTEGER DEFAULT 0)""")
    db.execute("INSERT OR IGNORE INTO gt_still_state(scope) VALUES(?)", (scope,))
    db.execute("""CREATE TABLE IF NOT EXISTS gt_still_visits(
        mid INTEGER PRIMARY KEY, rid INTEGER UNIQUE, scope TEXT, sid TEXT, stamp INTEGER, provider TEXT)""")
    db.execute("CREATE INDEX IF NOT EXISTS gt_still_source ON gt_still_visits(scope,sid)")
    db.execute("""CREATE TABLE IF NOT EXISTS gt_still_items(
        id INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT, kind TEXT, name TEXT, value TEXT,
        day TEXT, due TEXT, until_day TEXT, mid INTEGER, base INTEGER, op TEXT, noted TEXT)""")
    db.execute("CREATE INDEX IF NOT EXISTS gt_still_message ON gt_still_items(mid)")
    db.execute("CREATE INDEX IF NOT EXISTS gt_still_base ON gt_still_items(base)")
    db.execute("""CREATE TABLE IF NOT EXISTS gt_still_reviews(
        item INTEGER, mid INTEGER, day TEXT, PRIMARY KEY(item,mid))""")
    db.execute("CREATE INDEX IF NOT EXISTS gt_still_display ON gt_still_reviews(mid)")
    # SQLite foreign keys are connection-local. Use triggers so that deletion, edits,
    # withdrawal and privacy changes made on other relay connections are atomic too.
    db.execute("""CREATE TRIGGER IF NOT EXISTS gt_still_retract AFTER DELETE ON gt_still_visits
        BEGIN
          UPDATE gt_still_state SET rev=rev+1,epoch=epoch+1 WHERE scope=OLD.scope
            AND (EXISTS(SELECT 1 FROM gt_still_items WHERE mid=OLD.mid)
              OR EXISTS(SELECT 1 FROM gt_still_reviews WHERE mid=OLD.mid));
          DELETE FROM gt_still_reviews WHERE mid=OLD.mid;
          DELETE FROM gt_still_items WHERE base IN (SELECT id FROM gt_still_items WHERE mid=OLD.mid);
          DELETE FROM gt_still_items WHERE mid=OLD.mid;
        END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS gt_still_unshow AFTER DELETE ON gt_still_items
        BEGIN DELETE FROM gt_still_reviews WHERE item=OLD.id; END""")
    if windows.exists(db, "messages"):
        db.execute("""CREATE TRIGGER IF NOT EXISTS gt_still_remove AFTER DELETE ON messages
            BEGIN DELETE FROM gt_still_visits WHERE mid=OLD.id OR rid=OLD.id; END""")
        db.execute("""CREATE TRIGGER IF NOT EXISTS gt_still_modify AFTER UPDATE OF text,meta ON messages
            WHEN EXISTS(SELECT 1 FROM gt_still_visits WHERE mid=OLD.id OR rid=OLD.id)
            AND (OLD.text IS NOT NEW.text OR CASE WHEN json_valid(NEW.meta) THEN
              json_extract(NEW.meta,'$.web_deleted') IS NOT NULL OR
              json_extract(NEW.meta,'$.api_session') IS NOT json_extract(OLD.meta,'$.api_session') OR
              json_extract(NEW.meta,'$.sensitive') IS NOT NULL OR json_extract(NEW.meta,'$.ephemeral') IS NOT NULL OR
              json_extract(NEW.meta,'$.private') IS NOT NULL OR json_extract(NEW.meta,'$.whisper') IS NOT NULL
              ELSE 1 END)
            BEGIN DELETE FROM gt_still_visits WHERE mid=OLD.id OR rid=OLD.id; END""")


def forget(db, sid):
    if windows.exists(db, "gt_still_visits"):
        db.execute("DELETE FROM gt_still_visits WHERE sid=?", (sid,))


def prefs(db, scope):
    return tuple(db.execute("SELECT enabled,rev,epoch FROM gt_still_state WHERE scope=?", (scope,)).fetchone())


def bump(db, scope, *, invalidate=False):
    db.execute("UPDATE gt_still_state SET rev=rev+1,epoch=epoch+? WHERE scope=?", (int(invalidate), scope))


def token(scope, sid):
    return hashlib.sha256((scope + "\0" + sid).encode()).hexdigest()[:24]


def restrict(db, scope, ordinary):
    if ordinary is None:
        return None
    check(type(ordinary) is list and len(ordinary) <= 500 and
          all(isinstance(k, str) and 0 < len(k) <= 160 for k in ordinary))
    if not windows.exists(db, "gt_still_visits"):
        return []
    keep = set(ordinary)
    return [token(scope, sid) for sid, in db.execute(
        "SELECT DISTINCT sid FROM gt_still_visits WHERE scope=?", (scope,)) if sid in keep]


def admit(path, sid, ordinary):
    """Persist only opaque permissions for existing sources, never a device's list of windows."""
    if ordinary is None:
        return True
    try:
        with room.transaction(path) as db:
            check(isinstance(ordinary, list) and sid in ordinary)
            return restrict(db, rel.read(db)["relationship_id"], ordinary)
    except (ValueError, TypeError, sqlite3.Error, RuntimeError, KeyError):
        return False


def prune(db, scope, day):
    db.execute("DELETE FROM gt_still_items WHERE scope=? AND kind='today' AND day<?", (scope, day.isoformat()))
    # Keep timestamps only for the 45-day rhythm and for source/withdrawal references.
    cutoff = datetime.combine(day-timedelta(days=rhythm.LOOKBACK_DAYS), datetime.min.time(), rules.ZONE)
    db.execute("""DELETE FROM gt_still_visits WHERE scope=? AND stamp<?
        AND NOT EXISTS(SELECT 1 FROM gt_still_items i WHERE i.mid=gt_still_visits.mid)
        AND NOT EXISTS(SELECT 1 FROM gt_still_reviews r WHERE r.mid=gt_still_visits.mid)""",
        (scope, int(cutoff.timestamp())))


def visible_visits(db, scope, permit):
    """When an answer is re-rolled, keep only the copied, unedited prefix of its ancestors."""
    def permitted(sid):
        return permit is None or token(scope, sid) in permit

    visits = list(db.execute("SELECT sid,mid,rid,stamp FROM gt_still_visits WHERE scope=?", (scope,)))
    sources = {v[0] for v in visits if permitted(v[0])}
    selected = {s for s in sources if windows.selected(db, s)}
    prefix = {}
    if sources - selected and windows.exists(db, "web_message_versions") and windows.exists(db, "web_version_selections"):
        roots = {web_session_context.root_id(db, s) for s in sources - selected}
        for root in roots:
            row = db.execute("SELECT version_id FROM web_version_selections WHERE root_id=?", (root,)).fetchone()
            if not row or not permitted(row[0]) or web_worlds.bound(db, row[0]):
                continue
            current, retained, seen = row[0], None, set()
            while current != root and current not in seen:
                seen.add(current)
                edge = db.execute("SELECT parent_id FROM web_message_versions WHERE version_id=? AND root_id=?",
                                  (current, root)).fetchone()
                if not edge or not permitted(edge[0]):
                    break
                copied = db.execute("""SELECT id,json_extract(meta,'$.branch_origin.message_id') FROM messages
                    WHERE json_extract(meta,'$.api_session')=? AND json_extract(meta,'$.version_copy')=1
                    AND json_extract(meta,'$.branch_origin.session_id')=? AND json_extract(meta,'$.web_deleted') IS NULL
                    AND kind IN ('user','reply')""", (current, edge[0]))
                retained = {orig for mid, orig in copied if retained is None or mid in retained}
                if not retained:
                    break
                current = edge[0]
                prefix[current] = retained
    return {mid: stamp for sid, mid, rid, stamp in visits if sid in selected or
            (sid in prefix and mid in prefix[sid] and rid in prefix[sid])}


class View:
    def __init__(self, db, scope, allowed, at):
        self.scope, self.day = scope, rules.today(at)
        self.enabled, self.rev, self.epoch = prefs(db, scope)
        self.active, self.history, self.stopped, self.latest = {}, [], [], {}
        self.undo = None
        permit = set(allowed) if isinstance(allowed, list) else None
        visits = visible_visits(db, scope, permit)
        dates = [datetime.fromtimestamp(stamp, rules.ZONE) for stamp in visits.values()
                 if stamp >= at.timestamp()-47*86400]
        self.profile = rhythm.profile(dates, at=at)
        shown = {}
        for item, day, mid in db.execute("""SELECT r.item,r.day,v.mid FROM gt_still_reviews r
               JOIN gt_still_visits v ON v.mid=r.mid WHERE v.scope=?""", (scope,)):
            if mid in visits:
                shown.setdefault(item, set()).add(day)
        rows = db.execute("""SELECT i.*,v.provider,b.mid AS origin,b.value AS original
            FROM gt_still_items i LEFT JOIN gt_still_visits v ON i.mid=v.mid
            LEFT JOIN gt_still_items b ON i.base=b.id
            WHERE i.scope=? AND (i.kind='recent' OR i.day=?) ORDER BY i.id DESC""", (scope, self.day.isoformat()))
        history_counts = {}
        for r in rows:
            if ((r["mid"] and r["mid"] not in visits) or (r["origin"] and r["origin"] not in visits)
                    or (r["base"] and not r["original"])):
                continue
            key = (r["kind"], r["name"])
            days = shown.get(r["id"], set())
            retired = r["op"] == "drop" or len(days) >= rules.GRACE_DAYS
            item = dict(id=r["id"], key=r["name"], kind=r["kind"], value=r["original"] or r["value"],
                        day=r["noted"], updated=r["day"], due=r["due"], until=r["until_day"],
                        source=r["provider"] or "manual", base=r["base"], mid=r["mid"],
                        pending=bool(r["due"] and r["due"] < self.day.isoformat()), shown=sorted(days))
            previous = self.latest.get(key)
            if not previous:
                self.latest[key] = item
                if not self.undo and r["mid"] and r["day"] > (self.day-timedelta(days=rules.TURN_WRITES_DAYS)).isoformat():
                    self.undo = r["mid"]
                if not retired:
                    self.active[key] = item
                    continue
                when = r["day"] if r["op"] == "drop" else max(days)
                if when > (self.day-timedelta(days=rules.TOMBSTONE_DAYS)).isoformat():
                    self.stopped.append(r["name"])
            if r["kind"] != "recent" or r["op"] == "drop" or previous and previous["value"] == item["value"]:
                continue
            if history_counts.get(key, 0) < 8 and len(self.history) < 120:
                reason = "expired" if retired else "replaced" if previous and previous["value"] else "closed"
                self.history.append(dict(item, reason=reason))
                history_counts[key] = history_counts.get(key, 0) + 1

    def group(self, kind):
        return [x for (k, _), x in self.active.items() if k == kind]

    def public(self):
        def visible(rows):
            return [{k: v for k, v in r.items() if k not in ("mid", "base", "shown", "id")} for r in rows]
        return dict(enabled=bool(self.enabled), rev=self.rev, day=self.day.isoformat(), undo=bool(self.undo),
                    today=visible(self.group("today")), recent=visible(self.group("recent")),
                    archive=visible(self.history), samples=self.profile["n_days"])


def write(db, view, kind, name, action, value="", until="", mid=None):
    check(kind in rules.LIMIT and isinstance(name, str) and action in ("set", "drop", "renew"))
    old = view.active.get((kind, name))
    if action == "set":
        rules.clean(name, value)
        check(old or len(view.group(kind)) < rules.LIMIT[kind], "full", 409)
    else:
        check(old and (kind == "recent" or action == "drop"), "changed", 409)
    day = view.day.isoformat()
    noted, base, due, known = day, None, "", ""
    if kind == "recent" and action != "drop":
        if action == "renew" or (old and value == old["value"]):
            value, base, noted = "", old["base"] or old["id"], old["day"]
        due, known = rules.deadline(view.day, until, old if base else None)
    db.execute("""INSERT INTO gt_still_items(scope,kind,name,value,day,due,until_day,mid,base,op,noted)
          VALUES(?,?,?,?,?,?,?,?,?,?,?)""", (view.scope, kind, name, value, day, due, known, mid, base, action, noted))


def manage(path, body=None):
    with room.transaction(path) as db:
        scope = rel.freeze(db)["relationship_id"]
        ensure(db, scope)
        q = dict(body) if body is not None else {"op": "get"}
        allowed = restrict(db, scope, q.pop("windows", None))
        now = rules.now()
        prune(db, scope, rules.today(now))
        view = View(db, scope, allowed, now)
        op = q.get("op")
        if op == "get":
            keys(q, "op")
            return view.public()
        check(type(q.get("rev")) is int and q["rev"] == view.rev and q.get("day") == view.day.isoformat(), "changed", 409)
        q.pop("rev")
        q.pop("day")
        if op == "enabled":
            keys(q, "op", "value")
            check(type(q["value"]) is bool)
            db.execute("UPDATE gt_still_state SET enabled=? WHERE scope=?", (int(q["value"]), scope))
        elif op == "clear":
            keys(q, "op")
            db.execute("DELETE FROM gt_still_items WHERE scope=?", (scope,))
            db.execute("DELETE FROM gt_still_visits WHERE scope=?", (scope,))
        elif op == "undo":
            keys(q, "op")
            check(view.undo, "changed", 409)
            db.execute("DELETE FROM gt_still_items WHERE scope=? AND mid=? AND base IS NOT NULL", (scope, view.undo))
            db.execute("""DELETE FROM gt_still_items WHERE base IN
                    (SELECT id FROM gt_still_items WHERE scope=? AND mid=?)""", (scope, view.undo))
            db.execute("DELETE FROM gt_still_items WHERE scope=? AND mid=?", (scope, view.undo))
        elif op in ("set", "drop", "renew"):
            keys(q, "op", "kind", "key", *(("value", "until") if op == "set" else ()))
            check(isinstance(q.get("kind"), str) and isinstance(q.get("until", ""), str))
            check(q["kind"] == "recent" or not q.get("until"))
            write(db, view, q["kind"], q["key"], op, q.get("value", ""), q.get("until", ""))
        else:
            check(False)
        bump(db, scope, invalidate=True)
        return View(db, scope, allowed, now).public()
