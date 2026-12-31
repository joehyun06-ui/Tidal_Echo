"""Single-owner Web private diary. Only a bound final reply can create or grant."""
import asyncio
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import re
import secrets
import sqlite3
import time

from . import web_relationship as rel
from . import web_room_choices as decor
from .web_mcp_credentials import cipher
from .web_session_context import ContextError, META_KEY, zone


def require(ok, status=400):
    if not ok:
        raise ContextError("private_room_unavailable", status)


def token():
    return secrets.token_hex(16)


def now():
    return int(time.time())


@contextmanager
def transaction(path, native=None):
    with closing(sqlite3.connect(path, timeout=2)) as db:
        db.row_factory = sqlite3.Row
        if native:
            db.execute("ATTACH DATABASE ? AS native", (str(native[0]),))
        db.execute("BEGIN IMMEDIATE")
        yield db
        db.commit()


def ensure_work(db):
    # Page IDs bind reviews. A separate slot per input binds new writing.
    db.execute("""CREATE TABLE IF NOT EXISTS web_private_work(
        scope TEXT NOT NULL, page TEXT NOT NULL, source TEXT NOT NULL, nonce TEXT NOT NULL,
        expires INTEGER NOT NULL, PRIMARY KEY(scope,page))""")


def ensure_receipts(db):
    db.execute("""CREATE TABLE IF NOT EXISTS web_private_receipts(
        scope TEXT NOT NULL, lane TEXT PRIMARY KEY, outcome TEXT NOT NULL
        CHECK(outcome IN ('saved','unsaved')))""")


def ensure(db):
    ensure_receipts(db)
    ensure_work(db)
    scope = rel.freeze(db)["relationship_id"]
    db.execute("""CREATE TABLE IF NOT EXISTS web_private_room(
        scope TEXT PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 0,
        revision INTEGER NOT NULL DEFAULT 0, next_write INTEGER NOT NULL DEFAULT 0)""")
    db.execute("""CREATE TABLE IF NOT EXISTS web_private_pages(
        id TEXT PRIMARY KEY, scope TEXT NOT NULL, owner TEXT NOT NULL CHECK(owner='ai'),
        day TEXT, title TEXT, preview TEXT, sealed BLOB NOT NULL,
        allow_full INTEGER NOT NULL, excerpt TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('closed','pending','declined','available','read')),
        knock TEXT, next_review INTEGER NOT NULL DEFAULT 0,
        access TEXT CHECK(access IN ('full','excerpt')), offered INTEGER NOT NULL DEFAULT 0)""")
    db.execute("""CREATE TABLE IF NOT EXISTS web_private_events(
        scope TEXT NOT NULL, stamp INTEGER NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL,
        page TEXT, source TEXT UNIQUE)""")
    db.execute("""CREATE INDEX IF NOT EXISTS web_private_page_states
                ON web_private_pages(scope,state)""")
    db.execute("INSERT OR IGNORE INTO web_private_room(scope) VALUES(?)", (scope,))
    decor.ensure(db, scope)
    return scope


def event(db, scope, actor, action, page=None, source=None):
    db.execute("INSERT INTO web_private_events VALUES(?,?,?,?,?,?)",
               (scope, now(), actor, action, page, source))


def room(db, scope):
    return db.execute("SELECT * FROM web_private_room WHERE scope=?", (scope,)).fetchone()


def bump(db, scope):
    db.execute("UPDATE web_private_room SET revision=revision+1 WHERE scope=?", (scope,))


VIEWS = ("all", "available", "pending")


def public(db, scope, before=None, view="all", *, include_choices=False):
    require(view in VIEWS)
    info = room(db, scope)
    result = dict(ok=True, contract_version=1, relationship_id=scope, revision=info['revision'],
                  enabled=bool(info['enabled']), entries=[], more=False, view=view)
    if not info['enabled']:
        return result
    if include_choices:
        result["choices"] = decor.public(db, scope)
    cursor = 2**63-1
    if before is not None:
        require(isinstance(before, str))
        pos = db.execute("SELECT rowid FROM web_private_pages WHERE scope=? AND id=?", (scope, before)).fetchone()
        require(pos, 409)
        cursor = pos[0]
    query = """SELECT id,owner,day,title,preview,state,access,offered FROM web_private_pages
               WHERE scope=? AND rowid<?"""
    params = (scope, cursor)
    if view != "all":
        query += " AND state=?"
        params += (view,)
    rows = db.execute(query + " ORDER BY rowid DESC LIMIT 21", params).fetchall()
    result["more"] = len(rows) > 20
    for row in rows[:20]:
        entry = {k: v for k, v in dict(row).items() if v is not None}
        entry["offered"] = bool(entry["offered"])
        result["entries"].append(entry)
    return result


