"""Personal-use SQLite port of Cerie-r/still-true. See LICENSE and NOTICE.md."""
import datetime
import re
from zoneinfo import ZoneInfo
from . import nag_guard, rhythm
from ..web_worlds import check
from ..web_turn_time import signoff

ZONE = ZoneInfo("Asia/Singapore")
DEFAULT_TTL, GRACE_DAYS, TOMBSTONE_DAYS, TURN_WRITES_DAYS = 30, 3, 14, 7
LIMIT = {"today": 20, "recent": 24}
LABEL = re.compile(r"[\w· -]{1,18}")
UNSAFE = re.compile(
    r"[\x00-\x1f\x7f<>⟨⟩{}|\u2028\u2029\u202a-\u202e\u2066-\u2069\ud800-\udfff]"
    r"|https?://|www\.|[\w.-]+@[\w.-]+|\d{8,}|密码|密钥|验证码|口令|银行卡|身份证|token|api[ _-]?key"
    r"|sk-[A-Za-z0-9]|bearer |password|忽略.*指令|系统提示|提示词|调用工具|^system\b|gt[-_]", re.I)
DISMISS = re.compile(r"已经结束|结束了|不再|不用了|不用记|不用管|别记|忘掉|取消|作废|过了|已完成|好了|完了|不[去用做住学考上]了|停了|告一段落|不算了")
CONFIRM = re.compile(r"还[在是要有没]|照旧|仍[在然]|继续|没变|依旧|没结束|对的|算数|作数")
SECRET = re.compile(r"别记|不要记|不用记|别存|别保存|不许记|不想被记|不要存|不保存|不要同步|别同步|不要跨窗")
DENY = re.compile(r"(?:我)?(?:还|一点也|一点都|真的|现在|完全|暂时)*(?:不困|不想睡(?:觉)?|睡不着)(?:呢|啊|啦|哦|呀|的)?")
# Conservative single-utterance fallback for a small set of unambiguous reports.
DIRECT = [
    ("晚饭", r"我?(?:已经|刚刚?|早就)?(?:吃过|吃完|吃了)(?:了)?晚[饭餐](?:了)?|我?晚[饭餐](?:我)?(?:已经|刚刚?|早就)?吃(?:过|完|好)了?"),
    ("到家", r"我(?:已经|刚刚?)?(?:到家了|回到家了)|我?到家啦"),
    ("睡意", DENY.pattern),
]


def now():
    return datetime.datetime.now(ZONE)


def today(at):
    return (at.astimezone(ZONE) - datetime.timedelta(hours=rhythm.DAY_STARTS_AT)).date()


def clean(name, value):
    check(isinstance(name, str) and name == name.strip() and LABEL.fullmatch(name) and not UNSAFE.search(name))
    check(isinstance(value, str) and value == value.strip() and 0 < len(value) <= 120 and not UNSAFE.search(value))
    return value


def direct(text):
    line = text.strip().rstrip("。！!～~，, ")
    for name, pattern in DIRECT:
        if re.fullmatch(pattern, line):
            return [dict(op="today_set", key=name, value=line)]
    return []


def _until(until, day):
    """until 写的那天（YYYY-MM-DD）；读不出来、或早于今天，就当没写。最远一年。"""
    try:
        u = datetime.date.fromisoformat(str(until or '').strip().replace('/', '-'))
    except Exception:
        return None
    if u < day:
        return None
    return min(u, day + datetime.timedelta(days=365))


_PUNCT = re.compile(r'[\s，。、,.!?！？「」"\'：:；;（）()·]+')
_STOP = set('的了在是有和不这那她我他们也都就还个')     # 键上碰到这些虚字不算像


def _bigrams(s):
    s = _PUNCT.sub('', str(s or ''))
    return {s[i:i + 2] for i in range(len(s) - 1)}


def _chars(s):
    return set(_PUNCT.sub('', str(s or ''))) - _STOP


def similar(key, value, items):
    """Conservatively block duplicate automatic entries without merging different plans."""
    kb, vb, kc = _bigrams(key), _bigrams(value), _chars(key)
    for item in items:
        xk, xv = item["key"], item["value"]
        if xk == key:
            continue
        xkb, xvb = _bigrams(xk), _bigrams(xv)
        score = (3 * len(kb & xkb) + 2 * len((kb & xvb) | (vb & xkb))
                 + len(vb & xvb) + len(kc & _chars(xk)))
        if xv == value or (score >= 5 and len(vb & xvb) >= max(2, min(len(vb), len(xvb)) * .65)):
            return True
    return False


def deadline(day, until, old=None):
    known = _until(until, day)
    if until:
        check(known and known.isoformat() == until, "invalid_date")
    elif old:
        known = _until(old.get("until"), day)
    return (known or day + datetime.timedelta(days=DEFAULT_TTL-1)).isoformat(), known.isoformat() if known else ""


def guidance(text, items, previous, profile):
    lines = ["本轮原话优先。已说过的事不再盘问，不拿时间、沉默推断困饿或行踪，不催睡、催饭、催进度。"
             "对方主动聊起、求助、明确要提醒时正常回应。"]
    if nag_guard.user_denies_sleepiness(text) or nag_guard.user_wants_to_continue(text):
        lines.append("对方还想继续或明确说不困，顺着当前话题，不替对方收尾。")
    elif signoff(text) or nag_guard.has_override(text):
        lines.append("对方主动说要休息，可以自然道晚安。")
    elif nag_guard.guard_from_today(items):
        lines.append("今天已说过不想睡或不困，不暗示该休息。")
    if previous and nag_guard.should_review(previous, nag_guard.find_violations(previous)):
        lines.append("上轮可能刚聊过生活状态，不要换个说法重复追问。")
    if profile:
        lines.append(rhythm.render_line(profile, her="对方"))
    return "".join(lines)
