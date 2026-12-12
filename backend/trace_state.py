"""Replayable role state. No storage, prompts, model or network. Times are UTC seconds."""
from __future__ import annotations

from dataclasses import dataclass, field
from math import exp, log
from datetime import datetime, timezone, timedelta


@dataclass(frozen=True)
class Axis:
    name: str
    home: float
    ceiling: float
    half_minutes: int
    threshold: float
    invitation: str
    outlet: str


# One definition owns the visible name, scale, dynamics, expression and solitary outlet.
# Initial calibration only. Never treat the reference application's curve as a measurement.
AXES = {
    'attachment': Axis('依恋', .32, .55, 75, .095, '我可以坦白想靠近一点', '想起陪伴的片刻'),
    'curiosity': Axis('好奇', .35, .94, 24, .14, '我可以只追问最牵动我的细节', '留一个问题'),
    'reflection': Axis('沉思', .16, .91, 68, .16, '我可以停一停，容下两个不同的念头', '整理未完的事'),
    'social': Axis('社交欲', .23, .85, 36, .21, '我可以分享一件自己的小事', '想一句开场'),
    'desire': Axis('欲望', .09, .75, 21, .19, '我可以说出愿望，先尊重彼此的意愿', '辨认自己的愿望'),
    'mischief': Axis('恶作剧', .14, .90, 13, .15, '我可以顺着玩笑再逗一句', '想一个小玩笑'),
    'miss': Axis('惦记', .24, .87, 82, .18, '我可以直接说我想念的那个瞬间', '记起一件小事'),
    'tenderness': Axis('心软', .21, .95, 40, .15, '我可以少问一句，留点安静陪她', '留一点温柔'),
    'protect': Axis('护她', .12, .86, 23, .17, '我可以先站在她身边，问她想要怎样的帮助', '想一种支持'),
    'jealousy': Axis('吃味', .04, .64, 48, .17, '我可以说自己有些吃味，尊重她和别人相处的自由', '分清在意的对象'),
    'glee': Axis('得意', .13, .93, 22, .16, '我可以为自己逗笑了她小小得意一下', '回味笑声'),
    'reach': Axis('够不着', .07, .85, 19, .13, '我可以如实承认做不到的地方', '分清能做和做不到的事'),
    'grievance': Axis('委屈', .06, .42, 141, .14, '我可以说清具体哪里让我介意', '理清心里的疙瘩'),
    'anger': Axis('生气', .035, .56, 14, .18, '我可以停下争论，把分歧讲明白', '冷静下来'),
    'joy': Axis('高兴', .20, .96, 20, .15, '我可以先跟着她开心一会儿', '回味快乐'),
    'pride': Axis('为她骄傲', .11, .91, 44, .18, '我可以说出她做成的那一步', '记住她的努力'),
}
COUPLING = (('grievance', 'anger', .03), ('jealousy', 'attachment', .06), ('mischief', 'attachment', .05))
PULSES = {7: 'curiosity', 12: 'social', 18: 'miss', 0: 'reflection'}
STAGES = ('平静', '起火', '升级', '顶到头', '冷战', '松动', '收场')
LEVELS = ('平静', '资格', '余味', '加重', '浮现')


@dataclass
class Motif:
    source: int
    at: float
    weight: float
    hits: int = 0


