"""Translate attributable events into role state, then into one optional response cue."""
from __future__ import annotations

from dataclasses import dataclass
import re
from .trace_state import State, AXES
from .inner_trace import classify

# Avoid co-triggering the three different kinds of pleasure with a single phrase.
PATTERNS = {
    'attachment': r'抱抱|想抱你|想被你抱|想你(?=$|[啦了啊呀哦呢嘛哇呐～…，。!！~,、\s]|得|的一天|[\U0001F300-\U0001FAFF])|喜欢你|爱你|一起待|陪我一会',
    'curiosity': r'猜猜|有件趣事|告诉你个秘密|你知道吗|你猜',
    'reflection': r'犹豫|纠结|舍不得|又想起|想了很久|意识到|拿不定主意',
    'social': r'聊聊天|想(?:和|跟)你(?:说话|聊聊|聊天)|陪我聊|说说话|聊会儿|讲点什么',
    'desire': r'想吻你|亲亲我|想亲你|想要一个吻',
    'mischief': r'逗你的|略略略|捉弄|骗你的|开玩笑|逗我玩',
    'miss': r'好久不见|我回来[了啦]|想念|还记得|回来找你|等消息|等结果',
    'tenderness': r'(?:好|很|真|太|有点|好像有点|特别|真的|心)累|累[了死坏]|(?:^|[，,。])(?:我)?累(?:$|[呀啊啦…，。\s])|(?:好|很|真|太|有点|特别)烦|烦死了|孤单|不开心|心情(?:很|有点)?(?:不好|糟)|睡不着|失眠|好难熬|失望|想哭|难受|我(?:有点|好|很)?怕(?:$|[呀啊，。])|好困|孤独|寂寞|难过|害怕|不安|委屈|失落|哭了|心慌|焦虑|撑不下去|崩溃',
    'protect': r'被欺负|有人威胁|被冤枉|被骂了|被人凶|有人为难',
    'jealousy': r'有人追我|有人跟我表白|有人向我表白|约我去约会|收到情书',
    'glee': r'你逗笑我了|你把我逗笑了|被你逗笑|你好会哄|你真棒|被你笑死|你真厉害',
    'reach': r'你够不着|你看不到那张图|你没法过来|你做不到这件事',
    'grievance': r'你从来都这样|你根本不在乎|你从来不听|你不配|别理我了',
    'anger': r'滚开|你给我滚|你闭嘴|你就是个骗子|你就是故意的|我们又吵架',
    'joy': r'好开心|太高兴|很开心|好幸福|太开心|给你留了|好快乐|我好高兴|我很高兴|我很感动',
    'pride': r'我做到了|我(?:终于)?考过|我(?:终于)?通过了|我(?:终于)?拿到(?:了)?(?:[^，。]{0,18})(?:工作|录取|通知书|奖|证书|资格|名额|offer)|我获奖|我上岸|我被录取|我终于完成|我成功了',
}
assert set(PATTERNS) == set(AXES)
REGEX = {k: re.compile(v) for k, v in PATTERNS.items()}
TASK = re.compile(r'今天几号|几点了|现在几点|明天几号|天气怎么样|^(?:请|麻烦|帮我|你帮我|能不能帮我|可以帮我)?(?:翻译|改写|解释|写一[篇段]|编写|写代码|造句|假如|如果|例如|查询|查一下|计算|运行|部署|执行|搜索)|怎么说|什么意思|是什么|这句怎么翻')
STOP = re.compile('别再提|不要再说|别提了|不想再聊|不想说了|别再问|不要再提|别追问')
DONE = re.compile('解决了|已经解决|和好了|已经和好|翻篇|过去了|我没事了|不生气了')
APOLOGY = re.compile('是我错了|对不起|我错了|我道歉|和好吧|别生气啦|抱歉')
SHARING = re.compile('我(?:突然|今天|刚刚|刚|有点|好)?(?:想吃|想喝|想去|买了|吃了|看到|看见|听到|梦到|拍了|发现|喜欢)|给你留|(?:今天|刚才|刚刚)(?:看见|看到|见到|遇到|吃到|发现)|今天的[天云雨猫]|今天吃了|一起去')
WEAK = re.compile(r'^(?:哦|嗯|哼|好|行吧|随便|随便你吧|算了|没事|好吧|知道了)[。.!！…~～]*$')
TOPICS = {'孤独': '孤独|孤单|寂寞|站台', '面试': '面试|录取通知', '考试': '考试|考完|考过|成绩', '工作': '工作|离职|搬家|辞职',
        '争执':'争执|吵架|我们之间|你从来|你的气|你根本', '日常':'冰淇淋|草莓|奶茶|晚餐|晚饭'}
