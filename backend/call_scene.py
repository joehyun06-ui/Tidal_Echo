"""Per-turn call controls. Audio, file names and the call key stay off the model path."""

import json
import secrets
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass

from . import web_calls as calls
from . import web_private_room as room

BEDS = {
    "rain": "窗雨",
    "sea": "海浪",
    "wind": "林风",
    "fire": "壁炉",
    "white": "白噪音",
    "pink": "粉红噪音",
    "brown": "棕色噪音",
}
STATES = {
    "playing": "播放中",
    "paused": "暂停",
    "ended": "已结束",
    "stopped": "已停止",
    "loading": "尚未确认",
    "error": "未能播放",
}


def setup(db):
    db.execute("""CREATE TABLE IF NOT EXISTS web_call_scene(
        k TEXT PRIMARY KEY, rid TEXT NOT NULL, report TEXT NOT NULL,
        reply INTEGER, issued INTEGER, command TEXT)""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS close_call_scene AFTER UPDATE OF ended ON web_calls
        WHEN NEW.ended IS NOT NULL BEGIN DELETE FROM web_call_scene WHERE k=NEW.k; END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS drop_call_scene AFTER DELETE ON web_calls
        BEGIN DELETE FROM web_call_scene WHERE k=OLD.k; END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS invalidate_call_scene AFTER DELETE ON messages
        BEGIN DELETE FROM web_call_scene WHERE reply=OLD.id
        OR rid=CASE WHEN json_valid(OLD.meta) THEN json_extract(OLD.meta,'$.client_request_id') END; END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS edit_call_scene AFTER UPDATE OF text,kind,meta ON messages
        WHEN NEW.kind!=OLD.kind OR NEW.text!=OLD.text OR instr(NEW.meta,'"web_deleted"')>0
        BEGIN DELETE FROM web_call_scene WHERE reply=OLD.id
        OR rid=CASE WHEN json_valid(OLD.meta) THEN json_extract(OLD.meta,'$.client_request_id') END; END""")


def library(count):
    return {
        "piano": "窗边微光（原创轻钢琴）",
        **{str(i): f"本机第{i}首" for i in range(1, count + 1)},
    }


def integer(value, low, high):
    return type(value) is int and low <= value <= high


def bind(db, key, rid, report):
    # A fresh input invalidates any earlier decision, including on opt-out.
    # The phone can still hold a live lease created just before a server update.
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='web_call_scene'"
    ).fetchone():
        setup(db)
    db.execute("DELETE FROM web_call_scene WHERE k=?", (key,))
    if report is None:
        return
    calls.check(
        isinstance(report, dict)
        and report.keys() == {"main", "bed", "count", "remaining"}
    )
    calls.check(
        integer(report["count"], 0, 12) and integer(report["remaining"], 0, 7200)
    )
    for lane, catalog in (("main", library(report["count"])), ("bed", BEDS)):
        item = report[lane]
        calls.check(isinstance(item, dict) and item.keys() == {"id", "state"})
        calls.check(
            isinstance(item["id"], str) and (item["id"] in catalog or item["id"] == "")
        )
        calls.check(isinstance(item["state"], str) and item["state"] in STATES)
        calls.check(item["id"] or item["state"] in ("stopped", "error", "ended"))
    db.execute(
        "INSERT INTO web_call_scene(k,rid,report) VALUES(?,?,?)",
        (key, rid, json.dumps(report)),
    )


def consume(db, sid, call, mid, now):
    # Only the same authenticated live phone can collect the latest delivery once.
    row = db.execute(
        "SELECT * FROM web_call_scene WHERE k=? AND rid=?",
        (call["k"], call["last_request"]),
    ).fetchone()
    if not row:
        return {"pending": False, "command": None}
    calls.answer(db, sid, call, mid)
    if not row["reply"]:
        return {"pending": True, "command": None}
    calls.check(row["reply"] == mid, "lost", 404)
    db.execute("DELETE FROM web_call_scene WHERE k=?", (call["k"],))
    fresh = 0 <= now - row["issued"] <= 15
    return {"pending": False, "command": json.loads(row["command"]) if fresh else None}


def valid_command(value, count):
    if not value or set(value) - {"main", "bed", "minutes", "loop"}:
        return False
    if "minutes" in value and not integer(value["minutes"], 0, 120):
        return False
    if "loop" in value and type(value["loop"]) is not bool:
        return False
    if "bed" in value and value["bed"] not in (*BEDS, "pause", "resume", "stop"):
        return False
    if "main" in value:
        songs = value["main"]
        if isinstance(songs, list):
            if not 1 <= len(songs) <= 13 or not all(
                isinstance(i, str) and i in library(count) for i in songs
            ):
                return False
            return len(songs) == len(set(songs))
        if songs not in ("pause", "resume", "next", "stop"):
            return False
    return True


