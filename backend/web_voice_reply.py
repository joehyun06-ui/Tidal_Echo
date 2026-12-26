"""A single spoken answer to an explicit request. No ambient mode or history scans."""

import asyncio
import json
import re
import sqlite3
import time
import unicodedata
from contextlib import closing
from pathlib import Path

from . import web_voice_performance as performance
from . import web_voice_scene

# Only whole first-person requests and imperatives qualify. No model decides
# whether to spend credit, and examples, reported speech and negation fail shut.
_REQUEST = re.compile(
    r"(?:(?:哥哥|宝贝|宝宝|亲爱的|老公|欧欧|papa|亲亲|那个|那就|那|好呀|嗯|请你|请|你|现在|这次|这回|"
    r"这一条|下一条|下条|这条|下一句|这句|可不可以|可以|能不能|能|麻烦你|我现在|我也|我好|我很|我有点|用英[文语]|用中文)){0,4}"
    r"(?:"
    r"(?:我)?(?:想|要|想要|好想|想再|很想|想要再)听(?:一下|听)?(?:一?[段条个])?(?:你的?|你发的)?"
    r"(?:(?:发(?:一?[段条个])?)?(?:英[文语]|中文)?语音(?:条|消息|回复|版)?|声音|说话|用语音说(?:晚安|早安))"
    r"|(?:给我|帮我)?(?:发给我|发我|发|来|回我|回|说|录给我|录)(?:一?[段条个]|封)?(?:英[文语]|中文)?语音(?:条|消息|回复)?"
    r"|(?:给我|请)?(?:用|换成|发个|发条|直接用)?语音(?:版|条)?(?:回(?:复|答)?我?|说|跟我说|发给我|回复给我|给我)"
    r"|(?:用语音|语音回复|语音版|语音条|发语音)"
    r"|(?:下一条|下一句|这次)(?:回复)?(?:就)?(?:发|给我发|用)(?:一?[条段个])?语音(?:条|消息)?"
    r"|(?:让我|给我)听(?:听|一下)?(?:你的?|一条)?(?:声音|语音)"
    r")"
    r"(?:(?:说(?:一句|声)?|跟我说|给我说|跟我道)?(?:晚安|早安|好梦|想我|我爱你|想你了|我想你了)|哄我睡觉|哄哄我)?"
    r"(?:说?(?:一句|几句|一段)?(?:英[文语]|中文)|给我听听?|听听)?"
    r"(?:可以吗|好不好|好吗|行吗|嘛|嘛嘛|啊|呀|吗|吧|呢|啦|哦|好嘛|呗|一下|给我|~){0,3}",
    re.IGNORECASE,
)
_EN = re.compile(
    r"(?:(?:can|could|would) you )?(?:please )?(?:send (?:me )?a voice (?:note|message|reply)"
    r"|reply (?:by voice|with a voice (?:message|note))|i (?:want to|wanna) hear your voice)(?: please)?",
    re.IGNORECASE,
)
_SKIP = re.compile(
    r"不要|不用|不想|不需要|先不|不了|别(?:再|发|给|用|说|回|来|录)|不(?:要再|许|发|用|行)|(?<!能)不能|取消|算了|"
    r"说错|改成文字|只发文字|不方便|静音|打字就好|(?:如果|假如|比如|例如|类似于|翻译|解释|引用|测试|触发词|命令|怎么设置)|"
    r"[「」“”\"『』‘’<>]|[\x60]|https?://|(?:don['’]?t|do not|never|cancel|instead|for example)\b",
    re.IGNORECASE,
)
_CAPABILITY = re.compile(
    r"(?:(?:哥哥|宝宝|宝贝|老公|你|归汀|这里|现在|目前|已经|还|到底)){0,5}"
    r"(?:能|会|可以|支持|能否|可不可以|能不能)(?:直接|用)?(?:发|发送|回|回复|生成)?"
    r"语音(?:条|消息|回复)?(?:了)?(?:吗|么|嘛|呢)?"
)
_DISCUSSION = re.compile(
    r"有没有工具|语音工具|检查工具|开关|怎么(?:开|打开|触发|使用)|设置在哪|如何(?:开启|触发)|先别|别说话"
)
TOPIC = re.compile(r"语音|声音|elevenlabs|\bvoice\b", re.IGNORECASE)
HINT = (
    "仅这一轮，用户明确想听语音。归汀会把你最终回复的正文合成为一条语音消息。"
    "直接说给对方听，沿用对话语言和你平常的口吻，简短自然，建议一到四句，最多400字。"
    "不要写语音标签、动作旁白、音效、链接或格式标记，无需解释发送过程。"
    "本轮结束后恢复普通文字回复。"
)
MAX_CHARS = 500
MAX_WAIT = 75
_tasks = set()