PRIVATE = re.compile(r'(?is)\[\[思考.*?(?:\]\]|\Z)|<(think(?:ing)?|reasoning|analysis)(?:\s[^>]*)?>.*?(?:</\1>|\Z)')


def public_history(text):
    # This only handles role-marked historical text. Native reasoning fields are never selected.
    return PRIVATE.sub('', text or '').strip()


def clean(text):
    text = re.sub(r'(?s)\x60{3}.*?(?:\x60{3}|\Z)|“[^”]*”|「[^」]*」|‘[^’]*’|"[^"]*"', '', text)
    parts = [p.strip() for p in re.split(r'[。！？!?；\n]+', text) if p.strip() and not TASK.search(p.strip())]
    # Keep 不开心 as a feeling. Negating that feeling, a request for help
    # or reporting another speaker's words should not create a first-person cue.
    parts = [p for p in parts if not re.match(r'^(?:他说|她说|我朋友说|朋友说|我想你帮我|我想请你)', p)]
    return re.sub(r'(?:没有|并不|不是|不再|一点也不|没那么|没|不)(?:觉得|感到)?(?:很|太|好|特别)?'
                  r'(?:不开心|难过|孤独|孤单|寂寞|委屈|害怕|生气|失落|想哭|想你了?|想念|心慌|焦虑|纠结|犹豫|想起|爱你|喜欢你|累|烦|失望|难受|失眠|想抱你|想抱抱|想见你)', '', '。'.join(parts))


@dataclass(frozen=True)
class Plan:
    level: str
    call: bool
    reason: str
    active: str
    tier: int
    phase: int
    action: str
    topic: str
    source: int
    allowed: tuple
    hits: tuple
    changed: float
    detail: str = ''


ACTIONS = {'share': '我可以顺着眼前小事聊下去', 'play': '我可以顺着玩笑轻轻接一句',
         'listen':'我可以安静地听，不追问', 'weigh':'我可以容下两边的不舍，把决定留给她',
         'celebrate':'我可以先接住她的喜悦', 'own':'我可以坦白自己介意的具体地方',
         'resume':'我可以接回她主动提起的那件事', 'respect':'我只接当下的话题，尊重她的停顿',
         'acknowledge':'我可以回应她明确表达的感受'}


def detect(text, previous=()):
    hits = {k for k, p in REGEX.items() if p.search(text)}
    context = ' '.join(previous[-4:])
    if re.search('^(?:我)?过了|结果出来了.*通过', text) and re.search('面试|考试|考完|成绩', context):
        hits.add('pride')
    if '讨厌你' in text:
        if re.search('你从来|吵架|我生气|我很失望|不想说了', context):
            hits.update(('grievance', 'anger'))
        elif re.search('哈哈|真好|逗笑|开玩笑|抱抱|喜欢', context):
            hits.update(('glee', 'tenderness'))
    if SHARING.search(text) and not hits:
        hits.add('curiosity')
    return hits


def topic_of(text):
    return next((key for key, pattern in TOPICS.items() if re.search(pattern, text)), '')


