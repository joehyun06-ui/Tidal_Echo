"""Disposable project and real Pi/recipe runtimes, no live model, GitHub or sandbox calls."""
import json
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace

from backend import web_workspace as d, workspace_agent as a, workspace_cloud as c, workspace_studio as studio
from backend.tests import test_web_workspace as fixture

SOURCE = studio.GUIDE["tool"]["example"]
TOKEN = "fixture-token-00000"


def decision(action, **args):
    return {"outcome": "success", "text": json.dumps({"action": action, "args": args})}


class Lab(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.Workspace.asyncSetUp
    post = fixture.Workspace.post
    create = fixture.Workspace.create
    save = fixture.Workspace.save
    latest = fixture.Workspace.latest
    control = fixture.Workspace.control

    async def begin(self, files=(), kind="agent", cap=5, code=200, **more):
        self.ticket = d.new_id()
        return await self.post("start", code, ticket=self.ticket, provider="" if kind == "vm" else self.provider,
                               kind=kind, prompt="合成任务", budget=cap, files=list(files), **more)

    async def options(self, **kwargs):
        return await self.post("rules", **dict(dict(rules="记录依据", share=False, learn=False, tools=False), **kwargs))

    async def test_real_pi_repair_then_register_match_and_run_in_other_project(self):
        await self.create()
        fid = await self.save("输入.txt", "a\na\nb")
        await self.options(tools=True)
        self.model.side_effect = [
            decision("plan", text="按行去重并验证"),
            decision("test", source="assert 1 == 0"),
            decision("test", source=SOURCE),
            decision("publish", name="整理.tool.txt", source=SOURCE+" "),
            decision("publish", name="整理.tool.txt", source=SOURCE),
        ]
        await self.begin([fid])
        await self.worker.tick()
        await self.worker.tick()
        j = await self.latest()
        self.assertEqual((j["state"], j["used"]), ("done", 5), j)
        self.assertEqual((await self.post("file", file=j["output"]))["text"], SOURCE)
        last = json.loads(self.model.call_args.args[0][1]["content"])
        self.assertIn("failure", last["previous"][1])
        self.assertEqual(last["previous"][2]["tests"], 2)
        self.assertEqual(last["previous"][3]["failure"], "untested")
        self.assertEqual(len((await self.post("library"))["tools"]), 1)
        await self.create("另一个项目")
        self.assertFalse((await self.post("read"))["current"]["timeline"])
        await self.options(tools=True)
        fid = await self.save("一.txt", "x\nx\nZ")
        self.model.side_effect = [decision("run", name="整理.tool.txt"), decision("answer", text="已完成")]
        await self.begin([fid])
        await self.worker.tick()
        await self.worker.tick()
        p = (await self.post("read"))["current"]
        self.assertEqual((await self.post("file", file=p["files"][0]["id"]))["text"], "x\nZ")
        self.assertEqual(p["timeline"][-1]["body"], "已完成")

    async def test_budget_invalid_action_and_no_script_bypass(self):
        await self.create()
        await self.begin(cap=15, code=400)
        await self.begin(cap=3)
        self.model.side_effect = [
            decision("shell", text="never"), decision("note", text="untrusted"),
            decision("finish", name="伪造.tool.txt", text=SOURCE)]
        await self.worker.tick()
        p = (await self.post("read"))["current"]
        self.assertFalse(p["options"]["rules"] or p["files"])
        self.assertEqual(p["jobs"][0]["reason"], "budget")
        self.assertEqual(self.model.await_count, 3)

    async def test_consent_handoff_and_rule(self):
        await self.create()
        await self.options(learn=True)
        self.model.side_effect = [decision("note", text="先测试"), decision("handoff", text="接收说明")]
        await self.begin()
        await self.worker.tick()
        j = await self.latest()
        self.assertEqual(j["state"], "paused", j)
        self.assertEqual(j["approval"]["text"], "接收说明")
        await self.control("resume", 409)
        await self.post("approve", 409, ticket=self.ticket, nonce=d.new_id(), target="b", provider="codex")
        self.native.assert_not_awaited()
        fields = dict(ticket=self.ticket, nonce=j["approval"]["nonce"], target="b", provider="codex")
        await self.post("approve", **fields)
        await self.post("approve", 409, **fields)
        self.provider = "codex"
        self.native.return_value = decision("finish", name="确认.md", text="有依据")
        await self.worker.tick()
        payload = json.loads(self.native.call_args.args[-1])
        self.assertIn("先测试", payload["rules"])
        self.assertEqual(payload["previous"], [{"handoff": "接收说明"}])
        self.assertEqual(payload["history"], [])
        self.assertEqual((await self.latest())["state"], "done")

    async def test_consult_context_opt_in_and_clear(self):
        await self.create()
        await self.begin(kind="consult", cap=1)
        await self.worker.tick()
        self.assertFalse(json.loads(self.model.call_args.args[0][1]["content"])["history"])
        await self.latest()
        await self.options(share=True)
        self.provider = "codex"
        await self.begin(kind="consult", cap=1)
        await self.worker.tick()
        self.assertEqual(json.loads(self.native.call_args.args[-1])["history"][-1]["text"], "模拟成果")
        await self.latest()
        await self.post("clear_board")
        self.assertFalse((await self.post("read"))["current"]["timeline"])

    async def test_rate_limit_defers_but_uncertain_never_retried(self):
        await self.create()
        await self.begin()
        self.model.side_effect = [{"outcome": "rate_limited"}, {"outcome": "dispatch_uncertain"}]
        await self.worker.tick()
        j = await self.latest()
        self.assertGreater(j["wake"], d.now())
        self.assertEqual(j["used"], 0)
        await self.worker.tick()
        self.assertEqual(self.model.await_count, 1)
        with patch.object(d, "now", return_value=j["wake"]+1):
            await self.worker.tick()
        self.assertEqual((await self.latest())["reason"], "model")
        await self.worker.tick()
        self.assertEqual(self.model.await_count, 2)

    async def test_cancel_ignores_late_tool(self):
        await self.create()
        await self.begin()

        async def late(*args, **kwargs):
            await self.control("cancel")
            return decision("finish", name="迟到.txt", text="迟到")
        self.model.side_effect = late
        await self.worker.tick()
        p = (await self.post("read"))["current"]
        self.assertEqual(p["jobs"][0]["state"], "cancelled")
        self.assertFalse(p["files"])

    async def test_web_state_cas_reply_and_edit_invalidation(self):
        await self.create()
        fid = await self.save("玩具.html", "<p>fixture</p>")
        await self.post("web_save", file=fid, value={"n": 1}, version=0)
        await self.post("web_save", 409, file=fid, value={}, version=0)
        await self.post("web_save", 413, file=fid, value="a"*17000, version=1)
        await self.post("web_event", file=fid, text="一")
        await self.begin([fid])
        self.model.return_value = decision("reply", file=fid, text="二")
        await self.worker.tick()
        await self.worker.tick()
        await self.latest()
        opened = await self.post("web_open", file=fid)
        self.assertEqual((opened["value"], opened["reply"]), ({"n": 1}, "二"))
        await self.post("save", file=fid, name="更新.html", text="ok")
        self.assertIsNone((await self.post("web_open", file=fid))["value"])

    async def connect(self, kind="render"):
        config = await self.post("connect", service=kind, target="tea-testing" if kind == "render" else "a/b",
                                 secret=TOKEN)
        self.assertNotIn(TOKEN, json.dumps(config))
        self.assertNotIn(TOKEN.encode(), self.path.read_bytes())

    async def test_sandbox_approval_exact_script_and_observation(self):
        await self.create()
        await self.connect()
        self.model.side_effect = [decision("vm", name="test.py", source="print(1)", packages=""),
                                  decision("answer", text="已通过")]
        await self.begin()
        with patch.object(c, "sandbox", new_callable=AsyncMock, return_value=(0, "1\n")) as run:
            await self.worker.tick()
            j = await self.latest()
            run.assert_not_awaited()
            await self.post("approve", ticket=self.ticket, nonce=j["approval"]["nonce"], target="", provider="")
            await self.worker.tick()
            await self.worker.tick()
            self.assertEqual(run.await_count, 1)
            self.assertEqual(run.call_args.args[2]["source"], "print(1)")
            data = self.model.call_args.args[0][1]["content"]
            self.assertNotIn(TOKEN, data)
            self.assertEqual(json.loads(data)["previous"][-1]["exit"], 0)

    async def test_sandbox_restricted_network_upload_and_cleanup(self):
        from render.sandbox import SandboxExecOutput, SandboxExecExit
        await self.create()
        fid = await self.save("test.js", "console.log(2)")
        args = dict(kind="vm", cap=0, file=fid, packages="")
        await self.begin(code=409, **args)
        await self.connect()
        await self.begin(code=400, **{**args, "packages": "--install=1"})
        await self.begin(**args)

        async def command(sid, line):
            self.assertIn("node ./test.js", line)
            yield SandboxExecOutput("stdout", "2")
            yield SandboxExecExit(0)

        async def upload(sid, folder, remote):
            self.assertEqual([p.name for p in Path(folder).iterdir()], ["test.js"])
            self.assertNotIn(TOKEN, (Path(folder)/"test.js").read_text())
        service = SimpleNamespace(create=AsyncMock(return_value=SimpleNamespace(id="box")),
                                  wait_until_running=AsyncMock(), copy_to=upload, exec=command, terminate=AsyncMock())
        with patch("render.RenderAsync", return_value=SimpleNamespace(sandboxes=service)):
            await self.worker.tick()
            self.assertEqual(service.create.call_args.kwargs["network_policy"], "deny-all")
            service.terminate.assert_awaited_once_with("box")
            self.assertEqual((await self.latest())["state"], "done")
            service.copy_to = AsyncMock(side_effect=RuntimeError(TOKEN))
            await self.begin(**{**args, "packages": "demo@1.2.3"})
            await self.worker.tick()
            self.assertEqual(service.create.call_args.kwargs["network_policy"].rules[0].domain, "registry.npmjs.org")
            self.assertEqual(service.terminate.await_count, 2)
            self.assertEqual((await self.latest())["reason"], "sandbox")
        self.model.assert_not_awaited()


    async def test_pause_and_resume_preserves_last_result(self):
        await self.create()
        await self.begin()

        async def first(*args, **kwargs):
            await self.control("pause")
            return decision("plan", text="第一步")
        self.model.side_effect = first
        await self.worker.tick()
        self.assertEqual((await self.latest())["state"], "paused")
        await self.control("resume")
        self.model.side_effect = None
        self.model.return_value = decision("answer", text="接着来")
        await self.worker.tick()
        self.assertEqual((await self.latest())["used"], 2)
        self.assertEqual(json.loads(self.model.call_args.args[0][1]["content"])["previous"][0]["text"], "第一步")

    async def test_repo_read_diff_stale_rev_pr_checks_merged_deployment(self):
        await self.create()
        await self.connect("github")
        base, tree, new, new_tree, merged = (ch*40 for ch in "abcde")
        writes = []
        state = dict(default=base, merged=False, conclusion="skipped")

        def github(client, route, body=None):
            self.assertEqual(str(client.base_url), "https://api.github.com/repos/a/b/")
            self.assertFalse(client.follow_redirects)
            if body:
                writes.append(route)
            if route.endswith("/status?per_page=100"):
                return {"total_count": 0, "statuses": []}
            if "/check-runs" in route:
                return {"total_count": 1, "check_runs": [
                    dict(name="ci", head_sha=route.split("/")[1], status="completed", conclusion=state["conclusion"])]}
            pr = {"head": {"sha": new}, "base": {"ref": "main", "sha": base}, "number": 8,
                  "merged": state["merged"], "merge_commit_sha": merged}
            data = {
                "": {"default_branch": "main"},
                "commits/main": {"sha": state["default"], "commit": {"tree": {"sha": new_tree if state["merged"] else tree}}},
                "git/trees/"+tree: {"truncated": False, "tree": [
                    dict(path="a.txt", type="blob", mode="100644", size=1, sha=tree)]},
                "git/blobs/"+tree: {"content": "YQ==", "encoding": "base64"},
                "git/trees": {"sha": new_tree}, "git/commits": {"sha": new}, "git/refs": {},
                "pulls": pr, "pulls/8": pr, "deployments": {"id": 12345},
            }
            if route == "git/refs":
                self.assertTrue(body["ref"].startswith("refs/heads/workspace/"))
            if route == "deployments":
                self.assertEqual(body["ref"], merged)
                self.assertFalse(body["auto_merge"])
            return data[route]

        with patch.object(c, "request", github):
            for path in ("../a.txt", ".env", "secret.txt", ".github/workflows/x.yml", "a/../safe.md"):
                await self.post("repo_import", 400, path=path)
            fid = (await self.post("repo_import", path="a.txt"))["current"]["files"][0]["id"]
            await self.post("repo_diff", 409, file=fid, path="a.txt")
            await self.post("save", file=fid, name="a.txt", text="b")
            diff = await self.post("repo_diff", file=fid, path="a.txt")
            self.assertIn("+b", diff["diff"])
            await self.save("新.txt")
            await self.post("repo_submit", 409, nonce=diff["nonce"])
            diff = await self.post("repo_diff", file=fid, path="a.txt")
            state["default"] = new
            await self.post("repo_submit", 409, nonce=diff["nonce"])
            self.assertFalse(writes)
            pending = (await self.post("read"))["current"]["claim"]
            await self.post("repo_ack", claim=pending)
            state["default"] = base
            diff = await self.post("repo_diff", file=fid, path="a.txt")
            result = await self.post("repo_submit", nonce=diff["nonce"])
            self.assertEqual(result["current"]["delivery"]["head"], new)
            await self.post("repo_submit", 409, nonce=diff["nonce"])
            self.assertEqual(writes, ["git/trees", "git/commits", "git/refs", "pulls"])
            self.assertFalse((await self.post("repo_status"))["ready"])
            state.update(merged=True, default=merged)
            self.assertFalse((await self.post("repo_status"))["ready"])
            state["conclusion"] = "success"
            ready = await self.post("repo_status")
            self.assertEqual(ready["ref"], merged)
            result = await self.post("repo_deploy", ref=ready["ref"])
            self.assertEqual(result["current"]["delivery"]["deployment"], 12345)
            await self.post("repo_deploy", 409, ref=ready["ref"])
            self.assertEqual(writes.count("deployments"), 1)
