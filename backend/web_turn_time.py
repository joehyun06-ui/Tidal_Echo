"""Per-turn clocks. No polling, history text scan, scheduled sends or sleep log."""
from datetime import datetime, timezone
import re
import unicodedata

# A sign-off can qualify only the immediately following user turn.
SOON = 30 * 60
EXPIRE = 12 * 60 * 60
_ADDRESS = r"(?:哥哥|姐姐|爸比|老公|老婆|宝贝|宝宝|宝贝儿|亲爱的|乖乖|宝|papa|babe|dear)"
_NIGHT = r"(?:晚安(?:啦|了|呀|哦|哟|呐|啊|咯)?|晚安安|晚安好梦|好梦晚安|good\s*night|night\s+night)"
_BED = r"(?:我(?:先|要|去|准备|先去|要去|准备去)?(?:睡觉|睡)了[呀哦啊]?|我(?:先|要|去|准备|先去|要去|准备去)?(?:睡觉|睡)[啦咯]|我先去睡觉|我要去睡觉)"
_END = re.compile(
    rf"(?:{_ADDRESS}\s*)?(?:{_BED}\s*(?:{_NIGHT})?|{_NIGHT}\s*(?:{_BED})?)(?:\s*{_ADDRESS})?",
    re.IGNORECASE)
_PAUSE = re.compile(r"[\s,，、。.!！~～…·]+")
_DECORATION = re.compile(r"[🌙🌛🌜🌝⭐✨💤😴🥱💗💖💕💜🩷🤍❤️♥🫶😘🥰💋🛌\ufe0f]+")


def signoff(text):
    """Recognize only a short, standalone farewell, not a quote, request or topic."""
    if not isinstance(text, str) or not 0 < len(text) <= 64:
        return False
    value = unicodedata.normalize("NFKC", text.strip())
    if "\n" in value or "\r" in value:
        return False
    value = _PAUSE.sub(" ", _DECORATION.sub(" ", value)).strip()
    return _END.fullmatch(value) is not None


def _instant(value):
    if not isinstance(value, str) or len(value) > 48:
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.tzinfo is not None:
            return stamp.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        pass
    return None


def _last(conn, sid, *, human=False):
    # Read only timing metadata. Never scan past chat bodies for a sign-off.
    role = "AND direction='in' AND kind IN ('user','voice')" if human else ""
    return conn.execute("""SELECT id,ts,direction,
        json_extract(meta,'$.web_context_v1.time.rest') AS rest,
        json_extract(meta,'$.web_context_v1.revision') AS revision,
        (json_extract(meta,'$.source')='relay' AND json_extract(meta,'$.channel')='web'
        AND json_extract(meta,'$.branch_origin') IS NULL
        AND json_extract(meta,'$.version_copy') IS NULL) AS original
        FROM messages WHERE json_extract(meta,'$.api_session')=?
        AND json_extract(meta,'$.web_deleted') IS NULL
        AND json_extract(meta,'$.whisper') IS NULL AND json_extract(meta,'$.private') IS NULL
        AND ((direction='in' AND kind IN ('user','voice')) OR (direction='out' AND kind='reply'))
        """ + role + " ORDER BY id DESC LIMIT 1", (sid,)).fetchone()


def capture(conn, sid, now, zone, *, revision, sleep_enabled, text=None):
    if now.tzinfo is None:
        raise ValueError("clock_timezone_required")
    # Elapsed time must cross DST folds in UTC, not by subtracting wall clocks.
    utc = now.astimezone(timezone.utc)
    here = utc.astimezone(zone)
    clock = {"local_time": here.isoformat(timespec="seconds"), "timezone": str(zone),
             "weekday": "周" + "一二三四五六日"[here.weekday()]}
    last = _last(conn, sid)
    previous = _instant(last["ts"]) if last else None
    if previous and previous <= utc:
        clock.update(previous_role="user" if last["direction"] == "in" else "assistant",
                     gap_seconds=int((utc - previous).total_seconds()))
    user = last if not last or last["direction"] == "in" else _last(conn, sid, human=True)
    at = _instant(user["ts"]) if user else None
    if at and at <= utc:
        gap = int((utc - at).total_seconds())
        try:
            local = at.astimezone(zone)
        except OverflowError:
            local = None
        if local:
            clock.update(previous_user_time=local.isoformat(timespec="seconds"), user_gap_seconds=gap)
            # Deletion or a private follow-up must not revive an old cue.
            if (sleep_enabled and gap < EXPIRE and user["rest"] == "goodnight"
                    and user["original"] and user["revision"] == revision
                    and not conn.execute("""SELECT 1 FROM messages WHERE id>? AND direction='in'
                        AND kind IN ('user','voice') AND json_extract(meta,'$.api_session')=? LIMIT 1""",
                                         (user["id"], sid)).fetchone()):
                clock["rest"] = "soon" if gap < SOON else "later"
    if sleep_enabled and signoff(text):
        clock["rest"] = "goodnight"
    return clock


def valid(clock):
    """Validate a new snapshot without consulting today's clock or zone database."""
    required = {"local_time", "timezone", "weekday"}
    last = {"gap_seconds", "previous_role"}
    human = {"previous_user_time", "user_gap_seconds"}
    if not required <= clock.keys() or clock.keys() - required - last - human - {"rest"}:
        return False
    if not isinstance(clock["timezone"], str) or not re.fullmatch(r"[a-zA-Z0-9_+./-]{1,80}", clock["timezone"]):
        return False
    for group in (last, human):
        if clock.keys() & group and not group <= clock.keys():
            return False
    for key in ("gap_seconds", "user_gap_seconds"):
        if key in clock and (type(clock[key]) is not int or not 0 <= clock[key] <= 315537897600):
            return False
    if "previous_role" in clock and clock["previous_role"] not in ("user", "assistant"):
        return False
    for key in ("local_time", "previous_user_time"):
        if key in clock and (not isinstance(clock[key], str) or not re.fullmatch(
                r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}[+-][0-9]{2}:[0-9]{2}(:[0-9]{2})?", clock[key])):
            return False
    now = _instant(clock["local_time"])
    if not now or clock["weekday"] != "周" + "一二三四五六日"[datetime.fromisoformat(clock["local_time"]).weekday()]:
        return False
    gap = clock.get("user_gap_seconds")
    if gap is not None:
        prior = _instant(clock["previous_user_time"])
        if prior is None or prior > now or not 0 <= (now - prior).total_seconds() - gap <= 1:
            return False
    if "rest" not in clock:
        return True
    rest = clock["rest"]
    return rest == "goodnight" or (gap is not None and (
        (rest == "soon" and gap < SOON) or (rest == "later" and SOON <= gap < EXPIRE)))


def guidance(clock):
    # Only this turn's tail changes. Never put a cue in a reusable prompt prefix.
    text = "按本轮当地日期理解相对时间。gap_seconds 距上一条，user_gap_seconds 距用户上次发言。勿推断作息或情绪。"
    cue = clock.get("rest")
    if cue:
        text += {
            "goodnight": "用户在道晚安，按平时语气轻轻收尾，不追问。",
            "soon": "用户刚道过晚安又开口了，自然接住眼前的话，不催睡、不追问怎么还没睡。",
            "later": "上次用户道了晚安，按现在的当地时间和新话题接话，不假定睡过或刚醒。",
        }[cue] + "提示仅本轮有效，不做健康管理或说教。"
    return text
