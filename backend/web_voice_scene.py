"""Private, read-only placement hints for an already authorized voice note.

Only classify the bound pair. No model request, transcript markup, conversation
scan or persistent listening state. Missing hints mean ordinary playback.
"""
import re

from . import web_voice_performance as voice


def _has(pattern, text):
    return bool(re.search(pattern, text, re.I))


def placement(request, answer):
    # Do not interpret quoted instructions, explanations or negative actions.
    if not answer or voice.direction(request) is voice.Tone.PLAIN:
        return None
    text = request + "\n" + answer
    if _has(r'(?:不要|不用|别|不想|不能|不许|不再|没有|不)[^。！？,，\n]{0,8}'
            r'(?:靠|贴|抱|吻|亲|绕|耳|移|音效|沉浸|立体|靠近|动|退开)'
            r'|原声|正常说|只用文字|解释|举例|耳(?:朵)?[疼痛鸣]|听不见|不舒服|\b(?:no effects|original audio|plain voice|'
            r'don[’\x27]?t|do not|can[’\x27]?t|will not|won[’\x27]?t|not going to|never|no kiss|no hug|without)\b|[\[\]【】“”「」"]', text):
        return None

    # The model's spoken words supply the action. An explicit listener direction
    # takes precedence over a different side mentioned later in the answer.
    side = "auto"
    for part in (request, answer):
        left = _has(r'左[侧边]?耳|左边说|\bleft (?:ear|side)\b', part)
        right = _has(r'右[侧边]?耳|右边说|\bright (?:ear|side)\b', part)
        if left != right:
            side = "left" if left else "right"
            break
    away = _has(r'退开|离远一点|稍微远一点|\b(?:step back|move away|pull back)\b', text)
    sleep = _has(r'晚安|睡吧|哄[我你]?睡|好梦|睡前|闭上眼|入睡|\b(?:good ?night|sleep (?:well|tight)|'
                 r'bedtime|close your eyes|sweet dreams|drift off)\b', text)
    close = _has(r'低声|耳语|轻声|小声|凑近|靠近|耳边|贴近|悄悄|贴耳|\b(?:whisper\w*|come closer|in your ear|softly)\b', text)
    kind, effect = None, None
    if _has(r'绕(?:到|过|一圈|着)|换只耳朵|换一边说|另一只耳|\b(?:around (?:your|my) head|other ear)\b', text):
        kind = "around"
    elif sleep:
        kind = "sleep"
    elif _has(r'从(?:你|我)?身后|在(?:你|我)?背后|脑后|\b(?:from behind|behind you)\b', text):
        kind = "behind"
    elif close or side != "auto" or away:
        kind = "close"
    # Never add a second kiss to a v4 line with an existing sound cue.
    if not _has(r'[?？]|如果|记得|能不能|要不要|亲吻声|\b(?:if|remember)\b', answer):
        if _has(r'亲亲你|亲你一下|吻你|晚安吻|给你一个吻|\b(?:kiss you|one little kiss|a kiss for you|'
                r'(?:a|one) good ?night kiss)\b', answer):
            kind = kind or "close"
            if not voice._KISS.fullmatch(answer.strip()):
                effect = "kiss"
        elif _has(r'抱紧你|把你抱|搂住你|抱住你|\b(?:hold you close|wrap my arms around you|pull you close)\b', answer):
            kind = kind or "hug"
            effect = "cloth"
    if not kind:
        return None
    scene = {"kind": kind, "side": side}
    if effect:
        scene["effect"] = effect
    if away:
        scene["away"] = True
    return scene
