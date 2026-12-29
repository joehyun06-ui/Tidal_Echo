"""Independent AU direction. A single chat generation owns the whole scene."""
import json
import re

from . import web_worlds as w

SLOTS = ("world", "human", "partner", "bond", "start", "air", "object", "state", "where", "wish")
OPTIONS = {
    "opening": ("prologue", "live"),
    "pace": ("slow", "natural", "brisk"),
    "narrator": ("manual", "auto"),
    "cast": ("manual", "auto"),
    "tone": ("everyday", "tender", "intimate"),
}
DEFAULT = dict(opening="prologue", pace="natural", narrator="manual", cast="manual", tone="everyday")
ORDERS = {"【场外·继续】": "next", "【场外·旁白】": "narrate", "【场外·配角】": "guest"}
PACE = {"slow": "放慢镜头，写足眼下一个动作里的细微变化，仍要有所进展。",
        "natural": "顺着对话推进一个具体动作，停在可以自然接话的地方。",
        "brisk": "略去过场，三到六句带来一件新进展，不越过对方必须做的决定。"}
TONE = {"everyday": "日常质感，不主动升级亲密程度。",
        "tender": "温柔含蓄，用停顿和小动作表达靠近。",
        "intimate": "只在双方均为成年人且明确自愿时描写亲密氛围，不替对方同意。"}


def options(data):
    w.keys(data, *OPTIONS)
    for key, values in OPTIONS.items():
        w.check(data[key] in values)
    return dict(data)


def words(path, update=None):
    # This single-household relay shares the editor across devices. Missing
    # keys use the built-in pool; an explicit [] disables that column.
    with w.db(path) as c:
        c.execute("""CREATE TABLE IF NOT EXISTS web_au_words(
                     id INTEGER PRIMARY KEY CHECK(id=1), rev INTEGER NOT NULL, value TEXT NOT NULL)""")
        row = c.execute("SELECT rev,value FROM web_au_words WHERE id=1").fetchone()
        rev, value = (row[0], json.loads(row[1])) if row else (0, {})
        if update is not None:
            w.keys(update, "rev", "pools")
            w.check(w.number(update["rev"]) == rev, "changed", 409)
            data = update["pools"]
            w.check(isinstance(data, dict) and data.keys() <= set(SLOTS))
            clean = {}
            for key, items in data.items():
                w.check(isinstance(items, list) and len(items) <= 80, "words_invalid")
                w.check(all(w.context._valid_text(s, 40) and s.strip() and
                            not re.search(r"[\n\t]", s) for s in items), "words_invalid")
                clean[key] = list(dict.fromkeys(s.strip() for s in items))
            if clean != value:
                rev, value = rev + 1, clean
                c.execute("INSERT OR REPLACE INTO web_au_words VALUES (1,?,?)", (rev, w.dump(value)))
        return {"rev": rev, "pools": value}


def read(c, wid):
    if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_au_play'").fetchone():
        return None
    row = c.execute("SELECT value FROM web_au_play WHERE wid=?", (wid,)).fetchone()
    return options(json.loads(row[0])) if row else None


def save(c, wid, play):
    c.execute("CREATE TABLE IF NOT EXISTS web_au_play(wid TEXT PRIMARY KEY, value TEXT NOT NULL)")
    c.execute("INSERT OR REPLACE INTO web_au_play VALUES(?,?)", (wid, w.dump(play)))


def order(text):
    line = (text or "").strip()
    if line.startswith("【停】"):
        return "stop"
    return next((name for prefix, name in ORDERS.items() if line.startswith(prefix)), "")


def directions(play, action, first):
    cfg = options(play)
    w.check(action in ("", "stop", *ORDERS.values()) and type(first) is bool)
    rules = [
        "一条回复写完这一拍，仍用我和你，不替你说话、动作、选择或描写你的内心。"
        "设定不能盖过当下的意愿。说停、拒绝或表示不适时立即停止相关情节，优先确认边界。",
        "场外调度不属于台词或剧情事实，不复述指令，不写进状态板。"
        "正文按说话人分段，换人另起一行。只写我时无需标签。多人时用【晏川】、【旁白】、"
        "【配角·姓名】标明每段，不输出提示词或幕后调度。",
        PACE[cfg["pace"]], TONE[cfg["tone"]],
    ]
    if first and cfg["opening"] == "live":
        rules.append("从第一幕演起。开场是尚未发生的契机，不是回忆。只演它的第一拍，不提前揭谜；"
                     "如果对方已行动，从那个动作接起，不重复。")
    if action == "stop":
        rules.append("已明确出戏。立刻停下，不写剧情或配角，只简短回应对方，等对方明确提出继续。")
    else:
        rules.append("旁白只写可感知的环境或外部变化，不写人物心理、对白或擅自跳时。"
                     "配角须符合现场身份与所知，最多两位，各一两句，不为推进凭空闯入。")
        if action == "narrate":
            rules.append("本轮按场外提示只写一小段【旁白】，不要我或其他角色开口。")
        elif action == "guest":
            rules.append("本轮按场外提示只让点到的配角直接接话，以【配角·姓名】开头。我保持沉默。")
        else:
            if action == "next":
                rules.append("对方此刻没有说话，请我自己往下演一拍，不能虚构对方的反应。")
            rules.append("只有环境真的改变时才让旁白出场，大多数时候不必写旁白。"
                         if cfg["narrator"] == "auto" else "本轮不另加旁白。")
            rules.append("判断话是对谁说的。若在问在场的配角，直接让那人回答，我可以全程不出声。"
                         "没有需要就不安排配角。"
                         if cfg["cast"] == "auto" else "本轮不代其他人物说话。")
    return "\n" + "\n".join(rules)