@dataclass(repr=False)
class Turn:
    path: object
    sid: str
    mid: int
    native: tuple | None
    nonce: str
    rid: str
    key: str
    report: dict
    source: tuple

    @property
    def instruction(self):
        tracks = library(self.report["count"])

        def describe(lane, catalog):
            item = self.report[lane]
            return catalog.get(item["id"], "") + STATES[item["state"]]

        return (
            "【仅本轮电话 · 陪伴音景】对方允许你选择，可不操作。"
            "手机回报主轨"
            + describe("main", tracks)
            + "，环境音"
            + describe("bed", BEDS)
            + "，定时剩余秒数（0 表示未定时）"
            + str(self.report["remaining"])
            + "。"
            "只能选以下编号。主轨曲库"
            + json.dumps(tracks, ensure_ascii=False)
            + "，环境音"
            + json.dumps(BEDS, ensure_ascii=False)
            + "。不要猜本机曲名或声音。"
            "想放歌、铺环境音或按对方要求调整时，正文结束后换行，单独一行写一次私有指令，行尾不加标点。示例\n"
            '<gt-sound>{"gt_sound":"'
            + self.nonce
            + '","main":["piano"],"bed":"rain","minutes":20,"loop":true}</gt-sound>\n'
            "字段均可省略（保留 gt_sound 和至少一个操作）。main 是不重复的编号歌单或 next，bed 是单个环境音编号。"
            "两轨也都可写 pause/resume/stop。minutes 为整个音景定时1至120分钟，0取消。loop 控制歌单循环。"
            "不要覆盖对方手动的暂停和停止，不要频繁切换，先尊重安静和拒绝。"
            "指令放在其他私有尾标之前。正文必须有一句正常回答，不复述指令，不说已经放出声音，等下轮手机确认。"
        )

    def parse(self, raw):
        try:
            obj = json.loads(raw, object_pairs_hook=room.distinct)
            if (
                isinstance(obj, dict)
                and obj.pop("gt_sound", None) == self.nonce
                and valid_command(obj, self.report["count"])
            ):
                return obj
        except (ValueError, TypeError, RecursionError):
            pass
        return None

    def deliver(self, db, reply, command):
        scope, digest, meta = room.active(db, self.sid, self.mid, self.native, reply)
        if (scope, digest) != self.source or meta.get("client_request_id") != self.rid:
            return
        now = int(time.time())
        db.execute(
            """UPDATE web_call_scene SET reply=?,issued=?,command=?
            WHERE k=? AND rid=? AND reply IS NULL AND EXISTS(
            SELECT 1 FROM web_calls WHERE k=? AND last_request=? AND sid=? AND ended IS NULL
            AND seen>? AND started>?)""",
            (
                reply,
                now,
                json.dumps(command),
                self.key,
                self.rid,
                self.key,
                self.rid,
                self.sid,
                now - calls.LEASE_SECONDS,
                now - calls.MAX_SECONDS,
            ),
        )

    def commit(self, reply, command, db):
        try:
            if db is not None:
                self.deliver(db, reply, command)
            else:
                with room.transaction(self.path, self.native) as conn:
                    self.deliver(conn, reply, command)
        except Exception:  # noqa: BLE001 - optional audio never blocks delivery
            return


def offer(path, sid, mid, native, nonce):
    try:
        with closing(sqlite3.connect(path, timeout=0.4)) as db:
            db.row_factory = sqlite3.Row
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='web_call_scene'"
            ).fetchone():
                return None
            now = int(time.time())
            row = db.execute(
                """SELECT c.k,c.last_request,s.report FROM web_calls c
                JOIN web_call_scene s ON s.k=c.k AND c.last_request=s.rid
                JOIN messages m ON m.id=? AND json_extract(m.meta,'$.client_request_id')=s.rid
                WHERE c.sid=? AND c.ended IS NULL AND c.seen>? AND c.started>?
                AND s.reply IS NULL AND json_type(m.meta,'$.web_context_v1.web_call')='object'""",
                (mid, sid, now - calls.LEASE_SECONDS, now - calls.MAX_SECONDS),
            ).fetchone()
            if not row:
                return None
            if native:
                db.execute("ATTACH DATABASE ? AS native", (str(native[0]),))
            scope, digest, _ = room.active(db, sid, mid, native)
            return Turn(
                path,
                sid,
                mid,
                native,
                nonce or secrets.token_hex(12),
                row[1],
                row[0],
                json.loads(row[2]),
                (scope, digest),
            )
    except Exception:  # noqa: BLE001 - optional, never fall back to unverified data
        return None
