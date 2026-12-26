"""One-use delivery directions for Eleven v4. Never serialize a performance script."""

import re
from enum import Enum

MODEL = "eleven_v4"


class Tone(Enum):
    # Only application-owned instructions may be added to a spoken copy.
    CONVERSATION = "warm, low"
    TEASING = "amused"
    SOFT = "softly, unhurried"
    REASSURE = "gently reassuring"
    CURIOUS = "curious, conversational"
    BRIGHT = "brightly, with warmth"
    SERIOUS = "quietly, sincere"
    LOW = "in a low, intimate voice"
    NIGHT = "soft, slow"
    CLOSE = "low, close"
    PLAIN = ""


# Explicit delivery preferences are reduced locally to fixed values. Never
# interpolate a request, conversation history or private context into speech.
_PLAIN = re.compile(
    r"原样读|平铺直叙|不加语气|正常读|照原文读|\b(?:plain reading|read verbatim|no tags)\b", re.IGNORECASE
)
_SOBER = re.compile(
    r"别笑|不要笑|别逗|严肃|认真点|不许笑|no (?:laugh|chuckl|teas)|without (?:laugh|chuckl|teas)|don['’]?t (?:laugh|chuckle|tease)",
    re.IGNORECASE,
)
_LOW = re.compile(r"小声|耳语|低声|悄悄|轻声|whisper|low voice|quietly", re.IGNORECASE)
_SOFT = re.compile(r"温柔|轻柔|慢一点|慢些|软一点|\b(?:softly|gently|tenderly|slowly)\b", re.IGNORECASE)
_TEASE = re.compile(
    r"调皮|俏皮|调侃|坏笑|逗我|带点笑|轻笑|\b(?:teasing|tease me|playful|playfully|chuckle)\b", re.IGNORECASE
)
_SERIOUS = re.compile(
    r"害怕|难受|难过|失去|痛了|睡不着|噩梦|不开心|不安全|伤心|难熬|担心|委屈|疼|生病|哭|痛苦|心碎|失眠|去世|对不起|抱歉|别笑|不舒服|出事|不好笑|受伤|焦虑|紧急|危险|安全|生气|孤单|崩溃"
    r"|\b(?:hurt\w*|anxious|anxiety|panic\w*|sick|grief|died|death|dead|scared|afraid|fear|alone|lonely|cry\w*|sad|upset|distress|exhausted|tired|trouble sleeping|can['’]?t sleep|loss|pain\w*|sorry|worry\w*|worried|nightmare\w*|serious\w*|unsafe|emergency|angry|bad news|not funny|insomnia)\b",
    re.IGNORECASE,
)
_COMFORT = re.compile(
    r"慢慢来|慢慢说|我在(?:呢|听|这里|(?=[。！!，,]|$))|不着急|别急|没事|陪着你|陪你|深呼吸|放心|抱抱|别怕"
    r"|\b(?:take your time|take a breath|breathe|no rush|i['’]m (?:right )?here|i['’]ve got you|it['’]s okay|you['’]re safe)\b",
    re.IGNORECASE,
)
_GOODNIGHT = re.compile(
    r"晚安|好梦|闭上眼|睡吧|早些睡|早点睡|想你了|轻轻|耳边|悄悄"
    r"|\b(?:good ?night|sweet dreams|sleep (?:well|tight)|close your eyes|drift off|i miss you|hush)\b",
    re.IGNORECASE,
)
_PLAYFUL = re.compile(
    r"还没睡|还醒着|被我逮到|被你发现|逗你|小坏蛋|又是你|狡猾|开玩笑|淘气"
    r"|\b(?:still (?:awake|up)|caught (?:you|me)|you got me|nice try|just teasing|you win|sneaky|cheeky|troublemaker|kidding)\b",
    re.IGNORECASE,
)
_CELEBRATE = re.compile(
    r"太好了|好耶|真棒|恭喜|做到了|成功啦|好消息"
    r"|\b(?:we did it|you did it|congrats|congratulations|so proud of you|great news|amazing)\b",
    re.IGNORECASE,
)
_BEAT = re.compile(
    r"^(?:really|oh|wait|hey|hmm|well|guess what|you know what|seriously|真的(?:吗)?|是吗|怎么|嗯|等等|嘿)[.!?。？！](?=\s*[\w“‘\"'])",
    re.IGNORECASE,
)
# Only a short playful exchange merits a laugh, never a concern or a bare question.
_REACTION = re.compile(
    r"^(?:really|oh|wait|well|真的(?:吗)?|是吗|嗯)[!?？！]|(?:you caught me|you got me|nice try|被我逮到|被你发现)[.!。！]?$",
    re.IGNORECASE,
)
_BOUNDARY = re.compile(r"(?:[!?。！？]|\.(?!\d))[”’\"']?\s*")
_BRACKETS = str.maketrans({"[": "(", "]": ")", "［": "(", "］": ")"})


