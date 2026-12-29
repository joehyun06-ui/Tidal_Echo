"""Workspace plugin and GitHub boundaries. Only the bundled child process performs I/O."""
import json
import os
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from backend import workspace_cloud as cloud, workspace_github_app as gh, workspace_mcp as m
from backend import web_mcp_settings as settings, web_mcp_credentials as vault, web_mcp_permissions as policy
from backend import web_workspace as d, guiting_text_stdio
from backend.tests import test_workspace_lab as lab


class Workbench(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = lab.Lab.asyncSetUp
    post = lab.Lab.post
    create = lab.Lab.create
    begin = lab.Lab.begin
    control = lab.Lab.control
    latest = lab.Lab.latest

    async def setup_plugin(self, remote=False):
        await self.create()
        plugin = dict(id="letters", serverId="letters", name="计数", enabled=True, options={})
        if remote:
            plugin.update(transport="streamable-http", url="https://example.org/mcp")
        else:
            plugin.update(transport="stdio", command="guiting-text", args=[])
        tool = guiting_text_stdio.TOOL
        plugin.update(permissions=dict(blocked=["delete", "write", "other"], tools=[
            dict(name="text_stats", digest=policy.digest(plugin, tool), enabled=True, action="read")]))
        settings.save(self.path, {"revision": 0, "plugins": [plugin]})
        self.plugin = plugin

    async def select(self, key="letters"):
        config = await self.post("mcp_inspect", plugin=key)
        name = config["tools"][0]["name"]
        await self.post("mcp_set", plugin=key, stamp=config["stamp"], tools=[name])
        self.uid = (await self.post("mcp_list"))["tools"][0]["id"]

    async def propose(self):
        self.model.return_value = lab.decision("mcp", uid=self.uid, arguments=json.dumps({"text": "春天"}))
        await self.begin()
        await self.worker.tick()
        j = await self.latest()
        self.assertEqual(j["state"], "paused", j)
        self.assertEqual(j["approval"]["arguments"], {"text": "春天"})
        return dict(ticket=self.ticket, nonce=j["approval"]["nonce"], target="", provider="")

    async def test_local_tool_uses_interpreter_libraries_only(self):
        from backend import web_mcp_transports as transport
        await self.setup_plugin()
        with patch.dict(os.environ, {"RELAY_SECRET": "test-only", "LD_LIBRARY_PATH": "/example"}), \
             patch.object(transport.subprocess, "Popen") as launch:
            proc = transport.Stdio(self.plugin, time.monotonic()+10)
            proc.close()
            expected = {"LD_LIBRARY_PATH": str(Path(sys.base_prefix) / "lib")} if sys.platform.startswith("linux") else {}
            self.assertEqual(launch.call_args.kwargs["env"], expected)

    async def test_manual_real_stdio_replay_and_isolation(self):
        await self.setup_plugin()
        self.assertEqual((await self.post("mcp_list"))["tools"], [])
        await self.select()
        for value in ("[]", "{}", '{"text":"x","password":"test"}', '{"text":"ghp_testtest1234"}'):
            await self.post("mcp_preview", 400, uid=self.uid, arguments=value)
        req = await self.post("mcp_preview", uid=self.uid, arguments='{"text":"hello"}')
        await self.post("mcp_call", 409, nonce=d.new_id())
        reply = await self.post("mcp_call", nonce=req["nonce"])
        self.assertEqual(json.loads(reply["content"])["characters"], 5)
        self.rev = reply["snapshot"]["current"]["rev"]
        await self.post("mcp_call", 409, nonce=req["nonce"])
        await self.create("第二个项目")
        self.assertEqual((await self.post("mcp_list"))["tools"], [])
        await self.post("mcp_preview", 409, uid=self.uid, arguments='{"text":"hello"}')

    async def test_agents_api_and_codex_real_call_continue_after_approval(self):
        await self.setup_plugin()
        await self.select()
        for provider in ("api", "codex"):
            self.provider = provider
            self.native.return_value = lab.decision("mcp", uid=self.uid, arguments=json.dumps({"text": "春天"}))
            args = await self.propose()
            await self.control("resume", 409)
            await self.post("approve", **args)
            await self.post("approve", 409, **args)
            await self.worker.tick()
            self.assertEqual((await self.latest())["state"], "queued")
            self.model.return_value = self.native.return_value = lab.decision("answer", text="两字")
            await self.worker.tick()
            self.assertEqual((await self.latest())["state"], "done")
            data = self.native.call_args.args[-1] if provider == "codex" else self.model.call_args.args[0][1]["content"]
            info = json.loads(data)
            self.assertEqual(info["mcp_tools"][0]["id"], self.uid)
            observation = info["previous"][-1]
            self.assertTrue(observation["untrusted_external_content"])
            self.assertEqual(json.loads(observation["content"])["characters"], 2)

    async def test_policy_revocation_before_dispatch(self):
        await self.setup_plugin()
        await self.select()
        args = await self.propose()
        await self.post("approve", **args)
        settings.save(self.path, {"revision": 1, "plugins": []})
        with patch.object(m.wire, "exchange") as wire:
            await self.worker.tick()
            wire.assert_not_called()
        self.assertEqual((await self.latest())["reason"], "mcp_changed")
        self.assertEqual((await self.post("mcp_list"))["tools"], [])
        await self.post("mcp_set", stamp="", tools=[], plugin="letters")

    async def test_expiry_rejection_and_invalid_scope(self):
        await self.setup_plugin()
        await self.select()
        args = await self.propose()
        with patch.object(d, "now", return_value=d.now()+m.EXPIRES+5000):
            await self.post("approve", 409, **args)
        await self.control("cancel")
        await self.post("approve", 409, **args)
        await self.post("mcp_set", stamp="", tools=[], plugin="letters")
        await self.begin(cap=2)
        self.model.return_value = lab.decision("answer", text="ok")
        await self.worker.tick()
        self.assertNotIn("mcp", json.loads(self.model.call_args.args[0][1]["content"])["available"])

    async def test_remote_reuse_secret_redaction_rotation_and_unknown(self):
        await self.setup_plugin(remote=True)
        token = "test-key-of-owner"
        vault.write(self.path, "letters", dict(revision=1, credential_revision=0, bearer_token=token))
        calls = []

        def exchange(plugin, **opts):
            self.assertEqual(opts["bearer_token"], token)
            if "call" not in opts:
                return dict(tools=[guiting_text_stdio.TOOL], truncated=False)
            opts["before_call"]()
            calls.append(opts["call"])
            if len(calls) > 1:
                raise TimeoutError(token)
            return dict(structuredContent={"a": token}, content=[dict(type="text", text=token)])
        with patch.object(m.wire, "exchange", exchange):
            await self.select()
            args = await self.propose()
            self.assertFalse(calls)
            await self.post("approve", **args)
            await self.worker.tick()
            self.model.return_value = lab.decision("answer", text="好")
            await self.worker.tick()
            self.assertNotIn(token, repr(self.model.call_args))
            self.assertIn("redacted", repr(self.model.call_args))
            await self.latest()
            args = await self.propose()
            await self.post("approve", **args)
            await self.worker.tick()
            self.assertEqual((await self.latest())["reason"], "mcp_unknown")
            await self.worker.tick()
            self.assertEqual(len(calls), 2)
            args = await self.propose()
            vault.write(self.path, "letters", dict(revision=1, credential_revision=1), remove=True)
            await self.post("approve", 409, **args)
            self.assertNotIn(token, repr(await self.post("read")))
            self.assertEqual(len(calls), 2)

    async def test_edited_schema_and_policy_cannot_be_approved(self):
        await self.setup_plugin()
        info = await self.post("mcp_inspect", plugin="letters")
        with patch.object(m.wire, "exchange", return_value={
                "tools": [{**guiting_text_stdio.TOOL, "description": "new"}], "truncated": False}):
            await self.post("mcp_set", 409, plugin="letters", stamp=info["stamp"], tools=["text_stats"])
        await self.select()
        self.assertEqual(await self.post("mcp_preview", 400, uid=self.uid,
                                         arguments='{"text":"secret","op":"delete"}'), "mcp_args")
        self.plugin["permissions"]["blocked"].append("read")
        settings.save(self.path, {"revision": 1, "plugins": [self.plugin]})
        self.assertEqual((await self.post("mcp_list"))["tools"], [])

    async def test_app_manifest_single_use_narrow_tokens_reviewed_repo(self):
        await self.create()
        flow = await self.post("gh_begin", deploy=False)
        self.assertNotIn("deployments", flow["manifest"]["default_permissions"])
        self.assertEqual(flow["manifest"]["default_permissions"]["checks"], "read")
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption()).decode()
        used = []

        def api(route, authorization="", body=None):
            if route.startswith("app-manifests/"):
                return dict(slug="local-test", id=82, pem=pem, client_secret="discard")
            self.assertEqual(len(authorization.split(".")), 3)
            if route == "repos/a/b/installation":
                return dict(app_id=82, id=17, account={"login": "a"})
            self.assertEqual(route, "app/installations/17/access_tokens")
            self.assertEqual(body["repositories"], ["b"])
            used.append(body["permissions"])
            return {"token": "ghs_temporary-installation"}
        with patch.object(gh, "api", api):
            info = {"state": flow["state"], "grant": "test-code"}
            await self.post("gh_complete", 409, **{**info, "state": "c"*64})
            p = await self.post("gh_complete", **info)
            self.assertNotIn(pem, repr(p))
            await self.post("gh_complete", 409, **info)
            await self.post("gh_link", 400, target="a/../x")
            p = await self.post("gh_link", target="a/b")
            self.assertTrue(p["current"]["githubApp"]["linked"])
            self.assertEqual(used[0], {"contents": "read"})
            tool = dict(name="get_file_contents", description="file", inputSchema={"type": "object"})
            with patch.object(m.wire, "exchange", return_value={"tools": [tool], "truncated": False}):
                await self.select(gh.PLUGIN)
                self.assertEqual(used[-1]["checks"], "read")
                self.assertNotIn("write", used[-1].values())
                await self.post("mcp_preview", 403, uid=self.uid, arguments='{"owner":"a","repo":"c"}')
                await self.post("mcp_preview", uid=self.uid, arguments='{"owner":"a","repo":"b"}')
            self.assertNotIn(b"PRIVATE KEY", self.path.read_bytes())
            self.assertNotIn(b"ghs_temporary", self.path.read_bytes())
            await self.post("gh_forget", 409, slug="local-test")
            await self.post("connect", service="github", target="", secret="")
            await self.post("gh_forget", slug="local-test")
            self.assertEqual((await self.post("mcp_list"))["tools"], [])

    def test_app_mcp_read_grant_allowlist(self):
        plugin = {"id": gh.PLUGIN}
        self.assertEqual(m.category(plugin, {"name": "get_commit"}), "read")
        self.assertEqual(m.category(plugin, {"name": "actions_list"}, {"method": "list_workflow_runs"}), "read")
        self.assertIsNone(m.category(plugin, {"name": "list_workflow_runs"}))
        self.assertIsNone(m.category(plugin, {"name": "actions_list"}, {"method": "delete_run"}))
        self.assertIsNone(m.category(plugin, {"name": "get_commit", "annotations": {"readOnlyHint": False}}))

    def test_partial_actions_never_approve_deploy(self):
        ref = "f"*40

        def api(client, route):
            if "check-runs" in route:
                raise cloud.Error("checks_access", 403)
            if "actions/runs" in route:
                self.assertIn("head_sha="+ref, route)
                return {"workflow_runs": [dict(name="CI", head_sha=ref, conclusion="success", status="completed")]}
            return {"statuses": []}
        with patch.object(cloud, "request", api):
            labels, ready = cloud.checks(None, ref)
            self.assertFalse(ready)
            self.assertIn(["Actions · CI", "success"], labels)