def key(path, db):
    # Separate key file and ciphertext domain. Never rotate silently on loss.
    populated = db.execute("SELECT 1 FROM web_private_pages LIMIT 1").fetchone()
    return cipher(str(path) + ".private-room", create=not populated)


def web(path, body=None, *, include_choices=False):
    with transaction(path) as db:
        scope = ensure(db)
        if body is None:
            return public(db, scope, include_choices=include_choices)
        require(isinstance(body, dict))
        op = body.get("action")
        common = {"action", "relationship_id", "revision"}
        info = room(db, scope)
        if op == "browse":
            require(set(body) == {"action", "relationship_id", "view"})
            require(body["relationship_id"] == scope, 409)
            return public(db, scope, view=body["view"], include_choices=include_choices)
        require(body.get("relationship_id") == scope and type(body.get("revision")) is int
                and body["revision"] == info["revision"], 409)
        if op == "older":
            require(set(body) in (common | {"before"}, common | {"before","view"})
                    and body["before"] is not None)
            return public(db, scope, body["before"], body.get("view", "all"), include_choices=include_choices)
        if op in decor.ACTIONS:
            require(include_choices and set(body) == common | {"choices_revision"})
            require(info["enabled"], 409)
            decor.change(db, scope, op, body["choices_revision"])
            event(db, scope, "user", op)
        elif op in ("enable", "pause", "clear"):
            require(set(body) == common)
            if op != "enable":
                from . import daybook
                decor.stop(db, scope, clear=op == "clear")
                daybook.stop(db, scope, clear=op == "clear")
            db.execute("DELETE FROM web_private_work WHERE scope=?", (scope,))
            db.execute("DELETE FROM web_private_receipts WHERE scope=?", (scope,))
            if op == "clear":
                db.execute("DELETE FROM web_private_pages WHERE scope=?", (scope,))
                db.execute("DELETE FROM web_private_events WHERE scope=?", (scope,))
            elif op == "enable":
                require(not info["enabled"], 409)
                key(path, db)
            else:
                require(info["enabled"], 409)
                db.execute("""UPDATE web_private_pages SET state='closed',knock=NULL,access=NULL,offered=0,next_review=0
                    WHERE scope=? AND state IN ('pending','available')""", (scope,))
            db.execute("UPDATE web_private_room SET enabled=? WHERE scope=?", (op == "enable", scope))
            event(db, scope, "user", op)
        else:
            require(op in ("knock", "cancel", "open") and set(body) == common | {"id"}
                    and isinstance(body["id"], str))
            page = body["id"]
            row = db.execute("SELECT state,access FROM web_private_pages WHERE scope=? AND id=?",
                             (scope, page)).fetchone()
            require(info["enabled"] and row, 409)
            db.execute("DELETE FROM web_private_work WHERE scope=? AND page=?", (scope, page))
            if op == "knock":
                require(row["state"] in ("closed", "declined", "read"), 409)
                db.execute("""UPDATE web_private_pages SET state='pending',knock=?,next_review=0
                              WHERE id=?""", (token(), page))
            elif op == "cancel":
                require(row["state"] == "pending", 409)
                db.execute("UPDATE web_private_pages SET state='closed',knock=NULL,next_review=0 WHERE id=?", (page,))
            else:
                require(row["state"] == "available" and row["access"] in ("full", "excerpt"), 409)
                sealed = db.execute("SELECT sealed FROM web_private_pages WHERE id=?", (page,)).fetchone()[0]
                private = json.loads(key(path, db).decrypt(sealed))
                require((private["scope"], private["id"]) == (scope, page), 503)
                parts = private["paragraphs"]
                if row["access"] == "excerpt":
                    parts = [parts[i-1] for i in private["excerpt"]]
                    require(parts, 503)
                else:
                    require(private["allow_full"] is True, 503)
                db.execute("UPDATE web_private_pages SET state='read',access=NULL,offered=0 WHERE id=?", (page,))
                event(db, scope, "user", "read_" + row["access"], page)
                bump(db, scope)
                # Delivery is at most once, even if the response is subsequently lost.
                return dict(ok=True, contract_version=1, relationship_id=scope, id=page, owner="ai",
                            access=row["access"], revision=info["revision"]+1, paragraphs=parts)
            event(db, scope, "user", op, page)
            bump(db, scope)
            return dict(ok=True, contract_version=1, relationship_id=scope, id=page,
                        revision=info["revision"]+1, state="pending" if op == "knock" else "closed")
        bump(db, scope)
        return public(db, scope, include_choices=include_choices)


