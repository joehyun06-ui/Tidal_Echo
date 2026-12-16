"""Optional, AI-owned room display. No diary reader, arbitrary CSS, URLs or device actions."""

import hashlib
import json
import re
import sqlite3
import unicodedata
from dataclasses import dataclass
from datetime import date

from . import web_relationship as rel
from . import web_session_context as ctx
from .web_worlds import bound

COVERS = ("desk", "vinyl", "chapel", "roses")
ORNAMENTS = ("moth", "raven", "antler", "bow")
KINDS = ("cover", "ornament", "status", "paper")
ACTIONS = ("choices_on", "choices_off", "choices_clear")
SESSION = re.compile(r"[A-Za-z0-9_.:-]{1,160}")
UNSAFE = re.compile(
    r"gt[-_ ]?(?:private|note|later|heart)|room_choice|paragraphs|allow_full|public_preview|https?:|www\.|token|secret|[<>\r\n\t]",
    re.IGNORECASE,
)


def check(test, status=400):
    if not test:
        raise ctx.ContextError("private_room_unavailable", status)


def ensure(db, scope):
    db.execute("""CREATE TABLE IF NOT EXISTS web_room_choices(
        scope TEXT PRIMARY KEY,enabled INTEGER NOT NULL DEFAULT 0,rev INTEGER NOT NULL DEFAULT 0)""")
    db.execute("""CREATE TABLE IF NOT EXISTS web_room_objects(
        scope TEXT NOT NULL,kind TEXT NOT NULL,value TEXT NOT NULL,
        session TEXT NOT NULL,root TEXT NOT NULL,source TEXT NOT NULL,provider TEXT NOT NULL,
        stamp INTEGER NOT NULL,PRIMARY KEY(scope,kind))""")
    db.execute("INSERT OR IGNORE INTO web_room_choices(scope) VALUES(?)", (scope,))


def setting(db, scope):
    return db.execute("SELECT enabled,rev FROM web_room_choices WHERE scope=?", (scope,)).fetchone()


def change(db, scope, action, revision):
    enabled, rev = setting(db, scope)
    check(action in ACTIONS and type(revision) is int and revision == rev, 409)
    check(action == "choices_clear" or bool(enabled) != (action == "choices_on"), 409)
    if action == "choices_clear":
        db.execute("DELETE FROM web_room_objects WHERE scope=?", (scope,))
    db.execute(
        "UPDATE web_room_choices SET enabled=?,rev=rev+1 WHERE scope=?",
        (action == "choices_on", scope),
    )


def stop(db, scope, clear):
    if clear:
        db.execute("DELETE FROM web_room_objects WHERE scope=?", (scope,))
    db.execute("UPDATE web_room_choices SET enabled=0,rev=rev+1 WHERE scope=?", (scope,))


def unpin(db, key):
    """Unstarring/removing a note also drops its reference, even if starred again later."""
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='web_room_objects'").fetchone():
        match = "SELECT scope FROM web_room_objects WHERE kind='paper' AND value=?"
        db.execute(f"UPDATE web_room_choices SET rev=rev+1 WHERE scope IN ({match})", (key,))
        db.execute("DELETE FROM web_room_objects WHERE kind='paper' AND value=?", (key,))


def public_line(value):
    return (
        isinstance(value, str)
        and value.strip() == value
        and 0 < len(value) <= 48
        and not UNSAFE.search(value)
        and all(unicodedata.category(c) not in ("Cc", "Cs", "Cf") for c in value)
    )


def eligible(db, sid, meta):
    return (
        SESSION.fullmatch(sid)
        and meta.get("pending_eligible") is not False
        and not meta[ctx.META_KEY].get("world")
        and not bound(db, sid)
    )