_NIGHT = re.compile(r"哄(?:我|你)?(?:入)?睡|睡前故事|数羊|\b(?:bedtime|lullaby|drift off|sleepy|to sleep)\b", re.I)
_CLOSE = re.compile(r"靠近[一我你]|抱紧|贴近|在你耳边|亲亲你|吻你|\b(?:come closer|hold (?:me|you) close|kiss you|in your ear)\b", re.I)
_KISS = re.compile(r"^(?:亲亲你|亲你一下|晚安吻|给你一个吻|a kiss for you|one little kiss)[。.!！]?$", re.I)
_HAN = re.compile(r"[\u3400-\u9fff\U00020000-\U0002fa1f]")
_ENGLISH = re.compile(r"[a-zA-Z]+(?:['’\-][a-zA-Z]+)*")
_SENTENCE = re.compile(r'(?:[。！？!?；;]+|\.+(?=\s|$))[”’")）]*\s*')
_REPEAT_CUE = re.compile(r"重复|再说|两遍|三遍|一遍|\b(?:repeat|twice|again|verbatim)\b", re.I)


def language(text):
    """Only canonical spoken words count. A short address cannot switch an English sentence."""
    han = len(_HAN.findall(text))
    words = len(_ENGLISH.findall(text))
    if not han or words and han <= 2:
        return "en"
    return "zh" if han >= words else "en"


def _units(text):
    return len(text) + 2.25 * len(_HAN.findall(text))


def _sentences(text):
    start = 0
    for end in _SENTENCE.finditer(text):
        tail = text[start:end.end()]
        if re.search(r"\b(?:Mr|Dr|Ms|Mrs|Prof|e\.g|i\.e)\.\s*$", tail, re.I):
            continue
        yield tail
        start = end.end()
    if start < len(text):
        yield text[start:]


def clean_repeats(text, preference=None):
    """Conservative source-side guard. Do not shorten deliberate beats, quotes or counts."""
    if preference is Tone.PLAIN or _REPEAT_CUE.search(text) or re.search(r'[“”"「」\d]', text):
        return text
    # Two identical long sentences are a common streaming seam. Short repetitions stay.
    parts = list(_sentences(text))
    for i in range(1, len(parts)):
        phrase = parts[i].strip()
        if (parts[i-1].strip() == phrase and
                (len(_HAN.findall(phrase)) >= 14 or len(_ENGLISH.findall(phrase)) >= 6)
                and sum(p.strip() == phrase for p in parts) == 2):
            del parts[i-1]
            break
    body = "".join(parts)
    # Catch an echoed introductory clause, never a stutter, name or intentional "嗯嗯".
    lead = re.match(r"^([^，,。.!?！？]{6,52})[，,]\s*\1(?=[，,])", body)
    if lead and (len(_HAN.findall(lead[1])) >= 6 or len(_ENGLISH.findall(lead[1])) >= 4):
        return lead[1] + body[lead.end():]
    return body


def groups(text, preference=None):
    """Keep short sentences together. Split on complete clauses, with at most three claims."""
    clean = clean_repeats(text, preference)
    result, current = [], ""
    for sentence in _sentences(clean):
        if current and len(result) < 2:
            # Do not isolate a greeting, a name or a short closing.
            switch = (language(current) != language(sentence)
                      and min(_units(current), _units(sentence)) >= 18
                      and (len(_HAN.findall(sentence)) >= 5 or len(_ENGLISH.findall(sentence)) >= 4))
            full = _units(current) >= 65 and _units(current + sentence) > 115 and (_units(sentence) >= 15 or _units(current) >= 115)
            if switch or full:
                result.append(current.strip())
                current = ""
        current += sentence
    if current.strip():
        result.append(current.strip())
    return result


