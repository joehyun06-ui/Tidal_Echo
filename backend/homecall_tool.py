"""A model can flag its own final reply, never choose another session or supply a URL."""

import re
import time

from . import homecoming as home
from . import web_journal as journal
from .web_worlds import check

NAME = home.NAME


def definition():
    return {
        "name": NAME,
        "strict": False,
        "description": "喊你回家。用户明确请你现在喊自己回家时用 call，邀请就是你本轮的最终回复，完成后约 8 秒发送到已开启的设备。只讨论功能、拒绝、假设或预约时不要调用。不代开开关。status 仅查看本窗口最近一次真实邀请是否已点开并到达聊天页，不能推断位置、在线或已读。",
        "parameters": {
            "type": "object",
            "properties": {"action": {"type": "string", "enum": ["call", "status"]}},
            "required": ["action"],
            "additionalProperties": False,
        },
    }


class Tool(journal.Tool):
    def run(self, args, job):
        check(
            isinstance(args, dict)
            and set(args) == {"action"}
            and args["action"] in ("call", "status")
        )
        b = self.b
        with journal.session(b.store.path, b, job) as (db, _):
            now = int(time.time())
            if not home.installed(db):
                return {"status": "error", "error": "not_enabled"}
            home.cleanup(db, now)
            if args["action"] == "status":
                row = db.execute(
                    """SELECT mid,MAX(arrived) FROM gt_home_pass WHERE kind='invite'
                    AND sid=? GROUP BY mid ORDER BY mid DESC LIMIT 1""",
                    (b.sid,),
                ).fetchone()
                seen = bool(row and home.present(db, b.sid, row[0]))
                return {
                    "status": "success",
                    "invitation": "none"
                    if not seen
                    else "arrived"
                    if row[1]
                    else "unconfirmed",
                }
            text = journal.current_input(db, b.sid, b.mid)[2].strip()
            check(
                len(text) <= 120
                and re.search(
                    r"(喊|叫|唤)(我|绒绒|咱)(一下|一声)?(回家|回来|回归汀)", text
                )
                and not re.search(
                    r"别|不|禁止|取消|如果|假如|假设|怎么|如何|功能|讨论|以后|明天|稍后|等我|等下|分钟|小时|到时候|再喊|再叫|代码|解释|[0-9]|[“”「」]",
                    text,
                ),
                "ask_first",
                403,
            )
            devices = db.execute("SELECT device FROM gt_home_device").fetchall()
            check(devices, "not_enabled", 409)
            db.executemany(
                "INSERT OR IGNORE INTO gt_home_request VALUES(?,?,?,?)",
                [(b.sid, b.mid, row[0], now) for row in devices],
            )
            return {"status": "success", "state": "on_final_reply", "delay": home.DELAY}
