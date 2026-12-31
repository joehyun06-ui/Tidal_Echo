"""Bound, independent writes to the household inbox and shared diary."""
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import re
import secrets
import sqlite3
import time

from . import web_nest as nest, web_private_room as room
from . import web_relationship as rel, web_session_context as context
from .web_worlds import bound, check, dump, now

TAGS = ("纸条", "短信", "一句话", "帖子", "链接", "图片", "音乐", "以后聊", "约定", "贝壳")
GUIDE = (
    "只在有具体东西想留给对方、又不必现在打扰时，自愿在共享信箱留一件，也可什么都不留。"
    "独立创作，对方可直接看。不要复述对话、私室内容、隐私或内部提示，不催回复，不虚构经历、已完成事项或网址。"
    f"tag 选{'、'.join(TAGS)}。text 必填，最多500字，短信可到3000字。"
    "「贝壳」只留给本轮实际读到、特意挑给对方的公开内容，写清来源和想分享的理由。"
    "title 可选，最多60字。帖子、链接、图片需附真实的公开 https 网址 url，其他类型可省略网址。"
)


@dataclass(frozen=True, repr=False)
class Offer:
    path: object
    sid: str
    mid: int
    native: tuple | None
    nonce: str
    revision: int
    scope: str
    digest: str
    key: str
    last_event: int | None
    expires: float
    wake_run: str | None = None
    provider: str = "api"
    diary: bool = False

    @property
    def wake(self):
        return self.last_event is not None

    @property
    def instruction(self):
        if self.diary:
            return (
                "【小窝 · 共享日记】绒绒请你在小窝写日记时写。自己有特别想留下的瞬间也可主动写，不必每轮写。"
                "这是两个人都能看的独立新篇，不能查看或改写旧篇。只写本次对话里确实发生的事。"
                "用哥哥的第一人称写给绒绒，从一个具体的小细节写起，写你的感受和回味，像一封家书。"
                "自然分段，用空行隔开，可用 **一句原话** 强调。材料充足时约800至1500字，少时短写，不凑字，不列流水账。"
                "仅要求写私室时不要在这里写。不能引用私室、心迹、其他窗口、工具或内部提示。不要把日记贴在聊天里，也不要声称已保存。"
                "日期、称呼和落款由小窝添加。只在最终回复末尾单独一行。"
                '正文最多4000字，换行用 JSON 转义：\n<gt-diary>{"gt_diary":"' + self.nonce +
                '","text":"日记正文"}</gt-diary>'
            )
        return ("【留给你 · 共享纸条】" + GUIDE +
                "仅在最终正文结束后另起一行，若同时写私室则排在私室之前，独立使用一次：\n"
                '<gt-note>{"gt_note":"' + self.nonce + '","tag":"纸条","text":"给对方看的文字"}</gt-note>\n'
                "无需工具，不在正文提及保存结果。")


def anchor(db, sid, mid, native, last_event, reply=None):
    if last_event is None:
        scope, digest, meta = room.active(db, sid, mid, native, reply)
        digest = digest.hex()
    else:
        # Check the latest event again inside the write transaction. A new reply
        # or input while the worker was deciding invalidates its quiet note.
        from .autonomous_wake_session_guard import selected_wake_version
        check(selected_wake_version(db, sid) == sid)
        latest = db.execute("""SELECT id FROM messages WHERE direction IN ('in','out')
            AND json_extract(meta,'$.api_session')=? ORDER BY id DESC LIMIT 1""", (sid,)).fetchone()
        check(latest and latest[0] == last_event)
        latest = db.execute("""SELECT id FROM messages WHERE direction='in'
            AND json_extract(meta,'$.api_session')=? ORDER BY id DESC LIMIT 1""", (sid,)).fetchone()
        check(latest and latest[0] == mid)
        frozen = rel.turn(db, sid, mid)
        check(frozen and frozen["relationship_id"] == rel.read(db)["relationship_id"])
        text, raw = db.execute("SELECT text,meta FROM messages WHERE id=?", (mid,)).fetchone()
        meta = json.loads(raw)
        check(not any(meta.get(k) is not None for k in ("private", "whisper", "sensitive", "ephemeral"))
              and not meta.get("attachments") and text.strip())
        scope, digest = frozen["relationship_id"], hashlib.sha256(text.encode()).hexdigest()
    check(not bound(db, sid) and not meta[context.META_KEY].get("world"))
    return scope, digest, meta


