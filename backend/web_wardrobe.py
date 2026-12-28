"""Shared fitting room. Only the owner can pin a look to a boarding pass."""

import asyncio
import hashlib
import json
import re
import sqlite3
from datetime import datetime

from fastapi import Request
from starlette.exceptions import HTTPException

from . import web_journal as journal
from . import web_stopover as travel
from .web_worlds import Error, check, keys, number

NAME = "guiting_wardrobe"
PEOPLE = ("me", "partner")
SLOTS = ("wear", "hat", "scarf")
ITEMS = {
    "avatar": {
        "bunny": "奶糖兔",
        "deer": "小鹿",
        "pup": "柠檬小狗",
        "cat": "小花猫",
        "bear": "白熊",
        "fox": "赤狐",
    },
    "wear": {
        "berry": "草莓格裙",
        "latte": "拿铁背带裤",
        "sailor": "海盐水手裙",
        "soda": "柠檬工装裤",
        "floral": "野花裙",
        "picnic": "郊游背心",
        "snow": "莓果大衣",
        "fir": "松针大衣",
        "letter": "信笺风衣",
        "ink": "墨蓝西装",
        "luna": "月牙睡裙",
        "star": "星星睡衣",
        "peach": "蜜桃家居服",
        "milk": "牛奶睡衣",
    },
    "hat": {
        "bare": "摘下",
        "bow": "樱桃结",
        "mocha": "咖啡贝雷帽",
        "straw": "夏日草帽",
        "cap": "水手帽",
        "daisy": "雏菊花环",
        "knit": "绒球帽",
        "nightcap": "晚安帽",
        "crown": "小皇冠",
    },
    "scarf": {
        "loose": "取下",
        "red": "莓果围巾",
        "mint": "薄荷围巾",
        "gold": "蜂蜜领结",
        "sky": "海蓝领巾",
        "lace": "蕾丝披肩",
        "plaid": "奶茶格巾",
    },
}
SETS = {
    "cafe": ["小鹿喫茶", ["berry", "bow", "loose"], ["latte", "mocha", "gold"]],
    "lemon": ["柠檬汽水", ["sailor", "cap", "sky"], ["soda", "straw", "loose"]],
    "garden": ["春日野餐", ["floral", "daisy", "loose"], ["picnic", "straw", "plaid"]],
    "winter": ["雪夜散步", ["snow", "knit", "mint"], ["fir", "bare", "red"]],
    "post": ["旧城来信", ["letter", "mocha", "plaid"], ["ink", "bare", "gold"]],
    "dream": ["枕边星河", ["luna", "nightcap", "loose"], ["star", "bare", "loose"]],
    "cloud": ["棉花糖", ["peach", "bow", "loose"], ["milk", "nightcap", "loose"]],
}
SLEEP = ["luna", "star", "peach", "milk"]
CATALOG = {"items": ITEMS, "sets": SETS, "sleep": SLEEP}


def suit(pair, key):
    check(isinstance(key, str) and key in SETS)
    return {
        who: dict(avatar=pair[who]["avatar"], **dict(zip(SLOTS, outfit)))
        for who, outfit in zip(PEOPLE, SETS[key][1:])
    }


def snapshot(pair):
    def look(x):
        return {
            "avatar": x["avatar"],
            "items": [x[k] for k in SLOTS],
            "label": ITEMS["avatar"][x["avatar"]] + " · " + ITEMS["wear"][x["wear"]],
        }

    return dict(version=1, **{k: look(pair[k]) for k in PEOPLE})


def load(db, scope):
    db.execute(
        "CREATE TABLE IF NOT EXISTS book.wardrobe(scope TEXT PRIMARY KEY, state TEXT NOT NULL)"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS book.wardrobe_ops(scope TEXT,key TEXT,digest TEXT,trip INTEGER,PRIMARY KEY(scope,key))"
    )
    row = db.execute(
        "SELECT state FROM book.wardrobe WHERE scope=?", (scope,)
    ).fetchone()
    if row:
        return json.loads(row[0])
    return {
        "rev": 0,
        "pair": suit(
            {"me": {"avatar": "bunny"}, "partner": {"avatar": "deer"}}, "cafe"
        ),
        "saved": [],
        "by": "",
    }


