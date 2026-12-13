"""Private interaction preferences on the existing conversation settings revision."""
from contextlib import closing
import sqlite3

# The short, editable label stays in the existing "mode" field. Only new turns
# capture the cue. Reading an old message never consults this catalog.
PRESETS = (
    ("comfort", "安慰", "先听我说，回应我的感受。等我想听建议时，再一起想办法。"),
    ("talk", "正经讨论", "认真讨论我的问题，说明理由和不确定的地方。可以有不同看法。"),
    ("work", "技术工作", "先弄清目标和限制，再给出可执行的步骤和验证方法。"),
    ("play", "玩闹", "轻松一点，接我的梗，陪我开开玩笑。"),
    ("quiet", "安静陪伴", "少说几句，让我慢慢说。不催我回答，也不用每次都提问。"),
    ("write", "写作 / AU", "和我一起写，沿用当前故事的设定、人物和文风。"),
)
ALIASES = {"安慰 / 抱抱": "安慰", "安静陪着": "安静陪伴", "写作/AU": "写作 / AU"}
CUES = {name: cue for _, name, cue in PRESETS}


def for_turn(mode):
    cue = CUES.get(ALIASES.get(mode, mode))
    return f"{mode} · {cue}" if cue else mode


def project(sid, value):
    config = value["config"]
    mode = config["mode"]
    return {
        "ok": True, "contract_version": 1, "api_session": sid,
        "root_id": value["root_id"], "revision": value["revision"], "mode": mode,
        "capsule_enabled": config["capsule_enabled"], "state_enabled": config["state_enabled"],
        "selected": ALIASES.get(mode, mode),
        "presets": [{"id": key, "name": name, "cue": cue} for key, name, cue in PRESETS],
    }


def read(path, sid):
    from . import web_session_context as context

    with closing(sqlite3.connect(path, timeout=5)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_session_context'").fetchone():
            value = context._get(conn, sid)
        else:
            value = dict(root_id=context.root_id(conn, sid), config=context.defaults(), revision=0)
        return project(sid, value)


def validate_patch(body):
    from . import web_session_context as context

    if (not isinstance(body, dict) or set(body) != {"root_id", "revision", "mode"}
            or not context._valid_text(body["root_id"], 160) or not body["root_id"]
            or type(body["revision"]) is not int
            or not 0 <= body["revision"] < 2**53 or not context._valid_text(body["mode"], context.TEXT_LIMITS["mode"])):
        raise context.ContextError("context_invalid")
    return body["mode"].strip()


def save(path, sid, body):
    from . import web_session_context as context

    mode = validate_patch(body)
    with context.database(path) as conn:
        value = context._get(conn, sid)
        if (body["root_id"], body["revision"]) != (value["root_id"], value["revision"]):
            raise context.ContextError("context_revision_conflict", 409)
        # Do not enable a disabled state or rewrite any adjacent setting.
        if value["config"]["mode"] != mode:
            config = {**value["config"], "mode": mode}
            value = context.write_in_transaction(conn, value, config)
        return project(sid, value)
