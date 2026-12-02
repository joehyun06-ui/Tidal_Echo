"""Validate emitted wire requests against schemas from the installed real CLI."""
import asyncio
import importlib.metadata
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from types import MethodType

from codex_cli_bin import bundled_codex_path
from jsonschema import Draft7Validator

from backend.codex_generation_hardening_transport import CodexGenerationHardeningTransport
from backend.codex_generation_protocol import CodexGenerationConfig, CodexGenerationProtocol
from backend.codex_model_catalog import read_models
from backend.codex_app_server_shared_transport import CodexSharedAppServerRuntime, CodexSharedTransportConfig
from backend.codex_generation_progress import ReplyProgress
from backend.codex_generation_images import ImageInput, ImageMessageInput


class Codex0160ContractTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp.cleanup)
        cls.root = Path(cls.temp.name)
        cls.schema_dir = cls.root / "schema"
        home = cls.root / "schema-home"
        home.mkdir()
        # Schema/version commands get no real home, config, auth or parent secrets.
        env = {"PATH": os.defpath, "HOME": str(home), "CODEX_HOME": str(home), "RUST_LOG": "off"}
        cls.version = subprocess.check_output([str(bundled_codex_path()), "--version"], text=True,
                                              env=env, cwd=cls.root, timeout=10, stderr=subprocess.PIPE).strip()
        subprocess.run([str(bundled_codex_path()), "app-server", "generate-json-schema", "--experimental", "--out", str(cls.schema_dir)],
                       check=True, capture_output=True, timeout=30, env=env, cwd=cls.root)

    def schema(self, name):
        return json.loads((self.schema_dir / "v2" / (name + ".json")).read_text())

    def test_bound_turn_notifications_do_not_supply_a_replay_contract(self):
        expected = {
            "TurnStartedNotification": {"threadId", "turn"},
            "TurnCompletedNotification": {"threadId", "turn"},
            "AgentMessageDeltaNotification": {"delta", "itemId", "threadId", "turnId"},
            "ItemStartedNotification": {"item", "startedAtMs", "threadId", "turnId"},
            "ItemCompletedNotification": {"item", "completedAtMs", "threadId", "turnId"},
        }
        for notification, names in expected.items():
            with self.subTest(notification=notification):
                self.assertEqual(set(self.schema(notification)["properties"]), names)
        envelope = json.loads((self.schema_dir / "ServerNotification.json").read_text())
        self.assertEqual(set(envelope["properties"]), {"emittedAtMs"})
        resume = self.schema("ThreadResumeParams")["properties"]
        self.assertIn("thread/turns/list", resume["initialTurnsPage"]["description"])
        self.assertNotIn("cursor", resume)
        turns = self.schema("ThreadTurnsListParams")["properties"]
        self.assertIn("last turn", turns["cursor"]["description"])

    async def test_persisted_terminal_can_hide_a_missing_final_item_across_restart(self):
        thread_id = "019221a1-c00d-7444-a587-f8b1764483e6"
        turn_id = "019221a1-c00d-7444-a587-f8b1764483e7"
        stamp = "2026-10-01T00:00:00.000Z"
        binary = str(bundled_codex_path())

        async def read_history(root, env):
            server = await asyncio.create_subprocess_exec(
                binary, "app-server", "--listen", "stdio://", cwd=root, env=env,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            request_id = 0

            async def rpc(method, params):
                nonlocal request_id
                request_id += 1
                server.stdin.write((json.dumps({"id": request_id, "method": method, "params": params}) + "\n").encode())
                await server.stdin.drain()
                while line := await asyncio.wait_for(server.stdout.readline(), 10):
                    message = json.loads(line)
                    if message.get("id") == request_id:
                        self.assertIn("result", message)
                        return message["result"]
                self.fail("App Server closed before its response")

            try:
                await rpc("initialize", {
                    "clientInfo": {"name": "offline-snapshot-test", "version": "1"},
                    "capabilities": {"experimentalApi": True},
                })
                server.stdin.write(b'{"method":"initialized","params":{}}\n')
                scope = {"threadId": thread_id}
                read = await rpc("thread/read", {**scope, "includeTurns": True})
                turns = await rpc("thread/turns/list", {**scope, "itemsView": "full"})
                items = await rpc("thread/items/list", {**scope, "turnId": turn_id})
                timeline = await rpc("thread/timeline/list", scope)
                repeated = await rpc("thread/timeline/list", scope)
                self.assertEqual(timeline, repeated)
                return read, turns, items, timeline
            finally:
                server.stdin.close()
                try:
                    await asyncio.wait_for(server.wait(), 5)
                except TimeoutError:
                    server.kill()
                    await server.wait()

        for missing in (False, True):
            with self.subTest(missing=missing), tempfile.TemporaryDirectory(dir=self.root) as directory:
                root = Path(directory)
                home = root / "codex"
                rollout = home / "sessions/2026/10/01" / f"rollout-2026-10-01T00-00-00-{thread_id}.jsonl"
                rollout.parent.mkdir(parents=True)
                env = {
                    "PATH": os.defpath, "HOME": directory, "CODEX_HOME": str(home), "RUST_LOG": "off",
                    "HTTP_PROXY": "http://127.0.0.1:1", "HTTPS_PROXY": "http://127.0.0.1:1",
                    "ALL_PROXY": "http://127.0.0.1:1",
                }
                meta = {
                    "id": thread_id, "timestamp": stamp, "cwd": directory, "originator": "codex",
                    "cli_version": "0.160.0", "source": "cli", "model_provider": "openai",
                }
                started = {"type": "task_started", "turn_id": turn_id, "started_at": 1}
                user = {"type": "user_message", "kind": "plain", "message": "fixture", "client_id": "client-1"}
                earlier = {"type": "agent_message", "phase": "final_answer", "message": "earlier final item"}
                final = {**earlier, "message": "actual final item"}
                completed = {
                    "type": "task_complete", "turn_id": turn_id, "completed_at": 2,
                    "last_agent_message": final["message"],
                }
                lines = [json.dumps({"type": "session_meta", "timestamp": stamp, "payload": meta})]
                for event in (started, user, earlier, final, completed):
                    lines.append("{malformed" if missing and event is final else json.dumps({
                        "type": "event_msg", "timestamp": stamp, "payload": event,
                    }))
                rollout.write_text("\n".join(lines) + "\n", encoding="utf-8")
                migration = await asyncio.to_thread(
                    subprocess.run, [binary, "migrate-rollouts", "--apply", "--json", "--thread", thread_id],
                    cwd=root, env=env, capture_output=True, timeout=20,
                )
                self.assertEqual(migration.returncode, 0, migration.stderr.decode())
                self.assertEqual(json.loads(migration.stdout)["outcomes"][0]["status"], "migrated")

                read, turns, items, timeline = await read_history(root, env)
                restarted = await read_history(root, env)
                self.assertEqual((turns, items, timeline), restarted[1:])
                self.assertEqual(read["thread"]["id"], thread_id)
                self.assertEqual(read["thread"]["historyMode"], "paginated")
                for projected in (read["thread"]["turns"][0], turns["data"][0]):
                    self.assertEqual((projected["id"], projected["status"], projected["itemsView"]),
                                     (turn_id, "completed", "full"))
                self.assertIsNone(turns["nextCursor"])
                self.assertIsNone(items["nextCursor"])
                self.assertIsNone(timeline["nextCursor"])
                last_item = earlier if missing else final
                self.assertEqual(turns["data"][0]["items"][-1]["text"], last_item["message"])
                self.assertEqual(items["data"][-1]["item"]["text"], last_item["message"])
                self.assertTrue(all(entry["turnId"] == turn_id for entry in timeline["data"]))
                self.assertEqual(timeline["data"][-2]["item"]["text"], last_item["message"])
                self.assertEqual(timeline["data"][-1]["status"], "completed")

    def ledger_fixture(self):
        from backend.tests import test_usage_ledger_codex as fixtures
        # A plain TestCase holds only synchronous fixture cleanups, not an
        # unrun IsolatedAsyncioTestCase with a runner awaiting destruction.
        fixture = unittest.TestCase()
        self.addCleanup(fixture.doCleanups)
        for name in ('make', 'job'):
            setattr(fixture, name, MethodType(getattr(fixtures.CodexLedgerTests, name), fixture))
        fixtures.CodexLedgerTests.setUp(fixture)
        return fixture

    def ledger_wire(self, fixture, events):
        names = {'turn/started': 'TurnStartedNotification', 'turn/completed': 'TurnCompletedNotification',
                 'thread/tokenUsage/updated': 'ThreadTokenUsageUpdatedNotification',
                 'item/started': 'ItemStartedNotification', 'item/completed': 'ItemCompletedNotification'}
        envelope = Draft7Validator(json.loads((self.schema_dir / 'ServerNotification.json').read_text()))
        for message in events:
            envelope.validate(message)
            Draft7Validator(self.schema(names[message['method']])).validate(message['params'])
            fixture.collector.receive(message['method'], message['params'], epoch=1)
        fixture.collector.reconcile(epoch=1)

    async def test_ledger_jsonl_fixtures_match_actual_cli_notification_contract(self):
        from backend.tests import test_usage_ledger_native_transport as wire
        fixture = self.ledger_fixture()
        for n in (1, 2):
            fixture.job(n)
            self.ledger_wire(fixture, wire.turn(n))
        rows = fixture.ledger.records('codex')
        self.assertIsNone(rows[0]['usage_baseline'])
        self.assertEqual(rows[-1]['normalized']['metrics']['input'], 100)
        self.assertEqual(rows[-1]['normalized']['metrics']['output'], 20)
        self.assertEqual(rows[-1]['normalized']['metrics']['reasoning'], 5)
        self.assertTrue(rows[-1]['usage_complete'])

    async def test_ledger_nullable_context_and_native_cache_fields_do_not_invent_api_accounting(self):
        from backend.tests import test_usage_ledger_native_transport as wire
        from backend.usage_ledger import build_view
        fixture = self.ledger_fixture()
        total = {'inputTokens': 100, 'outputTokens': 20, 'totalTokens': 120,
                 'reasoningOutputTokens': 5, 'cachedInputTokens': 80, 'cacheWriteInputTokens': 10}
        for n in (1, 2):
            raw = {'total': dict(total), 'last': dict(total)}
            if n == 1: raw['modelContextWindow'] = None
            fixture.job(n); self.ledger_wire(fixture, wire.turn(n, raw))
        row = fixture.ledger.records('codex')[-1]
        self.assertEqual(row['raw_usage']['total']['cachedInputTokens'], 80)
        self.assertEqual(row['raw_usage']['total']['cacheWriteInputTokens'], 10)
        self.assertIsNone(build_view(fixture.ledger, 'codex', 'session-a')['context']['limit'])
        self.assertEqual(row['normalized']['metrics']['input'], 0)
        self.assertTrue(row['usage_complete'])
        for name in ('cache_read', 'cache_write', 'cache_miss'):
            self.assertIsNone(row['normalized']['metrics'][name])
        self.assertIsNone(row['cost']['amount'])

    async def test_ledger_compaction_lifecycle_matches_cli_without_claiming_memory_preserved(self):
        from backend.tests import test_usage_ledger_native_transport as wire
        from backend.tests import test_usage_ledger_codex as counters
        fixture = self.ledger_fixture()
        fixture.job(1); self.ledger_wire(fixture, wire.turn(1, counters.usage(10000, 2000, 100)))
        fixture.job(2)
        events = [wire.event('turn/started', 2),
                  wire.event('thread/tokenUsage/updated', 2, tokenUsage=counters.usage(12000, 2400, 120)),
                  wire.event('item/started', 2, startedAtMs=1, item={'id': 'synthetic-compaction', 'type': 'contextCompaction'}),
                  wire.event('item/completed', 2, completedAtMs=2, item={'id': 'synthetic-compaction', 'type': 'contextCompaction'}),
                  wire.event('thread/tokenUsage/updated', 2, tokenUsage=counters.usage(13000, 2600, 130, last=counters.counters(200, 40, 10))),
                  wire.event('turn/completed', 2)]
        self.ledger_wire(fixture, events)
        row = fixture.ledger.records('codex')[-1]
        self.assertIsNone(row['usage_baseline']); self.assertFalse(row['usage_complete'])
        compact = [e for e in fixture.ledger.events('codex') if e['kind'] == 'compaction'][-1]
        self.assertEqual(compact['status'], 'completed')
        self.assertEqual(compact['before_tokens'], 14400); self.assertEqual(compact['after_tokens'], 240)
        self.assertIsNone(compact['memory_preserved'])

    async def test_ledger_terminal_contracts_preserve_outcome_without_saving_reply_or_error_text(self):
        from backend.tests import test_usage_ledger_native_transport as wire
        fixture = self.ledger_fixture()
        for n, status in enumerate(('completed', 'failed', 'interrupted'), 1):
            fixture.job(n); events = wire.turn(n)
            events[-1]['params']['turn'].update(status=status,
                error={'message': 'synthetic-private-error'} if status == 'failed' else None,
                items=[{'type': 'agentMessage', 'id': 'synthetic-item', 'text': 'synthetic-private-reply', 'phase': 'final_answer'}])
            self.ledger_wire(fixture, events)
        rows = fixture.ledger.records('codex')
        self.assertEqual([r['status'] for r in rows], ['completed', 'error', 'interrupted'])
        self.assertTrue(rows[-1]['usage_complete'])
        for text in ('synthetic-private-error', 'synthetic-private-reply'):
            self.assertNotIn(text, json.dumps(rows))

    async def test_native_plugin_bridge_matches_pinned_dynamic_tool_schema(self):
        from backend.codex_mcp_chat import TOOLS, output
        schema = self.schema('ThreadStartParams')
        Draft7Validator(schema).validate({'dynamicTools': TOOLS})
        request = {'threadId': 'thread', 'turnId': 'turn', 'callId': 'call', 'namespace': None,
                   'tool': 'guiting_plugin_call', 'arguments': {'name': 'mcp_fixture', 'arguments': {'query': 'synthetic'}}}
        for name, payload in [('DynamicToolCallParams', request), ('DynamicToolCallResponse', output({'status': 'completed'}))]:
            Draft7Validator(json.loads((self.schema_dir / (name + '.json')).read_text())).validate(payload)

    async def test_reply_projection_accepts_real_cli_notification_schemas(self):
        progress = ReplyProgress()
        context = {"threadId": "thr-fixture", "turnId": "turn-fixture"}
        events = [
            ("item/started", "ItemStartedNotification", {**context, "startedAtMs": 1, "item": {"type": "agentMessage", "id": "a1", "text": "", "phase": "final_answer"}}),
            ("item/agentMessage/delta", "AgentMessageDeltaNotification", {**context, "itemId": "a1", "delta": "哈哈"}),
            ("item/completed", "ItemCompletedNotification", {**context, "completedAtMs": 2, "item": {"type": "agentMessage", "id": "a1", "text": "哈哈，完成", "phase": "final_answer"}}),
        ]
        for method, schema_name, payload in events:
            Draft7Validator(self.schema(schema_name)).validate(payload)
            progress.receive(method, payload)
        snapshot = progress.snapshot({"thread_id": "thr-fixture", "turn_id": "turn-fixture", "api_session": "a", "generation_id": "codex-gen-1", "canonical_message_id": 1, "created_at": "2026-10-07T00:00:00Z"})
        self.assertEqual(snapshot["text"], "哈哈，完成")

    async def test_pinned_binary_and_emitted_generation_requests(self):
        self.assertEqual(importlib.metadata.version("openai-codex"), "0.160.0")
        self.assertEqual(self.version, "codex-cli 0.160.0")
        names = {
            "account/read": "GetAccountParams", "model/list": "ModelListParams",
            "config/read": "ConfigReadParams", "thread/start": "ThreadStartParams",
            "thread/resume": "ThreadResumeParams", "turn/start": "TurnStartParams",
            "thread/fork": "ThreadForkParams",
            "turn/interrupt": "TurnInterruptParams", "thread/unsubscribe": "ThreadUnsubscribeParams",
        }
        calls = []
        owner = self
        class Transport:
            async def request(self, method, params):
                schema = owner.schema(names[method])
                Draft7Validator(schema).validate(params)
                owner.assertFalse(set(params) - schema.get("properties", {}).keys(), method)
                calls.append((method, params))
                if method == "account/read": return {"account": {"type":"chatgpt"}}
                if method == "model/list": return {"data":[{"model":"fixture-model", "isDefault":True, "defaultReasoningEffort":"adaptive", "supportedReasoningEfforts":[{"reasoningEffort":"adaptive"}]}]}
                if method == "config/read": return {"config":{"mcp_servers":{"fixture":{"command":"never-launched"}}}}
                if method in {"thread/start", "thread/resume", "thread/fork"}:
                    return {"thread":{"id":"thr-fork" if method == "thread/fork" else "thr-fixture", "ephemeral":False, "historyMode":"paginated"}, "model":params["model"], "modelProvider":"openai", "cwd":params["cwd"], "sandbox":{"type":"readOnly"}, "approvalPolicy":"never", "initialTurnsPage":{"data":[]}}
                if method == "turn/start": return {"turn":{"id":"turn-fixture", "status":"inProgress"}}
                return {}
        transport = CodexGenerationHardeningTransport(Transport())
        protocol = CodexGenerationProtocol(CodexGenerationConfig(True, self.root / "workspace"), transport)
        models = await read_models(protocol._request)
        self.assertEqual(models[0]["reasoning_efforts"], ["adaptive"])
        thread = await protocol.start_thread(api_session="api-fixture", attempt_id="attempt-fixture", persona="test")
        await protocol.resume_thread(thread_id=thread.thread_id, model=thread.model, model_provider=thread.model_provider, reasoning_effort="adaptive", cwd=thread.cwd, persona="test")
        await protocol.start_turn(thread_id=thread.thread_id, client_message_id="msg-fixture", text="schema test only", model=thread.model, reasoning_effort="adaptive")
        for caption in ("", "look at this image"):
            image = ImageInput(self.root / "upload.png", "a" * 64, "image/png", 128)
            await protocol.start_turn(thread_id=thread.thread_id, client_message_id="msg-image", text=ImageMessageInput(caption, (image,)), model=thread.model, reasoning_effort="adaptive")
            self.assertEqual(calls[-1][1]["input"][-1], {"type":"localImage", "path":str(image.path)})
        await protocol.interrupt(thread_id=thread.thread_id, turn_id="turn-fixture")
        await protocol.unsubscribe(thread_id=thread.thread_id)
        fork = await protocol.fork_thread(thread_id=thread.thread_id, last_turn_id="turn-fixture", api_session="fork-fixture", attempt_id="fork-fixture", model=thread.model, model_provider=thread.model_provider, reasoning_effort="adaptive", persona="test")
        self.assertEqual(fork.thread_id, "thr-fork")
        for method, params in calls:
            if method in {"thread/start", "thread/resume", "thread/fork"}:
                self.assertEqual(params["config"]["model_reasoning_effort"], "adaptive")
                self.assertEqual(params["config"]["default_permissions"], ":read-only")
                self.assertEqual(params["config"]["cloud.skills.enabled"], False)
                self.assertEqual(params["config"]["mcp_servers"], {"fixture":{"enabled":False}})
                self.assertNotIn("effort", params)

    async def test_real_binary_initialize_account_and_flattened_config_without_login(self):
        # A separate empty home; no real account, login request or inference.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "home").mkdir(); (root / "workspace").mkdir()
            (root / "home" / "config.toml").write_text('default_permissions = ":read-only"\n[mcp_servers.fixture]\ncommand = "never-launched"\nenabled = false\n')
            runtime = CodexSharedAppServerRuntime(CodexSharedTransportConfig(True, root / "home", root / "workspace", 10), _parent_environment={"PATH":os.defpath})
            scope = runtime.scope(methods=frozenset({"account/read", "config/read"}))
            try:
                account = await scope.request("account/read", {"refreshToken":False})
                self.assertIsNone(account["account"])
                config = await scope.request("config/read", {"includeLayers":False, "cwd":str(root / "workspace")})
                self.assertIn("fixture", config["config"]["mcp_servers"])
                self.assertEqual(config["config"]["default_permissions"], ":read-only")
                Draft7Validator(self.schema("ConfigReadResponse")).validate(config)
            finally:
                await runtime.close()

