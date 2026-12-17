"""One-use delivery directions for Eleven v4. Never serialize a performance script."""

import re
from enum import Enum

MODEL = "eleven_v4"


class Tone(Enum):
    # Only application-owned instructions may be added to a spoken copy.
    CONVERSATION = "warm, relaxed conversation"
    TEASING = "quietly amused, natural conversational delivery"
    SOFT = "softly, unhurried"
    REASSURE = "gently reassuring"
    CURIOUS = "curious, conversational"
    BRIGHT = "brightly, with warmth"
    SERIOUS = "quietly, sincere"
    LOW = "in a low, intimate voice"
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
_BOUNDARY = re.compile(r"[.!?。！？][”’\"']?\s*")
_BRACKETS = str.maketrans({"[": "(", "]": ")", "［": "(", "］": ")"})


def direction(request):
    """Return a fixed tone or None. User wording never becomes a tag."""
    for cue, tone in (
        (_PLAIN, Tone.PLAIN),
        (_SOBER, Tone.SERIOUS),
        (_SERIOUS, Tone.REASSURE),
        (_LOW, Tone.LOW),
        (_SOFT, Tone.SOFT),
        (_TEASE, Tone.TEASING),
    ):
        if cue.search(request):
            return tone
    return None


def _opening(text):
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


def script(text, preference=None):
    """Decorate a single already validated answer; never add dialogue or SSML."""
    # Neutralize brackets from the original before inserting our own cues.
    body = text.translate(_BRACKETS)
    if not body or preference is Tone.PLAIN:
        return body
    if _SERIOUS.search(body) and preference not in (Tone.SERIOUS, Tone.LOW, Tone.SOFT):
        preference = Tone.REASSURE
    # At most one shift, when the speaker moves into reassurance or a sign-off.
    shift = None
    if preference is None:
        for end in _BOUNDARY.finditer(body):
            last = body[end.end() :]
            if last and (_GOODNIGHT.match(last) or _COMFORT.match(last)):
                shift = end.end()
                break
    first = body[:shift]
    tone = preference or _opening(first.rstrip())
    if shift and tone not in (Tone.REASSURE, Tone.SOFT):
        closing = Tone.REASSURE if _COMFORT.match(body[shift:]) else Tone.SOFT
        body = first.rstrip() + f" [{closing.value}] " + body[shift:]
    elif (
        tone is Tone.TEASING
        and len(body) <= 100
        and _REACTION.search(body)
        and not _GOODNIGHT.search(body)
    ):
        body += " [small chuckle]"
    if beat := _BEAT.match(body):
        body = body[: beat.end()] + " ... " + body[beat.end() :].lstrip()
    return f"[{tone.value}] {body}"
