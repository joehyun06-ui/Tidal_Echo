"""Offline, synthetic Web test fixtures, including a pinned native Codex with a loopback model."""
import asyncio
from datetime import datetime, timedelta
import json
import re
import uuid
from contextlib import closing
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi import FastAPI, HTTPException
import httpx

from backend import private_inline, web_world_routes, web_private_room as room
from backend.still_true import store, rules
from backend import web_message_versions
from backend.tests import test_web_handoff as web
from backend.tests import test_pending_thoughts as api, test_private_inline as fixture
from backend.web_worlds import Error

DAY = dict(op="today_set", key="晚饭", value="我吃完了南瓜面")
PLAN = dict(op="ctx_set", key="排练", value="最近我在排练小提琴")


def frame(p, *ops):
    ticket = re.search(r'"gt_now":"([a-f0-9]+)"', p)
    if not ticket:
        return "没看到状态。"
    return "知道啦。\n<gt-now>" + json.dumps(dict(gt_now=ticket[1], ops=ops), ensure_ascii=False) + "</gt-now>"


def edit(path, op, **kwargs):
    view = store.manage(path)
    return store.manage(path, dict(op=op, rev=view["rev"], day=view["day"], **kwargs))


class API(unittest.IsolatedAsyncioTestCase):
    setUp = api.API.setUp
    asyncSetUp = api.API.asyncSetUp
    say = api.API.say

    async def post(self, text, sid="s", allowed=True, **extra):
        return await self.say(text, sid, still_allowed=allowed, **extra)

    def test_boundary_format_and_guard(self):
        raw = frame('{"gt_now":"123abc"}', DAY)
        for i in range(4, len(raw)+1):
            self.assertEqual(private_inline.project(raw[:i], live=True)[0], "知道啦。")
        for broken in (raw[:-1], raw+raw, raw+"after", raw.replace("<gt-now>", ""), raw.replace("<","&lt;"),
                       raw.replace("gt-now","gt_now")):
            dest = []
            self.assertEqual(private_inline.project(broken, living=dest), ("知道啦。", None))
            self.assertFalse(dest)
        self.assertTrue(private_inline.private_arguments({"query":raw}, "abc"))
        joint = private_inline.Joint(SimpleNamespace(nonce="012345"), "",
                                     living=SimpleNamespace(excerpts=(DAY["value"],)))
        self.assertTrue(private_inline.private_arguments({"query":DAY["value"]}, joint.tool_guard))
        self.assertEqual(joint.public(DAY["value"]), DAY["value"])
        before = datetime(2026, 12, 30, 5, 59, tzinfo=rules.ZONE)
        self.assertEqual(str(rules.today(before)), "2026-12-29")
        self.assertEqual(str(rules.today(before + timedelta(minutes=1))), "2026-12-30")
        self.assertIn("不困", rules.guidance("我不困", {}, "", {}))
        self.assertIn("晚安", rules.guidance("晚安", {}, "", {}))
        self.assertIn("上轮", rules.guidance("嗯", {}, "早点睡", {}))

    async def test_http_private_controls(self):
        app = FastAPI()

        def auth(req):
            if req.headers.get("authorization") != "Bearer test":
                raise HTTPException(401)

        web_world_routes.install_relay(SimpleNamespace(app=app, DB_PATH=self.path, check_auth=auth))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            url = "/app/still-true"
            self.assertEqual((await client.get(url)).status_code, 401)
            self.assertEqual((await client.post(url, json={"op":"clear"})).status_code, 401)
            client.headers["authorization"] = "Bearer test"
            self.assertEqual((await client.get(url+"?token=test")).status_code, 401)
            r = await client.get(url)
            self.assertIn("no-store", r.headers["cache-control"])
            s = r.json()
            self.assertTrue(s["enabled"])
            query = dict(op="set", day=s["day"], rev=0, kind="today", key="到家", value="到家啦", until="")
            self.assertEqual((await client.post(url, json=dict(query, value="密码123"))).status_code, 400)
            self.assertEqual((await client.post(url, json=query)).json()["today"][0]["value"], "到家啦")
            self.assertEqual((await client.post(url, json=query)).status_code, 409)
            self.assertFalse(edit(self.path, "clear")["today"])

    async def test_cross_window_undo_correction_and_retraction(self):
        self.reply = lambda p: frame(p, DAY, PLAN)
        message = await self.post(DAY["value"]+"。"+PLAN["value"])
        self.assertEqual(message["text"], "知道啦。")
        self.assertNotIn("gt-now", str(self.events))
        view = store.manage(self.path)
        self.assertEqual(view["today"][0]["value"], DAY["value"])
        self.assertEqual(view["recent"][0]["value"], PLAN["value"])
        changed = dict(PLAN, value="最近改成学钢琴了")
        self.reply = lambda p: frame(p, changed)
        await self.post(changed["value"], "other")
        self.assertIn(DAY["value"], str(self.calls[-1]))
        self.assertEqual(store.manage(self.path)["archive"][0]["reason"], "replaced")
        self.assertEqual(edit(self.path, "undo")["recent"][0]["value"], PLAN["value"])
        self.reply = lambda p: frame(p, dict(op="ctx_drop", key="排练"))
        await self.post("排练已经结束了", "other")
        self.assertFalse(store.manage(self.path)["recent"])
        self.assertEqual(store.manage(self.path)["archive"][0]["reason"], "closed")
        self.reply = lambda p: "好"
        await self.post("一起玩", "other")
        self.assertIn('"已撤下":["排练"]', str(self.calls[-1]))
        self.assertNotIn(PLAN["value"], str(self.calls[-1]))
        edit(self.path, "undo")
        with room.transaction(self.path) as db:
            db.execute("UPDATE messages SET meta=json_set(meta,'$.web_deleted',1) WHERE id=?", (message["id"],))
        self.assertFalse(store.manage(self.path)["recent"])
        self.assertFalse(store.manage(self.path)["today"])

    async def test_restricted_windows_and_untrusted_changes(self):
        self.reply = lambda p: "好"
        await self.post("我吃过晚饭了")
        self.assertEqual(store.manage(self.path)["today"][0]["key"], "晚饭")
        for extra in [dict(pending_eligible=False), dict(private=True), dict(whisper=True), dict(sensitive=True),
                      dict(ephemeral=True), dict(fork_origin="f"), dict(handoff=True), dict(version_copy=True)]:
            await self.post("好", **extra)
            self.assertNotIn("gt_now", str(self.calls[-1]))
        await self.say("旧客户端")
        self.assertNotIn("gt_now", str(self.calls[-1]))
        for line in ["别记，我到家啦","验证码 2222", "https://example.com"]:
            await self.post(line)
            self.assertNotIn("gt_now", str(self.calls[-1]))
        allowed = store.admit(self.path, "other", ["other"])
        await self.post("另一窗", "other", allowed)
        self.assertNotIn("我吃过晚饭了", str(self.calls[-1]))
        self.assertFalse(store.manage(self.path, dict(op="get", windows=["other"]))["today"])
        self.assertFalse(store.admit(self.path, "s", []))
        self.reply = lambda p: frame(p, PLAN)
        for line in ["天气好", "如果"+PLAN["value"], "你觉得"+PLAN["value"]+"？"]:
            await self.post(line)
        self.assertFalse(store.manage(self.path)["recent"])
        self.reply = lambda p: frame(p, PLAN).replace('"gt_now"', '"gt_now":"bad","gt_now"')
        await self.post(PLAN["value"])
        self.assertFalse(store.manage(self.path)["recent"])

    async def test_revocation_wins_without_breaking_answer(self):
        def disable(p):
            edit(self.path, "enabled", value=False)
            return frame(p, PLAN)
        self.reply = disable
        self.assertEqual((await self.post(PLAN["value"]))["text"], "知道啦。")
        self.assertFalse(store.manage(self.path)["recent"])
        self.reply = lambda p: "好"
        await self.post("我到家啦")
        self.assertNotIn("gt_now", str(self.calls[-1]))
        self.assertFalse(store.manage(self.path)["today"])

    async def test_manual_date_and_no_renewal_by_unrelated_progress(self):
        expiry = (rules.today(rules.now())+timedelta(days=65)).isoformat()
        edit(self.path, "set", kind="recent", key="排练", value=PLAN["value"], until=expiry)
        self.reply = lambda p: frame(p, dict(op="ctx_renew",key="排练"))
        await self.post("排练还在继续")
        self.assertEqual(store.manage(self.path)["recent"][0]["due"], expiry)
        self.reply = lambda p: frame(p, dict(op="ctx_drop",key="排练"))
        await self.post("作业写完了")
        self.assertEqual(store.manage(self.path)["recent"][0]["value"], PLAN["value"])
        with self.assertRaises(Error):
            edit(self.path, "set", kind="recent", key="排练", value="其他", until="not-a-date")
        with room.transaction(self.path) as db:
            store.forget(db, "s")
        self.assertEqual(store.manage(self.path)["recent"][0]["source"], "manual")

    async def test_story_never_receives_ordinary_snapshot(self):
        edit(self.path,"set",kind="recent",key="排练",value=PLAN["value"],until="")
        self.reply = lambda p: "好"
        with patch("backend.web_elsewhere.in_world", return_value=True):
            await self.post("开一篇故事")
        self.assertNotIn("gt_now", str(self.calls[-1]))
        self.assertNotIn(PLAN["value"], str(self.calls[-1]))

    async def test_alternative_answer_retains_only_unchanged_prefix(self):
        self.reply = lambda p: frame(p, DAY)
        first = await self.post(DAY["value"])
        self.reply = lambda p: frame(p, PLAN)
        second = await self.post(PLAN["value"])
        with closing(web_message_versions.connect(self.path)) as db, db:
            db.execute("INSERT INTO web_message_versions VALUES ('new','s','s','regenerate',?,?,?)",
                       (second["id"], second["id"], second["id"]-1))
            for original in list(db.execute("SELECT * FROM messages WHERE id<?", (second["id"],))):
                meta = dict(api_session="new", version_copy=True,
                            branch_origin=dict(session_id="s",message_id=original["id"]))
                db.execute("INSERT INTO messages(ts,direction,kind,text,meta) VALUES(?,?,?,?,?)",
                           (original["ts"],original["direction"],original["kind"],original["text"],json.dumps(meta)))
            db.execute("INSERT INTO web_version_selections VALUES ('s','new')")
        self.assertEqual(store.manage(self.path)["today"][0]["value"], DAY["value"])
        self.assertFalse(store.manage(self.path)["recent"])
        with room.transaction(self.path) as db:
            db.execute("UPDATE web_version_selections SET version_id='s'")
            db.execute("UPDATE messages SET text='改掉了' WHERE id=?", (first["id"]-1,))
        self.assertFalse(store.manage(self.path)["today"])
        self.assertEqual(store.manage(self.path)["recent"][0]["value"], PLAN["value"])

    async def test_stopped_generation_is_inert(self):
        self.block = asyncio.Event()
        self.reply = lambda p: frame(p, DAY)
        m = self.runtime.store.accept("s", DAY["value"], dict(api_session="s", channel="web", source="relay",
            still_allowed=True, web_context_v1=fixture.context.snapshot(self.path,"s","Asia/Singapore")))
        ack = await self.runtime.ingest(dict(id=m["id"],session_id="s",text=m["text"]))
        task = self.runtime.tasks[m["id"]]
        await asyncio.wait_for(self.block.wait(), 3)
        self.assertEqual(self.runtime.status("s")["snapshot"]["text"], "知道啦。")
        await self.runtime.stop("s", ack["generation_id"])
        await task
        self.assertFalse(store.manage(self.path)["today"])
        self.assertEqual(store.manage(self.path)["samples"], 0)

    async def test_rolling_days_review_renewal_and_rhythm(self):
        start = rules.now().replace(hour=14)
        self.reply = lambda p: "知道了。"
        def at(n):
            return patch.object(rules, "now", return_value=start+timedelta(days=n))
        with at(0):
            edit(self.path, "set", kind="today", key="晚饭", value="吃过了", until="")
            recent = edit(self.path, "set", kind="recent", key="排练", value=PLAN["value"], until="")["recent"][0]
            self.assertEqual(recent["due"], (start.date()+timedelta(days=29)).isoformat())
        with at(30):
            self.assertFalse(store.manage(self.path)["today"])
            self.assertTrue(store.manage(self.path)["recent"][0]["pending"])
            renewed = edit(self.path, "renew", kind="recent", key="排练")["recent"][0]
            self.assertEqual(renewed["day"], recent["day"])
            self.assertFalse(renewed["pending"])
        for n in (90, 90, 91, 99, 100, 101, 102, 103, 104):
            with at(n), patch("backend.still_true._instant", return_value=rules.now()):
                self.assertEqual(bool(store.manage(self.path)["recent"]), n<=99)
                await self.post("周末见")
                if n in (90, 91, 99):
                    self.assertIn('"待核实":{"排练"', str(self.calls[-1]))
                if n == 100:
                    self.assertNotIn(PLAN["value"], str(self.calls[-1]))
                    self.assertEqual(store.manage(self.path)["archive"][0]["reason"], "expired")
                if n == 104:
                    self.assertIn("真实到达记录", str(self.calls[-1]))