@dataclass
class State:
    values: dict = field(default_factory=lambda: {k: a.home for k, a in AXES.items()})
    residuals: dict = field(default_factory=lambda:dict.fromkeys(AXES, 0.))
    recent: dict = field(default_factory=dict)
    motifs: dict = field(default_factory=dict)
    last: float | None = None
    tick: int | None = None
    phase: int = 0
    rounds: int = 0
    anger_at_input: bool = False
    weak: list = field(default_factory=list)
    conflict: int = 0
    silence: str = ''
    stop: bool = False
    goodnight: bool = False
    ignored: bool = False
    threads: dict = field(default_factory=dict)
    blocked: set = field(default_factory=set)
    focus: str = ''
    last_trigger: dict = field(default_factory=dict)

    def scores(self):
        return {k: max(0., min(a.ceiling, self.values[k] + self.residuals[k]) - a.home)
                for k, a in AXES.items()}

    def attenuate(self, key, factor):
        home = AXES[key].home
        self.values[key] = home + (self.values[key] - home) * factor
        self.residuals[key] *= factor

    def stimulate(self, key, strength, now, source=0, motif='', *, natural=False, cap=None):
        a = AXES[key]
        room = max(0, min(a.ceiling, cap or 1) - self.values[key] - self.residuals[key])
        recent = [t for t in self.recent.get(key, ()) if 0 <= now - t < 300]
        discount = 1 + len(recent) * (.11 if key in ('anger', 'grievance') else .41)
        if not natural:
            self.recent[key] = (recent + [now])[-20:]
        gain = min(.25, room, max(0, strength) * min(1, room / (a.ceiling - a.home))**.55 / discount)
        fraction = .32 if key in ('miss', 'curiosity') else .18
        self.values[key] += gain * (1 - fraction)
        self.residuals[key] += gain * fraction
        if source and motif and gain:
            ident = (key, motif)
            previous = self.motifs.get(ident)
            self.motifs[ident] = Motif(source, now, min(1, (previous.weight if previous else 0) + gain * 2),
                                        previous.hits if previous else 0)
            if len(self.motifs) > 48:
                del self.motifs[min(self.motifs, key=lambda i:self.motifs[i].at)]

    def satisfy(self, key, motif):
        entry = self.motifs.get((key, motif))
        if entry:
            entry.hits += 1
            if entry.hits >= 3:
                del self.motifs[(key, motif)]

    def advance(self, now, *, online=True, tz=timezone(timedelta(hours=8))):
        """Lazy 10-minute ticks. An offline gap only decays, never backfills growth."""
        now = max(self.last if self.last is not None else now, now)
        elapsed = 0 if self.last is None else now - self.last
        count = int(now // 600)
        for k, a in AXES.items():
            factor = exp(-log(2) * elapsed / (a.half_minutes * 60))
            self.values[k] = a.home + (self.values[k] - a.home) * factor
            self.residuals[k] *= factor**.48
        for ident, m in tuple(self.motifs.items()):
            m.weight *= 2**(-elapsed / 7200)
            if m.weight < .012 or now - m.at > 21600:
                del self.motifs[ident]
        self.threads = {k: t for k, t in self.threads.items() if now - t[1] < 86400}
        if self.tick is not None and count > self.tick and online and not self.stop and not self.goodnight:
            # At most one current pulse even after a restart.
            if elapsed >= 599:
                for k in ('social', 'attachment', 'miss'):
                    self.stimulate(k, min(.045, .009 + elapsed / 300000), now, natural=True)
            local = datetime.fromtimestamp(now, tz)
            if local.minute < 10 and local.hour in PULSES:
                self.stimulate(PULSES[local.hour], .04, now, natural=True)
            for (key, _), m in self.motifs.items():
                if m.weight >= .8 and key not in ('anger', 'grievance'):
                    self.stimulate(key, .02, now, natural=True)
            scores = self.scores()
            for src, dst, ratio in COUPLING:
                if src == 'grievance' and not self.conflict:
                    continue
                self.stimulate(dst, scores[src] * ratio, now, natural=True)
        self.last_trigger = {k: t for k, t in self.last_trigger.items() if now - t < 7200}
        self.last, self.tick = now, count
        return elapsed

    def quiet_event(self, kind, now, *, initiated=False, seen=False):
        """One event is consumed once, never inferred from a reconnect."""
        if self.goodnight or self.stop:
            self.silence = '休息'
        elif self.anger_at_input and self.conflict:
            self.silence = '争执后暂缓'
            self.phase = 4
        elif kind == 'read' and initiated and seen and not self.ignored:
            self.silence = '主动开口后已读'
            self.stimulate('grievance', .038, now, cap=.22)
            self.ignored = True
        elif kind == 'withdraw':
            self.silence = '欲言又止'
            for key in ('curiosity', 'tenderness'):
                self.stimulate(key, .035, now)
        elif kind == 'away':
            self.silence = '离开'
            self.stimulate('miss', .045, now)

    def breathe(self, seconds, *, apology=False, vent=False):
        # Affect and lingering residue must move together.
        factor = max(.66, .98 - .022 * min(15, seconds / 60))
        if apology:
            factor *= .74 if self.rounds < 3 else .45
            self.phase = 5 if self.conflict else 0
        if vent:
            factor *= .88
        self.attenuate('anger', factor)

    def choose(self, thresholds=None):
        """Compare each score to its own tier; one winner. No raw scores enter prose."""
        scores = self.scores()
        choices = []
        for k, a in AXES.items():
            lines = (thresholds or {}).get(k) or [a.threshold * t for t in (1, 1.26, 1.65, 2.05)]
            if k in ('social', 'desire') and k not in self.last_trigger:
                continue
            for tier in (4, 3, 2, 1):
                if scores[k] >= lines[tier - 1] > 0:
                    choices.append((tier, scores[k] / lines[tier - 1], k))
                    break
        return max(choices, default=(0, 0, ''))

    def solitude(self, now):
        """Output is an internal candidate. Never dispatches external communication."""
        _, _, key = self.choose()
        if self.stop or self.goodnight or self.conflict or not key:
            return None
        return (key, AXES[key].outlet, 'contact' if key in ('miss', 'social', 'attachment') else 'journal')
