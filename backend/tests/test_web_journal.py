"""Private calendar, authenticated owner and synthetic model calls in temporary databases."""

import base64
import hashlib
import io
import json
import secrets
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import httpx
from backend import api_mcp_model
from backend import codex_generation_store as jobs
from backend import codex_mcp_chat as native
from backend import web_journal as book
from backend import web_mcp_chat as mcp
from backend import web_relationship as rel
from backend import web_session_context as ctx
from backend.tests.test_web_circle import photo
from fastapi import FastAPI, HTTPException
from PIL import Image

DAY = "2026-12-27"
EVENT = {
    "op": "event",
    "day": DAY,
    "end": DAY,
    "title": "看展",
    "kind": "plan",
    "yearly": False,
    "start": 800,
    "finish": 860,
    "id": 0,
    "rev": 0,
}
NOTE = {"op": "place", "day": DAY, "kind": "note", "link": 0, "text": "记得带票", "x": 0, "y": 600}


def command(action, i=0, text=""):
    return {
        "action": action,
        "id": i,
        "text": text,
        "kind": "",
        "start": -1,
        "finish": -1,
        "day": DAY,
        "end": "",
    }


class Journal(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name) / "relay.db"
        app = FastAPI()

        def auth(req):
            if req.headers.get("authorization") != "Bearer fixture":
                raise HTTPException(401)

        book.install(SimpleNamespace(app=app, DB_PATH=self.path, check_auth=auth))
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://local",
            headers={"Authorization": "Bearer fixture"},
        )
        self.addAsyncCleanup(self.client.aclose)
        self.endpoint = "/app/journal"

    async def send(self, d, code=200, raw=None):
        data = d.copy()
        if data["op"] not in ("month", "day", "kit", "settings"):
            data.setdefault("request", secrets.token_hex(16))
        kwargs = (
            {"json": data}
            if raw is None
            else {
                "data": {"data": json.dumps(data)},
                "files": {"photo": ("secret-name.jpg", raw, "image/jpeg")},
            }
        )
        r = await self.client.post(self.endpoint, **kwargs)
        self.assertIn("no-store", r.headers["Cache-Control"])
        self.assertEqual(r.status_code, code, r.text[:120])
        return r.json()

    def turn(self, text="看看这一天的手帐整页", **extra):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute(
                "CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY,direction,kind,text,ts,meta)"
            )
            db.execute("CREATE TABLE IF NOT EXISTS api_web_generations(session_id,message_id,status)")
            db.execute("INSERT INTO api_web_generations VALUES('a',1,'running')")
            meta = dict(
                channel="web", source="relay", api_session="a", client_request_id=secrets.token_hex(16), **extra
            )
            meta[ctx.META_KEY] = {"version": ctx.CURRENT_VERSION, "remarks": rel.freeze(db)}
            if extra.get("world"):
                meta[ctx.META_KEY]["world"] = {"id": "demo"}
            db.execute(
                "INSERT OR REPLACE INTO messages VALUES(1,'in','user',?,'2026-12-25T19:00:01+00:00',?)",
                (text, json.dumps(meta)),
            )

    def month(self):
        return book.owner(self.path, {"op": "month", "day": DAY})

    async def test_dates(self):
        def parse(s):
            return book.schedule.parse(s, datetime.fromisoformat("2026-12-25T19:00:01+00:00"))

        for t in [
            "明天下午3点去看牙医吗？",
            "如果明天去上课",
            "取消明天的面试",
            "明天不去上课",
            "不要记，明天要答辩",
            "明天可能出差",
            "昨天去体检",
            "【一起看】明天下午3点去开会",
            "2月30日去体检",
            "明天下午3点改到下周日去医院",
            "下周一我不打算去上课",
            "明天去体检吗",
            "明天没有考试",
            "今天已经开完会了",
        ]:
            self.assertFalse(parse(t), t)
        e = parse("12月29日至1月2日去旅行")[0]
        self.assertEqual((e["day"], e["end"]), ("2026-12-29", "2027-01-02"))
        self.assertEqual(parse("我的生日是1月8日")[0]["day"], "2027-01-08")
        self.assertEqual(parse("下周一9:30–10:45面试")[0]["finish"], 645)
        self.assertEqual(parse("明天下午三点半去看牙医")[0]["start"], 930)
        self.assertEqual(len(parse("明天下午三点开会，后天上午9点去面试")), 2)
        self.assertEqual(parse("明晚11点半去机场")[0]["end"], "2026-12-28")

    async def test_privacy_and_auto(self):
        text = "明天下午三点去看牙医"
        for flag in [
            "private",
            "world",
            "attachments",
            "whisper",
            "version_copy",
            "branch_origin",
            "sensitive",
            "web_deleted",
            "pending_eligible",
            "autonomous",
            "recording",
            "_call",
            "handoff",
        ]:
            self.turn(text, **{flag: flag != "pending_eligible"})
            book.record(self.path, "a", 1)
            self.assertIsNone(getattr(mcp.prepare(self.path, "a", 1), "journal", None), flag)
        self.assertFalse(self.month()["events"])
        self.turn(text)
        book.record(self.path, "a", 1)
        book.record(self.path, "a", 1)
        (event,) = self.month()["events"]
        self.assertEqual((event["day"], event["title"], event["author"]), (DAY, "看牙医", "auto"))
        await self.send({"op": "remove", "what": "event", "id": event["id"], "rev": 1})
        book.record(self.path, "a", 1)
        self.assertFalse(self.month()["events"])
        await self.send({"op": "settings", "auto": False, "vision": True, "rev": 1})
        self.turn(text)
        book.record(self.path, "a", 1)
        self.assertFalse(self.month()["events"])

    async def test_private_photo(self):
        for auth in ["", "Bearer bad"]:
            r = await self.client.post(
                self.endpoint + "?token=fixture",
                headers={"authorization": auth},
                json={"op": "day", "day": DAY},
            )
            self.assertEqual(r.status_code, 401)
        self.assertFalse(book.path_for(self.path).exists())
        await self.send(dict(NOTE, author="ai"), 400)
        await self.send({"op": "share"}, 400)
        await self.send({"op": "month", "day": DAY, "scope": "public"}, 400)
        p = dict(NOTE, kind="photo", text="")
        await self.send(p, 400, raw=b"<svg/>")
        i = (await self.send(p, raw=photo()))["id"]
        self.assertNotIn("image", str(self.month()["marks"]))
        with closing(sqlite3.connect(book.path_for(self.path))) as db:
            (blob,) = db.execute("SELECT photo FROM pieces").fetchone()
            self.assertFalse(Image.open(io.BytesIO(blob)).getexif())
            self.assertNotIn(b"do-not-retain", blob)
        self.turn()
        tools = mcp.prepare(self.path, "a", 1)

        async def see():
            return json.loads(await tools.invoke(book.NAME, command("see")))

        def jpeg(result):
            return Image.open(io.BytesIO(base64.b64decode(result["preview"])))

        first = jpeg(await see())
        self.assertGreater(first.height, first.width * 3)
        self.assertGreater(first.getpixel((208, 1160))[0] - first.getpixel((208, 1160))[1], 50)
        await self.send(
            {"op": "arrange", "id": i, "rev": 1, "x": 6300, "y": 1000, "scale": 90, "angle": 8, "text": ""}
        )
        self.assertNotEqual(first.tobytes(), jpeg(await see()).tobytes())
        await self.send({"op": "settings", "auto": True, "vision": False, "rev": 1})
        self.assertNotIn("preview", await see())
        await self.send({"op": "settings", "auto": True, "vision": True, "rev": 2})
        await self.send({"op": "remove", "what": "piece", "id": i, "rev": 2})
        self.assertFalse((await self.send({"op": "day", "day": DAY}))["paper"]["pieces"])
        self.assertNotEqual(first.tobytes(), jpeg(await see()).tobytes())
        for prompt in ["今天好", "不要看整页手帐", "手帐里有几项日程"]:
            self.turn(prompt)
            self.assertNotIn(
                "preview", json.loads(await mcp.prepare(self.path, "a", 1).invoke(book.NAME, command("see")))
            )

    async def test_switch_and_late_revocation(self):
        self.turn("能不能帮我看看今天的手帐？")
        tools = mcp.prepare(self.path, "a", 1)
        original = book.paper.render

        def revoke(*args):
            preview = original(*args)
            book.owner(self.path, {"op": "settings", "auto": False, "vision": False, "rev": 1})
            return preview

        with patch.object(book.paper, "render", revoke):
            reply = json.loads(await tools.invoke(book.NAME, command("see")))
        self.assertNotIn("preview", reply)
        self.assertEqual(reply["error"], "changed")
        reply = json.loads(await tools.invoke(book.NAME, command("create", 0, "观星")))
        self.assertEqual(reply["error"], "request_required")
        self.assertFalse(self.month()["events"])
        self.turn("帮我记一条日程")
        tools = mcp.prepare(self.path, "a", 1)
        self.assertEqual(
            json.loads(await tools.invoke(book.NAME, command("create", 0, "观星")))["status"], "success"
        )
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE api_web_generations SET status='done'")
        self.assertEqual(json.loads(await tools.invoke(book.NAME, command("list")))["error"], "stale")

    async def test_calendar_crud_and_conflict(self):
        await self.send(dict(EVENT, day="2026-02-30"), 400)
        await self.send(dict(EVENT, finish=700), 400)
        e = dict(EVENT, end="2027-01-03", request="1" * 32)
        i = (await self.send(e))["id"]
        self.assertTrue((await self.send(e))["replay"])
        await self.send(dict(e, title="other"), 409)
        await self.send(dict(EVENT, title="周年", kind="anniversary", yearly=True))
        await self.send(
            dict(EVENT, title="生日", day="2024-02-29", end="2024-02-29", kind="birthday", yearly=True)
        )
        self.assertTrue((await self.send({"op": "month", "day": "2028-02-01"}))["events"])
        self.assertFalse((await self.send({"op": "month", "day": "2027-02-01"}))["events"])
        self.assertEqual((await self.send({"op": "month", "day": "2027-12-01"}))["events"][0]["original"], DAY)
        self.assertEqual(len((await self.send({"op": "day", "day": "2027-01-01"}))["events"]), 1)
        await self.send(dict(NOTE, link=i))
        await self.send(dict(NOTE, kind="sticker", text="cat"))
        await self.send(dict(EVENT, id=i, rev=1, title="新标题", end="2027-01-03"))
        await self.send(dict(EVENT, id=i, rev=1), 409)
        sheet = (await self.send({"op": "day", "day": DAY}))["paper"]
        self.assertEqual(sheet["pieces"][0]["link_title"], "新标题")
        self.assertNotIn("photo", sheet["pieces"][0])
        await self.send({"op": "remove", "id": i, "what": "event", "rev": 2})
        self.assertEqual((await self.send({"op": "day", "day": DAY}))["paper"]["pieces"][0]["link"], 0)

    async def test_partner_and_scope(self):
        note = (await self.send(NOTE))["id"]
        self.turn()
        tools = mcp.prepare(self.path, "a", 1)

        async def call(*args):
            return json.loads(await tools.invoke(book.NAME, command(*args)))

        self.assertEqual((await call("heart", note))["error"], "read_first")
        await call("list")
        self.assertEqual((await call("remove_note", note))["error"], "owner_only")
        self.assertEqual((await call("heart", note))["status"], "success")
        event = (await call("create", 0, "逛公园"))["id"]
        await call("note", event, "别忘了带相机")
        items = (await call("list"))["notes"]
        self.assertEqual(items[0]["hearts"], 2)
        self.assertEqual(items[1]["author"], "ai")
        await self.send({"op": "heart", "id": items[1]["id"], "rev": 1, "liked": True})
        self.assertEqual((await call("edit_note", items[1]["id"], "新内容"))["error"], "changed")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE web_relationship SET relationship_id=?", (secrets.token_hex(16),))
        self.assertFalse(self.month()["events"])
        self.assertEqual((await call("see"))["error"], "stale")

    async def test_api_image_only_on_request_in_this_turn(self):
        await self.send(NOTE)
        self.turn()
        for responses_mode in [False, True]:
            tools = mcp.prepare(self.path, "a", 1)
            legacy = SimpleNamespace(
                _uses_responses_api=lambda _, mode=responses_mode: mode, LOOP_ASSISTANT_MAX_CHARS=1024
            )
            rounds, original = [], [{"role": "user", "content": "look"}]

            async def trip(_, route, history, definitions, sink, *, responses, rounds=rounds):
                rounds.append(list(history))
                if len(rounds) == 3:
                    return "done", {}, [], []
                cmd = command("list") if len(rounds) == 1 else command("see")
                return "", {}, [] if responses else {}, [(str(len(rounds)), book.NAME, cmd)]

            with patch.object(api_mcp_model, "round_trip", trip):
                result = await api_mcp_model.run(legacy, {"model": "fixture"}, original, tools, None)
            self.assertEqual(result["outcome"], "success")
            self.assertNotIn("base64", str(rounds[:2]))
            self.assertNotIn("base64", str(rounds[2][:-1]))
            self.assertTrue(
                rounds[2][-1]["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
            )
            self.assertEqual(original, [{"role": "user", "content": "look"}])

    async def test_native_owner_bound_image_and_text(self):
        await self.send(NOTE)
        self.turn()
        gen = self.path.with_name("native.db")
        jobs.initialize(gen)
        jobs.pin_session(
            gen,
            api_session="a",
            model="fixture",
            model_provider="openai",
            reasoning_effort=None,
            persona_hash=hashlib.sha256(b"fixture").hexdigest(),
        )
        jobs.enqueue_job(
            gen,
            api_session="a",
            canonical_message_id=1,
            input_digest="a" * 64,
            generation_id="codex-gen-1",
            client_message_id="client-1",
            callback_identity="callback-1",
        )
        job = jobs.claim_next_job(gen)
        jobs.begin_thread_dispatch(gen, job_id=job["id"], thread_attempt_id="try", cwd=str(self.path.parent))
        jobs.bind_session_thread(
            gen, job_id=job["id"], thread_attempt_id="try", thread_id="t", cwd=str(self.path.parent)
        )
        jobs.begin_turn_dispatch(gen, job_id=job["id"])
        jobs.record_turn_started(gen, job_id=job["id"], turn_id="r")
        manager = native.Manager(self.path, gen)
        manager.record_thread("thread/start", {}, {"thread": {"id": "t"}})
        await manager.begin(job)
        self.addAsyncCleanup(manager.finish)

        async def invoke(args, thread="t"):
            return await manager.handle(
                {
                    "threadId": thread,
                    "turnId": "r",
                    "callId": secrets.token_hex(8),
                    "tool": "guiting_plugin_call",
                    "arguments": {"name": book.NAME, "arguments": args},
                }
            )

        self.assertFalse((await invoke(command("list"), "other"))["success"])
        self.assertTrue((await invoke(command("list")))["success"])
        response = await invoke(command("see"))
        self.assertEqual(response["contentItems"][1]["type"], "inputImage")
        self.assertNotIn("preview", response["contentItems"][0]["text"])
        self.assertTrue((await invoke(command("note", 0, "一起去公园")))["success"])
