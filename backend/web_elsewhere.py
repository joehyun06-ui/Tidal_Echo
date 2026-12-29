"""Fiction-only context. Project the timeline from still-visible, delivered pairs."""
from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
import re
import sqlite3
import uuid

from . import web_session_context as ctx, web_worlds as w, web_au_play as play

PERSONA = ("这是两人共同创作的虚构故事。你是故事里的我，称对方为你。只用本世界给出的资料，"
           "不调用外部工具，不改变世界以外的任何状态。自然延续场景，主动推进一件具体的事，"
           "给对方留出回应空间。绝不代写对方的台词、感受或选择，不在结尾列选项。")
MODES = {"none": "双方都不记得现实中的彼此", "ai": "仅叙述者（晏川）记得现实，对方不记得",
         "user": "仅用户记得现实，叙述者不记得，不能认出或暗示前缘", "both": "双方都记得现实中的彼此"}
LIMITS = {"recall": 800, "meeting": 500, "opening": 1200, "lore": 2600}
EMPTY = {"mode": "none", **dict.fromkeys(LIMITS, "")}
BOARD = ("clock", "place", "bond", "mood", "event", "threads")
PRIVATE = ("web_deleted", "private", "whisper", "sensitive", "ephemeral", "autonomous",
           "private_inline", "temporary")


def entries(value):
    for line in value.splitlines():
        if not line.strip():
            continue
        names, sep, fact = line.replace("｜", "|", 1).partition("|")
        words = [s.strip().casefold() for s in re.split("[,，、]", names) if s.strip()]
        w.check(sep and 1 <= len(words) <= 8 and max(map(len, words)) <= 40
                and 0 < len(fact.strip()) <= 420, "lore_invalid")
        yield words, fact.strip()


def profile(v):
    w.keys(v, *EMPTY)
    w.check(v["mode"] in tuple(MODES))
    w.check(all(ctx._valid_text(v[k], n) for k, n in LIMITS.items()))
    w.check(len(list(entries(v["lore"]))) <= 32, "lore_invalid")
    return {k: v[k] for k in EMPTY}