def requested(text, *, replay=False):
    if not isinstance(text, str) or not 1 <= len(text) <= 500:
        return False
    text = unicodedata.normalize("NFKC", text).strip()
    if _SKIP.search(text) or (
        "语音" not in text
        and "声音" not in text
        and "说话" not in text
        and "voice" not in text.lower()
    ):
        return False
    # Permit a subject after the request, or a request at the end of a sentence.
    parts = [
        p.strip().rstrip("🥺🥹😚😘❤️💕").rstrip()
        for p in re.split(r"[,。.!?\n;…，！？]+", text)
        if p.strip()
    ]
    if not parts or len(parts) > 6:
        return False
    # An old V131 clip can predate this distinction. Listening to saved audio
    # cannot initiate a provider request so preserve its original eligibility.
    if not replay and (
        _DISCUSSION.search(text)
        or any(_CAPABILITY.fullmatch(re.sub(r"\s+", "", p)) for p in parts)
    ):
        return False
    return any(
        _REQUEST.fullmatch(re.sub(r"\s+", "", p)) or _EN.fullmatch(p)
        for p in (parts[0], parts[-1])
    )


def revision(db):
    """No provider request. A pre-V131 database is unconditionally off."""
    try:
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='web_elevenlabs'"
        ).fetchone():
            row = db.execute("""SELECT revision FROM web_elevenlabs WHERE id=1
                AND chat_enabled=1 AND config IS NOT NULL AND token IS NOT NULL""").fetchone()
            if row and type(row[0]) is int and row[0] > 0:
                return row[0]
    except sqlite3.Error:
        pass
    return 0


def private(meta):
    return any(
        meta.get(k)
        for k in (
            "private",
            "whisper",
            "sensitive",
            "ephemeral",
            "web_deleted",
            "branch_origin",
            "version_copy",
        )
    )


# Only fixed application text enters the native developer context. Neither a
# tool call nor a model decision can set the frozen user consent flag.
_DELIVERY = {
    "off": "按需语音回复未开启。本轮文字。问起时可提示在「设置 → 声音与试听」保存声音并开启「按需语音回复」。",
    "text": "按需语音回复已开启。本轮文字。问起语音时说明可以直接说「我想听语音」或「给我发条语音」，只有那条回复会转成语音条。",
    "voice": "按需语音回复已开启。本轮语音。归汀将把本轮最终正文合成为一条语音。直接说想让对方听到的话，遵循对方的语言要求，简短自然。无需查找插件或解释限制。不要声称已发送。",
}


def delivery_guide(mode):
    if mode not in _DELIVERY:
        return None
    return (
        "语音条由归汀聊天服务自动合成和发送，无需调用工具，插件清单不决定该能力。"
        + _DELIVERY[mode]
        + "只按本轮状态判断。无关时不提。"
    )


def delivery_mode(path, sid, mid):
    """Look up only the bound Web input and current activation, never the key or voice."""
    try:
        uri = Path(path).absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as db:
            db.execute("BEGIN")
            row = db.execute(
                "SELECT meta,text FROM messages WHERE id=? AND direction='in' AND kind='user'",
                (mid,),
            ).fetchone()
            if not row:
                return None
            meta = json.loads(row[0])
            if (
                not isinstance(meta, dict)
                or meta.get("channel") != "web"
                or meta.get("source") != "relay"
                or meta.get("api_session") != sid
                or private(meta)
                or not isinstance(meta.get("web_context_v1"), dict)
            ):
                return None
            if "web_call" in meta["web_context_v1"]:
                return None  # The Web call has its own delivery contract.
            active = revision(db)
            frozen = meta["web_context_v1"].get("voice_request")
            if not active:
                if (
                    frozen
                    or TOPIC.search(row[1] or "")
                    or db.execute(
                        "SELECT 1 FROM sqlite_master WHERE name='web_elevenlabs'"
                    ).fetchone()
                ):
                    return "off"
                return None
            if type(frozen) is int and frozen == active and requested(row[1]):
                return "voice"
            return "text"
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return None


