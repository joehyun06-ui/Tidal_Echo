"""Exercise the pinned native turn precondition against a blocked local upstream."""
import asyncio
from contextlib import suppress
import json
import os
from pathlib import Path
import tempfile
import unittest

from backend.codex_app_server_shared_transport import _bundled_codex_path


class NativeSteerTests(unittest.IsolatedAsyncioTestCase):
    async def test_corrected_input_reaches_provider_and_requires_the_current_turn(self):
        observed = asyncio.get_running_loop().create_future()

        release = asyncio.Event()
        corrected = asyncio.get_running_loop().create_future()

        async def provider(reader, writer):
            try:
                headers = await reader.readuntil(b"\r\n\r\n")
                fields = dict(line.split(b":", 1) for line in headers.lower().split(b"\r\n")[1:] if b":" in line)
                body = json.loads(await reader.readexactly(int(fields[b"content-length"])))
                if not observed.done():
                    observed.set_result(body["input"])
                elif not corrected.done():
                    corrected.set_result(body["input"])
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n")
                await writer.drain()
                await release.wait()
                item = {"id":"answer-1","type":"message","role":"assistant","status":"completed",
                        "content":[{"type":"output_text","text":"一段回答"}]}
                events = [{"type":"response.output_item.done","item":item},
                          {"type":"response.completed","response":{"id":"response-1","status":"completed"}}]
                for event in events:
                    writer.write(("data: " + json.dumps(event) + "\n\n").encode())
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(provider, "127.0.0.1", 0)
        self.addAsyncCleanup(server.wait_closed)
        self.addCleanup(server.close)
        self.addCleanup(release.set)
        port = server.sockets[0].getsockname()[1]
        with tempfile.TemporaryDirectory() as home:
            Path(home, "config.toml").write_text(
                f'project_doc_max_bytes=0\nmodel_provider="fixture"\n[model_providers.fixture]\nname="fixture"\n'
                f'base_url="http://127.0.0.1:{port}/v1"\nwire_api="responses"\n', encoding="utf-8",
            )
            env = {"PATH": os.environ["PATH"], "HOME": home, "CODEX_HOME": home,
                   "HTTPS_PROXY": "http://127.0.0.1:1", "HTTP_PROXY": "http://127.0.0.1:1",
                   "NO_PROXY": "127.0.0.1,localhost"}
            async def launch():
                return await asyncio.create_subprocess_exec(
                    _bundled_codex_path(), "app-server", "--listen", "stdio://", cwd=home, env=env,
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                )
            proc = await launch()
            request_id = 0

            async def rpc(method, params, *, error=False):
                nonlocal request_id
                request_id += 1
                proc.stdin.write(json.dumps({"id": request_id, "method": method, "params": params}).encode() + b"\n")
                await proc.stdin.drain()
                while line := await proc.stdout.readline():
                    message = json.loads(line)
                    if message.get("id") == request_id:
                        if error:
                            return message.get("error")
                        self.assertNotIn("error", message, method)
                        return message["result"]
                self.fail(f"App Server exited during {method}")

            try:
                async with asyncio.timeout(20):
                    await rpc("initialize", {"clientInfo": {"name": "fixture", "version": "1"},
                                             "capabilities": {"experimentalApi": True}})
                    started = await rpc("thread/start", {"model": "fixture-model", "cwd": home,
                        "historyMode": "paginated", "ephemeral": False, "sandbox": "read-only",
                        "approvalPolicy": "never", "environments": [], "runtimeWorkspaceRoots": []})
                    thread = {"threadId": started["thread"]["id"]}
                    turn = await rpc("turn/start", {**thread, "input": [{"type": "text", "text": "原问题"}],
                                                    "environments": []})
                    await observed
                    turn_id = turn["turn"]["id"]
                    command = {**thread, "expectedTurnId": turn_id,
                               "clientUserMessageId": "fixture-correction",
                               "input": [{"type": "text", "text": "先说结论"}]}
                    self.assertIsInstance(await rpc("turn/steer", {**command,"expectedTurnId":"other-turn"}, error=True), dict)
                    self.assertEqual(await rpc("turn/steer", command), {"turnId": turn_id})
                    release.set()
                    inputs = await asyncio.wait_for(corrected, timeout=8)
                    user_texts = [part.get("text") for item in inputs if item.get("role") == "user"
                                  for part in item.get("content", [])]
                    self.assertEqual(user_texts.count("先说结论"), 1)
            finally:
                with suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
