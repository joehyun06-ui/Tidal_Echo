"""Foreground overnight calls. A night's only audio input is opt-in, short 8 kHz mono PCM.
No raw audio or unverified client prose enters model context. Times are seconds from start.
"""
import base64
from contextlib import suppress
from dataclasses import dataclass
import io
import json
import re
import sqlite3
import time
import uuid
import wave

from fastapi import HTTPException

from . import web_handoff as windows, web_private_room as room, web_relationship as rel
from . import web_elevenlabs as el

MAX = 16 * 3600
WEEK = 7 * 86400
NAMES = {"voice": "疑似人声", "rustle": "摩擦声", "snore": "疑似鼾声",
         "cough": "疑似咳嗽", "cry": "疑似啜泣", "noise": "其他声音"}
EVENTS = set(NAMES) | {"watch", "wake", "pause", "resume", "muted", "offline", "back", "talk"}
LINES = {"cough": "我在呢。要不要喝口水，再慢慢躺好？", "cry": "我在这儿。慢慢来，想说话就叫我。",
         "morning": "早安，我还在。要再躺一小会儿吗？"}
ACTIONS = {
    "night_on": ("key", "clips", "share", "comfort", "morning"),
    "night_log": ("key", "events", "spans", "seq"), "night_resume": ("key",),
    "night_end": ("key", "events", "spans", "seq"),
    "night_clip": ("key", "at", "kind", "pcm"),
    "night_say": ("key", "kind"), "night_list": ("before",),
    "night_read": ("id",), "night_remove": ("id",), "night_play": ("id",),
    "night_drop": ("id",), "night_pin": ("id", "enabled"), "night_cards": ("mids",),
    "night_unshare": ("id",),
}


def check(value, error="invalid", status=400):
    if not value:
        raise el.VoiceError(error, status)


