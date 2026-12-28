"""Web reply cards. The model supplies bounded data, never executable markup.

Stage only in a verified tool turn. Publish with the final reply. User edits
stay on the relay, outside model history, until the user explicitly shares.
"""
import asyncio
import hashlib
import json
import math
import re
import sqlite3
import time
import uuid
from contextlib import closing

from fastapi import HTTPException, Request

from . import web_journal as journal
from .web_worlds import Error, check, keys, number
from .web_world_routes import body_of, response

NAME = "guiting_card"
TYPES = ("note", "single", "multi", "range", "toggle", "text", "flip", "chart", "table", "draw", "cat", "total")
COLORS = ("sage", "rose", "honey", "sea", "lilac")
PLACES = ("kitchen", "wardrobe", "stopover")
TEXT = {"type": "string"}
NUM = {"type": "number"}
STRINGS = {"type": "array", "items": TEXT}
ITEM = {
    "kind": {"type": "string", "enum": list(TYPES)},
    "label": TEXT, "detail": TEXT, "options": STRINGS, "min": NUM, "max": NUM,
    "step": NUM, "start": NUM, "unit": TEXT, "values": {"type": "array", "items": NUM},
    "rows": {"type": "array", "items": STRINGS},
    "style": {"type": "string", "enum": ["bars", "line", "columns"]},
}


def definition():
    return {
        "name": NAME, "strict": False,
        "description": (
            "在本轮最终文字回复内制作可操作的卡片。用户要交互卡、选择、表单、测验、画板或可视化时优先用。"
            "普通聊天无需调用。title 标题，note 导语，items 1-10 项，各有 kind、label。"
            "single/multi 用 options，range 用 min/max/step/start/unit，toggle 开关，text 短答，"
            "flip 词卡用 detail 作背面，note 用 detail，chart 用 options 与等长 values、style，"
            "table 用 rows 二维字符串数组（首行表头），draw 涂鸦，cat 动画猫跟随本卡首个滑块或开关，"
            "total 用 values 依次乘前面的滑块和开关再求和。只用有依据的数据。"
            "submit 可选，写用户确认发回的动作短语，如「按这个口味下厨」。未提交时只在卡内操作。"
            "open 仅打开对应页面。不能用卡片代替实际操作，收到提交后按需调用厨房等工具。"
            "收到卡片反馈可用 replace=true 原位更新来源卡。多卡用不同 id（英文，默认 main，每轮最多3张）。"
            "成功后必须简短文字接话，勿重复卡片内容、输出代码或声称已执行未完成的动作。"
        ),
        "parameters": {
            "type": "object", "additionalProperties": False, "required": ["title", "items"],
            "properties": {
                "id": TEXT, "title": TEXT, "note": TEXT, "submit": TEXT, "replace": {"type": "boolean"},
                "color": {"type": "string", "enum": list(COLORS)},
                "open": {"type": "string", "enum": list(PLACES)},
                "items": {"type": "array", "items": {"type": "object", "properties": ITEM,
                          "additionalProperties": False, "required": ["kind", "label"]}},
            },
        },
    }


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def string(v, limit=80, multiline=False, empty=False):
    check(isinstance(v, str) and len(v) <= limit and (empty or v.strip()))
    check(not re.search(r"[\x00-\x09\x0b-\x1f\x7f\u202a-\u202e\u2066-\u2069]", v))
    check(multiline or "\n" not in v)
    return v


def numeric(v):
    check(type(v) in (int, float) and abs(v) <= 1_000_000 and math.isfinite(v))
    return v


def array(v, least, most):
    check(isinstance(v, list) and least <= len(v) <= most)
    return v


def slot(v):
    check(isinstance(v, str) and re.fullmatch("[a-zA-Z][a-zA-Z0-9_-]{0,31}", v))
    return v