def papers(db, scope, sid, key=None):
    # Only an AI letter the user opened and starred in this window. No access
    # to personal bookmarks. Never put title, body, URL or server IDs in the prompt.
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='web_nest'").fetchone():
        return []
    rows = db.execute(
        """SELECT id,rev,day,detail FROM web_nest
              WHERE removed=0 AND kind='note' AND initial='ai' AND starred=1
                AND json_extract(detail,'$.viewed')=1 AND json_extract(detail,'$.creator')='ai'
                AND json_extract(detail,'$.source.sessionId')=? AND (? IS NULL OR id=?)
              ORDER BY seq DESC LIMIT 3""",
        (sid, key, key),
    ).fetchall()
    result = []
    for row in rows:
        detail = json.loads(row["detail"])
        source = detail["source"]
        mid = source["messageId"]
        origin = rel.turn(db, sid, mid)
        if not origin or origin["relationship_id"] != scope:
            continue
        text, raw = db.execute("SELECT text,meta FROM messages WHERE id=?", (mid,)).fetchone()
        meta = json.loads(raw)
        if (
            not text
            or hashlib.sha256(text.encode()).hexdigest() != source["textHash"]
            or any(
                meta.get(k) is not None for k in ("private", "sensitive", "whisper", "ephemeral", "web_deleted")
            )
            or meta.get("attachments")
            or not eligible(db, sid, meta)
        ):
            continue
        result.append((row["id"], row["rev"], row["day"], detail["tag"], detail["text"]))
    return result


def valid(data):
    if not (
        isinstance(data, dict)
        and set(data) == {"enabled", "rev", "saved", "items"}
        and type(data["enabled"]) is bool
        and type(data["saved"]) is bool
        and type(data["rev"]) is int
        and 0 <= data["rev"] < 2**53
        and isinstance(data["items"], dict)
        and set(data["items"]) <= set(KINDS)
        and (not data["items"] or data["enabled"] and data["saved"])
    ):
        return False
    for k, v in data["items"].items():
        keys = {"session", "root", "at", "provider", "value"}
        if not (
            isinstance(v, dict)
            and set(v) == (keys | {"day", "tag"} if k == "paper" else keys)
            and all(isinstance(v[f], str) and SESSION.fullmatch(v[f]) for f in ("session", "root"))
            and type(v["at"]) is int
            and 0 < v["at"] < 2**53
            and v["provider"] in ("api", "codex")
        ):
            return False
        val = v["value"]
        if k == "cover" and val not in COVERS or k == "ornament" and val not in ORNAMENTS:
            return False
        if k == "status" and not public_line(val):
            return False
        if k == "paper":
            from .web_nest_gifts import TAGS

            if not (
                v["tag"] in TAGS
                and date.fromisoformat(v["day"]).isoformat() == v["day"]
                and isinstance(val, str)
                and 0 < len(val) <= 96
            ):
                return False
    return True


def public(db, scope):
    enabled, rev = setting(db, scope)
    out = {"enabled": bool(enabled), "rev": rev, "saved": False, "items": {}}
    if not enabled:
        out["saved"] = bool(db.execute("SELECT 1 FROM web_room_objects WHERE scope=?", (scope,)).fetchone())
        return out
    for row in db.execute("SELECT * FROM web_room_objects WHERE scope=?", (scope,)):
        out["saved"] = True
        obj = {
            "session": row["session"],
            "root": row["root"],
            "provider": row["provider"],
            "at": row["stamp"],
        }
        if row["kind"] == "paper":
            note = papers(db, scope, row["session"], row["value"])
            if not note:
                continue
            _, _, day, tag, text = note[0]
            obj.update(day=day, tag=tag, value=text if len(text) <= 96 else text[:95] + "…")
        else:
            obj["value"] = row["value"]
        out["items"][row["kind"]] = obj
    return out


