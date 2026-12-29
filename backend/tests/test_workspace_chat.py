"""Real project transactions and API + Codex routing, external execution stays local."""
import io
import json
import sqlite3
import unittest
import zipfile
from contextlib import closing
from unittest.mock import AsyncMock, patch

from backend import web_mcp_chat as mcp, web_workspace as d, workspace_cloud as cloud, workspace_tree as tree
from backend.tests import test_workspace_lab as lab, test_web_workspace as fixture


class Chat(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.Workspace.asyncSetUp
    post = fixture.Workspace.post
    create = fixture.Workspace.create
    save = fixture.Workspace.save
    turn = fixture.Workspace.turn
    codex_tools = fixture.Workspace.codex_tools
    connect = lab.Lab.connect

    async def setup_chat(self, render=False, message="修改项目文件并运行测试"):
        await self.create()
        self.fid = await self.save()
        if render:
            await self.connect()
        for name in ("src/input.csv", "private.py"):
            await self.post("tree_write", path=name, digest="", body="initial")
        self.token = (await self.post("chat_share", token="", files=[self.fid], tree=["src/input.csv"]))["token"]
        self.turn(message)
        self.ctx = mcp.prepare(self.path, "a", 1)

    async def call(self, action, **more):
        return json.loads(await self.ctx.invoke(d.NAME, dict(action=action, **more)))

    async def status(self, sid="a"):
        return d.owner(self.path, {"op": "chat_status", "sid": sid, "id": ""})

    async def decide(self, code=200, approved=True, op="chat_decide", **values):
        ticket = (await self.status())["ticket"]
        return await self.post(op, code, token=self.token, ticket=ticket, approved=approved, **values)

    async def test_minimal_grants_and_private_context(self):
        self.assertEqual(await self.status(), {})
        await self.create()
        await self.post("share", token="", enabled=True)
        self.turn("修改项目文件")
        ctx = mcp.prepare(self.path, "a", 1)
        spec = next(t for t in ctx.definitions() if t["name"] == d.NAME)
        self.assertNotIn("replace", spec["parameters"]["properties"]["action"]["enum"])
        old = (await self.post("read"))["token"]
        await self.post("chat_share", token=old, tree=[])
        self.assertIn("revoked", await ctx.invoke(d.NAME, {"action": "inspect"}))
        self.assertIsNone(mcp.prepare(self.path, "a", 1).workspace)
        self.assertEqual(await self.status("b"), {})

    async def test_new_download_and_explicit_intent(self):
        await self.setup_chat(message="帮我新建文件 结果.csv")
        saved = await self.call("save", name="结果.csv", text="x,y\n2,3")
        self.assertEqual((await self.status())["output"], saved["file"])
        self.assertEqual(await self.post("download", file=saved["file"]), b"x,y\n2,3")
        self.turn("你好")
        self.assertEqual((await self.call("inspect"))["error"], "ask_first")

    async def test_flat_replace_replay_and_wrong_session(self):
        await self.setup_chat()
        spec = next(t for t in self.ctx.definitions() if t["name"] == d.NAME)
        actions = spec["parameters"]["properties"]["action"]["enum"]
        self.assertIn("replace", actions)
        self.assertNotIn("shell_exec", actions)
        old = await self.call("read", file=self.fid, offset=0)
        bad = await self.call("replace", file=self.fid, digest="", text="改")
        self.assertEqual(bad["error"], "tree_conflict")
        r = await self.call("replace", file=self.fid, digest=old["digest"], text="改")
        self.assertTrue(r["pending"])
        self.assertFalse(r["executed"])
        self.assertEqual((await self.post("file", file=self.fid))["text"], old["text"])
        self.assertEqual(await self.status("b"), {})
        self.assertNotIn("request", await self.status())
        self.assertIn("+改", (await self.post("read"))["chat"]["request"]["diff"])
        await self.decide(403, sid="b")
        self.assertEqual((await self.decide())["chat"]["state"], "saved")
        self.assertEqual((await self.post("file", file=self.fid))["text"], "改")
        await self.decide(409)

    async def test_tree_authorization_and_version_history(self):
        await self.setup_chat()
        self.assertNotIn("private.py", str(await self.call("inspect")))
        denied = await self.call("ws_read", path="private.py", offset=0)
        self.assertEqual(denied["error"], "tree_denied")
        src = (await self.call("ws_read", path="src/input.csv", offset=0))["data"]
        change = await self.call("ws_edit", path=src["path"], digest=src["digest"],
                                 match="initial", replacement="final")
        self.assertTrue(change["pending"])
        self.assertEqual((await self.post("tree_read", path=src["path"]))["body"], "initial")
        await self.decide()
        self.assertEqual((await self.post("tree_read", path=src["path"]))["body"], "final")
        previous = (await self.post("tree_versions"))["versions"][0]
        self.assertEqual(previous["path"], src["path"])
        self.assertEqual((await self.post("tree_revision", version=previous["rev"]))["body"], src["content"])

    async def test_stale_approval_and_revoke(self):
        await self.setup_chat()
        await self.call("ws_write", path="output.md", digest="", body="hello")
        await self.save("别处.md", "已变更")
        self.assertEqual((await self.status())["state"], "expired")
        await self.decide(409)
        ticket = (await self.status())["ticket"]
        await self.post("revoke")
        self.assertEqual(await self.status(), {})
        self.assertEqual((await self.call("result"))["error"], "revoked")
        await self.post("chat_decide", 403, ticket=ticket, token=self.token, approved=True)

    async def test_refuse_changed_turn_and_expiry(self):
        await self.setup_chat()
        await self.call("ws_write", path="out.txt", digest="", body="1")
        with patch.object(d, "now", return_value=d.now()+1801000):
            self.assertEqual(await self.decide(409), "expired")
        ticket = (await self.status())["ticket"]
        self.turn("修改项目文件并运行测试", private=True)
        self.assertNotIn("ticket", await self.status())
        await self.post("chat_decide", 409, token=self.token, ticket=ticket, approved=True)

    async def test_codex_plugin_list_and_denial(self):
        await self.setup_chat(render=True)
        manager, invoke = await self.codex_tools()
        result = await manager.handle({"threadId":"t", "turnId":"r", "callId":"list",
                                       "tool":"guiting_plugin_list", "arguments":{}})
        self.assertTrue(result["success"])
        spec = next(t for t in json.loads(result["contentItems"][0]["text"])["tools"] if t["name"] == d.NAME)
        self.assertIn("shell_exec", spec["parameters"]["properties"]["action"]["enum"])
        args = dict(action="shell_exec", script="python3 -V", tree=[], files=[], outputs=[], sync=[])
        self.assertFalse((await invoke(args, "other"))["success"])
        self.assertTrue((await invoke(args))["success"])
        self.assertEqual((await self.decide(approved=False))["chat"]["state"], "declined")
        await self.decide(409)
        self.assertFalse((await self.post("read"))["current"]["jobs"])

    async def test_pinned_vm_approved_artifact_and_explicit_writeback(self):
        await self.setup_chat(render=True)
        opts = dict(source="print('demo')", name="main.py", packages="openpyxl==3.1.5", files=[self.fid],
                    tree=["src/input.csv"], outputs=["report.xlsx"], sync=["src/input.csv"])
        for extra in [dict(sync=["private.py"]), dict(outputs=["../x"]), dict(packages="test"), dict(tree=["private.py"])]:
            self.assertIn("error", await self.call("vm", **{**opts, **extra}))
        self.assertTrue((await self.call("vm", **opts))["pending"])
        b = io.BytesIO()
        with zipfile.ZipFile(b, "w") as z:
            z.writestr("artifacts/report.xlsx", b"fixture")
            z.writestr("artifacts/src/input.csv", b"edited")
        with patch.object(cloud, "sandbox", new_callable=AsyncMock, return_value=(0, "ok", b.getvalue())) as run:
            await self.worker.tick()
            run.assert_not_awaited()
            self.assertEqual((await self.decide())["chat"]["state"], "queued")
            await self.worker.tick()
            await self.worker.tick()
            self.assertEqual(run.await_count, 1)
            _, _, vm, items = run.call_args.args
            self.assertEqual(vm["packages"], opts["packages"])
            self.assertEqual([f["name"] for f in items], ["计划.md", "src/input.csv"])
        s = (await self.post("read"))["chat"]
        self.assertTrue(s["sync"])
        self.assertIn("+edited", s["changes"][0]["diff"])
        self.assertEqual((await self.post("tree_read", path="src/input.csv"))["body"], "initial")
        self.assertEqual(await self.post("download", file=s["output"]), b.getvalue())
        await self.decide(op="chat_sync")
        self.assertEqual((await self.post("tree_read", path="src/input.csv"))["body"], "edited")
        await self.decide(409, op="chat_sync")

    async def test_flat_vm_output_keeps_original_until_writeback(self):
        await self.setup_chat(render=True)
        opts = dict(source="print(1)", name="main.py", packages="", files=[self.fid],
                    tree=[], outputs=[], sync=["计划.md"])
        self.assertTrue((await self.call("vm", **opts))["pending"])
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as bundle:
            bundle.writestr("artifacts/计划.md", "edited")
        await self.decide()
        with patch.object(cloud, "sandbox", new_callable=AsyncMock, return_value=(0, "ok", buf.getvalue())):
            for _ in range(3):
                await self.worker.tick()
        state = (await self.post("read"))["chat"]
        self.assertEqual(state["changes"][0]["file"], self.fid)
        self.assertEqual(await self.post("download", file=self.fid), "一\n二".encode())
        await self.decide(op="chat_sync")
        self.assertEqual(await self.post("download", file=self.fid), b"edited")

    async def test_old_tree_only_grant_and_unconfigured_runtime(self):
        await self.setup_chat()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE desk_chat_scope SET paths=?", (json.dumps(["src/input.csv"]),))
        self.assertFalse((await self.call("inspect"))["files"])
        self.assertEqual((await self.call("read", file=self.fid, offset=0))["error"], "tree_denied")
        self.assertEqual((await self.call("ws_ls"))["data"][0]["path"], "src/input.csv")
        self.assertIn("error", await self.call("vm", source="", tree=[], files=[]))

    async def test_authorized_tool_needs_approval_before_execution(self):
        await self.create()
        fid = await self.save("词表.txt", "tide\nshore\ntide")
        tool = await self.save("去重.tool.txt", lab.SOURCE)
        self.token = (await self.post("chat_share", files=[fid, tool], token="", tree=[]))["token"]
        self.turn("请运行项目工具给词表去重")
        self.ctx = mcp.prepare(self.path, "a", 1)
        self.assertTrue((await self.call("run", file=tool, files=[fid]))["pending"])
        pending = await self.post("read")
        self.assertEqual(pending["chat"]["request"]["machine"]["source"], lab.SOURCE)
        self.assertFalse(pending["current"]["jobs"])
        await self.decide(approved=False)
        await self.worker.tick()
        self.assertEqual(len((await self.post("read"))["current"]["files"]), 2)

    async def test_revoke_blocks_queued_command(self):
        await self.setup_chat(render=True)
        args = dict(script="python3 -V", tree=[], files=[], outputs=[], sync=[])
        self.assertTrue((await self.call("shell_exec", **args))["pending"])
        await self.decide()
        await self.post("share", enabled=True, token=self.token)
        with patch.object(cloud, "sandbox", new_callable=AsyncMock) as run:
            await self.worker.tick()
            run.assert_not_awaited()
        self.assertEqual((await self.post("read"))["current"]["jobs"][0]["state"], "cancelled")

    async def test_private_job_excluded_from_hall_after_revocation(self):
        from backend import workspace_agent as agent, workspace_rooms as rooms
        await self.setup_chat()
        await self.post("hall_settings", title="中庭", profile="窗口专属", preferred="a", extended=True)
        await self.post("rules", rules="", share=True,learn=True,tools=False)
        with d.transaction(self.path) as (db,_):
            agent.post(db, self.pid, "", "me", "message", "中庭专属资料")
        self.assertTrue((await self.call("develop",prompt="私聊词表",budget=3,tree=[],files=[]))["pending"])
        await self.decide()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE api_web_generations SET status='completed'")
        self.model.side_effect=[lab.decision("answer",text="私聊结果")]
        await self.worker.tick()
        self.assertEqual((await self.status())["state"], "done")
        self.assertNotIn("中庭专属资料", str(self.model.call_args))
        self.assertNotIn("窗口专属", str(self.model.call_args))
        own=(await self.post("read"))["current"]
        self.assertIn("私聊词表",str(own["jobs"]))
        other=(await self.post("read",sid="b"))["current"]
        self.assertNotIn("私聊词表",str(other))
        self.assertNotIn("私聊结果",str(other))
        self.assertTrue(other["jobs"][0]["isolated"])
        await self.post("seen",409,sid="b",ticket=own["jobs"][0]["ticket"])
        await self.post("share",token=self.token,enabled=False)
        current=(await self.post("read"))["current"]
        self.assertNotIn("私聊词表",str(current))
        self.assertEqual([e["body"] for e in current["timeline"]],["中庭专属资料"])
        with d.transaction(self.path) as (db,scope):
            self.assertNotIn("私聊",str(rooms.history(db,self.pid,"b","api",True)))
            seq=db.execute("SELECT seq FROM desk_board WHERE body='私聊词表'").fetchone()[0]
        await self.post("hall_context",404,project=self.pid,seq=seq)
        results=await self.post("hall_search",range="all",query="私聊",start=0,end=0,before=0)
        self.assertNotIn("私聊结果",str(results))

    async def test_develop_uses_existing_agent_with_repair(self):
        await self.setup_chat()
        self.assertTrue((await self.call("develop", prompt="测试并修复", budget=4, tree=["src/input.csv"], files=[]))["pending"])
        self.model.assert_not_awaited()
        await self.decide()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE api_web_generations SET status='completed'")
        self.model.side_effect = [lab.decision("test", source="assert 1 == 0"),
                                  lab.decision("answer", text="已核对")]
        await self.worker.tick()
        self.assertEqual((await self.status())["state"], "done")
        self.assertEqual(self.model.await_count, 2)
        self.assertNotIn("private.py", str(self.model.call_args))
        self.assertIn("failure", str(self.model.call_args))