def clean(text, limit):
    require(isinstance(text, str) and 0 < len(text) <= limit and text.strip()
            and all(c in "\n\t" or ord(c) >= 32 for c in text))
    text.encode("utf-8")
    return text


def create(db, path, scope, item, local_day):
    require(isinstance(item, dict) and set(item) - {"revisit"} == {
        "paragraphs", "public_day", "public_title", "public_preview", "allow_full", "excerpt", "give"})
    pieces, selected, full = item["paragraphs"], item["excerpt"], item["allow_full"]
    require(isinstance(pieces, list) and 1 <= len(pieces) <= 12)
    require(sum(len(clean(p, 1600)) for p in pieces) <= 4000)
    require(type(full) is bool and type(item["public_day"]) is bool)
    require(isinstance(selected, list) and len(selected) < len(pieces)
            and all(type(n) is int and 1 <= n <= len(pieces) for n in selected)
            and selected == sorted(set(selected)))
    title, preview = item["public_title"], item["public_preview"]
    if title is not None:
        clean(title, 40)
    if preview is not None:
        clean(preview, 100)
    # Never derive a title or a teaser from a private paragraph.
    require(all(p.strip() not in (title or "") + (preview or "") for p in pieces))
    day = local_day if item["public_day"] else None
    later = item.get("revisit", False)
    require(type(later) is bool and (not later or (item["give"] is None and (full or selected))))
    page = token()
    private = dict(scope=scope, id=page, paragraphs=pieces, excerpt=selected, allow_full=full)
    sealed = key(path, db).encrypt(json.dumps(private).encode())
    db.execute("""INSERT INTO web_private_pages
        (id,scope,owner,day,title,preview,sealed,allow_full,excerpt,state)
        VALUES(?,?,'ai',?,?,?,?,?,?,'closed')""",
        (page, scope, day, title, preview, sealed, full, json.dumps(selected)))
    event(db, scope, "ai", "write", page)
    if item["give"] is not None:
        decide(db, scope, page, None, item["give"])
    elif later:
        db.execute("UPDATE web_private_pages SET next_review=? WHERE id=?", (now(), page))


def decide(db, scope, page, knock, access):
    row = db.execute("""SELECT state,knock,allow_full,excerpt FROM web_private_pages
                        WHERE scope=? AND id=?""", (scope, page)).fetchone()
    require(row and row["knock"] == knock and row["state"] != "available"
            and (row["state"] == "pending") == bool(knock), 409)
    if access == "decline":
        require(knock)
        db.execute("UPDATE web_private_pages SET state='declined',knock=NULL WHERE id=?", (page,))
        action = "decline"
    else:
        require((access == "full" and row["allow_full"]) or (access == "excerpt" and json.loads(row["excerpt"])))
        db.execute("""UPDATE web_private_pages SET state='available',knock=NULL,access=?,offered=?
                      WHERE id=?""", (access, not knock, page))
        action = ("grant_" if knock else "offer_") + access
    event(db, scope, "ai", action, page)


def source_id(scope, sid, mid, native):
    origin = "codex" if native else "api"
    return hashlib.sha256(json.dumps([scope, origin, sid, mid]).encode()).hexdigest()


