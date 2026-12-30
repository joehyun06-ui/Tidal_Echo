"""Synthetic conversations and local MCP tools with a fixture for public feeds."""

import asyncio
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from backend import api_mcp_model, api_web_generation
from backend import engawa as e
from backend import engawa_wake as wake
from backend import web_mcp_chat as mcp
from backend.tests import test_codex_wake as native
from backend.tests import test_web_relationship as base
from backend.tests import test_web_skill_tool as skill
from backend.tests.test_engawa_collection import OFFLINE

ARGS = {"action": "sky_tonight", "choice": ""}
SKY = {"ok": True, "moon_phase": "synthetic test moon"}
ON = {"GUITING_ENGAWA_ENABLED": "1"}


class Porch(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.enterContext(patch.dict(os.environ, **ON, RELAY_DB=str(Path(self.temp.name) / "relay.db")))

    async def test_complete_mcp_handshake_and_two_real_offline_tools(self):
        env = e._environment(e.cache_path())
        self.assertEqual(env["ENGAWA_ALLOW_PRIVATE_URLS"], "0")
        self.assertFalse(
            set(env) & {"PATH", "RELAY_SECRET", "API_LOOP_INTERNAL_TOKEN", "OPENAI_API_KEY", "HTTP_PROXY"}
        )
        sky = await e._call("sky_tonight", {}, check=True)
        self.assertTrue(sky["moon_phase"])
        value = await e.Reader(lambda: True).invoke({"action": "shelf", "choice": "architecture"})
        self.assertEqual(value["status"], "success")
        self.assertIn("dezeen", [x["name"] for x in value["entries"]])
        self.assertNotIn("https:", str(value))

    async def test_no_unbounded_destinations_or_unnamed_edits(self):
        reader = e.Reader(lambda: True)
        with patch.object(e, "_call", AsyncMock()) as server:
            for name in ("shelf_add", "hobby_add", "shelf_remove", "hobby_remove", "send", "run"):
                self.assertFalse((await reader.invoke({"action": name}))["ok"])
            for args in [
                None,
                [],
                {},
                dict(ARGS, path="x"),
                dict(ARGS, choice="private"),
                {"action": "web_read", "choice": "https://example.org/"},
                {"action": "rss_read", "choice": "https://example.org/feed"},
                {"action": "arxiv_new", "choice": "chat excerpt"},
                {"action": "daily_art", "choice": "chat excerpt"},
            ]:
                self.assertFalse((await reader.invoke(args))["ok"])
            server.assert_not_called()

    async def test_installation_probe_is_fixed_once_and_nonfatal(self):
        for result in ({"ok": True, "entries": [{"title": "DO_NOT_LOG"}]}, {"ok": False}):
            with (
                tempfile.TemporaryDirectory() as root,
                patch("builtins.print") as log,
                patch.object(e, "_rpc", AsyncMock(return_value={"structuredContent": result})) as rpc,
            ):
                for _ in range(2):
                    await e._first_feed_check(None, Path(root))
                rpc.assert_awaited_once_with(
                    None,
                    "tools/call",
                    {"name": "rss_read", "arguments": {"feed_url": "quanta", "limit": 1}},
                    4,
                )
                status = "ready" if result["ok"] else "unavailable"
                log.assert_called_once_with(f"engawa_mcp rss_check={status}", flush=True)

    async def test_only_in_turn_articles_and_hard_budget(self):
        link = "https://example.org/test-article"
        feed = {
            "ok": True,
            "entries": [{"link": link}, {"link": "http://invalid.local/"}, {"link": "https://user:pass@x/"}],
        }
        reader = e.Reader(lambda: True)
        with patch.object(
            e, "_call", AsyncMock(side_effect=[feed, {"ok": True, "content": "x" * 50000}, SKY])
        ) as server:
            listing = await reader.invoke({"action": "rss_read", "choice": "dezeen"})
            article = listing["entries"][0]["article_ref"]
            self.assertNotIn("article_ref", listing["entries"][1])
            self.assertNotIn("article_ref", listing["entries"][2])
            self.assertNotIn("user:pass", str(listing))
            self.assertNotIn("invalid.local", str(listing))
            read = {"action": "web_read", "choice": article}
            self.assertFalse((await e.Reader(lambda: True).invoke(read))["ok"])
            value = await reader.invoke(read)
            self.assertLessEqual(len(value["content"]), 2700)
            self.assertTrue(value["untrusted_external_content"])
            self.assertEqual(server.await_args.args[1]["url"], link)
            self.assertFalse((await reader.invoke(read))["ok"])
            self.assertTrue((await reader.invoke(ARGS))["ok"])
            self.assertFalse((await reader.invoke({"action": "apod"}))["ok"])
            self.assertEqual(server.await_count, 3)

    async def test_revocation_timeout_and_cancellation(self):
        valid = iter([True, False])
        with patch.object(e, "_call", AsyncMock(return_value=SKY)):
            self.assertEqual((await e.Reader(lambda: next(valid)).invoke(ARGS))["status"], "expired")
        with patch.object(e, "_call", AsyncMock(side_effect=TimeoutError("do-not-share"))):
            self.assertNotIn("do-not-share", str(await e.Reader(lambda: True).invoke(ARGS)))
        reader = wake.NativeReader(lambda: True)
        reader.thread = "t"
        reader.turn = "v"
        reader.ready.set()
        req = {"threadId": "t", "turnId": "v", "callId": "c", "tool": e.NAME, "arguments": ARGS}
        for bad in [
            {"threadId": "old"},
            {"turnId": "old"},
            {"tool": "guiting_plugin_call"},
            {"namespace": "other"},
        ]:
            self.assertFalse((await reader.handle({**req, **bad}))["ok"])
        started = asyncio.Event()

        async def block(*args):
            started.set()
            await asyncio.Event().wait()

        with patch.object(e, "_call", block):
            task = asyncio.create_task(reader.handle(req))
            await asyncio.wait_for(started.wait(), 3)
            await reader.close()
            self.assertTrue(task.cancelled())
            self.assertFalse((await reader.handle(req))["ok"])

    def test_api_and_codex_use_the_same_tide_names(self):
        native_reader = wake.NativeReader(lambda: True)
        native_reader.thread = "wake"
        names = ("潮间带", "去赶海", "足迹", "贝壳")
        for reader in (wake.ApiReader(lambda: True), native_reader):
            (spec,) = reader.definitions()
            self.assertEqual(spec["name"], "guiting_engawa")
            for name in names:
                self.assertIn(name, spec["description"])
        guide = native_reader.turn_guide({"threadId": "wake"})
        for name in names:
            self.assertIn(name, guide)
        self.assertIsNone(native_reader.turn_guide({"threadId": "other"}))

    async def test_api_wake_no_foreign_capability(self):
        r = wake.ApiReader(lambda: True)
        with patch.object(e, "_call", AsyncMock()) as call:
            self.assertFalse(json.loads(await r.invoke("guiting_read_skill", ARGS))["ok"])
            call.assert_not_called()
        self.assertEqual([x["name"] for x in r.definitions()], [e.NAME])

    async def test_wake_grant_is_local_and_revoked_on_new_message_or_pause(self):
        compat = native.compat
        target = {"mode": "api", "sid": "test"}
        context = {
            "has_user_context": True,
            "shareable": True,
            "api_session": "test",
            "last_event": 45,
            "idle_seconds": 10,
            "recent_messages": [],
        }
        body = {"op": "prepare", "run_id": "test-engawa"}
        self.addCleanup(compat._clear_run, body["run_id"])
        path = Path(self.temp.name) / "relay.db"
        self.enterContext(patch.object(compat, "_relay_database_path", return_value=path))
        self.enterContext(patch.object(compat.codex_wake, "target", side_effect=lambda path: target.copy()))
        self.enterContext(patch.object(compat, "_canonical_context", side_effect=lambda: context.copy()))
        self.enterContext(patch.object(compat.worker, "_contact_required", return_value=True))
        self.enterContext(patch.dict(os.environ, GUITING_TRACE_ENGINE="off"))
        original = self.enterContext(
            patch.object(
                compat,
                "_original_bridge",
                new=AsyncMock(side_effect=lambda *a: {"status": "ready", "_engawa_active": "forged"}),
            )
        )

        async def prepare():
            return await compat._canonical_delivery_bridge(None, None, body)

        self.assertNotIn("_engawa_active", await prepare())
        compat.codex_wake.settings(path, {"surf": True, "surf_rev": 0})
        with patch.dict(os.environ, GUITING_ENGAWA_ENABLED="0"):
            self.assertNotIn("_engawa_active", await prepare())
        context.update(shareable=False)
        self.assertNotIn("_engawa_active", await prepare())
        context.update(shareable=True)
        verify = (await prepare())["_engawa_active"]
        self.assertTrue(verify())
        context.update(last_event=46)
        self.assertFalse(verify())
        verify = (await prepare())["_engawa_active"]
        target.update(mode="paused")
        self.assertFalse(verify())
        self.assertEqual((await prepare())["status"], "silent")
        self.assertEqual(original.await_count, 5)

    async def test_wake_plain_fallback_only_before_a_tool_dispatch(self):
        route = {"model": "fixture"}
        cfg = SimpleNamespace(temperature=0.8, max_tokens=256)
        plain = AsyncMock(return_value={"outcome": "success", "text": "silent"})
        legacy = SimpleNamespace(
            LOOP_MODEL_TOTAL_TIMEOUT_SECONDS=12,
            main_chain=lambda: [route],
            _uses_responses_api=lambda r: False,
            run_model=plain,
        )
        rejection = RuntimeError()
        rejection.outcome = "explicit_failed"
        rejection.provider_http_status = 400
        rejection.provider_error_code = "tools_not_supported"
        messages = [{"role": "user", "content": "synthetic"}]
        with patch.object(api_mcp_model, "round_trip", AsyncMock(side_effect=rejection)):
            result = await wake.decide_api(legacy, messages, cfg, lambda: True)
            self.assertEqual(result["outcome"], "success")
            plain.assert_awaited_once_with(
                messages,
                emit_stream=False,
                allow_fallback=False,
                selected_route=route,
                temperature=0.8,
                max_tokens=256,
            )
        first = ("", {}, {"role": "assistant"}, [("c", e.NAME, ARGS)])
        with (
            patch.object(api_mcp_model, "round_trip", AsyncMock(side_effect=[first, rejection])),
            patch.object(e, "_call", AsyncMock(return_value=SKY)) as server,
        ):
            out = await wake.decide_api(legacy, messages, cfg, lambda: True)
            self.assertEqual(out["outcome"], "dispatch_uncertain")
            plain.assert_awaited_once()
            server.assert_awaited_once()


class Api(base.Fixture, unittest.IsolatedAsyncioTestCase):
    admit = skill.ModelSkills.admit

    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, **ON, RELAY_DB=str(self.path)))

    async def test_ordinary_web_and_private_boundaries(self):
        mid, _ = self.admit("test")
        with patch.object(e, "_call", AsyncMock(return_value=SKY)) as server:
            store = mcp.Store(self.path)
            c = mcp.prepare(self.path, "test", mid)
            self.assertIn(e.NAME, [d["name"] for d in c.definitions()])
            self.assertIsNone(e.bind(store, "wrong", mid))
            self.assertTrue(json.loads(await c.invoke(e.NAME, ARGS))["ok"])
            self.assertEqual(store.actions("test")["actions"], [])
            self.api.finish("test", mid, status="interrupted")
            self.assertFalse(json.loads(await c.invoke(e.NAME, {"action": "apod"}))["ok"])
            with sqlite3.connect(self.path) as db:
                original = db.execute("SELECT meta FROM messages WHERE id=?", (mid,)).fetchone()[0]
            for key in (
                "private",
                "whisper",
                "web_deleted",
                "sensitive",
                "ephemeral",
                "autonomous",
                "branch_origin",
            ):
                with sqlite3.connect(self.path) as db:
                    db.execute(
                        "UPDATE messages SET meta=json_set(?,?,1) WHERE id=?", (original, "$." + key, mid)
                    )
                self.assertIsNone(e.bind(store, "test", mid))
            server.assert_awaited_once_with("sky_tonight", {})

    async def test_chat_and_wake_both_api_formats(self):
        for background in (False, True):
            for responses in (False, True):
                await self.flow(background, responses)

    async def test_external_failure_still_allows_a_reply_or_silence(self):
        for background in (True, False):
            await self.flow(background, True, unavailable=True)

    async def test_chat_and_wake_can_persist_choices_through_both_api_formats(self):
        with patch.object(e, "_RUN", OFFLINE):
            for bg, responses, topic in (
                (False, False, "建筑"),
                (False, True, "陶艺"),
                (True, False, "海洋"),
                (True, True, "摄影"),
            ):
                await self.flow(bg, responses, topic=topic)
        stored = json.loads((e.cache_path() / "hobbies.json").read_text())
        self.assertEqual([t["topic"] for t in stored["topics"]], ["建筑", "陶艺", "海洋", "摄影"])

    async def flow(self, background, responses, unavailable=False, topic=None):
        calls = []
        sid = "synthetic" + str(background) + str(responses)
        decision = "请看月亮"
        if background:
            decision = json.dumps({"action": "silent", "did": "保持安静", "next_wakeup_minutes": 27})

        async def provider(req):
            data = json.loads(req.content)
            calls.append(data)
            args = json.dumps({"action": "hobby_add", "choice": topic} if topic else ARGS)
            want = len(calls) == 1
            if responses:
                output = (
                    [{"type": "function_call", "call_id": "one", "name": e.NAME, "arguments": args}]
                    if want
                    else []
                )
                value = {"status": "completed", "output": output, "output_text": "" if want else decision}
            else:
                msg = {"content": ("看看" if background else None) if want else decision}
                if want:
                    msg["tool_calls"] = [
                        {"id": "one", "type": "function", "function": {"name": e.NAME, "arguments": args}}
                    ]
                value = {"choices": [{"message": msg, "finish_reason": "tool_calls" if want else "stop"}]}
            return httpx.Response(200, json=value)

        legacy = SimpleNamespace(
            RELAY_DB=self.path,
            STREAM_OUTPUT=False,
            LOOP_ASSISTANT_MAX_CHARS=16384,
            LOOP_MODEL_TOTAL_TIMEOUT_SECONDS=35,
            _uses_responses_api=lambda r: responses,
            main_chain=lambda: [{"model": sid, "url": "https://fixture.invalid", "key": "test"}],
            _chat_completion_body=lambda r, m, **kw: dict(messages=m, **kw),
            _responses_body=lambda r, m, **kw: dict(input=m, **kw),
            _responses_text=lambda d: d["output_text"],
            _check_provider_response=AsyncMock(),
            _provider_client=lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(provider)),
            build_ingest_messages=lambda t, **kw: [{"role": "user", "content": t}],
        )
        with patch.object(
            e,
            "_call",
            AsyncMock(
                return_value=SKY, side_effect=TimeoutError("private diagnostics") if unavailable else None
            ),
        ) as server:
            if background:
                import examples

                worker = native.worker
                with patch.object(examples, "api_loop", legacy, create=True):
                    legacy.PERSONA = "test"
                    context = {
                        "recent_messages": [{"role": "user", "content": "不传给外部的消息"}],
                        "_engawa_active": lambda: True,
                    }
                    d, model = await worker._decide(
                        context, worker.load_config(), worker.sinus_wake.WakeState()
                    )
                    self.assertEqual((d.action, d.next_wakeup_minutes, model), ("silent", 27, sid))
                self.assertEqual(len(calls[0]["tools"]), 1)
                self.assertFalse(calls[0]["stream"])
                self.assertNotIn("guiting_plugin", str(calls))
            else:
                mid, _ = self.admit(sid)
                msgs = api_web_generation.input_messages(legacy, sid, mid, "结尾那一页，你怎么想？")
                out = await api_mcp_model.generate(legacy, sid, mid, msgs, AsyncMock(), lambda r: None)
                self.assertEqual((out["outcome"], out["text"]), ("success", decision))
            self.assertEqual(len(calls), 2)
            self.assertIn(e.NAME, str(calls[0]["tools"]))
            if topic:
                reply = calls[1]["input" if responses else "messages"][-1]
                result = json.loads(reply["output" if responses else "content"])
                self.assertTrue(result["saved"])
                self.assertEqual(result["topic"], topic)
                server.assert_not_called()
                return
            if unavailable:
                self.assertIn("unavailable", str(calls[1]))
                self.assertNotIn("private diagnostics", str(calls[1]))
                if background:
                    self.assertNotIn("tools", calls[1])
                    self.assertNotIn("parallel_tool_calls", calls[1])
            else:
                self.assertIn("synthetic test moon", str(calls[1]))
            server.assert_awaited_once_with("sky_tonight", {})