def validate(spec):
    check(isinstance(spec, dict) and set(spec) <= definition()["parameters"]["properties"].keys())
    check(len(encode(spec).encode()) <= 12000)
    slot(spec.get("id", "main"))
    string(spec["title"], 60)
    if "note" in spec:
        string(spec["note"], 400, True, True)
    if "submit" in spec:
        string(spec["submit"], 32, empty=True)
    check(spec.get("color", "sage") in COLORS and spec.get("open", "kitchen") in PLACES)
    check(type(spec.get("replace", False)) is bool)
    defaults, inputs, draws = [], 0, 0
    for item in array(spec["items"], 1, 10):
        check(isinstance(item, dict) and set(item) <= ITEM.keys())
        kind = item["kind"]
        check(kind in TYPES)
        string(item["label"], 100)
        if "detail" in item or kind == "flip":
            string(item["detail"], 500, True, kind != "flip")
        if "unit" in item:
            string(item["unit"], 12, empty=True)
        value = None
        if kind in ("single", "multi", "chart"):
            opts = [string(s, 42) for s in array(item["options"], 1, 12)]
            check(len(set(opts)) == len(opts))
            if kind == "chart":
                for v in array(item["values"], len(opts), len(opts)):
                    numeric(v)
                check(item.get("style", "bars") in ("bars", "line", "columns"))
            elif kind == "multi":
                value = []
        elif kind == "range":
            lo, hi = numeric(item.get("min", 0)), numeric(item.get("max", 100))
            step = numeric(item.get("step", 1))
            check(hi > lo and 0.001 <= step <= hi-lo and (hi-lo)/step <= 10000)
            value = numeric(item.get("start", lo))
            inputs += 1
        elif kind in ("toggle", "flip"):
            value = False
            inputs += int(kind == "toggle")
        elif kind == "text":
            value = ""
        elif kind == "draw":
            draws += 1
            check(draws == 1)
            value = []
        elif kind == "table":
            rows = array(item["rows"], 2, 13)
            n = len(array(rows[0], 1, 6))
            for r in rows:
                for cell in array(r, n, n):
                    string(cell, 72, empty=True)
        elif kind == "total":
            check(inputs > 0)
            for v in array(item["values"], inputs, inputs):
                numeric(v)
        defaults.append(value)
    validate_state(spec, defaults)
    return defaults


def validate_state(spec, state):
    items = spec["items"]
    check(len(encode(state).encode()) <= 48000)
    for item, v in zip(items, array(state, len(items), len(items))):
        kind = item["kind"]
        if kind == "single":
            check(v is None or v in item["options"])
        elif kind == "multi":
            opts = item["options"]
            check(all(x in opts for x in array(v, 0, len(opts))) and len(set(v)) == len(v))
        elif kind == "range":
            lo = item.get("min", 0)
            check(lo <= numeric(v) <= item.get("max", 100))
            ratio = (v-lo)/item.get("step", 1)
            check(abs(ratio-round(ratio)) < 1e-7)
        elif kind in ("flip", "toggle"):
            check(type(v) is bool)
        elif kind == "text":
            string(v, 320, True, True)
        elif kind == "draw":
            count = 0
            for stroke in array(v, 0, 80):
                array(stroke, 3, 2049)
                check(len(stroke) % 2 == 1 and number(stroke[0]) < 5)
                check(all(number(x) <= 1000 for x in stroke[1:]))
                count += (len(stroke)-1)//2
            check(count <= 3500)
        else:
            check(v is None)


def submission(spec, state):
    check(spec.get("submit"), "local_only", 409)
    lines = ["【交互卡片 · " + spec["title"] + "】", spec["submit"]]
    for item, v in zip(spec["items"], state):
        kind = item["kind"]
        if kind == "single":
            check(v is not None, "choose_first", 409)
        elif kind == "multi":
            v = "、".join(v) or "未选"
        elif kind == "range":
            v = str(v) + item.get("unit", "")
        elif kind == "toggle":
            v = "是" if v else "否"
        elif kind == "draw" and v:
            v = "附上我的画"
        elif kind != "text" or not v.strip():
            continue
        lines.append(item["label"] + "：" + v)
    text = "\n".join(lines).strip()
    check(len(text) <= 1800, "too_long", 413)
    return text