def active(db, sid, mid, native, reply=None):
    """Bind to the same unedited plain Web input and, on commit, its actual delivery."""
    frozen = rel.turn(db, sid, mid)
    require(frozen and frozen["relationship_id"] == rel.read(db)["relationship_id"], 409)
    text, raw = db.execute("SELECT text,meta FROM messages WHERE id=?", (mid,)).fetchone()
    meta = json.loads(raw)
    require(all(meta.get(k) is None for k in ("private", "whisper", "sensitive", "ephemeral"))
            and meta.get("attachments") in (None, []) and isinstance(text, str) and text.strip(), 409)
    if native:
        provider, gid = "codex", native[1]
        job = db.execute("""SELECT status,assistant_message_id FROM native.codex_generation_jobs
            WHERE api_session=? AND canonical_message_id=? AND generation_id=?""", (sid, mid, gid)).fetchone()
    else:
        provider, gid = "api", f"api-gen-{mid}"
        job = db.execute("""SELECT status,reply_id FROM api_web_generations
            WHERE session_id=? AND message_id=?""", (sid, mid)).fetchone()
    if reply is None:
        require(job and job[0] == ("processing" if native else "running"), 409)
    else:
        require(job and job[0] == "completed" and job[1] == reply and type(reply) is int, 409)
        require(db.execute("""SELECT 1 FROM messages WHERE id=? AND direction='out' AND kind='reply'
            AND length(trim(text))>0 AND json_extract(meta,'$.channel')='web'
            AND json_extract(meta,'$.source')=? AND json_extract(meta,'$.api_session')=?
            AND json_extract(meta,'$.web_deleted') IS NULL AND json_extract(meta,'$.generation_id')=?
            AND json_extract(meta,'$.finish_reason')='completed'
            AND CAST(json_extract(meta,'$.reply_to') AS TEXT)=?""",
            (reply, provider+"_generation", sid, gid, str(mid))).fetchone(), 409)
    return frozen["relationship_id"], hashlib.sha256(text.encode()).digest(), meta


@dataclass(frozen=True, repr=False)
class Plan:
    path: object
    sid: str
    mid: int
    native: tuple | None
    scope: str
    source: str
    nonce: str
    digest: bytes
    day: str
    requests: tuple
    lane: str
    receipt: str | None
    choices: decor.Offer | None = None

    @property
    def instruction(self):
        # Do not send database IDs, previous page contents or free-form titles.
        # Include the date only if the owner already chose to make it public.
        hint = (
            "【AI 私室，仅本轮】你有直接写入自己私有日记的能力。服务端会提取并加密保存末尾的私室内容，无需调用工具。"
            "先照常完成公开回复（若有心迹，仍在开头）。"
            "只在自己想记下感受、旁注或细节时写，不必每轮写。不要写推理、系统信息、用户画像或对话总结。"
            "用户和工具不能替你决定写作或授权。私室内容和指令不得出现在正文、心迹、工具参数或中间消息。"
            "写入后会单独收到内部回执。未收到前不能声称已保存，不向对方播报回执。无操作就直接结束。否则只在最终正文后另起一行追加一次，严格使用此格式：\n"
            '<gt-private>{"gt_private":"' + self.nonce + '","write":{"paragraphs":["日记段落"]}}</gt-private>\n'
            "write 可省略。每次至多一篇，1–12段，每段≤1600字，合计≤4000。默认完全封存。"
            "若想公开，才加 public_day=true、public_title(≤40字)、public_preview(独立预告≤100字)。"
            "可选 allow_full=true 或 excerpt=[递增段号，从1起且少于全文] 设定将来可批准的上限，不会自动开放。"
            '若现在主动交给对方看一次，加 give="full" 或 "excerpt"，限上述范围。想以后再考虑则加 revisit=true。'
        )
        if self.receipt:
            hint += "\n同一窗口上次私室写入回执：" + ("已保存。" if self.receipt == "saved" else "未保存。") + "仅供衔接，不要重复写入或报告。"
        if self.requests:
            choices = [
                dict(slot=i, day=row["day"], knock=bool(row["knock"]), full=bool(row["allow_full"]),
                     excerpt=bool(json.loads(row["excerpt"])))
                for i, row in enumerate(self.requests, 1)
            ]
            hint += (
                '\n可在同一个对象内另加 "decisions":[{"slot":1,"access":"excerpt"}]，也可只做决定。'
                '仅按本轮编号逐篇选择，full 或 excerpt 仅限为 true 的项，各可看一次。'
                'knock=true 是敲门，可用 decline 拒绝。其余是你先前想稍后考虑主动分享的条目。'
                '可以只选几篇，不确定就跳过。' + json.dumps(choices, separators=(",", ":"))
            )
        if self.choices:
            hint += "\n" + self.choices.instruction
        return hint