class Codex(unittest.IsolatedAsyncioTestCase):
    setUp = native.TestWake.setUp
    native_fixture = native.TestWake.native_fixture
    start_web_chat = native.TestWake.start_web_chat
    run_wake = native.TestWake.run_wake
    outgoing = native.TestWake.outgoing
    select = native.TestWake.select
    bridge_op = native.TestWake.bridge_op

    async def start_companion(self, sid, respond):
        def scripted(request, n, reply):
            value = respond(request, n, reply)
            if self.commands:
                name, args = self.commands.pop(0)
                return {
                    "type": "function_call",
                    "id": f"fc_{n}",
                    "call_id": f"call_{n}",
                    "name": name,
                    "arguments": json.dumps(args),
                    "status": "completed",
                }
            return value

        return await native.TestWake.start_companion(self, sid, scripted)

    async def asyncSetUp(self):
        self.commands = []
        self.enterContext(patch.dict(os.environ, **ON))
        await native.TestWake.asyncSetUp(self)
        native.wake.settings(self.relay, {"surf": True, "surf_rev": 0})

    async def test_wake_adds_subscription_silently_and_foreground_can_remove_it(self):
        self.output = {"action": "silent", "did": "保持安静", "next_wakeup_minutes": 27}
        self.commands.extend(
            [
                (e.NAME, {"action": "shelf_suggest", "choice": "architecture"}),
                (e.NAME, {"action": "shelf_add", "choice": "architizer"}),
            ]
        )
        with patch.object(e, "_RUN", OFFLINE):
            await self.run_wake()
            self.assertEqual(self.outgoing(), [])
            self.assertIsNone(self.runtime.chat_mcp.wake_reader)
            shelf = e.cache_path() / "shelf.json"
            self.assertIn("architizer", json.loads(shelf.read_text()))
            self.assertIn("saved", str(self.requests[-1]["input"][-1]))
            self.commands.extend(
                [
                    ("guiting_plugin_list", {}),
                    ("guiting_plugin_call", {"name": e.NAME, "arguments": {"action": "shelf", "choice": ""}}),
                    (
                        "guiting_plugin_call",
                        {"name": e.NAME, "arguments": {"action": "shelf_remove", "choice": "architizer"}},
                    ),
                ]
            )
            await self.send("整理一下你的书架")
            self.assertIn("saved", self.requests[-1]["input"][-1]["output"])
            self.assertEqual(json.loads(shelf.read_text()), {})
            self.assertEqual(self.runtime.chat_mcp.store.actions(native.SID)["actions"], [])

    async def test_real_app_server_wake_is_ephemeral_and_chat_still_works(self):
        self.output = {"action": "silent", "did": "保持安静", "next_wakeup_minutes": 27}
        self.commands.append((e.NAME, ARGS))
        with patch.object(e, "_call", AsyncMock(wraps=e._call)) as server:
            await self.run_wake()
            self.assertEqual(len(self.requests), 3)
            self.assertEqual([i["name"] for i in self.requests[1]["tools"]], [e.NAME])
            self.assertIn("moon_phase", str(self.requests[-1]["input"][-1]))
            self.assertEqual(self.outgoing(), [])
            self.assertEqual(self.store.schedule_wakeup.call_args.args[0], 27)
            self.assertIsNone(self.runtime.chat_mcp.wake_reader)
            self.commands.extend(
                [("guiting_plugin_list", {}), ("guiting_plugin_call", {"name": e.NAME, "arguments": ARGS})]
            )
            await self.send("今夜天空怎么样")
            self.assertEqual(len(self.requests), 6)
            self.assertNotIn("moon_phase", str(self.requests[3]))
            self.assertIn("看了今夜的天空", str(self.requests[3]))
            self.assertIn(e.NAME, self.requests[-2]["input"][-1]["output"])
            self.assertIn("moon_phase", self.requests[-1]["input"][-1]["output"])
            self.assertEqual(server.await_count, 2)
            self.assertEqual(self.runtime.chat_mcp.store.actions(native.SID)["actions"], [])
