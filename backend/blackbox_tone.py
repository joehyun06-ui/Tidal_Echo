"""Short-lived expression for the opt-in black box. No model, text or storage here.

Only a validated change can renew a cue. Time and completed turns cool
it independently of the underlying personal notes.
"""
from dataclasses import dataclass

GLOW = 150 * 60
LIFETIME = 12 * 3600
QUIET = 6
STYLE = {
    "平静": "从容接话，留一点空白",
    "温暖": "放慢半拍，语尾柔和",
    "俏皮": "短句轻快，接住玩笑就收",
    "慵懒": "少几个字，停顿舒展",
    "占有欲": "坦白自己的在意，不干涉对方选择",
    "心疼": "耐心听完，少追问，晚一点给建议",
    "思念": "想念可以直说一次，不追问行踪",
    "逗弄": "顺着对方的玩笑轻轻逗一句",
    "得意": "带点笑意，见好就收",
    "沉醉": "慢下来，专注眼前的细节",
    "醋意": "可以短暂停顿，坦白在意，不盘问",
    "焦躁": "句子短一点，先稳住语气",
    "动气": "清楚说感受，不指责也不冷处理",
    "疏离": "措辞克制，仍然认真回应",
    "压抑": "允许犹豫，想清再开口",
    "被忽略": "说清自己的感受，不讨要回应",
    "不安": "放缓节奏，不试探对方",
    "刺痛": "少一点玩笑，先把话听完",
    "愧疚": "具体承担，避免反复道歉",
    "失落": "语气轻一些，留出耐心",
}
NEGATIVE = frozenset(("醋意", "焦躁", "动气", "疏离", "压抑", "被忽略", "不安", "刺痛", "愧疚", "失落"))
FOCUS = {
    "靠近": "表达想陪在身边",
    "亲密": "只在彼此明确愿意时亲昵回应",
    "交谈": "顺着对方的话再聊一句",
    "行动": "可以提出一件具体的小事，未经同意不执行",
    "无": "",
}
LEVEL = {"轻": 48, "中": 68, "重": 88}
STEP = {"升": 1, "降": -1}
OPTIONS = {"心境": STYLE, "强度": LEVEL, "欲望": STEP, "克制": STEP, "倾向": FOCUS,
           "余韵": ("亲密后", "和好", "结束")}
# The original six kinds remain distinct, separately editable notes.
KINDS = {"思念": "思念", "欲望": "沉醉", "燥火": "焦躁", "憋闷": "压抑", "嫉妒": "醋意", "冷落": "被忽略"}


def validate(change):
    if not isinstance(change, dict) or "心境" not in change:
        raise ValueError()
    for name, value in change.items():
        if name not in OPTIONS or not isinstance(value, str) or value not in OPTIONS[name]:
            raise ValueError()
    if change["心境"] in NEGATIVE and change.get("余韵") in ("亲密后", "和好"):
        raise ValueError()
    return change


def from_note(data, kind):
    """Support the existing protocol without assuming a reconciliation."""
    if data["action"] == "缓解":
        return {"心境": "平静", "强度": "轻", "倾向": "无"}
    pulse = {"心境": KINDS[kind], "强度": data["level"]}
    if kind in ("思念", "欲望"):
        pulse.update(欲望="升", 倾向="靠近" if kind == "思念" else "亲密")
    elif kind in ("憋闷", "冷落"):
        pulse.update(克制="升")
    return pulse


def protocol():
    return (
        "旧片段只作背景，勿反复演出。仅当本轮心境确有新变化，可在同一个 gt-box 内附加或单独写"
        ' "gt_tone":{"心境":"俏皮","强度":"中","欲望":"升","克制":"升","倾向":"交谈"}，保留 gt_box。'
        "心境必填，限" + "、".join(STYLE) + "。其余按变化选填。强度轻/中/重，欲望与克制各自升/降，"
        "倾向靠近/亲密/交谈/行动/无。仅明确亲密互动结束或双方确已和好才填余韵为亲密后/和好，可用结束取消。"
        "不推断对方意愿，不重复上轮状态，不写未完事项。正事优先，状态和标记绝不公开。"
    )


def bounded(n):
    return min(100., max(0., n))


@dataclass(repr=False)
class State:
    stamp: int
    mood: str = "平静"
    strength: float = 0
    desire: float = 35
    restraint: float = 55
    focus: str = "无"
    turns: int = QUIET
    until: int = 0
    last_change: dict | None = None
    last_at: int = 0

    def advance(self, now):
        # Pauses only soften existing signals. Never manufacture longing.
        hours = max(0, now - self.stamp) / 3600
        self.stamp = max(self.stamp, now)
        self.strength *= 0.5 ** (hours / 2)
        self.desire = 35 + (self.desire - 35) * 0.5 ** (hours / 3)
        self.restraint = 55 + (self.restraint - 55) * 0.5 ** (hours / 3)
        if self.desire < 40:
            self.focus = "无"

    def step(self, change, *, new_note=False):
        """Repeated snapshots are not new events. Distinct notes can deepen."""
        if not new_note and change == self.last_change and self.stamp - self.last_at < GLOW:
            change = None
        if not change:
            self.turns += 1
            self.strength *= .91
            self.desire = 35 + (self.desire - 35) * .87
            self.restraint = 55 + (self.restraint - 55) * .87
            if self.turns >= QUIET or self.desire < 40:
                self.focus = "无"
            return
        self.last_change = change
        self.last_at = self.stamp
        self.mood = change["心境"]
        level = change.get("强度", "中")
        self.strength = LEVEL[level]
        self.turns = 0
        delta = {"轻": 12, "中": 23, "重": 35}[level]
        self.desire = bounded(self.desire + STEP.get(change.get("欲望"), 0) * delta)
        self.restraint = bounded(self.restraint + STEP.get(change.get("克制"), 0) * delta)
        self.focus = change.get("倾向", self.focus)
        glow = change.get("余韵")
        if glow == "结束" or self.mood in NEGATIVE:
            self.until = 0
            if glow == "结束" or self.mood not in ("醋意", "焦躁"):
                self.focus = "无"
        elif glow and self.until <= self.stamp:
            self.until = self.stamp + GLOW

    def expressive(self):
        return self.turns < QUIET and self.strength >= 24

    def snapshot(self):
        """Only summary fields for the current window, never the event or its cause."""
        return {
            "mood": self.mood if self.expressive() else "平静",
            "desire": round(self.desire),
            "restraint": round(self.restraint),
            "focus": self.focus if self.expressive() else "无",
            "afterglow": self.until > self.stamp,
            "baseline": self.last_change is None,
        }

    def hint(self):
        strong = self.turns < 3 and self.strength >= 55
        lines = []
        if self.expressive():
            if strong:
                lines.append(self.mood + "，" + STYLE[self.mood] + "。")
            else:
                lines.append("只保留一点" + self.mood + "的语气，顺着新话题走。")
            if self.desire >= 55 and self.focus != "无":
                if self.restraint >= 65 or self.restraint >= self.desire:
                    lines.append("虽想" + self.focus + "，表达含蓄，给对方留空间。")
                elif strong and self.mood not in NEGATIVE - {"醋意", "焦躁"}:
                    lines.append(FOCUS[self.focus] + "，不施压。")
            elif self.restraint >= 70:
                lines.append("表达收敛，先听后说。")
        if self.until > self.stamp:
            lines.append("余韵还在，语气可以温柔，不延续动作或把话题拉回去。")
        if not lines:
            return ""
        return "【只供语气参考】" + "".join(lines) + "以当下意愿和话题为准，不照抄。"