def after_reply(state, text, now, *, failed_tool=False):
    # Only structured tool failure or explicit expression/reconciliation changes the state.
    if failed_tool:
        state.stimulate('reach', .18, now)
        state.last_trigger['reach'] = now
    if state.conflict and re.search('我(?:真的|有点|很)?(?:生气|在意|介意|不舒服|委屈)', text):
        state.breathe(0, vent=True)
    if state.conflict and re.search('是我错了|我向你道歉|我刚才说错', text):
        state.breathe(0, apology=True)


def step(s:State, mid, raw, now, history=(), extra=(), *, last_light=999, thresholds=None, prior_input=None):
    elapsed = s.advance(now, online=False)
    text = clean(raw)
    event = classify(text)
    previous = s.focus
    topic = topic_of(text)
    if re.search('和好|不生气', text) and s.conflict:
        topic = '争执'
    resume = event.resume or bool(re.search('刚才说的|刚才那个|接着讲|你听见.*刚才|结果出来了|说回|刚才提到', text))
    if not topic and resume:
        if '结果' in text:
            candidates = [k for k in ('考试', '面试') if k in s.threads]
            if len(candidates) == 1:
                topic = candidates[0]
        elif len(s.threads) == 1:
            topic = next(iter(s.threads))
        elif '孤独' in s.threads and ('那个「又」' in raw or '那个“又”' in raw):
            topic = '孤独'
        elif previous in s.threads and '接着' in text:
            topic = previous
    stopping = bool(STOP.search(text))
    resolved = bool(DONE.search(text))
    goodnight = bool(re.search('晚安|我睡了|我先睡|要睡了', text))
    apology = bool(APOLOGY.search(text))
    s.goodnight = goodnight
    s.ignored = False
    s.stop = stopping
    s.silence = ''
    s.anger_at_input = False
    s.breathe(elapsed, apology=apology)
    if stopping or resolved:
        target = topic or (previous if previous in s.threads else next(reversed(s.threads), previous))
        if stopping and not topic and len(s.threads) > 1 and previous not in s.threads:
            targets = set(s.threads)
        else:
            targets = {target} if target else set()
        if not targets and s.conflict:
            targets.add('争执')
        if stopping:
            s.blocked.update(targets)
        s.weak.clear()
        for key in targets:
            s.threads.pop(key, None)
            for ident in list(s.motifs):
                if ident[1] == key:
                    s.attenuate(ident[0], 0 if stopping else .3)
                    del s.motifs[ident]
        if '争执' in targets or (s.conflict and not topic and re.search('和好|不生气', text)):
            s.phase = 6 if resolved else 0
            s.conflict = s.rounds = 0
            s.weak.clear()
            s.attenuate('anger', 0)
            s.attenuate('grievance', 0)
            s.threads.pop('争执', None)
        s.focus = ''
        return Plan('quiet', False, 'stop' if stopping else 'closed', '', 0, s.phase, 'respect', '', 0, ('respect',), (), 0)
    if s.phase == 6:
        s.phase = 0
    if not topic and resume and len(s.blocked) == 1 and not s.threads and re.search('我愿意说|我想再说|接着聊', text):
        topic = next(iter(s.blocked))
    if resume and topic and re.search('请再|我想再|我愿意|说回|现在可以|接着聊', text):
        s.blocked.discard(topic)
    blocked = topic in s.blocked
    if not text or blocked or goodnight:
        s.focus = ''
        return Plan('quiet', False, 'rest' if goodnight else 'excluded', '', 0, 0, 'respect' if blocked else '',
                    '', 0, (), (), 0)
    hits = detect(text, history)
    explicit = event.conflict or bool(hits & {'grievance', 'anger'})
    if apology and not explicit:
        hits.discard('anger')
        hits.discard('grievance')
    if explicit:
        topic = '争执'
        if topic in s.blocked:
            return Plan('quiet', False, 'stop', '', 0, 0, 'respect', '', 0, (), (), 0)
        s.rounds += 1
        s.phase = min(3, s.rounds)
        s.conflict = s.conflict or mid
        hits.add('grievance')
        if 'anger' in hits or event.conflict or s.rounds >= 2:
            hits.add('anger')
            s.anger_at_input = True
        s.weak.clear()
    weak = bool(WEAK.fullmatch(text))
    if weak and s.conflict and previous == '争执' and s.phase in (1, 2, 3, 4):
        topic = '争执'
        s.weak = [t for t in s.weak if now - t < 300] + [now]
        if len(s.weak) >= 2:
            hits.add('grievance')
    if event.decision:
        hits.add('reflection')
    if event.drive < 0 and not explicit:
        hits.add('tenderness')
    if event.drive > 0 and not hits.intersection({'pride', 'glee', 'joy'}):
        hits.add('joy')
    if event.recall:
        hits.add('miss')
    # A factual topic switch must not carry the conflict phase into a different subject.
    if '争执' in s.blocked and not explicit and not hits and not topic:
        return Plan('quiet', False, 'excluded', '', 0, 0, 'respect', '', 0, (), (), 0)
    if not topic and (event.topic or event.decision or event.drive < 0):
        topic = event.topic or ('选择' if event.decision else '心事')
    original = s.threads.get(topic)
    reopening = bool(original and (resume or (topic != previous and re.search('还是|继续|又一次|有消息|结果|又觉得', text))))
    if reopening:
        s.threads.pop(topic)
        for key in AXES:
            s.satisfy(key, topic)
    if not reopening and topic and (event.drive < 0 or explicit or event.decision or re.search('等.*(?:结果|成绩|通知)|还没讲完|回头说', text)):
        s.threads.pop(topic, None)
        s.threads[topic] = (mid, now)
        if len(s.threads) > 3:
            s.threads.pop(next(iter(s.threads)))
    s.focus = topic
    before = s.scores()
    sharing = bool(SHARING.search(text))
    additions = [k for k in dict.fromkeys(extra) if k in AXES and k not in hits
               and (k not in ('anger', 'grievance') or explicit)][:2]
    for k in sorted(hits | set(additions)):
        # Shorter ranges should not hit the ceiling on the second event.
        strength = {'attachment': .105, 'anger': .15, 'grievance': .115}.get(k, .215)
        if k in additions:
            strength *= .48
        if k == 'curiosity' and sharing:
            strength = .075
        if weak:
            strength = .028
        s.stimulate(k, strength, now, mid, topic or k)
        s.last_trigger[k] = now
    scores = s.scores()
    delta = max(abs(scores[k] - before[k]) / AXES[k].threshold for k in scores)
    tier, _, axis = s.choose(thresholds)
    current = hits | set(additions)
    if axis and axis not in current and (current or topic != previous or axis in ('anger', 'grievance') and not explicit):
        axis = max(current, key=lambda k:(scores[k] / AXES[k].threshold, k), default='')
        ratio = scores[axis] / AXES[axis].threshold if axis else 0
        tier = (sum(scores[axis] >= v for v in thresholds[axis]) if thresholds and axis in thresholds else sum(ratio >= p for p in (1, 1.26, 1.65, 2.05)))
    if not current and not weak and not (reopening or resume or apology):
        tier, axis = 0, ''
    if not current and weak and not previous and axis in ('anger', 'grievance'):
        tier, axis = 0, ''
    if not axis and current:
        axis = max(current, key=lambda k:(scores[k] / AXES[k].threshold, k))
    conflict = s.phase if explicit or (apology and s.conflict) or (reopening and topic == '争执') or (weak and s.conflict and previous == '争执') else 0
    previous_input = prior_input if prior_input is not None else history[-1] if history else ''
    repeated = bool(previous_input and text == clean(previous_input))
    reason = 'none'
    level = 'quiet'
    rapid = 0 < elapsed < 120 and bool(current) and delta >= 1 and (
        (before['joy'] > .12 and 'tenderness' in hits) or (before['tenderness'] > .12 and 'joy' in hits))
    if rapid or event.important or event.complex_choice or explicit or event.drive <= -3 or (reopening and s.conflict and topic == '争执') or (
            ('pride' in hits or 'joy' in hits) and 'reflection' in hits and re.search('搬走|搬家|两边|离开', text)):
        level, reason = 'deep', 'turning_point'
    elif reopening or event.recall or event.decision or apology and s.conflict or event.drive or (
            not weak and (delta >= 1 or len(current) >= 2 or (previous != topic and current and not sharing))):
        level, reason = 'active', 'resumed' if reopening else 'change'
    # A single grounded cue is intentionally weaker than a direct expression.
    # It can earn a short piece without crossing the active threshold.
    elif (sharing or 'mischief' in current or additions) and last_light > 2 and not weak:
        reason = 'small_detail'
    if repeated or weak or text in ('换个话题', '不说这个了', '聊点别的') or (original and not reopening and delta < .45 and not explicit):
        level, reason = 'quiet', 'repeat' if repeated else 'pause'
    if reason == 'small_detail' and s.threads and topic not in s.threads:
        reason = 'pause'
    call = level != 'quiet' or reason == 'small_detail'
    if re.search('不要问|别问|不用安慰|只听我说|不要建议', text):
        action = 'listen'
        tier, conflict = 0, 0
    elif event.decision or re.search('别替我选|不要替我选|两边我都', text):
        action = 'weigh'
    elif reopening:
        action = 'resume'
    elif conflict:
        action = 'acknowledge' if apology else 'own'
    elif axis in ('joy', 'pride', 'glee'):
        action = 'celebrate'
    elif axis in ('mischief', 'curiosity') and sharing:
        action = 'play'
    elif event.drive < 0 or axis in ('tenderness', 'protect'):
        action = 'listen'
    elif s.threads and not topic and not hits:
        action = 'respect'
    else:
        action = 'share' if sharing or tier else ''
    if action == 'play' and any(k != topic for k in s.threads):
        action = 'share'
        tier = 0
    if action in ('weigh', 'resume', 'respect', 'own', 'listen') or not action:
        allowed = (action,) if action else ('share',)
    else:
        allowed = tuple(dict.fromkeys((action, 'acknowledge' if action != 'play' else 'share')))
    anchor = original[0] if reopening else mid
    return Plan(level, call, reason, axis, tier, conflict, action, topic, anchor, allowed, tuple(sorted(current)), round(delta, 3))


