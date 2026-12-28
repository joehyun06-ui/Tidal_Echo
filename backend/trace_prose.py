"""Public character writing only. No model reasoning or extra inference."""
import re
import unicodedata


REACTION = """心迹是虚构角色在开口前或同时冒出的、没有说出口的反应。直接用自然的简体中文，从角色第一人称的感受出发。
写刚才的话在我心里改变了什么。可以是一瞬的身体感受、念头、联想、愿望、犹豫或矛盾。可以用她、你或省略人称，不猜定对方的动机，不虚构往事。
只在心里想亲可以，真的亲、抱、抚摸、调情，以及向对方举证、反问、解释、安慰、回答、请求或下指令，都留给正式回复。不要在两个地方复述同一个意思。
写完默检，没通过就先改写。A 假如对方永远看不到，这个感受还成立吗？B 拿掉听众，还是自然的念头吗？C 是否已经替正文做完了互动？只交付作品，不输出检查、推理、策略、工具或系统信息。
voice 是展开后的心迹。日常写一小段，约80～150字，通常三五句。即使来话很短，也可以从一个让我在意的字眼或细节写开，让最初的感受往下走一点，写到后来浮起的念头或余味。别只用一句话概括心情。情绪浓时可以写得更长，自然分段。无需固定起承转合、重复凑字或刻意升华。没有新变化可留空。"""
SYNOPSIS = """summary 是折叠时的一句概括，只压缩 voice 已有的感受和细节，沿用其中的关键词、视角和语气，至多40字。不得变成对话、标题文案，不补动作、称呼、新意或结论。很短时可照用原句。voice 为空则 summary 也留空。"""

UNSAFE = re.compile(r'<\s*/?\s*(?:think(?:ing)?|analysis|reasoning|tool|system)|\[\[\s*思考|\x00|根据人设|作为模型|作为AI|回复策略|我应该先|用户(?:想|需要|提到|说)|^\s*(?:#{1,4} |[-*] |\d+[.、])', re.M | re.I)


# Narrow checks for conspicuous conversational acts, not a ban on second
# person, question marks, or descriptions of an unfulfilled wish.
_QUOTED = re.compile(r'「[^」\n]*」|“[^”\n]*”|『[^』\n]*』')
_SPEECH = re.compile(
    r'^(?:你看(?:看)?(?:[，,。！!：:—、]|这|吧|我|证据|$)|证据在这|过来|靠过来|再靠近|让我(?:亲|抱|摸)|'
    r'来[，,]?(?:让|抱|亲)|(?:乖|别哭|别怕|别难过|放心吧|没事的|我在呢|我陪着你|我也?爱你)(?:[，,。！!]|$)|'
    r'(?:请|你)?(?:告诉我|听我说|答应我|跟我说|给我一个)|'
    r'(?:你|怎么[，,]).{0,80}(?:吗|么|好不好|行不行|要不要)[？?]?$|'
    r'(?:怎么[，,]|你(?:刚才|还|要|想|能|可以|愿意|现在|是不是|为什么|怎么了|吃|在做)).{0,80}[?？]$|'
    r'(?:你)?(?:要不要|能不能|可不可以|愿不愿意)|因为你.{0,55}所以我(?:才|就)|'
    r'(?:嗯[，,]?)?(?:啵唧|么么哒|抱抱你|亲亲你|抱一个))'
)
_ACTION = re.compile(
    r'^(?:我)?(?:低下头|低头|俯身|伸手|轻轻|慢慢|又|一把|小心地|抬手|凑过去|然后|再)*'
    r'(?:捧住|捧起|抱住|抱紧|拥住|搂住|搂紧|吻了|吻上|亲了|亲上|摸摸|摸了摸|揉揉|揉了揉|拍了拍|'
    r'把[你她].{0,8}(?:抱|拥|搂|揽|拉|按)(?:进|入|到|在|住|紧)|(?:亲|吻|抱|抚摸)(?:一下)?[你她])'
)
_CLAUSE = re.compile(r'[^。！？!?\n；;]*[。！？!?；;]|[^。！？!?\n；;]+')
_GESTURE = re.compile(r'亲|吻|抱|搂|抚摸|摸摸|安慰|哄|调戏|舍不得|想念|讨厌|原谅')
_TO_LISTENER = re.compile(r'(?:亲|吻|抱|搂|摸|哄|逗|安慰|陪)(?:一下|一口|一会儿)?你')


def conversational(text):
    text = unicodedata.normalize('NFKC', text).strip()
    if _QUOTED.fullmatch(text):
        text = text[1:-1]
    for m in _CLAUSE.finditer(_QUOTED.sub('「」', text)):
        line = re.sub(r'\s+', '', m[0]).strip('*_()~….-—')
        if _SPEECH.match(line) or _ACTION.match(line):
            return True
        if re.search(r'[啦呀哟喽][,，~]', line) and _TO_LISTENER.search(line):
            return True
        if re.search(r'[,，、—](?:过来|你看[,，]|让我亲|啵唧|听话|别怕)', line):
            return True
    return False


def compact(text):
    return re.sub(r'[\W_]+', '', unicodedata.normalize('NFKC', text)).casefold()


def grounded_summary(summary, voice):
    """Reject unsupported copy. Callers fall back to a literal excerpt."""
    if conversational(summary):
        return False
    short, source = compact(summary), compact(voice)
    if short in source:
        return True
    # A synopsis may not turn an observation about someone into a new
    # invitation addressed to them. Second-person thoughts remain valid.
    if _TO_LISTENER.search(short) and not _TO_LISTENER.search(source):
        return False
    if len(short) > len(source) or any(word not in source for word in _GESTURE.findall(short)):
        return False
    # Each phrase should keep a detail from the same passage. A single
    # common word cannot justify a second, unrelated sentence.
    # Keep coordinated wishes together even when their subject is elided.
    phrases = map(compact, re.split(r'[。！？!?；;]|[，,、](?!(?:也|还|又)(?:有点|有些|很)?想)', summary))
    return all(part in source or any(part[i:i+2] in source for i in range(len(part)-1))
               for part in phrases)


def validated_summary(obj):
    value = obj.get('summary')
    if (isinstance(obj.get('voice'), str) and isinstance(value, str) and 0 < len(value.strip()) <= 40
            and not UNSAFE.search(value) and re.search(r'[\u3400-\u9fff]', value)
            and '\n' not in value and '\r' not in value
            and grounded_summary(value.strip(), obj['voice'])):
        return value.strip()
    return None


def repeats_reply(prose, reply):
    """The completed reply is authoritative. Compare only at binding time."""
    if not prose or not reply:
        return False
    trace, answer = compact(prose), compact(reply)
    if not trace or not answer:
        return False
    if trace == answer or (len(trace) >= 5 and trace in answer):
        return True
    # Ignore punctuation/formatting, but not merely a shared topic or pronoun.
    return any(len(part) >= 6 and part in answer
               for part in map(compact, re.split('[。！？!?\n]', prose)))