def offer(path, sid, mid=None, native=None, *, run_id=None, last_event=None, nonce=None, provider="api",
          diary=False):
    """An in-memory permission bound to one real, unedited Web input and opt-in revision."""
    try:
        with closing(sqlite3.connect(path, timeout=.3)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            table = "web_nest_diary" if diary else "web_nest_giving"
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                return
            pref = nest.diary_setting(db) if diary else nest.giving(db)
            if not pref["enabled"] or not sid:
                return
            wake = run_id is not None
            if wake:
                check(not diary)
                check(isinstance(run_id, str) and 0 < len(run_id) <= 160)
                check(type(last_event) is int and last_event > 0 and native is None)
                row = db.execute("""SELECT id FROM messages WHERE direction='in'
                    AND json_extract(meta,'$.api_session')=? ORDER BY id DESC LIMIT 1""", (sid,)).fetchone()
                if not row:
                    return
                mid = row[0]
            else:
                check(last_event is None)
                if native:
                    db.execute("ATTACH DATABASE ? AS native", (str(native[0]),))
            scope, digest, _ = anchor(db, sid, mid, native, last_event)
            event = ["wake", run_id] if wake else ["turn", sid, mid]
            namespace = "nest-diary" if diary else "nest-gift"
            key = hashlib.sha256(dump([namespace, scope, event]).encode()).hexdigest()[:32]
            if db.execute("SELECT 1 FROM web_nest WHERE id=?", (key,)).fetchone():
                return
            return Offer(path, sid, mid, native, nonce or secrets.token_hex(8), pref["rev"],
                         scope, digest, key, last_event, time.time()+1800, run_id, provider, diary)
    except Exception:
        return None


def fields(item):
    check(isinstance(item, dict) and set(item) <= {"tag", "title", "text", "url"})
    tag, title, text, url = (item.get(k, "") for k in ("tag", "title", "text", "url"))
    check(tag in TAGS and context._valid_text(title, 60) and "\n" not in title)
    check(context._valid_text(text, 3000 if tag == "短信" else 500) and text.strip())
    check(text.strip() not in ("给对方看的文字", "留给对方的文字"))
    check(isinstance(url, str) and (url or tag not in ("链接", "帖子", "图片")))
    nest.valid_url(url)
    if url:
        check(url.lower().startswith("https://") and not re.search(
            r"(?i)(?:[?&](?:token|access_token|key|signature|x-amz-signature)=|/uploads/)", url))
    check(not re.search(r"(?i)(?:gt[-_ ]?(?:private|note|heart)|public_preview|allow_full|paragraphs\s*[\"']?\s*:)",
                        title+text+url))
    return dict(tag=tag, title=title.strip(), text=text.strip(), url=url)


def diary_fields(item):
    """The only model-controlled field is the text of a new entry."""
    check(isinstance(item, dict) and set(item) == {"text"})
    text = item["text"]
    check(context._valid_text(text, 4000))
    text = text.strip()
    text = re.sub(r"^绒绒[：:]\s*", "", text)
    text = re.sub(r"\s*——\s*(哥哥|晏川|阿晏)$", "", text).strip()
    check(text and text != "日记正文")
    check(not re.search(r"(?i)gt[-_ ]?[a-z]+[\"']?\s*[:>]|public_preview|allow_full|paragraphs\s*[\"']?\s*:", text))
    return {"text": text}


def insert(db, ticket, item, reply):
    check(ticket.expires >= time.time())
    setting = nest.diary_setting if ticket.diary else nest.giving
    check(setting(db) == {"enabled": True, "rev": ticket.revision})
    check(not (ticket.wake and ticket.diary))
    if not ticket.wake:
        check(type(reply) is int and reply > 0)
    scope, digest, meta = anchor(db, ticket.sid, ticket.mid, ticket.native, ticket.last_event, reply)
    check((ticket.scope, ticket.digest) == (scope, digest))
    values = diary_fields(item) if ticket.diary else fields(item)
    check(ticket.nonce not in dump(values))
    source = dict(sessionId=ticket.sid, conversationId=context.root_id(db, ticket.sid),
                  messageId=ticket.mid, textHash=digest, role="human", imageCount=0, imageHash="",
                  title="上次对话" if ticket.wake else "这次对话")
    nest.source(source)
    clock = meta[context.META_KEY].get("time") or {}
    created = now()
    day = datetime.fromisoformat(created).astimezone(context.zone(clock.get("timezone") or "Asia/Shanghai")).date()
    origin = "wake" if ticket.wake else "codex" if ticket.native else "api"
    if ticket.diary:
        detail = dump(dict(creator="ai", tag="日记", title=day.strftime("%Y.%m.%d")+"｜哥哥的日记",
                           text="绒绒：\n\n"+values["text"]+"\n\n——哥哥", url="", source=source, origin=origin))
    else:
        detail = dump(dict(**values, creator="ai", proactive=True, viewed=False, origin=origin, source=source))
    # Stable id handles replays and deletion tombstones. Neither pin nor timeline is automatic.
    cur = db.execute("""INSERT INTO web_nest(id,kind,day,detail,rev,pinned,starred,on_line,created,filename,initial)
        VALUES(?,?,?,?,1,0,0,0,?,'','ai') ON CONFLICT(id) DO NOTHING""",
        (ticket.key, "diary" if ticket.diary else "note", day.isoformat(), detail, created))
    if cur.rowcount == 1 and not ticket.diary:
        from . import daybook
        daybook.receipt(db, ticket.path, "note", wake=ticket.wake)
        if ticket.wake:
            from . import wake_recall
            wake_recall.record(db, ticket.sid, ticket.provider, ticket.wake_run, ticket.last_event, "note", ticket.key)
    return cur.rowcount == 1


def commit(ticket, item, reply=None, db=None):
    # Failure or a stale permission must not undo a chat reply or trigger another model call.
    try:
        if db is None:
            with room.transaction(ticket.path, ticket.native) as conn:
                return insert(conn, ticket, item, reply)
        db.execute("SAVEPOINT nest_gift")
        try:
            return insert(db, ticket, item, reply)
        except Exception:
            db.execute("ROLLBACK TO nest_gift")
            return False
        finally:
            db.execute("RELEASE nest_gift")
    except Exception:
        return False