class Relay(unittest.IsolatedAsyncioTestCase):
    setUp = web.Handoff.setUp

    async def test_real_web_ingress_and_settings(self):
        for sid, permitted in (("room", True), ("next", True), ("private-room", False)):
            self.sessions.setdefault(sid,"api")
            payload = dict(session_id=sid, text="我刚到家了", client_request_id=str(uuid.uuid4()), still_true=True)
            if not permitted:
                payload["pending_windows"] = []
            r = await web.request(self.a,"POST","/app/send",headers=web.AUTH,json=payload)
            self.assertEqual(r.status_code, 200)
            mid = r.json()["id"]
            with room.transaction(self.db) as db:
                meta = json.loads(db.execute("SELECT meta FROM messages WHERE id=?", (mid,)).fetchone()[0])
                self.assertEqual(meta.get("still_allowed",False), permitted)
        r = await web.request(self.a,"POST","/app/still-true",headers=web.AUTH,json=dict(op="get",windows=None))
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["enabled"])


class Codex(unittest.IsolatedAsyncioTestCase):
    setUp = api.Codex.setUp
    native_fixture = api.Codex.native_fixture
    start_web_chat = api.Codex.start_web_chat
    start_companion = api.Codex.start_companion

    async def test_api_native_api_one_pass_no_backfill_no_cross_thread_residue(self):
        original = self.runtime
        self.enterContext(patch.object(fixture.api_mcp_model, "prepare", return_value=None))
        self.path, self.calls, self.events = self.relay, [], []
        self.reply = lambda p: frame(p, DAY)
        await fixture.ApiTests.asyncSetUp(self)
        await api.API.say(self, DAY["value"]+"，还有一段不用同步的话", "origin", still_allowed=True)
        api_runtime, self.runtime = self.runtime, original
        prompts = []

        def respond(request, n, reply):
            p = str(request["input"])
            prompts.append(p)
            reply["phase"] = "final_answer"
            reply["content"][0]["text"] = frame(p, PLAN) if n == 1 else "好啦。"
            return reply

        foundation, _, send = await self.start_companion("new-codex", respond)
        try:
            await send(PLAN["value"], still_allowed=True)
            self.assertIn(DAY["value"], prompts[0])
            self.assertNotIn("还有一段不用同步的话", prompts[0])
            self.assertEqual(store.manage(self.relay)["recent"][0]["source"], "codex")
            self.runtime = api_runtime
            self.reply = lambda p: "好呀。"
            await api.API.say(self, "你还记得吗", "origin", still_allowed=True)
            self.assertIn(PLAN["value"], str(self.calls[-1]))
            self.runtime = original
            edit(self.relay, "enabled", value=False)
            await send("再聊聊", still_allowed=True)
            self.assertNotIn("gt_now", prompts[-1])
            self.assertNotIn(DAY["value"], prompts[-1])
            self.assertEqual((len(prompts),len(self.calls)), (2,2))
            with room.transaction(self.relay) as db:
                self.assertNotIn("gt-now", str(db.execute("SELECT text FROM messages").fetchall()))
        finally:
            await foundation.close()
