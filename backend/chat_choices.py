"""Per-conversation permissions and single-use follow-ups for ordinary Web chat."""
import asyncio
from contextlib import closing, suppress
from dataclasses import dataclass
import json
import re
import secrets
import sqlite3
import time
from pathlib import Path
import unicodedata

from fastapi import Request
from . import chat_rhythm as rhythm, web_life_time as clocks, public_web
from . import web_handoff as windows, web_private_room as room, pending_thoughts, daybook
from .web_world_routes import body_of, run
from .web_worlds import SID, check, keys, number

# Emoji sequences, app sticker tokens and bounded face punctuation. No prose,
# bidi controls, markup, links or arbitrary attachments.
EMOJI = re.compile(r"[\U0001f1e6-\U0001f1ff\U0001f300-\U0001faff\u2600-\u27bf\u2300-\u23ff\u2b00-\u2bff\u00a9\u00ae\u203c\u2049\u2122\u2139\u3030\u303d\u3297\u3299\U0001f000-\U0001f02f\U0001f0cf\U0001f170-\U0001f251]|[0-9#*]\ufe0f?\u20e3")
STICKER = re.compile(r"\[sticker:[1-9][0-9]{7}\]")
FACIAL = set(
    "՞ﾉ〃」ゝ丿･ˋˊㆁㆆᴗᴛᵘ⤴⤵⸌ᐛ☁⬭⸝˃̣̣̥᷅₍₎₊⁺⁎⁽⁾⁄˖ෆʖຈʕᵕᵋꈊꑓᴖᐧᕱ⑅ᕗᕙᕦᕤ꒨꒪"
    "ʕʔʚɞʘᴗᴥᴖᴕᵕᵔᵒᵋᵌᐢᐡᐟᐠᗜ꒰꒱ꙍꈍ꒦꒳꒵Ꙫꪔ꒪ᜊ꒷꒥ʌᵀᥫ᭡ᝰᥬ᭄"
    "•̩̥̯̫͈̮̱̣̤̼̟́̀̑̈̄︠︡͜͡𓆩𓆪ིྀོ༎ຶ෴๑๓จงಥಠರೃ눈ᄒㅅㅠㅜᆺᆞᆼᆸヾノツシヘへミッメつっづゞロ乛ДдωΩεзЗΦθ"
    "▽△◇◆□○●■▲▼◉◕︿‿◡◠◌◞◟◝◜◔◍◐◑◦⊙⊚⊂⊃⊆⊇⊕⊖⊗⊘⊥∀∇∠∑∞∩∪∧∨≧≦≡≈≤≥≖≗∂∏"
    "˶˵ˊˋ˘˙˚˃˂´ˇˉ˗˖˔˛ˎˏˆːº°×÷╥╯╰╭╮─━┬┴┻┳┐┌┏┓┛┗￣﹏﹃﹌﹀～｡。、（），；：！？☆★♪♡♥→←↑↓↗↘⸝⸜⌓⤙⩊⸍⸌⸒૮ა໒ଘଓꔛᯓꕤღ୧୨"
)
FACE_ASCII = set("()[]{}<>:;~^_-'.,?!*/=+|@#$%&`\\\"")
FACES = re.compile(r"(?:QAQ|QwQ|owo|OwO|TAT|UwU|qwq|TWT|TwT|uwu|OvO|ovo|XD)+")
FACE_CHARS = FACIAL | FACE_ASCII | set("TQOXDotxowuqv38pP")


def expressive(text):
    if not isinstance(text, str) or not text.strip() or len(text) > 256:
        return False
    rest = STICKER.sub("", text)
    rest = EMOJI.sub("", rest)
    rest = "".join(c for c in rest if c not in " \n\t\ufe0e\ufe0f\u200d"
                   and unicodedata.category(c) not in ("Mn", "Zs"))
    if not rest:
        return bool(STICKER.search(text) or EMOJI.search(text))
    if FACES.fullmatch(rest):
        return True
    if re.search(r"[a-zA-Z0-9]{2}", rest) or not set(rest) <= FACE_CHARS:
        return False
    return (len(rest) >= 2 and any(c in FACIAL or c in "^_;:><=~" for c in rest)) or (
        bool(EMOJI.search(text)) and set(rest) <= FACE_ASCII)