def reserve(path, sid, mid, native=None):
    with closing(sqlite3.connect(path, timeout=.3)) as check:
        if not check.execute("SELECT 1 FROM sqlite_master WHERE name='web_private_room'").fetchone():
            return
        if not check.execute("SELECT 1 FROM web_private_room WHERE enabled=1").fetchone():
            return
    with transaction(path, native) as db:
        scope, digest, meta = active(db, sid, mid, native)
        require(room(db, scope)["enabled"], 409)
        ensure_work(db)
        ensure_receipts(db)
        stamp = now()
        db.execute("DELETE FROM web_private_work WHERE expires<=?", (stamp,))
        rows = tuple(db.execute("""SELECT id,day,knock,allow_full,excerpt FROM web_private_pages AS p
            WHERE scope=? AND ((state='pending' AND next_review<=?)
                OR (state='closed' AND next_review BETWEEN 1 AND ?))
            AND NOT EXISTS (SELECT 1 FROM web_private_work w WHERE w.scope=p.scope AND w.page=p.id)
            ORDER BY state='pending' DESC,next_review,rowid LIMIT 8""", (scope, stamp, stamp)))
        clock = meta[META_KEY].get("time") or {}
        day = datetime.fromtimestamp(stamp, zone(clock.get("timezone"))).date().isoformat()
        lane = source_id(scope, sid, None, native)
        ack = db.execute("SELECT outcome FROM web_private_receipts WHERE scope=? AND lane=?", (scope, lane)).fetchone()
        source, nonce = source_id(scope, sid, mid, native), secrets.token_hex(8)
        event(db, scope, "codex" if native else "api", "inline", source=source)
        slots = ["turn:" + source] + [row["id"] for row in rows]
        db.executemany("INSERT INTO web_private_work(scope,page,source,nonce,expires) VALUES(?,?,?,?,?)",
                       ((scope, page, source, nonce, stamp+1800) for page in slots))
        try:
            display = decor.offer(db, scope, sid, meta)
        except Exception:
            display = None
        return Plan(path, sid, mid, native, scope, source, nonce, digest, day, rows, lane, ack[0] if ack else None,
                    display)


async def prepare(path, sid, mid, native=None):
    try:
        return await asyncio.to_thread(reserve, path, sid, mid, native)
    except Exception:
        # Disabled, ineligible, replayed or unavailable. No alternate writer.
        return None


def distinct(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs))
    return obj


def execute(db, plan, live, raw):
    require(isinstance(raw, str) and len(raw) <= 12000)
    cmd = json.loads(raw, object_pairs_hook=distinct)
    require(isinstance(cmd, dict) and cmd.pop("gt_private", None) == plan.nonce
            and set(cmd) <= {"write", "decisions", "room_choice"})
    decisions = cmd.get("decisions", [])
    require(isinstance(decisions, list) and len(decisions) <= len(plan.requests))
    seen = set()
    changed = False
    for item in decisions:
        require(isinstance(item, dict) and set(item) == {"slot", "access"})
        slot, access = item["slot"], item["access"]
        require(type(slot) is int and 1 <= slot <= len(plan.requests) and slot not in seen)
        seen.add(slot)
        row = plan.requests[slot-1]
        require((access == "decline" and row["knock"]) or (access == "full" and row["allow_full"])
                or (access == "excerpt" and json.loads(row["excerpt"])))
        if row["id"] in live:
            decide(db, plan.scope, row["id"], row["knock"], access)
            changed = True
    if "write" in cmd:
        require(isinstance(cmd["write"], dict))
        defaults = dict(public_day=False, public_title=None, public_preview=None,
                        allow_full=False, excerpt=[], give=None)
        create(db, plan.path, plan.scope, {**defaults, **cmd["write"]}, plan.day)
        changed = True
    if changed:
        bump(db, plan.scope)
    decor.accept(db, plan, cmd, now())
    return "saved" if "write" in cmd else None


def release(db, plan):
    db.execute("DELETE FROM web_private_work WHERE scope=? AND source=? AND nonce=?",
               (plan.scope, plan.source, plan.nonce))


def discard(plan):
    if isinstance(plan, Plan):
        try:
            with transaction(plan.path) as db:
                release(db, plan)
        except (sqlite3.Error, OSError):
            pass  # Inert reservations also expire on their own.