def spoken(text):
    # Send only a short public answer. Complex documents keep their full text.
    if (
        not isinstance(text, str)
        or len(text) > MAX_CHARS
        or re.search(
            r"[\x00-\x08\x0b-\x1f\x60<>]|(?:https?://|www\.|gt[_-](?:note|private|later)|sk_[a-zA-Z0-9]{10})",
            text,
            re.IGNORECASE,
        )
    ):
        return ""
    text = re.sub(r"(?m)^\s*(?:#{1,6} |[-*] )", "", text)
    return re.sub(r"\s+", " ", text.replace("**", "").replace("__", "")).strip()


def mark(db, source, meta, text):
    """Only a completed answer to this exact frozen request can become a voice note."""
    context = source.get("web_context_v1")
    rev = context.get("voice_request") if isinstance(context, dict) else None
    if (
        type(rev) is int
        and rev > 0
        and source.get("channel") == "web"
        and source.get("source") == "relay"
        and source.get("api_session") == meta.get("api_session")
        and not private(source)
        and meta.get("finish_reason") == "completed"
        and rev == revision(db)
    ):
        meta["voice_reply"] = int(time.time()) if spoken(text) else -1


def initialize(db):
    # Independent encrypted audio. Never embed audio or the key in a message,
    # export, stream, prompt, notification or URL. Delete alongside either end.
    db.execute("""CREATE TABLE IF NOT EXISTS web_voice_clips (
        mid INTEGER PRIMARY KEY, source_id INTEGER NOT NULL UNIQUE, sid TEXT NOT NULL,
        revision INTEGER NOT NULL, status TEXT NOT NULL, seconds INTEGER, clip BLOB)""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS web_voice_clip_delete AFTER DELETE ON messages
        BEGIN DELETE FROM web_voice_clips WHERE mid=OLD.id OR source_id=OLD.id; END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS web_voice_clip_edit AFTER UPDATE OF kind,text,meta ON messages
        WHEN NEW.kind!=OLD.kind OR NEW.text!=OLD.text OR instr(NEW.meta,'"web_deleted"')>0
        BEGIN DELETE FROM web_voice_clips WHERE mid=OLD.id OR source_id=OLD.id; END""")


def clear(db):
    if db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='web_voice_clips'"
    ).fetchone():
        db.execute("DELETE FROM web_voice_clips")


def source_for(db, mid, sid, *, replay=False):
    """Recheck the canonical pair. Branch copies cannot authorize a new charge."""
    row = db.execute(
        """SELECT text,meta FROM messages WHERE id=?
        AND direction='out' AND kind='reply'""",
        (mid,),
    ).fetchone()
    if not row:
        return None
    meta = json.loads(row["meta"])
    stamp = meta.get("voice_reply")
    provider = meta.get("provider")
    parent = meta.get("reply_to")
    if (
        type(stamp) is not int
        or stamp <= 0
        or meta.get("api_session") != sid
        or private(meta)
        or provider not in ("api", "codex")
        or meta.get("source") != provider + "_generation"
        or meta.get("channel") != "web"
        or meta.get("finish_reason") != "completed"
        or not isinstance(parent, str)
        or not re.fullmatch(r"[1-9]\d{0,17}", parent)
    ):
        return None
    source = db.execute(
        """SELECT text,meta FROM messages WHERE id=?
        AND direction='in' AND kind IN ('user','voice')""",
        (int(parent),),
    ).fetchone()
    if not source:
        return None
    original = json.loads(source["meta"])
    if (
        original.get("api_session") != sid
        or original.get("channel") != "web"
        or original.get("source") != "relay"
        or private(original)
        or not requested(source["text"], replay=replay)
    ):
        return None
    frozen = original.get("web_context_v1")
    rev = frozen.get("voice_request") if isinstance(frozen, dict) else None
    if type(rev) is not int or rev < 1:
        return None
    tone = None if replay else performance.direction(source["text"])
    return int(parent), rev, stamp, spoken(row["text"]), tone, source["text"]