def setup(db):
    db.execute("""CREATE TABLE IF NOT EXISTS gt_nights(
        id TEXT PRIMARY KEY, k TEXT UNIQUE, sid TEXT, scope TEXT, start INTEGER, stop INTEGER,
        clips INTEGER, share INTEGER, comfort INTEGER, morning INTEGER, greeted INTEGER DEFAULT 0,
        last_help INTEGER DEFAULT 0, helps INTEGER DEFAULT 0, seq INTEGER DEFAULT 0,
        events TEXT DEFAULT '[]', spans TEXT DEFAULT '[]', opened INTEGER DEFAULT 0)""")
    db.execute("""CREATE INDEX IF NOT EXISTS gt_night_history ON gt_nights(sid,scope,start)""")
    db.execute("""CREATE TABLE IF NOT EXISTS gt_night_sounds(
        id TEXT PRIMARY KEY, night TEXT, at INTEGER, kind TEXT, size INTEGER, created INTEGER,
        pinned INTEGER DEFAULT 0, audio BLOB, UNIQUE(night,at))""")
    db.execute("""CREATE TABLE IF NOT EXISTS gt_night_cards(
        mid INTEGER PRIMARY KEY, clip TEXT, parent INTEGER)""")
    db.execute("""CREATE TABLE IF NOT EXISTS gt_night_turns(
        rid TEXT PRIMARY KEY, night TEXT)""")
    db.execute("""CREATE INDEX IF NOT EXISTS gt_night_by_call ON gt_night_turns(night)""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS gt_night_finish AFTER UPDATE OF ended ON web_calls
        WHEN NEW.ended IS NOT NULL BEGIN
        UPDATE gt_nights SET stop=COALESCE(stop,MAX(start,NEW.ended)) WHERE k=NEW.k; END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS gt_night_detach AFTER DELETE ON web_calls BEGIN
        UPDATE gt_nights SET stop=COALESCE(stop,MAX(start,OLD.seen)) WHERE k=OLD.k; END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS gt_night_remove AFTER DELETE ON gt_nights BEGIN
        DELETE FROM gt_night_sounds WHERE night=OLD.id;
        DELETE FROM gt_night_turns WHERE night=OLD.id; END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS gt_pickup_remove AFTER DELETE ON gt_night_sounds BEGIN
        DELETE FROM gt_night_cards WHERE clip=OLD.id; END""")
    for name, event in (("drop", "DELETE"), ("change", """UPDATE OF kind,text,meta""")):
        condition = "" if name == "drop" else """WHEN NEW.kind!=OLD.kind OR NEW.text!=OLD.text
            OR instr(NEW.meta,'"web_deleted"')>0"""
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS gt_pickup_{name} AFTER {event} ON messages
            {condition} BEGIN DELETE FROM gt_night_cards WHERE mid=OLD.id OR parent=OLD.id;
            DELETE FROM gt_night_turns WHERE rid=CASE WHEN json_valid(OLD.meta)
            THEN json_extract(OLD.meta,'$.client_request_id') END; END""")


def forget(db, sid):
    if windows.exists(db, "gt_nights"):
        db.execute("DELETE FROM gt_nights WHERE sid=?", (sid,))


def prune(db, now):
    db.execute("""DELETE FROM gt_night_sounds WHERE created<=? AND pinned=0
        AND NOT EXISTS(SELECT 1 FROM gt_night_cards c WHERE c.clip=gt_night_sounds.id)""", (now-WEEK,))


def overnight(db, key):
    if windows.exists(db, "gt_nights"):
        return db.execute("SELECT id FROM gt_nights WHERE k=? AND stop IS NULL", (key,)).fetchone()


def bind(db, key, rid):
    night = overnight(db, key)
    if night:
        db.execute("INSERT INTO gt_night_turns VALUES(?,?)", (rid, night[0]))
        return True
    return False


def number(value, end):
    return type(value) is int and 0 <= value <= end


def capture(db, n, data, now):
    events, spans, seq = data["events"], data["spans"], data["seq"]
    limit = min(MAX, now - n["start"] + 3)
    check(isinstance(events, list) and len(events) <= 350 and isinstance(spans, list)
          and len(spans) <= 200 and number(seq, 1000000))
    for rows in [events, spans]:
        last = 0
        for item in rows:
            check(isinstance(item, list) and len(item) == 2)
            at, value = item
            check(number(at, limit) and at >= last)
            if rows is events:
                check(isinstance(value, str) and value in EVENTS)
                last = at
            else:
                check(number(value, limit) and at < value)
                last = value
    db.execute("""UPDATE gt_nights SET seq=?,events=?,spans=? WHERE id=? AND seq<?""",
               (seq, json.dumps(events), json.dumps(spans), n["id"], seq))


def put_clip(path, db, n, data, now):
    at, kind, audio = data["at"], data["kind"], data["pcm"]
    check(n["clips"] and number(at, min(MAX, now-n["start"]+3))
          and isinstance(kind, str) and kind in NAMES and isinstance(audio, str))
    try:
        samples = base64.b64decode(audio, validate=True)
    except ValueError:
        raise el.VoiceError("invalid", 400) from None
    check(3200 <= len(samples) <= 64000 and len(samples) % 2 == 0)
    if db.execute("SELECT 1 FROM gt_night_sounds WHERE night=? AND at=?", (n["id"], at)).fetchone():
        return {}
    check(db.execute("SELECT COUNT(*) FROM gt_night_sounds WHERE night=?", (n["id"],)).fetchone()[0] < 12
          and db.execute("SELECT COUNT(*) FROM gt_night_sounds").fetchone()[0] < 500, "full", 409)
    vault = el.cipher(str(path)+".overnight", create=True)
    cid = str(uuid.uuid4())
    db.execute("INSERT INTO gt_night_sounds VALUES(?,?,?,?,?,?,0,?)",
               (cid, n["id"], at, kind, len(samples), now, vault.encrypt(cid.encode()+samples)))
    return {}


def play(path, s):
    raw = el.cipher(str(path)+".overnight").decrypt(s["audio"])
    check(raw[:36] == s["id"].encode() and len(raw) == s["size"]+36)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as audio:
        audio.setparams((1, 2, 8000, 0, "NONE", ""))
        audio.writeframes(raw[36:])
    return buf.getvalue()


def sound(s):
    return dict(id=s["id"], at=s["at"], kind=s["kind"], seconds=round(s["size"]/16000, 1),
                pinned=bool(s["pinned"]), sent=bool(s["sent"]))


def captions(db, n):
    # Only resolve canonical rows at read time. Edits/deletions invalidate links.
    inputs = db.execute("""SELECT m.id,m.ts,m.text FROM messages m JOIN gt_night_turns t
        ON t.rid=json_extract(m.meta,'$.client_request_id')
        WHERE t.night=? AND m.kind='user' AND m.direction='in'
        AND json_extract(m.meta,'$.api_session')=? AND json_extract(m.meta,'$.web_context_v1.web_call') IS NOT NULL
        AND json_extract(m.meta,'$.web_deleted') IS NULL ORDER BY m.id DESC LIMIT 250""",
        (n["id"], n["sid"])).fetchall()
    rows = {r["id"]: dict(ts=r["ts"], text=r["text"][:1200], me=True) for r in inputs}
    if rows:
        seen = set()
        for r in db.execute("""SELECT id,ts,text,meta FROM messages WHERE id>? AND direction='out'
            AND kind='reply' AND json_extract(meta,'$.api_session')=? ORDER BY id LIMIT 1500""",
            (min(rows), n["sid"])):
            meta = json.loads(r["meta"])
            parent = str(meta.get("reply_to"))
            if (parent.isdigit() and int(parent) in rows and rows[int(parent)]["me"]
                    and parent not in seen and windows.ordinary(meta)
                    and meta.get("source") in ("api_generation", "codex_generation")
                    and not meta.get("branch_origin")):
                rows[r["id"]] = dict(ts=r["ts"], text=r["text"][:3000], me=False)
                seen.add(parent)
    return [rows[k] for k in sorted(rows)]


def history(path, db, scope, sid, data, now):
    op = data["action"]
    if op == "night_list":
        check(number(data["before"], 2**53-1))
        running = db.execute("SELECT 1 FROM gt_nights WHERE sid=? AND scope=? AND stop IS NULL",
                             (sid, scope)).fetchone()
        return dict(running=bool(running), items=[dict(x) for x in db.execute("""SELECT id,start,stop,opened FROM gt_nights
            WHERE sid=? AND scope=? AND stop IS NOT NULL AND start<? ORDER BY start DESC LIMIT 30""",
            (sid, scope, data["before"] or now+1))])
    if op == "night_cards":
        ids = data["mids"]
        check(isinstance(ids, list) and 0 < len(ids) <= 200 and all(number(i, 2**53-1) for i in ids))
        sql = """SELECT c.mid,n.start,s.id,s.at,s.kind,s.size,s.pinned,1 AS sent FROM gt_night_cards c
            JOIN gt_night_sounds s ON s.id=c.clip JOIN gt_nights n ON s.night=n.id
            WHERE n.sid=? AND n.scope=? AND c.mid IN (""" + ",".join("?"*len(ids)) + ")"
        return dict(items=[dict(sound(x), mid=x["mid"], start=x["start"]) for x in db.execute(sql, (sid, scope, *ids))])
    ref = data["id"]
    check(isinstance(ref, str) and len(ref) == 36)
    if op in ("night_read", "night_remove", "night_unshare"):
        n = db.execute("SELECT * FROM gt_nights WHERE id=? AND sid=? AND scope=? AND stop IS NOT NULL",
                       (ref, sid, scope)).fetchone()
        check(n, "lost", 404)
        if op == "night_remove":
            db.execute("DELETE FROM gt_nights WHERE id=?", (ref,))
            return {}
        if op == "night_unshare":
            db.execute("UPDATE gt_nights SET share=0,morning=0 WHERE id=?", (ref,))
            return {}
        db.execute("UPDATE gt_nights SET opened=1 WHERE id=?", (ref,))
        sounds = db.execute("""SELECT id,at,kind,size,pinned,
            EXISTS(SELECT 1 FROM gt_night_cards WHERE clip=s.id) AS sent
            FROM gt_night_sounds s WHERE night=? ORDER BY at""", (ref,))
        return dict(start=n["start"], stop=n["stop"], spans=json.loads(n["spans"]), events=json.loads(n["events"]),
                    share=bool(n["share"]), clips=[sound(s) for s in sounds], captions=captions(db, n),
                    helps=n["helps"], greeted=bool(n["greeted"]))
    s = db.execute("""SELECT s.* FROM gt_night_sounds s JOIN gt_nights n ON n.id=s.night
        WHERE n.sid=? AND n.scope=? AND s.id=?""", (sid, scope, ref)).fetchone()
    check(s, "lost", 404)
    if op == "night_play":
        return play(path, s)
    if op == "night_drop":
        db.execute("DELETE FROM gt_night_sounds WHERE id=?", (ref,))
    else:
        check(op == "night_pin")
        db.execute("UPDATE gt_night_sounds SET pinned=? WHERE id=?", (data["enabled"], ref))
    return {}


def manage(path, db, sid, data, now):
    from . import web_calls as wc
    op = data["action"]
    scope = rel.freeze(db)["relationship_id"]
    check(windows.selected(db, sid), "lost", 404)
    if "key" not in data:
        prune(db, now)
        return history(path, db, scope, sid, data, now)
    key = wc.digest(data["key"])
    n = db.execute("SELECT * FROM gt_nights WHERE k=? AND sid=? AND scope=?", (key, sid, scope)).fetchone()
    if op == "night_end":
        check(n, "lost", 404)
        if n["stop"] is None:
            # Closing after a long hidden interval must not require reopening the mic.
            stop = min(now, n["start"]+MAX)
            capture(db, n, data, stop)
            db.execute("UPDATE web_calls SET ended=? WHERE k=? AND sid=? AND ended IS NULL", (stop, key, sid))
        return {"id": n["id"]}
    if op == "night_resume":
        # An expired heartbeat can rejoin only its own interrupted foreground call.
        # A later dial, deliberate hangup or release permanently blocks this operation.
        check(n and n["stop"] is None and db.execute("""UPDATE web_calls SET seen=?
            WHERE k=? AND sid=? AND ended IS NULL AND started>? AND NOT EXISTS(
            SELECT 1 FROM web_calls WHERE k!=? AND ended IS NULL)""",
            (now, key, sid, now-MAX, key)).rowcount, "expired", 409)
    call = wc.active(db, sid, data["key"], now)
    if op == "night_on":
        check(all(type(data[p]) is bool for p in ("clips", "share", "comfort")))
        check(number(data["morning"], MAX))
        if not n:
            db.execute("""INSERT INTO gt_nights(id,k,sid,scope,start,clips,share,comfort,morning)
                VALUES(?,?,?,?,?,0,0,0,0)""", (str(uuid.uuid4()), key, sid, scope, now))
            n = db.execute("SELECT * FROM gt_nights WHERE k=?", (key,)).fetchone()
        check(n and n["stop"] is None)
        db.execute("UPDATE gt_nights SET clips=?,share=?,comfort=?,morning=? WHERE k=?",
                   (data["clips"], data["share"], data["comfort"],
                    now+data["morning"] if data["morning"] else 0, key))
    check(n and n["stop"] is None, "expired", 409)
    if op == "night_clip":
        return put_clip(path, db, n, data, now)
    if op == "night_log":
        capture(db, n, data, now)
    db.execute("UPDATE web_calls SET seen=? WHERE k=?", (now, key))
    return dict(id=n["id"], start=n["start"], voice=bool(call["rev"] and call["rev"] == wc.voice.revision(db)))


def claim(db, sid, call, data, now):
    kind = data["kind"]
    check(isinstance(kind, str) and kind in LINES)
    n = db.execute("SELECT * FROM gt_nights WHERE k=? AND sid=? AND stop IS NULL", (call["k"], sid)).fetchone()
    check(n and n["scope"] == rel.read(db)["relationship_id"] and windows.selected(db, sid), "lost", 404)
    if kind == "morning":
        check(n["morning"] and 0 <= now-n["morning"] < 7200 and not n["greeted"], "claimed", 409)
        db.execute("UPDATE gt_nights SET greeted=1 WHERE id=?", (n["id"],))
    else:
        recent = {at for at, typ in json.loads(n["events"]) if typ == kind and 0 <= now-n["start"]-at < 100}
        check(n["comfort"] and len(recent) >= 2 and max(recent)-min(recent) >= 3
              and n["helps"] < 3 and now-n["last_help"] >= 1800, "claimed", 409)
        db.execute("UPDATE gt_nights SET helps=helps+1,last_help=? WHERE id=?", (now, n["id"]))
    return LINES[kind]


def accept(db, sid, mid, ref):
    try:
        check(windows.selected(db, sid) and isinstance(ref, str) and len(ref) == 36)
        scope = rel.read(db)["relationship_id"]
        prune(db, int(time.time()))
        check(db.execute("""SELECT 1 FROM gt_night_sounds s JOIN gt_nights n ON s.night=n.id
            WHERE s.id=? AND n.sid=? AND n.scope=? AND n.stop IS NOT NULL""", (ref, sid, scope)).fetchone())
        db.execute("INSERT INTO gt_night_cards VALUES(?,?,?)", (mid, ref, mid))
    except Exception:
        raise HTTPException(409, detail="pickup_unavailable") from None



@dataclass(repr=False)
class Turn:
    path: object
    sid: str
    mid: int
    native: object
    nonce: str
    scope: str
    digest: bytes
    night: str
    options: list
    instruction: str
    greet: bool

    def parse(self, raw):
        with suppress(Exception):
            data = json.loads(raw, object_pairs_hook=room.distinct)
            if (data.keys() == {"gt_pick", "index", "pin"} and data["gt_pick"] == self.nonce
                    and type(data["pin"]) is bool and number(data["index"], len(self.options))
                    and data["index"]):
                return self.options[data["index"]-1], data["pin"]

    def deliver(self, db, reply, pick):
        scope, digest, _ = room.active(db, self.sid, self.mid, self.native, reply)
        check(self.digest == digest and self.scope == scope and windows.selected(db, self.sid))
        n = db.execute("SELECT * FROM gt_nights WHERE id=? AND sid=? AND scope=?",
                       (self.night, self.sid, scope)).fetchone()
        check(n and (n["share"] or n["stop"] is None))
        if self.greet:
            db.execute("UPDATE gt_nights SET greeted=1 WHERE id=?", (self.night,))
        if pick and n["share"]:
            cid, keep = pick
            prune(db, int(time.time()))
            check(db.execute("SELECT 1 FROM gt_night_sounds WHERE id=? AND night=?", (cid, self.night)).fetchone())
            db.execute("INSERT INTO gt_night_cards VALUES(?,?,?)", (reply, cid, self.mid))
            if keep:
                db.execute("UPDATE gt_night_sounds SET pinned=1 WHERE id=?", (cid,))

    def commit(self, reply, pick, db):
        if pick or self.greet:
            with suppress(Exception):
                if db is None:
                    with room.transaction(self.path, self.native) as conn:
                        self.deliver(conn, reply, pick)
                else:
                    self.deliver(db, reply, pick)


def offer(path, sid, mid, native, nonce):
    # Only this version of this conversation. No raw audio or dream text is sent.
    with suppress(Exception), room.transaction(path, native) as db:
        if not windows.exists(db, "gt_nights") or not windows.selected(db, sid):
            return
        txt, raw = db.execute("SELECT text,meta FROM messages WHERE id=?", (mid,)).fetchone()
        meta = json.loads(raw)
        if not windows.ordinary(meta) or meta.get("pending_eligible") is False or meta.get("branch_origin"):
            return
        now = int(time.time())
        live = meta.get("overnight") and (meta.get("web_context_v1") or {}).get("web_call")
        if live:
            n = db.execute("""SELECT n.* FROM gt_nights n JOIN gt_night_turns t ON n.id=t.night
                JOIN web_calls w ON w.k=n.k WHERE n.sid=? AND t.rid=? AND w.last_request=t.rid
                AND n.stop IS NULL AND w.ended IS NULL AND w.seen>?""",
                (sid, meta["client_request_id"], now-95)).fetchone()
        elif not (meta.get("web_context_v1") or {}).get("web_call"):
            n = db.execute("""SELECT * FROM gt_nights WHERE sid=? ORDER BY start DESC LIMIT 1""", (sid,)).fetchone()
            if not n or not n["stop"] or not n["share"] or now-n["stop"] > WEEK:
                return
        else:
            return
        if not n:
            return
        morning = bool(not live and n["morning"] and not n["greeted"] and 0 <= now-n["morning"] < 7200)
        if not live and not morning and not re.search(r"昨晚|半夜|昨夜|梦话|同眠|夜里|拾音|打鼾|打呼|睡得|早安|起床了", txt):
            return
        scope, digest, _ = room.active(db, sid, mid, native)
        check(scope == n["scope"])
        events = json.loads(n["events"])
        heard = sum(b-a for a,b in json.loads(n["spans"]))
        counts = {title:sum(t == kind for _, t in events) for kind,title in NAMES.items()}
        stats = "、".join(f"{k}{v}次" for k,v in counts.items() if v) or "无声音标记"
        hint = ("【仅本次同眠】" + ("还在原通话里，先接住对方刚才的话，晚安后保持陪伴。明确起床时温柔道别。" if live
                else "这是上次已结束的同眠。") + f"同眠约{((n['stop'] or now)-n['start'])//60}分钟，"
                f"网页实际收音{heard}秒。{stats}。仅是粗略线索，不代表睡眠、梦话内容或健康状况。"
                "你没有听过原声，不编造，不诊断，不写入记忆，不交给工具。")
        if n["greeted"]:
            hint += "本晚早安已处理，不再主动重复问候。"
        if morning:
            hint += "已到约定早晨，可在这一轮自然问候一次，优先回答对方。"
        nonce = nonce or room.token()
        options, labels = [], []
        if n["share"] and not live:
            prune(db, now)
            for s in db.execute("""SELECT s.id,s.at,s.kind FROM gt_night_sounds s WHERE s.night=?
                AND NOT EXISTS(SELECT 1 FROM gt_night_cards c WHERE c.clip=s.id) ORDER BY s.at""", (n["id"],)):
                options.append(s["id"])
                labels.append(f"{len(options)}.第{s['at']//60+1}分钟{NAMES[s['kind']]}")
        if options:
            hint += ("允许在正文之后单独一行选择一段昨夜拾音发给对方，pin为是否同时收藏。"
                     "只在对方愿意时选，不要宣称已送达。放在gt-now后、gt-song前。"
                     "不要复述内部标记。可选："+"，".join(labels)+'\n<gt-pick>{"gt_pick":"'
                     +nonce+'","index":1,"pin":false}</gt-pick>')
        answered_morning = bool(live and n["morning"] and re.search(
            r"^(?:早安|早上好|(?:哥哥|晏川)?[，, ]*我(?:要|已经)?起床[了啦][。！! ]*$)", txt.strip()))
        return Turn(path, sid, mid, native, nonce, scope, digest, n["id"], options, hint,
                    morning or answered_morning)
