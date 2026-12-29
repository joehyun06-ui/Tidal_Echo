"""Atrium rooms, private profiles, opt-in handover and durable reminders."""
import base64
import io
from . import web_workspace as d
from .web_worlds import check, ident, label, number, keys, bound

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS desk_rooms(
       project TEXT REFERENCES desk_projects(id) ON DELETE CASCADE, room TEXT, title TEXT,
       profile TEXT, preferred TEXT, extended INTEGER, archived INTEGER, PRIMARY KEY(project,room))""",
    """CREATE TABLE IF NOT EXISTS desk_views(
       project TEXT PRIMARY KEY REFERENCES desk_projects(id) ON DELETE CASCADE, room TEXT, archived INTEGER)""",
    """CREATE TABLE IF NOT EXISTS desk_posts(
       seq INTEGER PRIMARY KEY REFERENCES desk_board(seq) ON DELETE CASCADE, room TEXT)""",
    """CREATE TABLE IF NOT EXISTS desk_cursors(
       project TEXT REFERENCES desk_projects(id) ON DELETE CASCADE, room TEXT, sid TEXT, provider TEXT,
       seq INTEGER, PRIMARY KEY(project,room,sid,provider))""",
    """CREATE TABLE IF NOT EXISTS desk_reminders(
       id TEXT PRIMARY KEY, project TEXT REFERENCES desk_projects(id) ON DELETE CASCADE, room TEXT,
       body TEXT, due INTEGER, fired INTEGER, seen INTEGER)""",
    """CREATE TABLE IF NOT EXISTS desk_models(
       project TEXT REFERENCES desk_projects(id) ON DELETE CASCADE, room TEXT,
       api TEXT, codex TEXT, effort TEXT, PRIMARY KEY(project,room))""",
    """CREATE TABLE IF NOT EXISTS desk_photos(
       id TEXT PRIMARY KEY, project TEXT REFERENCES desk_projects(id) ON DELETE CASCADE, room TEXT,
       title TEXT, created INTEGER, jpeg BLOB)""",
    "CREATE INDEX IF NOT EXISTS desk_time ON desk_reminders(fired,due)",
)
FIELDS = "op", "id", "rev", "sid"


def selected(db, pid):
    view = db.execute("SELECT room FROM desk_views WHERE project=?", (pid,)).fetchone()
    return view[0] if view else ""


def rooms(db, pid):
    result = [dict(r) for r in db.execute("SELECT * FROM desk_rooms WHERE project=? ORDER BY rowid", (pid,))]
    if not any(r["room"] == "" for r in result):
        result.insert(0, dict(project=pid, room="", title="主窗口", profile="", preferred="", extended=0, archived=0))
    return result


def profile(db, pid):
    current = selected(db, pid)
    return next(r for r in rooms(db, pid) if r["room"] == current)


def models(db, pid):
    row = db.execute("SELECT api,codex,effort FROM desk_models WHERE project=? AND room=?",
                     (pid, selected(db, pid))).fetchone()
    return dict(row) if row else {"api": "", "codex": "", "effort": ""}


def snapshot(db, p):
    pid = p["id"]
    p.update(models=models(db, pid), rooms=rooms(db, pid), room=selected(db, pid),
             photos=[dict(r) for r in db.execute(
                 """SELECT id,title,created FROM desk_photos WHERE project=? AND room=? ORDER BY rowid DESC""",
                 (pid, selected(db, pid)))],
             reminders=[dict(r) for r in db.execute(
                 """SELECT * FROM desk_reminders WHERE project=? AND seen=0 ORDER BY due""", (pid,))])


def photos(db, pid, ids):
    check(isinstance(ids, list) and len(ids) <= 4 and len(set(ids)) == len(ids))
    room = selected(db, pid)
    result = []
    for key in ids:
        r = db.execute("SELECT title,jpeg FROM desk_photos WHERE project=? AND room=? AND id=?",
                       (pid, room, ident(key))).fetchone()
        check(r, "missing", 404)
        result.append((r["title"], r["jpeg"]))
    return result


def store_photo(db, pid, data):
    from PIL import Image
    room = selected(db, pid)
    count, size = db.execute("""SELECT sum(room=?),sum(length(jpeg)) FROM desk_photos WHERE project=?""",
                             (room, pid)).fetchone()
    check((count or 0) < 16, "full", 409)
    text = data["jpeg"]
    check(isinstance(text, str) and len(text) <= 365000)
    blob = base64.b64decode(text, validate=True)
    buf = io.BytesIO()
    try:
        with Image.open(io.BytesIO(blob), formats=["JPEG"]) as image:
            check(max(image.size) <= 1600 and image.width*image.height <= 2400000, "materials", 413)
            clean = image.convert("RGB")
            clean.info.clear()
            clean.save(buf, format="JPEG", quality=86, optimize=True)
    except (Image.DecompressionBombError, OSError, SyntaxError, ValueError):
        raise d.Error("image", 400) from None
    jpeg = buf.getvalue()
    check(len(jpeg) <= 400000 and (size or 0)+len(jpeg) <= 16000000, "full", 409)
    db.execute("INSERT INTO desk_photos VALUES(?,?,?,?,?,?)",
               (d.new_id(), pid, room, label(data["title"]), d.now(), jpeg))


def history(db, pid, sid, provider, expanded):
    from .workspace_agent import board
    floor = 0
    if expanded:
        row = db.execute("""SELECT seq FROM desk_cursors WHERE project=? AND room=? AND sid=? AND provider=?""",
                         (pid, selected(db, pid), sid, provider)).fetchone()
        floor = row[0] if row else 0
    recent = []
    remaining = 24000 if expanded else 12000
    for r in reversed(board(db, pid, 400 if expanded else 12)):
        if r["seq"] <= floor or not remaining or len(recent) == 40:
            break
        if r["kind"] in ("message", "handoff", "result", "app"):
            value = r["body"][:min(remaining, 6000 if expanded else 1000)]
            recent.append({"from": r["author"], "text": value})
            remaining -= len(value)
    return recent[::-1]


def mark(db, j):
    seq = db.execute("SELECT max(seq) FROM desk_board WHERE project=? AND ticket=?",
                     (j["project"], j["ticket"])).fetchone()[0]
    if seq and j["sid"]:
        db.execute("INSERT OR REPLACE INTO desk_cursors VALUES(?,?,?,?,?)",
                   (j["project"], selected(db, j["project"]), j["sid"], j["provider"], seq))


def add_reminder(db, pid, body, due):
    body = d.text(body, 800).strip()
    now = d.now()
    check(body and now < number(due) <= now + 366*86400000, "deadline")
    check(db.execute("SELECT count(*) FROM desk_reminders WHERE project=? AND seen=0", (pid,)).fetchone()[0] < 40,
          "full", 409)
    db.execute("INSERT INTO desk_reminders VALUES(?,?,?,?,?,0,0)",
               (d.new_id(), pid, selected(db, pid), body, due))


def deliver(db, scope):
    from .workspace_agent import post
    now = d.now()
    for r in list(db.execute("""SELECT r.* FROM desk_reminders r JOIN desk_projects p ON p.id=r.project
                 WHERE p.scope=? AND fired=0 AND due<=? ORDER BY due LIMIT 20""", (scope, now))):
        db.execute("UPDATE desk_reminders SET fired=? WHERE id=?", (now, r["id"]))
        post(db, r["project"], "", "提醒", "alarm", r["body"], room=r["room"])


def search(db, scope, pid, data):
    keys(data, *FIELDS, "range", "query", "start", "end", "before")
    target = data["range"]
    query = d.text(data["query"], 120).strip()
    check(target in ("room", "project", "all"))
    start, end, before = (number(data[k]) for k in ("start", "end", "before"))
    terms = ["p.scope=?", "instr(lower(b.body),lower(?))>0"]
    args = [scope, query]
    if target != "all":
        terms.append("b.project=?")
        args.append(pid)
    if target == "room":
        terms.append("coalesce(x.room,'')=?")
        args.append(selected(db, pid))
    if end:
        check(start < end and end-start <= 27*3600000)
        terms.append("b.created>=? AND b.created<?")
        args += [start, end]
    if before:
        terms.append("b.seq<?")
        args.append(before)
    rows = [dict(r) for r in db.execute("""SELECT b.*,p.title,coalesce(x.room,'') room,
            coalesce(w.title,'主窗口') windowTitle FROM desk_room_board b
            JOIN desk_projects p ON b.project=p.id LEFT JOIN desk_posts x ON x.seq=b.seq
            LEFT JOIN desk_rooms w ON w.project=b.project AND w.room=coalesce(x.room,'')
            WHERE """ + " AND ".join(terms) + " ORDER BY b.seq DESC LIMIT 41", args)]
    return dict(results=rows[:40], before=rows[39]["seq"] if len(rows) > 40 else 0)


def owner(db, scope, p, data):
    pid, op = p["id"], data["op"]
    if op == "hall_search":
        return search(db, scope, pid, data)
    if op == "hall_context":
        keys(data, *FIELDS, "seq", "project")
        pid = d.project(db, scope, data["project"])["id"]
        seq = number(data["seq"])
        room = db.execute("""SELECT coalesce(x.room,'') FROM desk_room_board b LEFT JOIN desk_posts x ON x.seq=b.seq
                   WHERE b.project=? AND b.seq=?""", (pid, seq)).fetchone()
        check(room, "missing", 404)
        sql = """SELECT b.* FROM desk_room_board b LEFT JOIN desk_posts x ON x.seq=b.seq
                   WHERE b.project=? AND coalesce(x.room,'')=? AND b.seq"""
        before = list(db.execute(sql+"<? ORDER BY b.seq DESC LIMIT 12", (pid, room[0], seq)))
        after = list(db.execute(sql+">=? ORDER BY b.seq LIMIT 13", (pid, room[0], seq)))
        return {"events": [dict(r) for r in before[::-1]+after]}
    if op == "hall_image":
        keys(data, *FIELDS, "photo")
        return {"jpeg": base64.b64encode(photos(db, pid, [data["photo"]])[0][1]).decode()}
    if op == "hall_photo":
        keys(data, *FIELDS, "title", "jpeg")
        store_photo(db, pid, data)
    elif op == "hall_delete_photo":
        keys(data, *FIELDS, "photo")
        d.available(db, pid)
        check(db.execute("DELETE FROM desk_photos WHERE project=? AND room=? AND id=?",
                         (pid, selected(db, pid), ident(data["photo"]))).rowcount, "missing", 404)
    elif op == "hall_alarm":
        keys(data, *FIELDS, "body", "due")
        add_reminder(db, pid, data["body"], data["due"])
    elif op == "hall_dismiss":
        keys(data, *FIELDS, "alarm")
        check(db.execute("DELETE FROM desk_reminders WHERE project=? AND id=?",
                         (pid, ident(data["alarm"]))).rowcount, "changed", 409)
    else:
        d.available(db, pid)
        old = selected(db, pid)
        item = profile(db, pid)
        room = old
        archive = False
        if op in ("hall_new", "hall_fork"):
            keys(data, *FIELDS, "title", *(("seq",) if op == "hall_fork" else ()))
            check(len(rooms(db, pid)) < 24, "full", 409)
            room = d.new_id()
            db.execute("INSERT INTO desk_rooms VALUES(?,?,?,'','',0,0)", (pid, room, label(data["title"])))
            if op == "hall_fork":
                from .workspace_agent import post
                seq = number(data["seq"])
                rows = list(db.execute("""SELECT b.* FROM desk_room_board b LEFT JOIN desk_posts x ON x.seq=b.seq
                    WHERE b.project=? AND coalesce(x.room,'')=? AND b.seq<=? ORDER BY b.seq DESC LIMIT 40""",
                    (pid, old, seq)))
                check(rows and rows[0]["seq"] == seq, "missing", 404)
                for row in rows[::-1]:
                    post(db, pid, "", row["author"], row["kind"], row["body"], room=room)
        elif op == "hall_switch":
            keys(data, *FIELDS, "room")
            room = data["room"]
            check(any(r["room"] == room for r in rooms(db, pid)), "missing", 404)
            db.execute("UPDATE desk_rooms SET archived=0 WHERE project=? AND room=?", (pid, room))
        elif op == "hall_archive":
            keys(data, *FIELDS)
            check(old)
            db.execute("UPDATE desk_rooms SET archived=1 WHERE project=? AND room=?", (pid, old))
            room = ""
        elif op == "hall_shelve":
            keys(data, *FIELDS, "archived")
            archive = data["archived"]
            check(type(archive) is bool)
            if archive:
                db.execute("DELETE FROM desk_access WHERE project=?", (pid,))
        elif op == "hall_models":
            import re
            from .codex_model_catalog import valid_effort
            keys(data, *FIELDS, "api", "codex", "effort")
            api, codex, effort = (d.text(data[key], 512) for key in ("api", "codex", "effort"))
            check(not api or (api.strip() == api and api.isprintable()))
            check(not codex or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}", codex))
            check(not effort or (codex and valid_effort(effort)))
            db.execute("INSERT OR REPLACE INTO desk_models VALUES(?,?,?,?,?)", (pid, old, api, codex, effort))
        elif op == "hall_settings":
            keys(data, *FIELDS, "title", "profile", "preferred", "extended")
            sid = data["preferred"]
            if sid:
                check(not bound(db, d.sid_of(sid)), "session", 409)
            check(isinstance(sid, str) and type(data["extended"]) is bool)
            if data["extended"] != bool(item["extended"]):
                db.execute("DELETE FROM desk_cursors WHERE project=? AND room=?", (pid, old))
            db.execute("INSERT OR REPLACE INTO desk_rooms VALUES(?,?,?,?,?,?,0)",
                       (pid, old, label(data["title"]), d.text(data["profile"], 2000), sid, data["extended"]))
        else:
            raise d.Error()
        db.execute("INSERT OR REPLACE INTO desk_views VALUES(?,?,?)", (pid, room, int(archive)))
    d.touch(db, pid)
    return d.snapshot(db, scope, data["sid"], pid)
