"""Synthetic studio inputs; no account, network or paid model."""
import asyncio
import json
import unittest
from unittest.mock import patch

from backend import web_workspace as d, workspace_studio as studio, web_mcp_chat as mcp
from backend.tests import test_web_workspace as fixture

APP = studio.GUIDE["app"]["example"]
TOOL = studio.GUIDE["tool"]["example"]


class Studio(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.Workspace.asyncSetUp
    post = fixture.Workspace.post
    create = fixture.Workspace.create
    save = fixture.Workspace.save
    turn = fixture.Workspace.turn
    latest = fixture.Workspace.latest
    control = fixture.Workspace.control

    async def test_executes_closed_recipe_with_tests_and_output(self):
        await self.create()
        tool = await self.save("去重.tool.txt", TOOL)
        data = await self.save("资料.txt", "a\nb\na")
        for n in (1, 2):
            result = await self.post("run", file=tool, files=[data])
            self.assertEqual(result["tests"], 2)
            self.assertEqual((await self.post("file", file=result["file"]))["text"], "a\nb")
            self.assertEqual(result["name"] == "去重.txt", n == 1)
            await self.post("read")
        self.assertEqual(len((await self.post("read"))["current"]["files"]), 4)
        self.model.assert_not_awaited()

    async def test_failed_assert_does_not_publish(self):
        await self.create()
        tool = await self.save("断言.tool.txt", 'emit("x.txt","ignored")\nassert 1 == 2')
        self.assertEqual(await self.post("run", file=tool, files=[]), {"failure": "assertion", "line": 2})
        self.assertEqual(len((await self.post("read"))["current"]["files"]), 1)

    async def test_restricted_language_and_limits(self):
        def run(source):
            return studio.execute({"files": ["alpha"], "source": source})

        for invalid in ["import os", "def f(): pass", "files.count('a')", "open('missing')",
                        "while True: pass", 'x = "abc" * 20000000', 'emit("u.txt", files[2])',
                        'emit("a.txt", "x")\nemit("b.txt", "y")', "x = 1", "x = 2 ** 3",
                        "s = 10000000000000", "for i in [1]*100: pass"]:
            self.assertIn("failure", await asyncio.to_thread(run, invalid))
        with self.assertRaisesRegex(d.Error, "filename"):
            await asyncio.to_thread(run, 'emit("../x.md","ignored")')
        with self.assertRaisesRegex(d.Error, "filename"):
            await asyncio.to_thread(run, 'emit("x.tool.txt","ignored")')
        with patch.object(studio.subprocess, "run", side_effect=studio.subprocess.TimeoutExpired("closed", 4)):
            with self.assertRaisesRegex(d.Error, "sandbox_limit"):
                run("x = 2")

    async def test_loop_transform_and_minimal_process(self):
        source = ('values = []\nfor row in column(files[0], 1):\n'
                  '    if row != "":\n        values = values + [upper(strip(row))]\n'
                  'assert len(values) == 2\nemit("整理.md", join(sorted(values), ", "))')
        with patch.object(studio.subprocess, "run", wraps=studio.subprocess.run) as proc:
            r = await asyncio.to_thread(studio.execute, {"source": source, "files": ["1,b\n2,a\n3,"]})
        self.assertEqual(r["body"], b"A, B")
        self.assertTrue(proc.call_args.kwargs["close_fds"])
        self.assertFalse(proc.call_args.kwargs.get("shell", False))
        self.assertEqual(set(proc.call_args.kwargs["env"])-{"SYSTEMROOT", "LD_LIBRARY_PATH"}, set())
        self.assertNotIn(source, str(proc.call_args.args))

    async def test_duplicate_inputs_and_stale_revision(self):
        await self.create()
        tool = await self.save("tool.tool.txt", TOOL)
        f = await self.save()
        await self.post("run", 400, file=tool, files=[f, f])
        await self.post("run", 400, file=tool, files=[tool])
        await self.post("run", 409, rev=self.rev-1, file=tool, files=[f])
        original = studio.execute

        def concurrent(payload):
            d.owner(self.path, dict(op="edit", id=self.pid, sid="a", title="changed", brief="", rev=self.rev))
            return original(payload)

        with patch.object(studio, "execute", concurrent):
            await self.post("run", 409, file=tool, files=[f])
        self.assertEqual(len((await self.post("read"))["current"]["files"]), 2)

    async def test_tools_are_copies_not_ambient_grants(self):
        await self.create()
        tool = await self.save("收藏版.tool.txt", TOOL)
        lib = await self.post("collect", file=tool)
        item = lib["tools"][0]
        self.assertNotIn("source", item)
        await self.post("collect", 409, file=tool)
        await self.post("delete")
        await self.create("第二份")
        self.assertEqual((await self.post("read"))["current"]["files"], [])
        await self.post("import", tool=item["id"])
        p = (await self.post("read"))["current"]
        imported = p["files"][0]["id"]
        await self.post("forget", tool=item["id"])
        self.assertEqual((await self.post("file", file=imported))["text"], TOOL)
        self.assertEqual((await self.post("library"))["tools"], [])

    async def test_interactive_state_revision_and_edit(self):
        await self.create()
        app = await self.save("旅行.app.json", json.dumps(APP))
        s = await self.post("app", file=app)
        self.assertEqual(s["values"], [[[]], [3, None]])
        s["values"][0][0].append("车票")
        s["values"][1][0] = 5
        saved = await self.post("app_save", file=app, version=0, values=s["values"])
        self.assertEqual(saved["version"], 1)
        await self.post("app_save", 409, file=app, version=0, values=s["values"])
        self.assertEqual((await self.post("app", file=app, sid="b"))["values"], s["values"])
        s["values"][1][0] = 500
        await self.post("app_save", 400, file=app, version=1, values=s["values"])
        await self.post("save", file=app, name="另一版.app.json", text=json.dumps(APP))
        self.assertEqual((await self.post("app", file=app))["version"], 0)

    async def test_invalid_app_and_untrusted_actions(self):
        await self.create()
        for spec in [None, {}, dict(APP, script="x"), {"title": "t", "pages": []},
                     dict(APP, pages=[dict(APP["pages"][0], open="kitchen")]),
                     dict(APP, pages=[{"title": "t", "items": [{"kind": "html", "label": "x"}]}])]:
            self.assertEqual(await self.post("save", 400, name="无效.app.json", file="", text=json.dumps(spec)),
                             "app_format")
        await self.post("save", 400, name="大.tool.txt", file="", text="x"*10001)

    async def test_chat_creates_app_and_runs_restricted_tool(self):
        await self.create()
        tool = await self.save("去重.tool.txt", TOOL)
        f = await self.save()
        await self.post("share", token="", enabled=True)
        self.turn("给项目做个小应用并运行工作区里的去重工具")
        c = mcp.prepare(self.path, "a", 1)
        self.assertIn(".app.json", await c.invoke(d.NAME, {"action": "guide"}))
        self.assertIn("success", await c.invoke(d.NAME, {"action": "save", "name": "行李.app.json",
                                                       "text": json.dumps(APP)}))
        args = {"action": "run", "file": tool, "files": [f]}
        self.assertIn("success", await c.invoke(d.NAME, args))
        self.assertIn("already_saved", await c.invoke(d.NAME, args))
        self.turn("只看一下项目，不要运行工具")
        self.assertIn("ask_first", await c.invoke(d.NAME, args))

    async def pair(self, first="api", reviewer="b", status=200):
        self.ticket = d.new_id()
        self.types = {"a": first, "b": "codex" if first == "api" else "api"}
        auth = self.worker.integration.session_authority
        auth.row_for_session = lambda sid: {"provider": self.types[sid]}
        auth.provider_for_session = lambda sid: self.types[sid]
        self.model.return_value = {"outcome": "success", "text": "来自 API"}
        self.native.return_value = {"outcome": "success", "text": "来自 Codex"}
        return await self.post("start", status, ticket=self.ticket, provider=first, kind="pair", prompt="校对",
                               files=[], reviewer=reviewer)

    async def test_pair_handoff_only_draft_and_selected_content(self):
        await self.create()
        await self.save("无关.md", "没有勾选")
        await self.pair()
        await self.worker.tick()
        j = await self.latest()
        self.assertEqual(j["reviewing"], 1)
        await self.control("pause")
        await self.worker.tick()
        self.native.assert_not_awaited()
        await self.control("resume")
        await asyncio.gather(self.worker.tick(), self.worker.tick())
        await self.worker.tick()
        self.native.assert_awaited_once()
        self.model.assert_awaited_once()
        self.assertEqual(self.native.await_args.args[1], "b")
        self.assertEqual(self.model.await_args.kwargs["session_id"], "a")
        self.assertNotIn("没有勾选", str(self.model.await_args)+str(self.native.await_args))
        self.assertEqual(json.loads(self.native.await_args.args[-1])["first_draft"], "来自 API")
        j = await self.latest()
        report = (await self.post("file", file=j["output"]))["text"]
        self.assertIn("来自 API", report)
        self.assertIn("来自 Codex", report)

    async def test_reverse_pair_and_distinct_participants(self):
        await self.create()
        await self.pair("codex", reviewer="a", status=409)
        await self.pair("codex")
        for _ in range(3):
            await self.worker.tick()
        self.assertIn("来自 Codex", self.model.await_args.args[0][-1]["content"])
        self.assertEqual((await self.latest())["state"], "done")

    async def test_pair_lost_authority_no_second_call(self):
        await self.create()
        await self.pair()
        await self.worker.tick()
        self.types["b"] = "api"
        await self.worker.tick()
        self.native.assert_not_awaited()
        self.assertEqual((await self.latest())["state"], "failed")
        with d.transaction(self.path) as (db, _):
            self.assertEqual(db.execute("SELECT count(*) FROM desk_reviews").fetchone()[0], 0)

    async def test_cancel_clears_first_draft(self):
        await self.create()
        await self.pair()
        await self.worker.tick()
        await self.control("cancel")
        await self.worker.tick()
        self.native.assert_not_awaited()
        with d.transaction(self.path) as (db, _):
            self.assertEqual(db.execute("SELECT count(*) FROM desk_reviews").fetchone()[0], 0)
