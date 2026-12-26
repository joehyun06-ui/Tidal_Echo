"""Local calendar parsing for one new ordinary message. No transcript or model request."""

import re
import unicodedata
from datetime import date, timedelta, timezone

TZ = timezone(timedelta(hours=8))
DAYS = {
    "今天": 0,
    "今日": 0,
    "明天": 1,
    "明日": 1,
    "后天": 2,
    "大后天": 3,
    "今早": 0,
    "今晚": 0,
    "明早": 1,
    "明晚": 1,
    "today": 0,
    "tomorrow": 1,
}
WHEN = re.compile(
    r"大后天|后天|明天|明日|今天|今日|今早|今晚|明早|明晚|\btomorrow\b|\btoday\b|"
    r"(?:下下|下|本|这)?(?:周|星期|礼拜)[一二三四五六日天]|"
    r"(?<![\d:])(?:(?:20\d{2})[年./-])?\d{1,2}(?:月\d{1,2}[号日]?|[./-]\d{1,2}(?![\d:]))",
    re.IGNORECASE,
)
HOUR = re.compile(
    r"(?P<part>凌晨|早晨|早上|上午|中午|下午|傍晚|晚上|夜里|晚|早|清晨)?\s*"
    r"(?P<h>\d{1,2}|[零一二两三四五六七八九十]{1,3})\s*"
    r"(?:(?:点|时)(?P<m>半|一刻|三刻|\d{1,2}分?|[零一二三四五六七八九十]{1,3}分)?|:(?P<mm>\d{2})|\s*(?=[ap]m\b))\s*(?P<ap>[ap]m\b)?",
    re.IGNORECASE,
)
SKIP = re.compile(
    r"[?？吗]|还没确定|要不然|几点|哪里|会不会|需不需要|能不能|要不要|如果|假如|打算问|可能|不一定|是不是|有没有|还没定|考虑|比如|例如|取消|改到|"
    r"改成|改期|推迟|延期|提前到|不会|不打算|不准备|不需要|不能|不再|不来了|没去|没课|不上|不开|没有|没约|不去|不用|不想|不要|不记|别记|别加|别写|不准|没空|没安排|忘掉|"
    r"开玩笑|假设|刚去|去过|完了|结束了|是否|怎么办|听说|希望|你要|你去|你明天|你今天|已经|刚才|昨天|"
    r"\b(if|maybe|cancel(?:led)?|might|could|yesterday|don't|won't|not|instead)\b",
    re.IGNORECASE,
)
ACT = re.compile(
    r"约|去|答辩|面试|实习|交稿|开会|有个会|会议|看诊|复诊|医院|牙医|体检|考试|上课|上班|出差|旅行|"
    r"飞机|航班|高铁|火车|生日|纪念日|聚餐|电影|演出|演唱会|取件|取快递|拿快递|练习|作业|缴费|出发|回家|"
    r"提醒我|记一下|记得|安排|预订|预约|meeting|dentist|appointment|flight|exam|interview|class|dinner|lunch",
    re.IGNORECASE,
)
DROP = re.compile(
    r"(?:哥哥|帮我|请你|请|记得|记一下|记下来|加到日历|记到日历|记在日历|提醒我|我俩|我们|我|要去|要|得|会去|有个|有一场|去|at\b|i have\b|i will\b|my\b|remind me to\b|[\s,，:])+",
    re.IGNORECASE,
)


def as_day(word, today):
    w = word.lower()
    if w in DAYS:
        return today + timedelta(days=DAYS[w])
    if not w[0].isdigit() and w[-1] in "一二三四五六日天":
        n = "一二三四五六日天".index(w[-1])
        delta = min(n, 6) - today.weekday()
        if w.startswith("下下"):
            delta += 14
        elif w.startswith("下") or (delta < 0 and not w.startswith(("本", "这"))):
            delta += 7
        return today + timedelta(days=delta)
    digits = [int(x) for x in re.findall(r"\d+", w)]
    if len(digits) == 3:
        return date(*digits)
    d = date(today.year, *digits)
    return d if d >= today else d.replace(year=today.year + 1)