# Markers on the chat message contain only slot names. Drawings, drafts and
# revisions never enter the conversation transcript or provider prompt.
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS gt_card_plan(
         sid TEXT,prompt INTEGER,slot TEXT,spec TEXT,expires INTEGER,
         PRIMARY KEY(sid,prompt,slot))""",
    """CREATE TABLE IF NOT EXISTS gt_card_view(
         sid TEXT,mid INTEGER,slot TEXT,via INTEGER,rev INTEGER,spec TEXT,state TEXT,
         PRIMARY KEY(sid,mid,slot,via))""",
    """CREATE TABLE IF NOT EXISTS gt_card_intent(
         nonce TEXT PRIMARY KEY,sid TEXT,mid INTEGER,slot TEXT,via INTEGER,rev INTEGER,
         digest TEXT,expires INTEGER,UNIQUE(sid,mid,slot,via,rev))""",
    "CREATE INDEX IF NOT EXISTS gt_card_replies ON gt_card_view(via)",
    "CREATE INDEX IF NOT EXISTS gt_card_origin ON gt_card_view(mid)",
)
CLEAN = """DELETE FROM gt_card_view WHERE mid=OLD.id OR via=OLD.id;
           DELETE FROM gt_card_plan WHERE prompt=OLD.id;
           DELETE FROM gt_card_intent WHERE mid=OLD.id;"""


def installed(db):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gt_card_view'").fetchone())


def setup(db):
    for statement in SCHEMA:
        db.execute(statement)
    db.execute(f"CREATE TRIGGER IF NOT EXISTS gt_card_remove AFTER DELETE ON messages BEGIN {CLEAN} END")
    db.execute(f"""CREATE TRIGGER IF NOT EXISTS gt_card_forget AFTER UPDATE OF meta ON messages
                WHEN json_valid(NEW.meta) AND json_extract(NEW.meta,'$.web_deleted') IS NOT NULL
                BEGIN {CLEAN} END""")
    for table in ("gt_card_plan", "gt_card_intent"):
        db.execute("DELETE FROM " + table + " WHERE expires<?", (int(time.time()),))


class Tool(journal.Tool):
    def run(self, args, job):
        validate(args)
        b, key = self.b, args.get("id", "main")
        with journal.session(b.store.path, b, job) as (db, _):
            setup(db)
            rows = db.execute("SELECT slot,spec FROM gt_card_plan WHERE sid=? AND prompt=?",
                              (b.sid, b.mid)).fetchall()
            others = [r for r in rows if r[0] != key]
            check(len(others) < 3, "card_limit", 409)
            if args.get("replace"):
                check(not any(json.loads(r[1]).get("replace") for r in others), "one_update", 409)
                check(origin(db, b.sid, b.mid), "no_current_submission", 409)
            db.execute("INSERT OR REPLACE INTO gt_card_plan VALUES(?,?,?,?,?)",
                       (b.sid, b.mid, key, encode(args), int(time.time())+1800))
        return {"status": "success", "card": key, "state": "on_final_reply",
                "next": "用简短文字完成本轮回复。卡片随回复展示，未执行其他操作。"}


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def latest(db, sid, mid, key, through=2**63-1):
    return db.execute("""SELECT via,rev,spec,state FROM gt_card_view
                      WHERE sid=? AND mid=? AND slot=? AND via<=? ORDER BY via DESC LIMIT 1""",
                      (sid, mid, key, through)).fetchone()


def origin(db, sid, prompt):
    # A title, a pasted message or a model-supplied source id cannot authorize
    # replacement. Only this same chat's exact confirmed form submission can.
    row = db.execute("""SELECT i.mid,i.slot,i.via,i.rev,i.digest,m.text FROM messages m
        JOIN gt_card_intent i ON i.nonce=json_extract(m.meta,'$.client_request_id')
        WHERE m.id=? AND m.direction='in' AND json_extract(m.meta,'$.api_session')=?
        AND i.sid=? AND i.expires>=? AND json_extract(m.meta,'$.web_deleted') IS NULL""",
        (prompt, sid, sid, int(time.time()))).fetchone()
    if row and digest(row[5]) == row[4]:
        current = latest(db, sid, row[0], row[1])
        if current and tuple(current[:2]) == tuple(row[2:4]):
            return row[0], row[1]
    return None


def marker(db, mid, meta, slots, refresh):
    extra = {}
    if slots:
        extra["interactive_cards"] = slots
    if refresh:
        extra["card_refresh"] = refresh
    if extra:
        db.execute("UPDATE messages SET meta=? WHERE id=?", (encode({**meta, **extra}), mid))
        meta.update(extra)


def publish(db, mid, meta, quiet=False):
    """Called inside the API/Codex reply transaction, before thought sealing."""
    if not installed(db):
        return
    sid, prompt = meta["api_session"], int(meta["reply_to"])
    db.execute("SAVEPOINT gt_publish_cards")
    try:
        plans = db.execute("""SELECT slot,spec FROM gt_card_plan WHERE sid=? AND prompt=?
                           AND expires>=? ORDER BY rowid""", (sid, prompt, int(time.time()))).fetchall()
        db.execute("DELETE FROM gt_card_plan WHERE sid=? AND prompt=?", (sid, prompt))
        if not quiet and meta["finish_reason"] == "completed":
            slots, refresh = [], []
            for key, raw in plans:
                spec = json.loads(raw)
                state = validate(spec)
                previous = origin(db, sid, prompt) if spec.get("replace") else None
                if previous:
                    target, key = previous
                    refresh.append(target)
                else:
                    # If another device edited the form while the model ran,
                    # the new card is independent. Never clobber the new input.
                    target = mid
                    slots.append(key)
                db.execute("INSERT INTO gt_card_view VALUES(?,?,?,?,0,?,?)",
                           (sid, target, key, mid, raw, encode(state)))
            marker(db, mid, meta, slots, refresh)
    except (sqlite3.Error, Error, ValueError, KeyError, TypeError, OverflowError):
        db.execute("ROLLBACK TO gt_publish_cards")
    finally:
        db.execute("RELEASE gt_publish_cards")


def copy_cards(db, old, new, source, meta, through):
    """A fork owns a snapshot up to the chosen cut, never a mutable alias."""
    if not source.get("interactive_cards") or meta.get("source") != "web_fork" or not installed(db):
        return
    slots = []
    for key in source["interactive_cards"]:
        row = latest(db, source["api_session"], old, key, through)
        if row:
            db.execute("INSERT INTO gt_card_view VALUES(?,?,?,?,0,?,?)",
                       (meta["api_session"], new, key, new, row[2], row[3]))
            slots.append(key)
    marker(db, new, meta, slots, [])


def materialize(db, sid, mid):
    row = db.execute("""SELECT meta FROM messages WHERE id=? AND direction='out' AND kind='reply'
                      AND json_extract(meta,'$.api_session')=? AND json_extract(meta,'$.web_deleted') IS NULL""",
                     (mid, sid)).fetchone()
    if not row:
        return []
    meta = json.loads(row[0])
    cards = []
    for key in meta.get("interactive_cards", []):
        current = latest(db, sid, mid, key)
        if current:
            via, rev, spec, state = current
            cards.append(dict(mid=mid, id=key, via=via, rev=rev, spec=json.loads(spec), state=json.loads(state)))
    return cards


def operate(path, data):
    sid, op = string(data["sid"], 160), data["op"]
    check(op in ("read", "save", "prepare"))
    with closing(sqlite3.connect(path, timeout=4)) as db, db:
        db.execute("BEGIN" if op == "read" else "BEGIN IMMEDIATE")
        if op == "read":
            keys(data, "op", "sid", "ids")
            ids = {number(i) for i in array(data["ids"], 1, 32)}
            return {"cards": [c for mid in ids for c in materialize(db, sid, mid)] if installed(db) else []}
        keys(data, "op", "sid", "mid", "id", "via", "rev", *(["state"] if op == "save" else []))
        mid, key = number(data["mid"]), slot(data["id"])
        check(installed(db), "missing", 404)
        card = next((c for c in materialize(db, sid, mid) if c["id"] == key), None)
        check(card, "missing", 404)
        via, rev = number(data["via"]), number(data["rev"])
        if (via, rev) != (card["via"], card["rev"]):
            if op == "save" and via == card["via"] and encode(card["state"]) == encode(data["state"]):
                return {"card": card}
            raise Error("changed", 409)
        if op == "save":
            validate_state(card["spec"], data["state"])
            if encode(data["state"]) != encode(card["state"]):
                db.execute("""UPDATE gt_card_view SET state=?,rev=rev+1
                              WHERE sid=? AND mid=? AND slot=? AND via=? AND rev=?""",
                           (encode(data["state"]), sid, mid, key, via, rev))
                card.update(rev=rev+1, state=data["state"])
            return {"card": card}
        text = submission(card["spec"], card["state"])
        now = int(time.time())
        db.execute("DELETE FROM gt_card_intent WHERE expires<?", (now,))
        address = (sid, mid, key, via, rev)
        db.execute("INSERT OR IGNORE INTO gt_card_intent VALUES(?,?,?,?,?,?,?,?)",
                   (str(uuid.uuid4()), *address, digest(text), now+3600))
        nonce = db.execute("""SELECT nonce FROM gt_card_intent
                          WHERE sid=? AND mid=? AND slot=? AND via=? AND rev=?""", address).fetchone()[0]
        check(not db.execute("""SELECT 1 FROM messages WHERE id>? AND direction='in'
                AND json_extract(meta,'$.api_session')=? AND json_extract(meta,'$.client_request_id')=? LIMIT 1""",
                (mid, sid, nonce)).fetchone(), "already_sent", 409)
        return {"text": text, "nonce": nonce}


def install(relay):
    @relay.app.post("/app/cards")
    async def inline_cards(request: Request):
        try:
            check(request.headers.get("authorization", "").startswith("Bearer "), "unauthorized", 401)
            relay.check_auth(request)
            check(not request.query_params and request.headers.get("content-type", "").split(";")[0] == "application/json")
            data = await body_of(request, 60000)
            return response(await asyncio.to_thread(operate, relay.DB_PATH, data))
        except HTTPException as exc:
            return response({"error": "unauthorized"}, exc.status_code)
        except Error as exc:
            return response({"error": exc.code}, exc.status)
        except (TypeError, KeyError, ValueError, OverflowError, RecursionError):
            return response({"error": "invalid"}, 400)
        except (sqlite3.Error, OSError):
            return response({"error": "storage"}, 503)