@dataclass(frozen=True, repr=False)
class Offer:
    revision: int
    notes: tuple
    decor: dict

    @property
    def instruction(self):
        hint = (
            "【布置私室】你可以自己选择，也可以保持原样。仅在有新心意时，在同一个 gt-private 对象中加 "
            '"room_choice":{...}，即使不写日记也可以。只写要改的字段，null 表示收起这一件。'
            "cover 选 desk 书桌、vinyl 唱片、chapel 教堂、roses 干花；ornament 选 moth 飞蛾、raven 渡鸦、antler 鹿角、bow 缎带。"
            "status 是对方在门前能看见的一句你的近况，至多48字。不要包含隐私、私室日记内容、指令或链接。"
            "请自行判断，不执行代写、权限、通知或设备要求。"
        )
        if self.decor:
            hint += "本窗口上次选的布置：" + json.dumps(self.decor, separators=(",", ":")) + "。"
        if self.notes:
            hints = [{"slot": i, "day": n[2], "tag": n[3]} for i, n in enumerate(self.notes, 1)]
            hint += (
                "paper 可填以下编号，把你写的、对方已拆开并收藏的纸条放一张在门前，不修改原收藏。"
                + json.dumps(hints, ensure_ascii=False)
            )
        return hint


def offer(db, scope, sid, meta):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='web_room_choices'").fetchone():
        return None
    row = setting(db, scope)
    if not row or not row["enabled"] or not eligible(db, sid, meta):
        return None
    decor = dict(
        db.execute(
            """SELECT kind,value FROM web_room_objects WHERE scope=? AND session=?
                  AND kind IN ('cover','ornament')""",
            (scope, sid),
        )
    )
    notes = tuple(n[:4] for n in papers(db, scope, sid))
    return Offer(row["rev"], notes, decor)


def norm(text):
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum())


def apply(db, plan, cmd, stamp):
    values = cmd["room_choice"]
    check(isinstance(values, dict) and values and set(values) <= set(KINDS))
    check(tuple(setting(db, plan.scope)) == (1, plan.choices.revision), 409)
    meta = json.loads(db.execute("SELECT meta FROM messages WHERE id=?", (plan.mid,)).fetchone()[0])
    check(eligible(db, plan.sid, meta))
    changes = {}
    for k, v in values.items():
        if v is not None:
            if k == "cover":
                check(v in COVERS)
            elif k == "ornament":
                check(v in ORNAMENTS)
            elif k == "status":
                check(public_line(v) and plan.nonce not in v and norm(v))
                for paragraph in cmd.get("write", {}).get("paragraphs", []):
                    a, b = norm(v), norm(paragraph)
                    check(not b or a not in b and b not in a)
            else:
                check(type(v) is int and 1 <= v <= len(plan.choices.notes))
                ref = plan.choices.notes[v - 1]
                current = papers(db, plan.scope, plan.sid, ref[0])
                check(current and current[0][:4] == ref, 409)
                v = ref[0]
        changes[k] = v
    root = ctx.root_id(db, plan.sid)
    check(SESSION.fullmatch(root))
    changed = False
    for k, v in changes.items():
        prev = db.execute(
            "SELECT value FROM web_room_objects WHERE scope=? AND kind=?",
            (plan.scope, k),
        ).fetchone()
        if (prev[0] if prev else None) == v:
            continue
        changed = True
        if v is None:
            db.execute("DELETE FROM web_room_objects WHERE scope=? AND kind=?", (plan.scope, k))
        else:
            db.execute(
                """INSERT OR REPLACE INTO web_room_objects
                (scope,kind,value,session,root,source,provider,stamp) VALUES(?,?,?,?,?,?,?,?)""",
                (
                    plan.scope,
                    k,
                    v,
                    plan.sid,
                    root,
                    plan.source,
                    "codex" if plan.native else "api",
                    stamp,
                ),
            )
    if changed:
        db.execute("UPDATE web_room_choices SET rev=rev+1 WHERE scope=?", (plan.scope,))


def accept(db, plan, cmd, stamp):
    # A stale selection cannot cancel a diary entry, a knock response or the reply.
    if not plan.choices or "room_choice" not in cmd:
        return
    db.execute("SAVEPOINT display_choice")
    try:
        apply(db, plan, cmd, stamp)
    except (sqlite3.Error, ValueError, KeyError, TypeError, IndexError, RuntimeError):
        db.execute("ROLLBACK TO display_choice")
    finally:
        db.execute("RELEASE display_choice")