def claim(path, mid, sid):
    from . import web_elevenlabs as el

    with closing(el.database(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        source = source_for(db, mid, sid)
        if not source:
            return None
        parent, rev, stamp, text, direction, _ = source
        if not text or not 0 <= time.time() - stamp < MAX_WAIT or revision(db) != rev:
            return None
        row = el.state(db)
        initialize(db)
        if not db.execute(
            """INSERT OR IGNORE INTO web_voice_clips(mid,source_id,sid,revision,status)
            VALUES(?,?,?,?,'pending')""",
            (mid, parent, sid, rev),
        ).rowcount:
            return None
        return row, text, direction


def finish(path, mid, sid, rev, result):
    from . import web_elevenlabs as el

    with closing(el.database(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if not source_for(db, mid, sid) or revision(db) != rev:
            result = None
        seconds, clip = result or (None, None)
        db.execute(
            """UPDATE web_voice_clips SET status=?,seconds=?,clip=?
            WHERE mid=? AND sid=? AND revision=? AND status='pending'""",
            ("ready" if clip else "failed", seconds, clip, mid, sid, rev),
        )


async def produce(path, mid, sid):
    """Commit the once-only reservation before TTS. Never replay an uncertain call."""
    from . import web_elevenlabs as el

    try:
        job = await asyncio.to_thread(claim, path, mid, sid)
        if not job:
            return
        row, text, direction = job
        result = None
        try:
            vault = await asyncio.to_thread(el.cipher, el.key_file(path))
            key = vault.decrypt(row["token"]).decode("ascii")
            # The saved model is for previews. Preserve the voice, tuning and
            # the original profile/revision, including for older accounts.
            cfg = el.speaking_profile(json.loads(row["config"]), performance.language(text))
            if key in text or key in cfg["voice_id"]:
                return
            await asyncio.to_thread(el.current, path, row["revision"])
            # The canonical answer is already saved. Render a transient copy
            # here only, after the one-time claim, never in the reply stream.
            script = performance.script(text, direction)
            if key in script:
                return
            sound = await asyncio.wait_for(el.synthesize(key, cfg, script), timeout=35)
            # The relay explicitly requests CBR mp3_44100_128 (16,000 bytes/s).
            result = (
                max(1, round(len(sound) / 16000)),
                await asyncio.to_thread(vault.encrypt, sound),
            )
        finally:
            await asyncio.to_thread(finish, path, mid, sid, row["revision"], result)
    except (
        sqlite3.Error,
        OSError,
        TimeoutError,
        ValueError,
        TypeError,
        el.InvalidToken,
        el.SettingsError,
        el.VoiceError,
        el.httpx.HTTPError,
    ):
        # The text reply is already committed. Never log provider data, private
        # text or credentials. A missing/expired clip always falls back to text.
        return


def schedule(path, msg):
    meta = msg.get("meta", {})
    if (
        msg.get("kind") != "reply"
        or not isinstance(meta, dict)
        or type(meta.get("voice_reply")) is not int
        or meta["voice_reply"] <= 0
    ):
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(produce(path, msg["id"], meta["api_session"]))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


def read(path, data):
    """Read-only. Opening history or pressing play can never initiate TTS."""
    from . import web_elevenlabs as el

    el.require(
        isinstance(data, dict) and set(data) == {"action", "session_id", "message_id"}
    )
    sid, mid = data["session_id"], data["message_id"]
    el.require(
        data["action"] in ("status", "play")
        and type(mid) is int
        and 0 < mid < 2**53
        and isinstance(sid, str)
        and 1 <= len(sid) <= 160
    )
    with closing(el.database(path)) as db, db:
        db.execute("BEGIN")
        active = revision(db)
        el.require(active, "voice_off", 403)
        source = source_for(db, mid, sid, replay=True)
        el.require(source, "unavailable", 404)
        parent, requested_revision, stamp, spoken_text, _, request = source
        row = None
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='web_voice_clips'"
        ).fetchone():
            fields = (
                "status,seconds,clip" if data["action"] == "play" else "status,seconds"
            )
            row = db.execute(
                f"SELECT {fields} FROM web_voice_clips WHERE mid=? AND sid=? AND source_id=?",
                (mid, sid, parent),
            ).fetchone()
        # Before claim() runs there may be no row yet. A changed revision
        # rules out a new claim, e.g. after disconnect clears all clips.
        el.require(row is not None or requested_revision == active, "unavailable", 404)
        status = row["status"] if row else "pending"
        if status == "pending" and time.time() - stamp >= MAX_WAIT:
            status = "failed"
        if data["action"] == "status":
            result = {
                "ok": True,
                "status": status,
                "seconds": row["seconds"] if row else None,
            }
            if status == "ready":
                scene = web_voice_scene.placement(request, spoken_text)
                if scene:
                    result["scene"] = scene
            return result
        el.require(status == "ready", "unavailable", 409)
        audio = el.cipher(el.key_file(path)).decrypt(row["clip"])
    el.current(path, active)
    return audio
