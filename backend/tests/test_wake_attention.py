"""Exercise real Web turns and the local Codex app-server against scripted models."""

from __future__ import annotations

import json
import os
import re
import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from backend import codex_wake as wake
from backend import private_inline
from backend import wake_attention as attention
from backend import web_bubbles as b
from backend.tests import test_codex_wake as native
from backend.tests import test_web_bubbles as fixture

compat = native.compat
worker = compat.worker
QUIET = {"action": "silent", "next_wakeup_minutes": 27, "did": "下回再想"}
NOTE = "回来后问问那片蓝色的玻璃"
UPDATE = {"slot": 1, "scene": "正在看展", "note": NOTE, "ttl": 90}
KEEP = {"title": "玻璃窗", "category": "日常", "text": "想记下这次偶遇"}


def switch(path, value=True, rev=0):
    return wake.settings(path, {"attention": value, "attention_rev": rev})


def frame(prompt, change):
    nonce = re.search(r'"gt_wake":"([0-9a-f]+)"', prompt)[1]
    return (
        "慢慢看。\n<gt-wake>" + json.dumps(dict(gt_wake=nonce, **change), ensure_ascii=False) + "</gt-wake>"
    )


class Api(unittest.IsolatedAsyncioTestCase):
    setUp = fixture.API.setUp
    say = fixture.API.say
    choose = fixture.API.choose
    q = fixture.API.q

    async def asyncSetUp(self):
        await fixture.API.asyncSetUp(self)
        config = self.path.with_suffix(".json")
        config.write_text(
            json.dumps({"sessions": [{"id": "s", "provider": "api"}, {"id": "other", "provider": "api"}]})
        )
        self.enterContext(
            patch.dict(
                os.environ,
                LOOP_CONFIG=str(config),
                RELAY_DB=str(self.path),
                CODEX_GENERATION_ENABLED="false",
                AUTONOMOUS_WAKE_ENABLED="true",
            )
        )
        self.enterContext(patch.object(compat, "_active_api_session", return_value="s"))
        self.enterContext(patch.object(worker, "_bridge", compat._canonical_delivery_bridge))
        self.legacy = SimpleNamespace(
            RELAY_DB=self.path,
            PERSONA="fixture",
            run_model=AsyncMock(return_value={"outcome": "success", "text": "颜色很好看。"}),
        )
        self.enterContext(patch.dict("sys.modules", {"examples.api_loop": self.legacy}))
        import examples

        self.enterContext(patch.object(examples, "api_loop", self.legacy, create=True))
        self.cfg = worker.load_config({"AUTONOMOUS_WAKE_TIMEZONE": "UTC"})
        self.store = MagicMock()
        self.store.schedule_fallback.return_value.consecutive_fallbacks = 1
        self.reply = lambda p: "等你回来。"
        self.response = QUIET
        self.model = self.enterContext(
            patch.object(worker, "_invoke_model", new=AsyncMock(side_effect=self.invoke))
        )
        self.ack = {"ok": True, "status": "silent"}
        self.bridge = self.enterContext(
            patch.object(compat, "_original_bridge", new=AsyncMock(side_effect=self.dispatch))
        )

    async def dispatch(self, client, cfg, body):
        if body["op"] == "prepare":
            return {
                "ok": True,
                "status": "ready",
                "_attention": "forged",
                "_native_surf": True,
                "_zone": "bad",
            }
        return self.ack

    async def invoke(self, messages, cfg, **kw):
        return json.dumps(self.response, ensure_ascii=False), "offline"

    async def run_wake(self, run="api-fixture"):
        with patch.object(worker.sinus_wake, "wake_run_id", return_value=run):
            await worker.run_once(
                None, self.cfg, self.store, worker.sinus_wake.WakeState(did="not shared"), datetime.now(UTC)
            )

    def read(self):
        with wake.connection(self.path) as db:
            scope = attention.rel.read(db)["relationship_id"]
            return attention.cues(self.path, db, (scope, "api", "s"))

    async def test_empty_default_and_conflict(self):
        self.assertFalse(wake.settings(self.path)["attention"])
        await self.say("纸风车")
        self.assertNotIn("gt_wake", str(self.calls))
        await self.run_wake()
        guidance = str(self.model.await_args.args)
        self.assertIn("这段时间是你的", guidance)
        self.assertNotIn("gt_wake", guidance)
        self.assertNotIn("潮间带", guidance)
        self.assertNotIn("去赶海", guidance)
        self.assertTrue(switch(self.path)["attention"])
        with self.assertRaises(b.Error):
            switch(self.path, False, 0)
        with self.assertRaises(b.Error):
            wake.settings(self.path, {"attention": True, "attention_rev": 1, "surf": True})
        self.assertFalse(wake.settings(self.path)["surf"])

    async def test_chat_wake_return_expire_and_clear(self):
        switch(self.path)
        self.reply = lambda p: frame(p, dict(**UPDATE, after=6))
        msg = await self.say("我去看展了。")
        self.assertEqual(msg["text"], "慢慢看。")
        self.assertEqual(self.read()[1]["note"], NOTE)
        self.assertNotIn(NOTE, str(self.events))
        self.assertNotIn(NOTE.encode(), self.path.read_bytes())
        self.reply = lambda p: "好"
        await self.say("隔壁会话", sid="other")
        self.assertNotIn(NOTE, str(self.calls[-1]))
        self.response = dict(QUIET, update={"slot": 1, "note": "下次想说说展厅的光"})
        await self.run_wake()
        self.store.schedule_wakeup.assert_called_once()
        prompt = str(self.model.await_args.args[0])
        self.assertIn(NOTE, prompt)
        self.assertIn("Asia/Singapore", prompt)
        self.assertNotIn("not shared", prompt)
        self.assertNotIn("展厅", str(self.bridge.await_args_list) + str(self.store.mock_calls))
        self.assertEqual(self.read()[1]["note"], "下次想说说展厅的光")
        self.reply = lambda p: frame(p, {"slot": 1, "end": True})
        await self.say("回来了，看完了。")
        self.assertIn("下次想说说展厅的光", str(self.calls[-1]))
        self.assertEqual(self.read(), {})
        self.reply = lambda p: frame(p, UPDATE)
        await self.say("还有一场。")
        expiry = self.read()[1]["binding"][-1]
        with patch.object(attention.time, "time", return_value=expiry + 1):
            self.assertEqual(self.read(), {})
        switch(self.path, False, 1)
        switch(self.path, True, 2)
        self.assertEqual(self.read(), {})

    async def test_actual_bubble_and_denied_gift(self):
        switch(self.path)
        fixture.enabled(self.path)
        await self.say("你看，玻璃会变色。")
        self.response = dict(QUIET, keep=KEEP)
        self.ack = {"ok": True, "status": "silent", "duplicate": True}
        await self.run_wake("failed")
        self.assertFalse(self.q("list", cursor="")["items"])
        self.ack.pop("duplicate")
        await self.run_wake("accepted")
        self.assertIn("珍藏最近一次对话", str(self.model.await_args))
        (row,) = self.q("list", cursor="")["items"]
        item = self.q("open", id=row["id"])["item"]
        self.assertEqual(len(item["lines"]), 2)
        self.assertEqual(item["ai_reason"], KEEP["text"])
        await self.run_wake("repeat")
        self.assertNotIn("珍藏最近一次对话", str(self.model.await_args))
        self.assertIn("珍藏了对话泡泡",str(self.model.await_args))
        self.assertNotIn(KEEP["text"],str(self.model.await_args))
        self.assertEqual(len(self.q("list", cursor="")["items"]), 1)
        self.assertNotIn(KEEP["text"], str(self.bridge.await_args_list))
        switch(self.path, False, 1)
        switch(self.path, True, 2)
        await self.say("现在呢")
        self.assertNotIn("珍藏了对话泡泡", str(self.calls[-1]))

    async def test_private_parent_excluded_single_use_event(self):
        switch(self.path)
        await self.say("展览开幕了。")
        data = fixture.create([fixture.pick(self.choose()[0])])
        item = b.owner(self.path, data)["item"]

        def comment(item, text, share, parent=""):
            return self.q("comment", id=item["id"], rev=item["rev"], text=text, share=share, parent=parent)[
                "item"
            ]

        item = comment(item, "ONLY-HERE", False)
        parent = item["comments"][0]["id"]
        item = comment(item, "SHARED", True, parent)
        now = int(attention.time.time())
        self.assertFalse(attention.due(self.path, now, 120, 0))
        self.assertTrue(attention.due(self.path, now + 121, 120, 0))
        self.assertFalse(attention.due(self.path, now + 122, 120, 0))
        self.response = dict(QUIET, open_bubble=True)
        await self.run_wake()
        self.assertNotIn("SHARED", str(self.model.await_args))
        self.assertNotIn("ONLY-HERE", str(self.legacy.run_model.await_args))
        self.assertIn("SHARED", str(self.legacy.run_model.await_args))
        self.assertNotIn("私有扉页", str(self.legacy.run_model.await_args))
        self.assertNotIn("SHARED", str(self.bridge.await_args_list))
        result = self.q("open", id=item["id"])["item"]
        self.assertEqual(result["comments"][-1]["parent"], item["comments"][-1]["id"])
        self.assertEqual(result["comments"][-1]["author"], "ai")
        await self.run_wake("again")
        self.legacy.run_model.assert_awaited_once()

    async def test_stale_context_and_revocation(self):
        switch(self.path)
        self.reply = lambda p: frame(p, UPDATE)
        msg = await self.say("第一场")
        t = attention.offer(self.path, "s", "api", last=msg["id"])
        self.assertTrue(attention.current(t))
        self.reply = lambda p: "好"
        await self.say("第二场")
        self.assertFalse(attention.current(t))
        with self.assertRaises(ValueError):
            t.commit({"update": {"slot": 1, "end": True}})
        self.assertEqual(self.read()[1]["note"], NOTE)
        self.assertIsNone(attention.offer(self.path, "s", "codex", last=msg["id"]))
        with wake.connection(self.path, True) as db:
            db.execute("UPDATE messages SET text='改动' WHERE id=?", (t.mid,))
        self.assertEqual(self.read(), {})

        def revoke(p):
            switch(self.path, False, 1)
            return frame(p, UPDATE)

        self.reply = revoke
        await self.say("撤权")
        self.assertEqual(self.read(), {})

    async def test_busy_and_stale_after_dispatch(self):
        switch(self.path)
        await self.say("在等车")
        with patch.object(attention, "foreground", return_value=True):
            await self.run_wake("busy")
        self.model.assert_not_called()
        self.store.schedule_fallback.assert_called_once()
        self.assertLessEqual(self.store.schedule_fallback.call_args.args[0], 5)
        self.response = dict(QUIET, update=UPDATE)

        async def revoked(*args):
            switch(self.path, False, 1)
            return json.dumps(self.response), "test"

        self.model.side_effect = revoked
        await self.run_wake("changed")
        self.assertEqual(self.read(), {})
        self.assertEqual(self.bridge.await_args.args[2]["op"], "fail")

    async def test_old_and_withdrawn_invitations_never_wake(self):
        await self.say("展览开幕了。")
        data = fixture.create([fixture.pick(self.choose()[0])])
        item = b.owner(self.path, data)["item"]

        def add(item, value):
            return self.q("comment", id=item["id"], rev=item["rev"], text=value, share=True, parent="")[
                "item"
            ]

        item = add(item, "BEFORE")
        switch(self.path)
        self.response = QUIET
        await self.run_wake("not-retroactive")
        self.assertNotIn("open_bubble", str(self.model.await_args))
        item = add(item, "AFTER")
        t = attention.offer(self.path, "s", "api", last=self.choose()[-1]["id"])
        self.assertTrue(t.invitation)
        self.q("withdraw", id=item["id"], rev=item["rev"], comment=item["comments"][-1]["id"])
        with self.assertRaises(ValueError):
            attention.take_invitation(t)
        self.assertFalse(attention.due(self.path, attention.time.time() + 400, 120, 0))

    async def test_sent_text_once_in_api_wake_and_later_chat_until_deleted(self):
        await self.say("我先去上课")
        with wake.connection(self.path, True) as db:
            meta = dict(api_session="s", autonomous=True, source="autonomous_wake", autonomous_wake_run_id="sent")
            mid = db.execute("INSERT INTO messages(ts,direction,kind,text,meta) VALUES (?,'out','reply',?,?)",
                             (datetime.now(UTC).isoformat(), native.HELLO, json.dumps(meta))).lastrowid
        await self.run_wake("after-sent")
        prompt = str(self.model.await_args.args[0])
        self.assertEqual(prompt.count(native.HELLO), 1)
        self.assertIn("我主动发出的原话", prompt)
        self.assertNotIn(native.HELLO, str(self.bridge.await_args_list))
        await self.say("回来啦")
        await self.say("上次醒来你说了什么？")
        self.assertIn(native.HELLO, str(self.calls[-1]))
        with wake.connection(self.path, True) as db:
            db.execute("UPDATE messages SET meta=json_set(meta,'$.web_deleted',1) WHERE id=?", (mid,))
        await self.say("再说呢")
        self.assertNotIn(native.HELLO, str(self.calls[-1]))

    async def test_local_recall_returns_to_chat_and_next_wake_only_after_confirmed_actions(self):
        from backend import web_nest
        web_nest.save(self.path,dict(op="giving",value=True,rev=0))
        await self.say("去看星星")
        self.response = native.QUIET
        self.ack["duplicate"] = True
        await self.run_wake("duplicate-note")
        self.ack.pop("duplicate")
        self.assertFalse(web_nest.read(self.path,"note","")["items"])
        await self.run_wake("actual-note")
        self.assertNotIn("我最近的自唤醒记录",str(self.model.await_args))
        self.response = QUIET
        await self.run_wake("later")
        prompt = str(self.model.await_args.args[0])
        self.assertIn("在信箱留了纸条",prompt)
        self.assertNotIn(native.NOTE,prompt)
        self.assertNotIn("not shared",prompt)
        await self.say("隔壁",sid="other")
        self.assertNotIn("在信箱留了纸条",str(self.calls[-1]))
        await self.say("你刚才醒来做了什么")
        self.assertIn("在信箱留了纸条",str(self.calls[-1]))
        self.assertNotIn(native.NOTE,str(self.calls[-1]))
        self.assertNotIn("在信箱留了纸条",str(self.events)+str(self.bridge.await_args_list))
        note,=web_nest.read(self.path,"note","")["items"]
        web_nest.save(self.path,dict(op="delete",id=note["id"],rev=note["rev"]))
        await self.say("又来啦")
        self.assertNotIn("在信箱留了纸条",str(self.calls[-1]))

    async def test_target_and_privacy_boundary(self):
        switch(self.path)
        msg = await self.say("蓝色花瓶")
        t = attention.offer(self.path, "s", "api", last=msg["id"])
        attention.arm_delivery(t, "stale")
        wake.settings(self.path, {"mode": "paused", "sid": "", "rev": 0})
        self.assertFalse(attention.current(t))
        with wake.connection(self.path) as db:
            self.assertFalse(attention.delivery_valid(db, "s", "stale"))
        wake.settings(self.path, {"mode": "api", "sid": "", "rev": 1})
        with wake.connection(self.path, True) as db:
            db.execute("UPDATE messages SET meta=json_set(meta,'$.private',1) WHERE id=?", (t.mid,))
        ctx = compat._canonical_context()
        self.assertFalse(ctx["has_user_context"])
        self.assertNotIn("蓝色花瓶", str(ctx))

    async def test_restart_event_and_private_schedule(self):
        switch(self.path)
        self.reply = lambda p: frame(p, dict(**UPDATE, after=10))
        await self.say("今晚去看展")
        path = self.path.with_suffix(".clock")
        state = worker.sinus_wake.WakeStateStore(path)
        now = datetime.now(UTC)
        state.schedule_wakeup(120, "本轮已结束。", min_minutes=2, max_minutes=240, now=now)
        restored = worker.sinus_wake.WakeStateStore(path).load()
        self.assertNotIn(NOTE, path.read_text())
        self.assertFalse(worker.sinus_wake.is_due(restored, now=now))
        self.assertFalse(worker._event_due(restored, self.cfg, now))
        later = datetime.fromtimestamp(now.timestamp() + 601, UTC)
        self.assertTrue(worker._event_due(restored, self.cfg, later))
        self.assertFalse(worker._event_due(restored, self.cfg, later))
        self.assertFalse(worker.sinus_wake.is_due(restored, now=later))

    async def test_api_forced_contact_respects_cooldown(self):
        switch(self.path)
        await self.say("展览在二楼")

        async def bridge(client, cfg, body):
            if body["op"] == "prepare":
                return {
                    "ok": True,
                    "status": "ready",
                    "contact_cooldown_remaining_seconds": 20,
                    "memories": [
                        {"category": "wake_contact_state", "content": "连续自主 Wake 选择 silent = 2"}
                    ],
                }
            return {"ok": True}

        self.bridge.side_effect = bridge
        self.model.side_effect = [(json.dumps(QUIET), "test"), (json.dumps(native.MESSAGE), "test")]
        with patch.object(compat, "_original_delivery_bridge", new_callable=AsyncMock) as delivery:
            await self.run_wake("cooldown")
            delivery.assert_not_called()
        self.assertEqual(self.model.await_count, 2)
        self.assertEqual(self.bridge.await_args.args[2]["op"], "fail")
        self.store.schedule_fallback.assert_called_once()

    async def test_no_implicit_reopening_or_stale_save(self):
        switch(self.path)
        fixture.enabled(self.path)
        msg = await self.say("一块玻璃")
        t = attention.offer(self.path, "s", "api", last=msg["id"])
        self.assertTrue(t.keep)
        self.q("toggle", sid="s", enabled=False, rev=1)
        with self.assertRaises(ValueError):
            t.commit({"keep": KEEP})
        self.assertEqual(self.q("list", cursor="")["items"], [])
        switch(self.path, False, 1)
        switch(self.path, True, 2)
        self.assertFalse(attention.current(t))

    def test_contract_and_stream(self):
        for invalid in [
            {"slot": True, "note": "a"},
            {"slot": 2, "scene": ""},
            {"slot": 4, "note": "x"},
            {"slot": 2, "ttl": 1441, "note": "a"},
            {"slot": 2, "end": True, "note": "a"},
            {"slot": 1, "note": "<gt-private>"},
        ]:
            with self.assertRaises(ValueError):
                attention.change(invalid)
        for sample in (
            '<gt-wake>{"gt_wake":"xyz","note":"HIDDEN"}</gt-wake>',
            '{"gt_wake":"xyz","note":"HIDDEN"}',
        ):
            for i in range(len(sample)):
                self.assertNotIn("HIDDEN", private_inline.project("ok\n" + sample[:i], live=True)[0])
            self.assertEqual(private_inline.project("ok\n" + sample)[0], "ok")