def inspect(db, scope):
    world = travel.load(db, scope)
    return {
        "travel_rev": world["rev"],
        "trips": [
            {
                "id": t["id"],
                "city": travel.city(t["city"])["n"],
                "date": t["date_start"]
                or str(datetime.fromtimestamp(t["created"], journal.TZ).date()),
                "packed": "outfits" in t,
            }
            for t in reversed(world["checkins"])
        ],
    }


def pack(db, scope, s, d, key):
    keys(d, "id", "city", "travel_rev")
    world = travel.load(db, scope)
    tid = number(d["id"])
    pair = snapshot(s["pair"])

    def attach():
        if tid:
            check(d["city"] == "")
            ticket = travel.find(world, "trip", tid)
        else:
            cid = travel.city(d["city"])["id"]
            ticket = travel.change(
                db,
                scope,
                world,
                travel.kitchen.stamp(journal.now()),
                "POST",
                "checkin/" + cid,
                {},
            )["checkin"]
        travel.pack(ticket, pair)
        return {"id": ticket["id"]}

    return travel.write(
        db,
        scope,
        world,
        "wardrobe:" + key,
        {"rev": d["travel_rev"], "id": tid, "city": d["city"], "pair": pair},
        attach,
    )["id"]


def write(db, scope, s, key, d, actor):
    keys(d, "op", "rev", "body")
    digest = hashlib.sha256(json.dumps(d, sort_keys=True).encode()).hexdigest()
    row = db.execute(
        "SELECT digest,trip FROM book.wardrobe_ops WHERE scope=? AND key=?",
        (scope, key),
    ).fetchone()
    if row:
        check(row[0] == digest, "changed", 409)
        return {"replay": True, "trip": row[1]}
    check(number(d["rev"]) == s["rev"], "changed", 409)
    a, b = d["op"], d["body"]
    check(isinstance(b, dict))
    tid = None
    if a == "wear":
        keys(b, *PEOPLE)
        for who in PEOPLE:
            keys(b[who], *ITEMS)
            for slot, options in ITEMS.items():
                v = b[who][slot]
                check(isinstance(v, str) and v in options)
        s.update(pair=b, by=actor)
    else:
        check(actor == "user", "forbidden", 403)
        if a == "save":
            keys(b)
            check(len(s["saved"]) < 60, "full", 409)
            check(not any(r["pair"] == s["pair"] for r in s["saved"]), "exists", 409)
            s["saved"].insert(
                0,
                {
                    "id": s["rev"] + 1,
                    "pair": s["pair"],
                    "day": str(journal.now().date()),
                },
            )
        elif a == "remove":
            keys(b, "id")
            i = number(b["id"])
            check(any(r["id"] == i for r in s["saved"]), "not_found", 404)
            s["saved"] = [r for r in s["saved"] if r["id"] != i]
        else:
            check(a == "pack")
            tid = pack(db, scope, s, b, key)
    s["rev"] += 1
    db.execute(
        "INSERT OR REPLACE INTO book.wardrobe VALUES(?,?)",
        (scope, json.dumps(s, separators=(",", ":"))),
    )
    db.execute(
        "INSERT INTO book.wardrobe_ops VALUES(?,?,?,?)", (scope, key, digest, tid)
    )
    if s["rev"] % 128 == 0:
        db.execute(
            "DELETE FROM book.wardrobe_ops WHERE scope=? AND rowid NOT IN (SELECT rowid FROM book.wardrobe_ops WHERE scope=? ORDER BY rowid DESC LIMIT 512)",
            (scope, scope),
        )
    return {"trip": tid}


def owner(path, d):
    with journal.session(path) as (db, scope):
        s = load(db, scope)
        if d["op"] == "state":
            keys(d, "op")
            return {"state": s, "catalog": CATALOG}
        if d["op"] == "trips":
            keys(d, "op")
            return inspect(db, scope)
        keys(d, "op", "nonce", "rev", "body")
        check(isinstance(d["nonce"], str) and re.fullmatch("[a-f0-9]{32}", d["nonce"]))
        result = write(
            db,
            scope,
            s,
            "owner:" + d["nonce"],
            {k: v for k, v in d.items() if k != "nonce"},
            "user",
        )
        return dict(result, state=s)