def direction(request):
    """Return a fixed tone or None. User wording never becomes a tag."""
    for cue, tone in (
        (_PLAIN, Tone.PLAIN),
        (_SOBER, Tone.SERIOUS),
        (_SERIOUS, Tone.REASSURE),
        (_LOW, Tone.LOW),
        (_NIGHT, Tone.NIGHT),
        (_CLOSE, Tone.CLOSE),
        (_SOFT, Tone.SOFT),
        (_TEASE, Tone.TEASING),
    ):
        if cue.search(request):
            return tone
    return None


def _opening(text):
    if _NIGHT.search(text):
        return Tone.NIGHT
    if _CLOSE.search(text):
        return Tone.CLOSE
    if _COMFORT.search(text):
        return Tone.REASSURE
    if _GOODNIGHT.search(text):
        return Tone.SOFT
    if _PLAYFUL.search(text):
        return Tone.TEASING
    if _CELEBRATE.search(text):
        return Tone.BRIGHT
    if text.endswith(("?", "？")):
        return Tone.CURIOUS
    return Tone.CONVERSATION


def script(text, preference=None, *, final=True):
    """Decorate a single already validated answer; never add dialogue or SSML."""
    # Neutralize brackets from the original before inserting our own cues.
    body = clean_repeats(text, preference).translate(_BRACKETS)
    if not body or preference is Tone.PLAIN:
        return body
    if _SERIOUS.search(body) and preference not in (Tone.SERIOUS, Tone.LOW, Tone.SOFT):
        preference = Tone.REASSURE
    # At most one shift, when the speaker moves into reassurance or a sign-off.
    shift = None
    if preference is None and not _NIGHT.search(body):
        for end in _BOUNDARY.finditer(body):
            last = body[end.end() :]
            if last and (_GOODNIGHT.match(last) or _COMFORT.match(last)):
                shift = end.end()
                break
    first = body[:shift]
    tone = preference or _opening(first.rstrip())
    # Cues belong to one edge of a pause. Never combine inhale, laugh and exhale
    # at the same boundary, including between two independently rendered parts.
    if _KISS.fullmatch(body.strip()) and tone not in (Tone.SERIOUS, Tone.REASSURE):
        return f"{body} [soft kiss]" if final else body
    if shift and tone not in (Tone.REASSURE, Tone.SOFT, Tone.NIGHT):
        closing = Tone.REASSURE if _COMFORT.match(body[shift:]) else Tone.SOFT
        body = first.rstrip() + f" [{closing.value}] " + body[shift:]
    elif (
        tone is Tone.TEASING
        and len(body) <= 100
        and _REACTION.search(body)
        and not _GOODNIGHT.search(body)
    ):
        body += " [small chuckle]"
    elif tone not in (Tone.SERIOUS, Tone.BRIGHT, Tone.CURIOUS) and _units(body) >= 48:
        # An inhale hugs the following sentence. A quiet sign-off releases at the
        # end of the turn only. Skip explicit breaths already written into the text.
        if not re.search(r"呼吸|吸气|叹气|吐气|breath|sigh|inhale|exhale", body, re.I):
            cut = next((m.end() for m in _BOUNDARY.finditer(body)
                        if _units(body[:m.end()]) >= 18 and _units(body[m.end():]) >= 22), None)
            if final and tone in (Tone.NIGHT, Tone.SOFT, Tone.CLOSE):
                body = body.rstrip() + " [soft exhale]"
            elif cut and not _BEAT.match(body):
                body = body[:cut].rstrip() + " [soft inhale] " + body[cut:].lstrip()
    if beat := _BEAT.match(body):
        body = body[: beat.end()] + " ... " + body[beat.end() :].lstrip()
    # Short lead-ins after a direction are particularly prone to being doubled.
    if len(body) < 5 and preference is None and not _GOODNIGHT.search(body):
        return body
    body = re.sub(r"^(嗯|行|然后|well|okay|oh|hey)[,，]\s*(?=\w)", r"\1… ", body, flags=re.I)
    return f"[{tone.value}] {body}"