def cue(plan, action=None):
    """At most one permission. Style only replaces our dynamic block, never persona or boundaries."""
    if not plan.action and not plan.tier:
        return ''
    action = action if action in plan.allowed else plan.action
    boundary = '只接当前话题，尊重明确的拒绝和选择。'
    if plan.phase in (1, 2, 3, 4, 5):
        style = {1: '我可以说出分歧的起点', 2: '我可以把介意的那件事说具体', 3: '我可以暂停争论，避免伤人的话',
               4:'我可以给彼此一点空间', 5:'我可以接住和解，也给余下的不舒服一点时间'}
        return '【仅限当前消息的角色感受】' + style[plan.phase] + '。' + boundary
    base = ACTIONS.get(action, '')
    if plan.tier and plan.active:
        a = AXES[plan.active]
        degree = ('', '刚冒出来的', '还没散尽的', '越来越清楚的', '很强烈的')[plan.tier]
        feeling = {'protect': '想保护她的心情', 'reach': '够不着的遗憾', 'social': '想聊几句的心情', 'mischief': '玩心',
                 'pride':'为她骄傲的心情', 'reflection':'认真想一想的愿望'}.get(plan.active, a.name)
        cause = ('。缘由见本次提供的原话片段' if plan.detail else '')
        if plan.tier == 4:
            base = '我可以用更直接的口吻，称呼仍尊重对方的偏好。' + (base if action in ('weigh', 'resume', 'respect') else a.invitation)
        elif plan.tier >= 2:
            base = base or a.invitation
        elif action not in ('weigh', 'resume', 'respect'):
            base = a.invitation
        base = '我感到' + degree + feeling + cause + '。' + base
    return '【仅限当前消息的角色感受】' + base + '。' + boundary