def install(relay):
    from .web_world_routes import body_of, response

    @relay.app.post("/app/wardrobe")
    async def route(request: Request):
        try:
            check(
                request.headers.get("authorization", "").startswith("Bearer "),
                "unauthorized",
                401,
            )
            relay.check_auth(request)
            check(
                not request.query_params
                and request.headers.get("content-type", "").split(";")[0]
                == "application/json"
            )
            d = await body_of(request, 4096)
            return response(await asyncio.to_thread(owner, relay.DB_PATH, d))
        except Error as e:
            return response({"error": e.code}, e.status)
        except HTTPException as e:
            return response({"error": "unauthorized"}, e.status_code)
        except (
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            RecursionError,
            OverflowError,
            journal.ctx.ContextError,
        ):
            return response({"error": "invalid"}, 400)
        except (OSError, sqlite3.Error):
            return response({"error": "storage"}, 503)


def definition():
    return {
        "name": NAME,
        "strict": False,
        "description": "归汀双人衣帽间。用户提到衣帽间或穿搭时先 look 读当前穿搭、目录与 rev。仅在用户明确让你换装时用 dress，带 rev。选一套情侣装用 set 里的套装 ID，两人的单品顺序为衣服、帽子、围巾。单独搭配用 who（me 指用户，partner 指你自己）和要变动的 wear/hat/scarf/已有小人 avatar ID。未指定的单品保留。自选两套可按人各调用一次，每次带上最新 rev。用户只问建议、试探、拒绝或讨论功能时不写。收藏和打包需用户在界面完成。",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["look", "dress"]},
                "rev": {"type": "integer"},
                "set": {"type": "string", "enum": list(SETS)},
                "who": {"type": "string", "enum": list(PEOPLE)},
                **{
                    k: {"type": "string", "enum": list(values)}
                    for k, values in ITEMS.items()
                },
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    }


class Tool(journal.Tool):
    def run(self, args, job):
        check(
            isinstance(args, dict)
            and args.keys() <= definition()["parameters"]["properties"].keys()
        )
        b = self.b
        with journal.session(b.store.path, b, job) as (db, scope):
            text = journal.current_input(db, b.sid, b.mid)[2]
            check(
                re.search(
                    "衣帽间|换装|装扮|打扮|穿|衣服|裙|围巾|帽子|领巾|情侣装|搭一套|搭一身|穿搭|领结|小人|睡衣|wardrobe|outfit",
                    text,
                    re.IGNORECASE,
                ),
                "ask_first",
                403,
            )
            s = load(db, scope)
            ok = {"status": "success", "data_only": True}
            if args["action"] == "look":
                self.seen["rev"] = s["rev"]
                return dict(ok, rev=s["rev"], pair=s["pair"], catalog=CATALOG)
            check(args["action"] == "dress")
            check(
                not re.search(
                    "不要|别.{0,6}(换|穿|动|搭|改|戴)|不用|不想|先不|光看|只看|怎么换|如何换|怎么搭|适合穿|推荐.{0,5}(穿|搭)|只问|只说|只聊|只推荐|只建议|不许|不准|不需要|假如|如果|能不能做|不要更改|不换|不改",
                    text,
                )
                and re.search(
                    "换|穿上|穿一|戴上|戴一|摘|取下|脱|搭一|帮.{0,6}(搭|挑|选|打扮|穿)|给.{0,6}(搭|挑|选|装扮|穿)|来一套|打扮一下|dress (me|us)",
                    text,
                    re.IGNORECASE,
                ),
                "ask_first",
                403,
            )
            check(
                self.seen.get("rev") == s["rev"] == number(args["rev"]),
                "inspect_first",
                409,
            )
            pair = s["pair"].copy()
            if "set" in args:
                keys(args, "action", "rev", "set")
                pair = suit(pair, args["set"])
            else:
                who = args["who"]
                check(who in PEOPLE and args.keys() & ITEMS.keys())
                pair[who] = pair[who] | {k: args[k] for k in ITEMS if k in args}
            if pair != s["pair"]:
                targets = PEOPLE if "set" in args else (args["who"],)
                check(
                    not any(person in self.seen for person in targets),
                    "already_dressed",
                    409,
                )
                write(
                    db,
                    scope,
                    s,
                    f"turn:{b.mid}:{targets[0]}",
                    {"rev": s["rev"], "op": "wear", "body": pair},
                    "partner",
                )
                self.seen.update({person: True for person in targets}, rev=s["rev"])
            return dict(ok, rev=s["rev"], pair=s["pair"])