class Codex(unittest.IsolatedAsyncioTestCase):
    setUp = native.TestWake.setUp
    native_fixture = native.TestWake.native_fixture
    start_web_chat = native.TestWake.start_web_chat
    select = native.TestWake.select
    run_wake = native.TestWake.run_wake
    outgoing = native.TestWake.outgoing
    bridge_op = native.TestWake.bridge_op

    async def start_companion(self, sid, respond):
        def scripted(request, n, reply):
            reply = respond(request, n, reply)
            prompt = str(request["input"])
            if "发给你的留言" in prompt and "ONLY-ADDRESSED" in prompt:
                reply["content"][0]["text"] = "那片光还在。"
            elif "<gt-wake>" in prompt and self.next_change:
                reply["content"][0]["text"] = frame(prompt, self.next_change)
            return reply

        return await native.TestWake.start_companion(self, sid, scripted)

    async def asyncSetUp(self):
        self.next_change = None
        await native.TestWake.asyncSetUp(self)
        switch(self.relay)

    async def test_isolated_continuity_and_mandatory_third(self):
        self.next_change = UPDATE
        await self.send("我去看个展")
        self.assertIn("gt-wake", str(self.requests[-1]))
        self.assertNotIn(NOTE, str(self.runtime.progress.turns))
        self.output = dict(QUIET, update={"slot": 1, "note": "继续想那片光"})
        await self.run_wake("first-quiet")
        self.assertIn("这段时间是你的", str(self.requests[-1]))
        self.assertIn(NOTE, str(self.requests[-1]))
        self.assertNotIn("OTHER-", str(self.requests[-1]))
        self.assertNotIn("上轮保持安静", str(self.requests[-1]))
        self.assertNotIn("继续想那片光", str(self.bridge.await_args_list) + str(self.store.mock_calls))
        self.store.schedule_wakeup.assert_called_once()
        self.prepared["memories"] = [
            {"category": "wake_contact_state", "content": "连续自主 Wake 选择 silent = 2"}
        ]
        self.output = dict(native.MESSAGE, update={"slot": 1, "end": True})
        self.prepared["contact_cooldown_remaining_seconds"] = 10
        await self.run_wake("cooldown")
        self.assertIn("继续想那片光", str(self.requests[-1]))
        self.assertIn("不能再选择", str(self.requests[-1]))
        self.assertNotIn("继续睡觉", str(self.requests[-1]))
        self.delivery.assert_not_called()
        self.prepared["contact_cooldown_remaining_seconds"] = 0
        await self.run_wake("third")
        self.assertIn("继续想那片光", str(self.requests[-1]))
        self.delivery.assert_called_once()
        self.assertEqual(len(self.outgoing()), 1)
        self.next_change = None
        await self.send("回来了")
        self.assertNotIn("继续想那片光", str(self.requests[-1]))
        self.assertNotIn("gt-wake", str(self.outgoing()))

    async def test_open_only_addressed_and_keep_once(self):
        fixture.enabled(self.relay, native.SID)
        self.output = dict(QUIET, keep=KEEP)
        await self.run_wake("native-keep")
        self.assertIn("珍藏最近一次对话", str(self.requests[-1]))
        (row,) = b.owner(self.relay, {"op": "list", "cursor": ""})["items"]
        bid = row["id"]
        item = b.owner(self.relay, {"op": "open", "id": bid})["item"]

        def comment(item, body, share):
            return b.owner(
                self.relay,
                {"op": "comment", "id": bid, "rev": item["rev"], "text": body, "share": share, "parent": ""},
            )["item"]

        item = comment(item, "ONLY-HERE", False)
        item = comment(item, "ONLY-ADDRESSED", True)
        self.output = dict(QUIET, open_bubble=True)
        await self.run_wake("native-invitation")
        self.assertNotIn("ONLY-ADDRESSED", str(self.requests[:-1]))
        self.assertIn("ONLY-ADDRESSED", str(self.requests[-1]))
        self.assertNotIn("ONLY-HERE", str(self.requests))
        self.assertNotIn("ONLY-ADDRESSED", str(self.bridge.mock_calls))
        result = b.owner(self.relay, {"op": "open", "id": bid})["item"]
        self.assertEqual(result["comments"][-1]["text"], "那片光还在。")
        self.assertFalse(self.outgoing())
        self.api.assert_not_called()