def numeric(s):
    if s.isdigit():
        return int(s)
    s = s.replace("两", "二")
    if "十" in s:
        a, b = s.split("十")
        return (numeric(a) if a else 1) * 10 + (numeric(b) if b else 0)
    return int("".join(str("零一二三四五六七八九".index(c)) for c in s))


def minute(match, part):
    h = numeric(match["h"])
    m = match["m"] or match["mm"] or "0"
    m = {"半": 30, "一刻": 15, "三刻": 45}.get(m, m)
    if isinstance(m, str):
        m = numeric(m.rstrip("分"))
    a = (match["ap"] or match["part"] or part).lower()
    if a in ["下午", "晚上", "傍晚", "夜里", "晚", "pm"] and h < 12:
        h += 12
    if a == "中午" and h < 10:
        h += 12
    if a in ["am", "凌晨"] and h == 12:
        h = 0
    if h > 23 or m > 59:
        raise ValueError()
    return h * 60 + m


def parse(text, now):
    if (
        not isinstance(text, str)
        or not 3 <= len(text) <= 480
        or "://" in text
        or re.search(
            r"不(?:用|要|想|能|许|准)?(?:帮我)?(?:记|加|写|存|收录)|别(?:帮我)?(?:记|加|写|存)|不要自动|保密|私密|如果|假设|取消|改期|[?？]",
            text,
        )
        or text.lstrip().startswith(("【", ">", "/", "`", "“", '"'))
    ):
        return []
    today = now.astimezone(TZ).date()
    result = []
    for line in re.split(
        r"[。;；！!\n]|[,，](?=\s*(?:明天|后天|下周|周[一二三四五六日]|\d{1,2}月))",
        unicodedata.normalize("NFKC", text),
    ):
        hits = list(WHEN.finditer(line))
        if not hits or len(line) > 105 or SKIP.search(line) or len(hits) > 2:
            continue
        if len(hits) == 2 and not re.fullmatch(r"\s*[-~至到–—]+\s*", line[hits[0].end() : hits[1].start()]):
            continue
        try:
            first = as_day(hits[0][0], today)
            last = as_day(hits[-1][0], today)
            if first < today or not 0 <= (last - first).days <= 62:
                continue
            raw = line[: hits[0].start()] + " " + line[hits[-1].end() :]
            times = list(HOUR.finditer(raw))
            if len(times) > 2:
                continue
            start = finish = -1
            if times:
                part = hits[0][0][-1] if hits[0][0] in ("今早", "明早", "今晚", "明晚") else ""
                start = minute(times[0], part)
                if len(times) == 2:
                    if not re.fullmatch(r"\s*(?:[-~至到–—]+|to)\s*", raw[times[0].end() : times[1].start()]):
                        continue
                    finish = minute(times[1], times[0]["part"] or part)
                    if first == last and finish <= start:
                        continue
                else:
                    finish = (start + 60) % 1440
                    if finish <= start:
                        last += timedelta(days=1)
                raw = raw[: times[0].start()] + " " + raw[times[-1].end() :]
            if not ACT.search(line) and (
                not times or not re.search(r"我|要|得|定了|安排|预约|提醒|\bi\b", line, re.IGNORECASE)
            ):
                continue
            title = DROP.sub("", raw, count=1) if DROP.match(raw) else raw
            title = re.sub(r"\s+", " ", title).strip(" ,:~。").removesuffix("啦").removesuffix("哦")
            title = re.sub(r"^(?:凌晨|早上|下午|上午|中午|晚上|傍晚)\s*", "", title)
            title = re.sub(r"^的(生日|纪念日)是?$", r"我的\1", title)
            if title == "会":
                title = "开会"
            if (
                not 2 <= len(title) <= 48
                or "你" in title
                or re.search(r"有事|干什么|几点|聊过|日历里|时间表|有什么|别忘|待定", title)
            ):
                continue
            typ = "birthday" if "生日" in title else "anniversary" if "纪念日" in title else "plan"
            result.append(
                {
                    "day": first.isoformat(),
                    "end": last.isoformat(),
                    "start": start,
                    "finish": finish,
                    "title": title,
                    "kind": typ,
                    "yearly": False,
                }
            )
        except (ValueError, OverflowError, IndexError):
            continue
        if len(result) >= 4:
            break
    return result