def state(db, sid):
    value = dict(follow=False, allow=False, muted=False, rev=0, anchor=0)
    if sid and windows.exists(db, "gt_chat_choices"):
        row = db.execute("SELECT follow,allow,muted,rev,anchor FROM gt_chat_choices WHERE sid=?", (sid,)).fetchone()
        if row:
            value.update(follow=bool(row[0]), allow=bool(row[1]), muted=bool(row[2]), rev=row[3], anchor=row[4])
    return value


def newest(db, sid, anchor):
    if not anchor:
        return False
    row = db.execute("""SELECT id,direction,kind,json_extract(meta,'$.web_deleted') FROM messages
        WHERE json_extract(meta,'$.api_session')=? AND kind IN ('user','reply','voice')
        ORDER BY id DESC LIMIT 1""", (sid,)).fetchone()
    return bool(row and row[0]==anchor and row[1]=="out" and row[2]=="reply" and row[3] is None)


def store(db, sid, v):
    db.execute("""CREATE TABLE IF NOT EXISTS gt_chat_choices(sid TEXT PRIMARY KEY,
        follow INTEGER,allow INTEGER,muted INTEGER,rev INTEGER,anchor INTEGER)""")
    v["rev"] += 1
    db.execute("INSERT OR REPLACE INTO gt_chat_choices VALUES(?,?,?,?,?,?)",
               (sid,v["follow"],v["allow"],v["muted"],v["rev"],v["anchor"]))


def history_status(db, sid):
    # Current status, never a message attribute or part of the model's history.
    v = state(db, sid)
    pace = rhythm.state(db, sid)
    result = {"chat_rhythm": pace} if pace["rev"] else {}
    timing = clocks.state(db, sid)
    if timing["rev"]:
        result["time_sense"] = timing
    if v["rev"]:
        result["chat_choices"] = {name: v[name] for name in ("muted", "allow", "rev")}
    return result