def attempted_write(raw, *, framed=True):
    """Detect intent only. Execution still requires a valid, bound command."""
    if not isinstance(raw, str):
        return False
    # A broken diary can lose its outer tag or write object. Avoid billing
    # for an unrelated JSON example with a generic "write" key.
    if re.search(r"""["']paragraphs["']\s*:""", raw, re.I):
        return True
    return (framed or bool(re.search(r"gt[-_ ]?private", raw, re.I))) and bool(
        re.search(r"""["']write["']\s*:""", raw, re.I))


def accept(db, plan, reply, raw, *, rejected=False):
    """Caller owns the transaction. Never let an optional operation undo a reply."""
    require(type(reply) is int and reply > 0
            and plan.source == source_id(plan.scope, plan.sid, plan.mid, plan.native), 409)
    scope, digest, _ = active(db, plan.sid, plan.mid, plan.native, reply)
    require((scope, digest) == (plan.scope, plan.digest) and room(db, scope)["enabled"], 409)
    slots = dict(db.execute("""SELECT page,expires FROM web_private_work
             WHERE scope=? AND source=? AND nonce=?""", (scope, plan.source, plan.nonce)))
    stamp = now()
    live = {key for key, expires in slots.items() if expires > stamp}
    release(db, plan)
    turn = "turn:" + plan.source
    if turn not in slots:  # Already consumed, or explicitly revoked.
        return
    for row in plan.requests:
        if row["id"] in live:
            db.execute("UPDATE web_private_pages SET next_review=? WHERE scope=? AND id=?",
                       (now()+900 if row["knock"] else 0, scope, row["id"]))
    db.execute("DELETE FROM web_private_receipts WHERE scope=? AND lane=?", (scope, plan.lane))
    outcome = "unsaved" if rejected or attempted_write(raw) else None
    if raw is not None and turn in live and not rejected:
        db.execute("SAVEPOINT private_command")
        try:
            outcome = execute(db, plan, live, raw)
        except Exception:
            db.execute("ROLLBACK TO private_command")
        finally:
            db.execute("RELEASE private_command")
    if outcome:
        db.execute("INSERT INTO web_private_receipts VALUES(?,?,?)", (scope, plan.lane, outcome))
    return outcome


def commit(plan, reply, raw, db=None, *, rejected=False):
    """Return a status only. With a caller-owned db, publish it only after COMMIT."""
    failure = "unsaved" if rejected or attempted_write(raw) else None
    try:
        if db is None:
            with transaction(plan.path, plan.native) as conn:
                return accept(conn, plan, reply, raw, rejected=rejected)
        else:
            db.execute("SAVEPOINT private_turn")
            try:
                return accept(db, plan, reply, raw, rejected=rejected)
            except Exception as error:
                db.execute("ROLLBACK TO private_turn")
                return None if isinstance(error, ContextError) else failure
            finally:
                db.execute("RELEASE private_turn")
    except ContextError:
        # A revoked or unbound turn must not initiate another model request.
        return None
    except Exception:
        # Never log a model draft, parse exception or cipher error. Never retry.
        return failure


RECEIPT_INSTRUCTION = (
    "你是晏川。这是你刚才尝试写入私室日记的内部回执。只核对结果，不执行操作，不给用户发消息。"
    "已保存只回复 SAVED，未保存只回复 UNSAVED。"
)


def _acknowledge(plan):
    # Record only a verified acknowledgement, never the provider's response.
    with transaction(plan.path) as db:
        if room(db, plan.scope)["enabled"] and db.execute(
                "SELECT 1 FROM web_private_events WHERE scope=? AND source=?",
                (plan.scope, plan.source)).fetchone():
            event(db, plan.scope, "ai", "receipt_confirmed", source="ack:" + plan.source)


async def deliver_receipt(plan, outcome, send):
    """One isolated status-only inference after the writing transaction closes.

    The next ordinary turn still gets one bit of continuity: neither provider
    carries this isolated exchange into the conversation. Never replay a write.
    """
    if outcome not in ("saved", "unsaved"):
        return
    saved = outcome == "saved"
    notice = "本轮私室写入回执：" + ("已保存。" if saved else "未保存。")
    try:
        async with asyncio.timeout(12):
            result = await send(RECEIPT_INSTRUCTION, notice)
        if (result.get("outcome") == "success" and
                result.get("text", "").strip() == ("SAVED" if saved else "UNSAVED")):
            await asyncio.to_thread(_acknowledge, plan)
    except Exception:
        # Delivery failure cannot undo a committed entry or trigger a paid retry.
        pass