def exists(c, name):
    return bool(c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def read(c, wid):
    if exists(c, "web_au_profiles"):
        r = c.execute("SELECT value FROM web_au_profiles WHERE wid=?", (wid,)).fetchone()
        if r:
            return profile(json.loads(r[0]))
    return dict(EMPTY)


def in_world(path, sid):
    with closing(sqlite3.connect(path, timeout=5)) as c:
        return bool(w.bound(c, sid))


def digest(row):
    return hashlib.sha256(w.dump([row["question"], row["answer"]]).encode()).hexdigest()


def board(value):
    w.keys(value, *BOARD)
    w.check(all(ctx._valid_text(value[k], 220) for k in BOARD) and value["event"].strip())
    return {k: value[k].strip() for k in BOARD}


def pairs(c, sid, wid, *, before=2**53-1, limit=16):
    if not exists(c, "messages"):
        return []
    # A deleted, interrupted, private or different session's answer must never
    # seed a story. Keep filtering before LIMIT so old valid points stay reachable.
    visible = " AND ".join(f"json_extract({t}.meta,'$.{field}') IS NULL"
                           for t in ("q", "a") for field in PRIVATE)
    results = []
    sql = f"""SELECT a.id,a.ts,a.text AS answer,q.id AS mid,q.text AS question,
        json_extract(q.meta,'$.web_context_v1.world') AS frozen,
        json_extract(a.meta,'$.provider') AS provider
        FROM messages a JOIN messages q ON q.id=CAST(json_extract(a.meta,'$.reply_to') AS INTEGER)
        WHERE a.id<? AND a.direction='out' AND a.kind='reply' AND q.id<a.id
        AND q.direction='in' AND q.kind='user'
        AND json_extract(a.meta,'$.api_session')=? AND json_extract(q.meta,'$.api_session')=?
        AND json_extract(q.meta,'$.web_context_v1.world.id')=?
        AND json_extract(q.meta,'$.web_context_v1.world.scene.action') IS NOT 'stop'
        AND json_extract(a.meta,'$.channel')='web' AND json_extract(q.meta,'$.channel')='web'
        AND json_extract(q.meta,'$.source')='relay'
        AND json_extract(a.meta,'$.source') IN ('api_generation','codex_generation')
        AND json_extract(a.meta,'$.finish_reason')='completed'
        AND {visible} ORDER BY a.id DESC LIMIT ?"""
    annotations = exists(c, "web_au_scenes")
    for row in c.execute(sql, (before, sid, sid, wid, limit)):
        r = dict(row)
        r["frozen"] = json.loads(r["frozen"])
        r["state"] = None
        if annotations:
            saved = c.execute("""SELECT value FROM web_au_scenes WHERE reply=? AND mid=?
                                 AND sid=? AND signature=?""", (r["id"], r["mid"], sid, digest(r))).fetchone()
            if saved:
                r["state"] = board(json.loads(saved[0]))
        results.append(r)
    return results


def excerpt(s, limit):
    return " ".join(s.split())[:limit]


def summary(row):
    if row["state"]:
        return row["state"]["event"]
    if row["frozen"].get("scene", {}).get("action"):
        return excerpt(row["answer"], 150)
    return "你说「" + excerpt(row["question"], 54) + "」 我说「" + excerpt(row["answer"], 96) + "」"


def state_of(fields, rows):
    state = dict(clock=fields["timeline"], place=fields["places"], bond=fields["bond"],
                 mood="", event=fields["events"], threads=fields["threads"])
    for row in reversed(rows):
        if row["state"]:
            for k, v in row["state"].items():
                if v:
                    state[k] = "" if v == "已结束" else v
        else:
            state["event"] = summary(row)
    return {k: v[:240] for k, v in state.items()}


def memory(rows):
    # Rebuild the recap only from visible scenes. Rewrites and deletions
    # cannot leave a second independent, stale model-written summary.
    older = rows[6:][::-1]
    span = max(1, (len(older)+3)//4)
    recap = []
    for start in range(0, len(older), span):
        block = older[start:start+span]
        points = list(dict.fromkeys((0, len(block)//2, len(block)-1)))
        recap.append(" → ".join(summary(block[i])[:(174//len(points))] for i in points))
    return recap + [summary(r)[:180] for r in reversed(rows[:6])]


def freeze(c, sid, value, text):
    wid, p = value["id"], value["profile"]
    rows = pairs(c, sid, wid, limit=80)
    trigger = ((text or "")[:12000] + "\n" + (summary(rows[0]) if rows else "")).casefold()
    details = [fact for words, fact in entries(p["lore"]) if any(word in trigger for word in words)]
    action = play.order(text)
    stage = ({"play": value.get("play") or play.DEFAULT, "action": action, "first": not rows}
             if value.get("play") or action else {})
    return {"mode": p["mode"], "recall": p["recall"] if p["mode"] in ("ai", "both") else "",
            "meeting": p["meeting"], "opening": "" if rows else p["opening"],
            "facts": details[:4], "state": state_of(value["fields"], rows), "past": memory(rows), **stage}


def guidance(s):
    extra = ("play", "action", "first") if "play" in s else ()
    w.keys(s, "mode", "recall", "meeting", "opening", "facts", "state", "past", *extra)
    direction = play.directions(*(s[k] for k in extra)) if extra else ""
    live = bool(extra and s["first"] and s["play"]["opening"] == "live")
    w.check(s["mode"] in tuple(MODES))
    w.check(all(ctx._valid_text(s[k], n) for k, n in LIMITS.items() if k != "lore"))
    w.keys(s["state"], *BOARD)
    w.check(all(ctx._valid_text(v, 240) for v in s["state"].values()))
    for key, count, size in (("facts", 4, 420), ("past", 10, 180)):
        w.check(isinstance(s[key], list) and len(s[key]) <= count
                and all(ctx._valid_text(v, size) for v in s[key]))
    data = {"记忆边界": MODES[s["mode"]], "相遇": s["meeting"],
            "状态板": s["state"], "时光带（从早到晚）": s["past"], "相关设定": s["facts"]}
    if s["opening"]:
        data["待演的第一幕" if live else "已经发生的开场，接着写"] = s["opening"]
    if s["mode"] in ("ai", "both") and s["recall"]:
        data["允许带入的现实记忆"] = s["recall"]
    return ("\n" + PERSONA + "人物一是用户（你），人物二是叙述者（我）。"
            "严格遵守记忆边界，未给出的现实细节不要编造。以上设定与下面的状态只用于剧情，"
            + ("" if live else "顺着最近的动作或悬念继续，不复述前情，不重新初见。")
            + direction + "\n" + w.dump(data))


def timeline(path, wid, provider, sid="", before=2**53-1):
    w.check(provider in ("api", "codex") and (not sid or w.SID.fullmatch(sid)))
    with w.db(path) as c:
        value = w.read_book(c, wid)
        channel = wid + ":" + provider
        row = c.execute("SELECT sid FROM web_au_rooms WHERE channel=?", (channel,)).fetchone()
        if sid:
            w.check(w.bound(c, sid) == wid, "changed", 409)
            binding = c.execute("SELECT channel FROM web_au_rooms WHERE sid=?", (ctx.root_id(c, sid),)).fetchone()
            w.check(binding and binding[0] in (None, channel), "changed", 409)
        else:
            sid = row[0] if row else ""
        rows = pairs(c, sid, wid, before=w.number(before), limit=21) if sid else []
        points = [{"id": r["id"], "ts": r["ts"], "summary": summary(r), "derived": bool(r["state"]),
                   "question": r["question"][:1200], "answer": r["answer"][:2400],
                   "action": r["frozen"].get("scene", {}).get("action", ""),
                   "clipped": len(r["question"]) > 1200 or len(r["answer"]) > 2400} for r in rows[:20]]
        latest = pairs(c, sid, wid, limit=80) if sid and (before < 2**53-1 or len(rows) > 20) else rows
        return {"sid": sid, "provider": provider, "state": state_of(value["fields"], latest),
                "points": points, "more": len(rows) > 20, "rev": value["rev"]}


def branch(path, wid, body):
    """Editable detached draft. Do not include source revisions after the cut."""
    w.keys(body, "sid", "point")
    sid, point = body["sid"], w.number(body["point"])
    w.check(isinstance(sid, str) and w.SID.fullmatch(sid))
    with w.db(path) as c:
        w.check(w.bound(c, sid) == w.ident(wid), "changed", 409)
        rows = pairs(c, sid, wid, before=point+1, limit=80)
        w.check(rows and rows[0]["id"] == point, "changed", 409)
        frozen = rows[0]["frozen"]
        fields = w.book(frozen["fields"])
        scene = frozen.get("scene", {})
        p = {**EMPTY, "mode": scene.get("mode", "none"), "recall": scene.get("recall", ""),
             "meeting": scene.get("meeting", ""), "opening": excerpt(rows[0]["answer"], 1200)}
        current = w.read_book(c, wid)
        if current["profile"]["mode"] not in ("ai", "both") or p["recall"] != current["profile"]["recall"]:
            p["recall"] = ""
        if current["rev"] == frozen["rev"]:
            p["lore"] = current["profile"]["lore"]
        state = state_of(fields, rows)
        for k, name in (("timeline", "clock"), ("places", "place"), ("bond", "bond"), ("threads", "threads")):
            # Keep permanent lore intact even when it already fills the book.
            if state[name] != fields[k][:240] and len(state[name]) <= w.MAX_BOOK - sum(map(len,fields.values())) + len(fields[k]):
                fields[k] = state[name]
        recap = "\n".join(memory(rows) + [state["mood"]])
        room = min(2000, w.MAX_BOOK - sum(len(v) for k,v in fields.items() if k != "events"))
        extra = room - len(fields["events"])
        if extra > 1:
            fields["events"] = (fields["events"] + "\n" + recap[-(extra-1):]).strip()
        # The cut is an already delivered scene, even on a live-opening branch.
        stage = {"play": {**scene["play"], "opening": "prologue"}} if scene.get("play") else {}
        return {"title": frozen["title"][:52] + " · 另一条路", "cover": current["cover"],
                "fields": w.book(fields), "profile": profile(p), **stage}


@dataclass
class Turn:
    path: str
    sid: str
    mid: int
    nonce: str
    change: dict | None = None

    @property
    def instruction(self):
        return ("在故事正文之后另起一行，仅附一次以下内部状态板，正文不提标记。只依据本轮已经发生的事，"
                "保留未完线索，不预测将来，不推测用户想法。每项一句，未知填空串，线索结束填已结束。"
                '<gt-au>{"gt_au":"' + self.nonce + '","clock":"故事时间","place":"所在地点",'
                '"bond":"两人关系","mood":"叙述者心情","event":"本轮发生的具体事件与重要细节",'
                '"threads":"未完情节"}</gt-au>')

    def parse(self, frames):
        self.change = None
        if len(frames) == 1:
            try:
                data = json.loads(frames[0])
                if isinstance(data, dict) and data.pop("gt_au", None) == self.nonce and self.nonce not in w.dump(data):
                    self.change = board(data)
            except (ValueError, TypeError, RecursionError):
                pass

    def commit(self, reply, db=None):
        if not self.change:
            return
        try:
            if db is None:
                with w.db(self.path) as conn:
                    self.commit(reply, conn)
                return
            wid = w.bound(db, self.sid)
            if not wid:
                return
            result = pairs(db, self.sid, wid, before=reply+1, limit=1)
            if not result or result[0]["id"] != reply or result[0]["mid"] != self.mid:
                return
            db.execute("""CREATE TABLE IF NOT EXISTS web_au_scenes(
                reply INTEGER PRIMARY KEY,mid INTEGER,sid TEXT,signature TEXT,value TEXT)""")
            db.execute("INSERT OR IGNORE INTO web_au_scenes VALUES (?,?,?,?,?)",
                       (reply, self.mid, self.sid, digest(result[0]), w.dump(self.change)))
        except (sqlite3.Error, ValueError, OSError, TypeError):
            # The public pair is authoritative, and remains readable without a card.
            return


def turn(path, sid, mid):
    if in_world(path, sid):
        return Turn(path, sid, mid, uuid.uuid4().hex)
    return None

