"""Wake a local Codex app-server against a loopback-only scripted provider."""

import asyncio
import json
import os
import sqlite3
import unittest
from contextlib import closing
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from fastapi import FastAPI, HTTPException

from backend import codex_generation_store as store
from backend import codex_wake as wake
from backend import web_message_versions as versions
from backend import web_nest as nest
from backend.tests import test_private_inline as inline
from backend.tests.test_autonomous_wake_canonical_relay import compat
from backend.web_session_provider_authority import WebSessionProviderAuthority

worker = compat.worker
SID = "codex-fork-" + "a" * 32
TOKEN = "local-credential-for-a-loopback-test-only"
RUN = "sinus-v1-codex-test"
HELLO = "我刚想到，你上次没说完的那页，后来读完了吗？"
NOTE = "这句话我想先留在信箱。"
MESSAGE = {"action": "message", "message": HELLO, "did": "召回本会话", "next_wakeup_minutes": 18}
QUIET = {
    "action": "silent",
    "did": "保持安静",
    "next_wakeup_minutes": 27,
    "gift": {"tag": "纸条", "text": NOTE},
}


class TestWake(unittest.IsolatedAsyncioTestCase):
    setUp = inline.NativeTests.setUp
    native_fixture = inline.NativeTests.native_fixture
    start_web_chat = inline.NativeTests.start_web_chat
    start_companion = inline.NativeTests.start_companion

    async def asyncSetUp(self):
        self.cfg = self.root / "loop.json"
        self.cfg.write_text(
            json.dumps(
                {"sessions": [{"id": SID, "provider": "codex"}, {"id": "normal", "provider": "api"}]}
            )
        )
        self.enterContext(
            patch.dict(
                os.environ,
                CODEX_GENERATION_ENABLED="true",
                CODEX_GENERATION_DB=str(self.db),
                LOOP_CONFIG=str(self.cfg),
                RELAY_DB=str(self.relay),
                LOOP_PORT="3020",
                RELAY_PORT="8000",
                API_LOOP_INTERNAL_TOKEN=TOKEN,
                AUTONOMOUS_WAKE_ENABLED="true",
                AUTONOMOUS_WAKE_TOKEN=TOKEN,
                AUTONOMOUS_WAKE_BRIDGE_URL="https://fixture.invalid/bridge",
            )
        )
        self.output = MESSAGE
        self.requests = []

        def respond(request, n, reply):
            self.requests.append(request)
            reply["phase"] = "final_answer"
            if "自主唤醒规则" in str(request["input"]):
                reply["content"][0]["text"] = json.dumps(self.output, ensure_ascii=False)
            elif '"gt_life"' in str(request["input"]):
                from backend.tests.test_web_life_time import answer, TEA
                reply["content"][0]["text"] = answer(str(request["input"]), [TEA])
            return reply

        self.foundation, self.observed, self.send = await self.start_companion(SID, respond)
        await self.send("上回我只读到了中间。")
        self.initial_pin = store.get_session(self.db, SID)
        self.runtime.worker_healthy = lambda: True
        self.runtime.wake_slot = asyncio.Lock()
        self.authority = SimpleNamespace(provider_for_session=lambda sid: "codex" if sid == SID else "api")
        self.app = FastAPI()

        def check_header(request, name):
            if request.headers.get(name) != TOKEN:
                raise HTTPException(401)

        self.relay_app = SimpleNamespace(
            app=self.app,
            DB_PATH=self.relay,
            API_LOOP_INTERNAL_TOKEN=TOKEN,
            check_auth=lambda r: check_header(r, "authorization"),
            broadcast=AsyncMock(),
            app_subs=set(),
            push_to_all=AsyncMock(),
            notification_from_message=lambda m: {"id": m["id"]},
            app_payload=lambda m: m,
        )
        legacy = SimpleNamespace(check_internal_auth=lambda r: check_header(r, "x-api-loop-internal-token"))
        wake.install_relay(self.relay_app)
        wake.install_loop(self.app, legacy, SimpleNamespace(session_authority=self.authority), self.runtime)
        self.http = await self.enterAsyncContext(
            httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://127.0.0.1")
        )
        self.api = self.enterContext(
            patch.object(worker, "_invoke_model", new=AsyncMock(side_effect=AssertionError("API fallback")))
        )
        self.enterContext(patch.object(worker, "_bridge", compat._canonical_delivery_bridge))
        self.bridge = self.enterContext(
            patch.object(compat, "_original_bridge", AsyncMock(side_effect=self.bridge_op))
        )
        self.delivery = self.enterContext(
            patch.object(
                compat,
                "_original_delivery_bridge",
                AsyncMock(return_value={"ok": True, "status": "delivered"}),
            )
        )
        self.prepared = {
            "ok": True,
            "status": "ready",
            "recent_messages": [{"role": "user", "content": "OTHER-WINDOW"}],
            "memories": [{"category": "other", "content": "OTHER-MEMORY"}],
        }
        self.store = MagicMock()
        self.store.schedule_fallback.return_value.consecutive_fallbacks = 1
        self.config = worker.load_config()
        self.select()

    def select(self, mode="codex", sid=SID, rev=0):
        return wake.settings(self.relay, {"mode": mode, "sid": sid, "rev": rev})

    async def bridge_op(self, client, config, body):
        if body["op"] == "prepare":
            return self.prepared.copy()
        return {"status": body["op"], "ok": True}

    async def run_wake(self, run_id=RUN):
        with patch.object(worker.sinus_wake, "wake_run_id", return_value=run_id):
            await worker.run_once(
                self.http,
                self.config,
                self.store,
                worker.sinus_wake.WakeState(did="OTHER-PROVIDER-HISTORY"),
                datetime.now(UTC),
            )
        self.api.assert_not_called()

    def outgoing(self):
        with closing(sqlite3.connect(self.relay)) as db:
            return db.execute(
                "SELECT text,meta FROM messages WHERE json_extract(meta,'$.autonomous')=1"
            ).fetchall()

    async def select_regeneration(self):
        # The fixture already has a pinned original and a live second native thread.
        authority = WebSessionProviderAuthority(self.legacy)
        with wake.connection(self.relay, True) as db:
            db.execute("""UPDATE messages SET meta=json_set(meta,'$.channel','web','$.source','relay')
                          WHERE id IN (1,3,5)""")
            db.execute("UPDATE messages SET text=? WHERE id=3", ("上回我只读到了中间。",))
        edge = versions.prepare(authority, "source", dict(
            request_id="a" * 32, message_id=4, mode="regenerate"
        ), relay_db=self.relay)
        self.assertEqual(edge["version_id"], SID)
        self.legacy.cfg["sessions"].append({"id": SID, "provider": "codex"})
        self.cfg.write_text(json.dumps(self.legacy.cfg))
        self.select(sid="source", rev=1)
        versions.finish(authority, SID, relay_db=self.relay, select=True)
        # The first question on SID is the automatic resubmission, then a real follow-up.
        self.assertEqual(wake.target(self.relay)["sid"], "source")
        await self.send("这是昨晚在新版本发的。")
        self.assertEqual(wake.target(self.relay)["sid"], SID)
        return authority

    def send_on_original(self):
        with wake.connection(self.relay, True) as db:
            db.execute("INSERT INTO messages(ts,direction,kind,text,meta) VALUES(?,'in','user',?,?)",
                       (store.now_iso(), "回到原版继续聊。", json.dumps(
                           dict(api_session="source", channel="web", source="relay", user="human"))))
        self.assertEqual(wake.target(self.relay)["sid"], "source")

    async def test_search_keeps_wake_on_last_send_and_preserves_both_histories(self):
        authority = await self.select_regeneration()
        versions.select_version(authority, "source", {"version_id": "source"}, relay_db=self.relay)
        self.assertEqual(wake.settings(self.relay)["target"]["sid"], "source")
        self.assertEqual(wake.target(self.relay)["sid"], SID)
        with wake.connection(self.relay) as db:
            before = db.execute("SELECT * FROM messages ORDER BY id").fetchall()
        await self.run_wake()
        self.assertIn("这是昨晚在新版本发的", str(self.requests[-1]))
        self.assertNotIn("later", str(self.requests[-1]["input"]))
        ((text, raw),) = self.outgoing()
        self.assertEqual((text, json.loads(raw)["api_session"]), (HELLO, SID))
        self.assertEqual(versions.public_state(authority, relay_db=self.relay)["selections"],
                         [{"root_id": "source", "version_id": "source"}])
        for sid in ("source", SID):
            versions.select_version(authority, "source", {"version_id": sid}, relay_db=self.relay)
            self.assertEqual(wake.target(self.relay)["sid"], SID)
        with wake.connection(self.relay) as db:
            after = db.execute("SELECT * FROM messages ORDER BY id").fetchall()
        self.assertEqual(after[:-1], before)
        self.assertEqual(after[-1]["text"], HELLO)
        await self.send("还没读完。")
        self.assertIn(HELLO, str(self.requests[-1]["input"]))

    async def test_only_a_send_on_another_version_interrupts_native_generation(self):
        authority = await self.select_regeneration()
        cancelled = asyncio.Event()

        async def hold(*args, **kwargs):
            versions.select_version(authority, "source", {"version_id": "source"}, relay_db=self.relay)
            self.assertEqual(wake.target(self.relay)["sid"], SID)
            self.send_on_original()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        with patch("backend.web_codex_rewrite.generate", side_effect=hold):
            await asyncio.wait_for(self.run_wake(), 5)
        self.assertTrue(cancelled.is_set())
        self.assertFalse(self.runtime.wake_slot.locked())
        self.delivery.assert_not_called()
        self.assertEqual(self.outgoing(), [])

    async def test_send_on_other_version_after_decision_blocks_the_final_write(self):
        authority = await self.select_regeneration()
        prepared = await compat._canonical_delivery_bridge(
            self.http, self.config, {"op": "prepare", "run_id": RUN}
        )
        decision, model = await worker._decide(prepared, self.config, worker.sinus_wake.WakeState())
        versions.select_version(authority, "source", {"version_id": "source"}, relay_db=self.relay)
        wake.ready_to_send(self.relay, compat._native[RUN], model, decision.message)
        self.send_on_original()
        body = dict(message=decision.message, model=model, run_id=RUN)
        with self.assertRaisesRegex(RuntimeError, "active_session_changed"):
            await compat._canonical_delivery_bridge(self.http, self.config, dict(body, op="deliver"))
        for sid in (SID, "source"):
            r = await self.http.post("/internal/autonomous-wake/codex/out",
                                    json=dict(body, api_session=sid), headers={"x-internal-token": TOKEN})
            self.assertEqual(r.status_code, 409)
        self.assertEqual(self.outgoing(), [])
        self.delivery.assert_not_called()

    async def test_send_on_another_version_revokes_a_pending_inbox_note(self):
        authority = await self.select_regeneration()
        nest.save(self.relay, {"op": "giving", "rev": 0, "value": True})
        prepared = await compat._canonical_delivery_bridge(
            self.http, self.config, {"op": "prepare", "run_id": RUN}
        )
        try:
            ticket = wake.web_nest_gifts.offer(
                self.relay, SID, run_id=RUN, last_event=compat._native[RUN]["last"]
            )
            self.assertIsNotNone(ticket)
            versions.select_version(authority, "source", {"version_id": "source"}, relay_db=self.relay)
            self.send_on_original()
            self.assertFalse(wake.web_nest_gifts.commit(ticket, QUIET["gift"]))
            with self.assertRaises(ValueError):
                prepared["_nest_save"](QUIET["gift"])
            self.assertEqual(nest.read(self.relay, "note", "")["items"], [])
        finally:
            compat._clear_run(RUN)

    async def test_unrelated_window_and_stale_view_cannot_redirect_wake(self):
        await self.select_regeneration()
        with wake.connection(self.relay, True) as db:
            db.execute("UPDATE web_version_selections SET version_id='normal' WHERE root_id='source'")
            db.execute("INSERT INTO messages(ts,direction,kind,text,meta) VALUES(?,'in','user',?,?)",
                       (store.now_iso(), "OTHER-WINDOW", json.dumps(
                           dict(api_session="normal", channel="web", source="relay"))))
        await self.run_wake()
        ((_, raw),) = self.outgoing()
        self.assertEqual(json.loads(raw)["api_session"], SID)
        self.assertNotIn("OTHER-WINDOW", str(self.requests[-1]))
        self.assertEqual(self.select("paused", "", 2)["target"]["mode"], "paused")

    async def test_life_time_reaches_native_wake_without_rescheduling(self):
        from backend.tests.test_web_life_time import settings, EDIT
        settings(self.relay, "life", sid=SID)
        settings(self.relay, "editing", sid=SID)
        await self.send("我去泡茶", time_sense=dict(rev=2, **EDIT))
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.outgoing(), [])
        await self.run_wake()
        self.assertEqual(len(self.requests), 3)
        self.assertIn("未到估时", str(self.requests[-1]))
        self.assertNotIn("活跃编辑", str(self.requests[-1]))
        self.assertNotIn("gt_life", str(self.requests[-1]))
        self.assertEqual(len(self.outgoing()), 1)
        self.assertNotIn("未到估时", str(self.outgoing()))

    async def test_continuation_only_reaches_selected_wake_and_is_consumed(self):
        from backend import chat_choices as choices
        with wake.connection(self.relay, True) as db:
            v = choices.state(db, SID)
            latest = db.execute("SELECT max(id) FROM messages WHERE json_extract(meta,'$.api_session')=?", (SID,)).fetchone()[0]
            v.update(follow=True, anchor=latest)
            choices.store(db, SID, v)
        await self.run_wake()
        self.assertEqual(len(self.outgoing()), 1)
        self.assertIn("续话标记", str(self.requests[1]))
        self.assertFalse(choices.settings(self.relay, dict(sid=SID, op="get"))["pending"])
        self.assertNotIn("续话标记", str(self.outgoing()))

    async def test_native_delivery_real_app_server_and_dedup(self):
        await self.run_wake()
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.request_models[0], self.request_models[1])
        self.assertEqual(self.initial_pin, store.get_session(self.db, SID))
        self.assertIn("上回我只读到了中间", str(self.requests[1]))
        self.assertNotIn("OTHER-", str(self.requests[1]))
        self.assertNotIn("first", str(self.observed[1]))
        ((text, raw),) = self.outgoing()
        self.assertEqual(text, HELLO)
        self.assertEqual(json.loads(raw)["wake_provider"], "codex")
        self.assertEqual(json.loads(raw)["api_session"], SID)
        self.assertEqual(self.store.schedule_wakeup.call_args.args[0], 18)
        self.relay_app.push_to_all.assert_awaited_once()
        self.relay_app.broadcast.assert_awaited_once()
        reply = {"api_session": SID, "run_id": RUN, "message": HELLO, "model": self.initial_pin["model"]}
        r = await self.http.post(
            "/internal/autonomous-wake/codex/out", json=reply, headers={"x-internal-token": TOKEN}
        )
        self.assertTrue(r.json()["duplicate"])
        await self.run_wake()
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(len(self.outgoing()), 1)
        self.delivery.assert_awaited_once()
        self.relay_app.broadcast.assert_awaited_once()
        await self.send("还没读完。")
        self.assertIn(HELLO, str(self.requests[-1]["input"]))
        self.assertNotIn("next_wakeup_minutes", str(self.requests[-1]))
        self.assertNotIn("召回本会话", str(self.requests[-1]))
        from backend import web_codex_fork

        with wake.connection(self.relay, True) as db:
            db.execute("CREATE TABLE IF NOT EXISTS web_codex_fork_turns(message_id INTEGER,turn_id TEXT)")
            rows = db.execute(
                "SELECT * FROM messages WHERE kind IN ('user','reply') AND json_extract(meta,'$.api_session')=? ORDER BY id",
                (SID,),
            ).fetchall()
            bindings, _ = web_codex_fork.prefix_bindings(db, self.db, SID, rows)
            self.assertEqual(len(rows), 5)
            self.assertEqual(len(list(web_codex_fork.history_units(rows, bindings))), 2)

    async def test_wake_and_later_native_turns_see_verified_speech(self):
        nest.save(self.relay, {"op":"giving","rev":0,"value":True})
        await self.run_wake()
        self.output = QUIET
        await self.run_wake("after-message")
        ctx = str(self.requests[-1]["input"])
        self.assertIn("我最近的自唤醒记录",ctx)
        self.assertEqual(ctx.count(HELLO),1)
        await self.send("回来啦")
        await self.send("醒来时发的那句是什么？")
        ctx = str(self.requests[-1]["input"])
        self.assertIn("我主动发出的原话",ctx)
        self.assertIn(HELLO,ctx)
        self.assertIn("在信箱留了纸条",ctx)
        for secret in (NOTE,"OTHER-PROVIDER-HISTORY","召回本会话","next_wakeup_minutes"):
            self.assertNotIn(secret,ctx)
        self.assertEqual(len(self.outgoing()),1)
        self.relay_app.push_to_all.assert_awaited_once()

    async def test_pause_interrupts_generation_and_releases_slot(self):
        cancelled = asyncio.Event()

        async def hold(*args, **kwargs):
            self.select("paused", "", 1)
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        with patch("backend.web_codex_rewrite.generate", side_effect=hold):
            await asyncio.wait_for(self.run_wake(), 5)
        self.assertTrue(cancelled.is_set())
        self.assertFalse(self.runtime.wake_slot.locked())
        self.delivery.assert_not_called()
        await self.send("我回来了")
        self.assertNotIn(HELLO, str(self.requests[-1]["input"]))

    async def test_unverified_or_modified_delivery_is_rejected(self):
        headers = {"x-internal-token": TOKEN}
        for field in ("message", "api_session", "model"):
            p = await compat._canonical_delivery_bridge(
                self.http, self.config, {"op": "prepare", "run_id": field}
            )
            d, model = await worker._decide(p, self.config, worker.sinus_wake.WakeState())
            data = {"api_session": SID, "run_id": field, "message": d.message, "model": model}
            data[field] = "changed"
            r = await self.http.post("/internal/autonomous-wake/codex/out", json=data, headers=headers)
            self.assertEqual(r.status_code, 409)
            compat._clear_run(field)
        self.delivery.return_value = {"ok": True, "status": "delivered", "duplicate": True}
        await self.run_wake()
        self.assertEqual(self.outgoing(), [])
        self.relay_app.broadcast.assert_not_called()
        self.relay_app.push_to_all.assert_not_called()

    async def test_silent_gift_is_local_and_optional(self):
        authority = await self.select_regeneration()
        versions.select_version(authority, "source", {"version_id": "source"}, relay_db=self.relay)
        nest.save(self.relay, {"op": "giving", "rev": 0, "value": True})
        self.output = QUIET
        await self.run_wake()
        self.assertEqual(self.outgoing(), [])
        self.delivery.assert_not_called()
        self.relay_app.broadcast.assert_not_called()
        self.relay_app.push_to_all.assert_not_called()
        self.assertNotIn(NOTE, str(self.bridge.call_args_list))
        self.assertEqual(self.store.schedule_wakeup.call_args.args[0], 27)
        (letter,) = nest.read(self.relay, "note", "")["items"]
        self.assertEqual(letter["text"], "")
        self.assertEqual(letter["source"]["sessionId"], SID)
        self.assertEqual(letter["source"]["conversationId"], "source")
        self.assertEqual(
            nest.save(self.relay, {"op": "view", "rev": 1, "id": letter["id"]})["item"]["text"], NOTE
        )
        await self.send("晚安。")
        self.assertNotIn(NOTE, str(self.requests[-1]))

    async def test_unauthorized_cannot_spoof_choose_or_generate(self):
        for uri in ("/app/nest/wake", "/loop/autonomous-wake/codex", "/internal/autonomous-wake/codex/out"):
            self.assertEqual((await self.http.post(uri, json={})).status_code, 401)
        hdr = {"authorization": TOKEN}
        for v in (
            {"mode": "codex", "sid": "normal", "rev": 1},
            {"mode": "paused", "sid": "", "rev": 0},
            {"mode": "codex", "sid": "missing", "rev": 1},
            {"mode": "paused", "sid": "", "rev": 1, "enabled": True},
        ):
            r = await self.http.post("/app/nest/wake", json=v, headers=hdr)
            self.assertEqual(r.status_code, 409 if "enabled" not in v else 400)
        resp = await self.http.get("/app/nest/wake", headers=hdr)
        self.assertIn("no-store", resp.headers["cache-control"])
        self.assertEqual(resp.json()["target"], {"mode": "codex", "sid": SID, "rev": 1})
        self.assertEqual(
            (
                await self.http.post(
                    "/internal/autonomous-wake/codex/out",
                    json={"api_session": SID, "message": HELLO, "run_id": "other", "model": "fixture"},
                    headers={"x-internal-token": TOKEN},
                )
            ).status_code,
            409,
        )
        self.select("paused", "", 1)
        await self.run_wake()
        self.bridge.assert_not_called()
        self.assertEqual(self.select("api", "", 2)["target"], {"mode": "api", "sid": "", "rev": 3})
        self.assertEqual(len(self.requests), 1)

    async def test_disabled_retired_and_busy_do_not_use_api(self):
        with patch.dict(os.environ, AUTONOMOUS_WAKE_ENABLED="false"):
            self.assertFalse(wake.settings(self.relay)["enabled"])
            await self.run_wake("disabled")
        async with self.runtime.wake_slot:
            await self.run_wake("busy")
        self.prepared["min_contact_idle_seconds"] = 300
        await self.run_wake("too-soon")
        self.prepared["min_contact_idle_seconds"] = 0
        store.retire_session(self.db, api_session=SID)
        await self.run_wake("retired")
        self.assertEqual(self.outgoing(), [])
        self.assertEqual(len(self.requests), 1)
        self.delivery.assert_not_called()

    async def test_pause_and_new_input_invalidate_inflight_decision(self):
        for trigger in ("paused", "arrival"):
            p = await compat._canonical_delivery_bridge(
                self.http, self.config, {"op": "prepare", "run_id": trigger}
            )
            decision, model = await worker._decide(p, self.config, worker.sinus_wake.WakeState())
            if trigger == "paused":
                self.select("paused", "", 1)
                self.select("codex", SID, 2)
            else:
                await self.send("我回来了")
            with self.assertRaises(RuntimeError):
                await compat._canonical_delivery_bridge(
                    self.http,
                    self.config,
                    {"op": "deliver", "run_id": trigger, "message": decision.message, "model": model},
                )
        self.assertEqual(self.outgoing(), [])
        self.delivery.assert_not_called()

    async def test_native_failure_and_contact_rules_never_retry_on_api(self):
        with patch("backend.web_codex_rewrite.generate", new=AsyncMock(side_effect=TimeoutError)) as native:
            await self.run_wake("timeout")
            await self.run_wake("timeout")
            native.assert_awaited_once()
        self.output = QUIET
        nest.save(self.relay, {"op": "giving", "rev": 0, "value": True})
        self.prepared["memories"] = [
            {"category": "wake_contact_state", "content": "连续自主 Wake 选择 silent = 2"}
        ]
        await self.run_wake("must-contact")
        self.delivery.assert_not_called()
        self.assertEqual(nest.read(self.relay, "note", "")["items"], [])
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.outgoing(), [])