def settings(path, q):
    sid, op = q.get("sid"), q.get("op")
    check(isinstance(sid, str) and SID.fullmatch(sid))
    with closing(sqlite3.connect(path, timeout=2)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN" if op == "get" else "BEGIN IMMEDIATE")
        check(windows.selected(db, sid), "unavailable", 409)
        v = state(db, sid)
        if op == "input":
            return rhythm.signal(db, sid, q)
        if op == "web_search":
            public_web.change(db, sid, q)
        elif op in rhythm.OPTIONS:
            rhythm.change(db, sid, q)
        elif op in clocks.OPTIONS:
            clocks.change(db, sid, q)
        elif op == "get":
            keys(q,"sid","op")
        else:
            keys(q,"sid","op","value","rev")
            check(type(q["value"]) is bool and op in ("follow","allow","muted","cancel"))
            check(number(q["rev"]) == v["rev"], "changed", 409)
            if op != "cancel":
                v[op] = q["value"]
            if op == "cancel" or not v["follow"] or v["muted"]:
                v["anchor"] = 0
            store(db,sid,v)
            if v["muted"]:
                rhythm.cancel(db, sid)
        v["rhythm"] = rhythm.state(db, sid)
        v["time_sense"] = clocks.panel(db, sid)
        v["web_search"] = public_web.setting(db, sid)
        anchor = v.pop("anchor")
        return dict(**v, pending=newest(db,sid,anchor))


def accepts(db, sid, text, extra=False):
    return not state(db,sid)["muted"] or (not extra and expressive(text))


def muted(path, sid):
    with closing(sqlite3.connect(path, timeout=2)) as db:
        return state(db, sid)["muted"]


@dataclass(repr=False)
class Offer:
    path: object
    sid: str
    mid: int
    native: object
    nonce: str
    prefs: dict
    digest: bytes | None
    expires: float
    split: bool = False
    burst: bool = False

    @property
    def instruction(self):
        v = self.prefs
        lines = []
        if self.split:
            lines.append("分段气泡已开启。若有自然的停顿，公开正文可用 ||| 隔开两三段，像聊天时分几次说。短句不用拆。"
                         "代码、表情包和图片各自完整保留，不在内部断开。私密标记、心迹和语音稿中不用分隔符。")
        if self.burst:
            lines.append("对方用 ||| 连发了几条，按顺序一起读完，只回复这一轮。")
        if v["muted"]:
            lines.append("禁言生效。公开回复只能发 emoji 或颜文字，不写文字、动作描写、语音或解释。想结束时可在表情后解除，下一轮再说话。")
        elif v["allow"]:
            lines.append("如果你真想玩一会儿只用表情或颜文字聊天，可以主动开启禁言，开启这一条也只发表情。不要在认真或紧急的话题上开。")
        if v["follow"] and not v["muted"]:
            lines.append("只有确实还有话想稍后接着说时，才标记续话。对方先回答就自动取消。不要求续话，不约定发送时间。")
        actions = (["解除"] if v["muted"] else (["禁言"] if v["allow"] else []) + (["续话"] if v["follow"] else []))
        if actions and self.digest:
            lines.append('仅选择行动时，在正文后另起一行，置于其他 gt 私密标记之前，仅一次。action 只可选'+"、".join(actions)+
                         '。格式 <gt-chat>{"gt_chat":"'+self.nonce+'","action":"'+actions[0]+'"}</gt-chat>。不要复述标记或宣称操作成功。')
        return "\n".join(lines)

    def parse(self, raw):
        try:
            cmd = json.loads(raw, object_pairs_hook=room.distinct)
            keys(cmd, "gt_chat", "action")
            check(cmd["gt_chat"] == self.nonce and self.digest)
            action = cmd["action"]
            if self.prefs["muted"]:
                return action if action == "解除" else None
            if (action == "禁言" and self.prefs["allow"]) or (action == "续话" and self.prefs["follow"]):
                return action
        except Exception:
            pass


def offer(path, sid, mid, native, nonce=None):
    with closing(sqlite3.connect(path, timeout=2)) as db:
        db.row_factory=sqlite3.Row
        v=state(db,sid)
        pace = rhythm.state(db, sid)
        if not (v["follow"] or v["allow"] or v["muted"] or pace["split"] or pace["burst"]):
            return
        try:
            if native:
                db.execute("ATTACH DATABASE ? AS native", (str(native[0]),))
            check(windows.selected(db,sid))
            _, digest, meta = room.active(db, sid, mid, native)
            check(not meta.get("handoff") and not meta.get("_gt_ticket"))
            if not (v["follow"] or v["allow"] or v["muted"] or pace["split"] or meta.get("chat_batch")):
                return
            text = db.execute("SELECT text FROM messages WHERE id=?", (mid,)).fetchone()[0]
            if not v["muted"] and (pending_thoughts.STOP.search(text) or pending_thoughts.BUSY.search(text)
                                    or re.search("别.{0,4}找我|不要.{0,5}打扰|别.{0,3}禁言|不想玩", text)):
                return
        except Exception:
            if not v["muted"]:
                return
            digest, meta = None, {}
        return Offer(path,sid,mid,native,nonce or secrets.token_hex(8),v,digest,time.time()+600,
                     pace["split"] and not v["muted"], bool(meta.get("chat_batch")) and not v["muted"])


def commit(t, action, reply, db=None):
    def apply(conn):
        v = state(conn,t.sid)
        check(v==t.prefs and time.time()<t.expires and windows.selected(conn,t.sid))
        check(room.active(conn,t.sid,t.mid,t.native,reply)[1]==t.digest and newest(conn,t.sid,reply))
        # A second input can be accepted while the first reply is in flight.
        current = conn.execute("""SELECT max(id) FROM messages WHERE direction='in'
            AND json_extract(meta,'$.api_session')=?""", (t.sid,)).fetchone()[0]
        check(current == t.mid)
        if action == "续话":
            v["anchor"] = reply
        else:
            v.update(muted=action=="禁言",anchor=0)
        store(conn,t.sid,v)
        if v["muted"]:
            rhythm.cancel(conn, t.sid)
    with suppress(Exception):
        if db is None:
            with room.transaction(t.path,t.native) as conn:
                apply(conn)
        else:
            apply(db)


def plan(path, sid, last, run_id):
    """Only the selected wake target can consume the last unanswered public reply."""
    if not sid or not Path(path).is_file():
        return False
    with closing(sqlite3.connect(path, timeout=2)) as db:
        db.row_factory = sqlite3.Row
        if not windows.exists(db, "gt_chat_choices"):
            return False
        with db:
            db.execute("BEGIN IMMEDIATE")
            v=state(db,sid)
            if not (v["follow"] and not v["muted"] and last and last==v["anchor"] and newest(db,sid,last)):
                return False
            db.execute("""CREATE TABLE IF NOT EXISTS gt_follow_runs(run TEXT PRIMARY KEY, sid TEXT, anchor INTEGER, rev INTEGER)""")
            db.execute("INSERT OR REPLACE INTO gt_follow_runs VALUES(?,?,?,?)",(run_id,sid,last,v["rev"]))
            db.execute("DELETE FROM gt_follow_runs WHERE rowid NOT IN (SELECT rowid FROM gt_follow_runs ORDER BY rowid DESC LIMIT 64)")
            return True


def valid(db, sid, run_id):
    from .wake_attention import delivery_valid
    if (not delivery_valid(db, sid, run_id) or not rhythm.valid(db, sid, run_id)
            or not clocks.valid(db, sid, run_id)):
        return False
    v = state(db,sid)
    if v["muted"]:
        return False
    if windows.exists(db,"gt_follow_runs"):
        row=db.execute("SELECT sid,anchor,rev FROM gt_follow_runs WHERE run=?",(run_id,)).fetchone()
        if row:
            return (row[0]==sid and row[1]==v["anchor"] and row[2]==v["rev"] and v["follow"]
                    and newest(db,sid,row[1]))
    return True


def ready(path,sid,run_id):
    if not Path(path).is_file():
        return True
    with closing(sqlite3.connect(path, timeout=2)) as db:
        db.row_factory = sqlite3.Row
        return valid(db,sid,run_id)


def on_delivery(db, path, sid, run, mid, provider):
    """Both providers attach optional wake actions to the actual outgoing message."""
    from . import wake_recall, web_kitchen, web_postcards
    if windows.exists(db,"gt_follow_runs") and db.execute(
            "SELECT 1 FROM gt_follow_runs WHERE run=? AND sid=?", (run,sid)).fetchone():
        daybook.receipt(db, path, "return", wake=True)
        wake_recall.record(db, sid, provider, run, mid, "return")
    if web_kitchen.on_wake(db, path, sid, run, mid):
        wake_recall.record(db, sid, provider, run, mid, "kitchen")
    trip = web_postcards.on_wake(db, sid, run, provider)
    if trip:
        wake_recall.record(db, sid, provider, run, mid, "trip", trip)


def install(relay):
    @relay.app.api_route("/app/nest/chat-choices", methods=["GET", "POST"])
    async def control(request: Request):
        async def action():
            check(request.headers.get("authorization","").startswith("Bearer "), "unauthorized", 401)
            relay.check_auth(request)
            if request.method == "GET":
                check(list(request.query_params) == ["sid"])
                return await asyncio.to_thread(settings, relay.DB_PATH, {"op":"get", "sid":request.query_params["sid"]})
            check(not request.query_params and request.headers.get("content-type","").split(";")[0]=="application/json")
            return await asyncio.to_thread(settings,relay.DB_PATH,await body_of(request,1024))
        return await run(action)
