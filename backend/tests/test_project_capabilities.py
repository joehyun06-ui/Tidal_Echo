"""A grant, a reviewed schema and a live skill revision must all remain valid."""
import json
import unittest
from unittest.mock import patch

from backend import web_mcp_chat as mcp, web_workspace as desk, web_core_settings as core
from backend import project_capabilities as caps, workspace_mcp, workspace_agent
from backend.tests import test_web_workspace as fixture, test_workspace_mcp as plugins, test_web_skill_tool as skills


class Projects(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.Workspace.asyncSetUp
    post = fixture.Workspace.post
    turn = fixture.Workspace.turn
    create = fixture.Workspace.create
    codex_tools = fixture.Workspace.codex_tools
    setup_plugin = plugins.Workbench.setup_plugin
    select = plugins.Workbench.select

    async def configure(self, enabled=True, short=False, skills=()):
        await self.post("mcp_policy", enabled=enabled, short=short, skills=list(skills))

    async def test_two_projects_and_revoked_approvals(self):
        await self.setup_plugin()
        await self.select()
        await self.configure()
        await self.post("chat_share", token="", tree=[], files=[])
        a = self.pid
        await self.create("乙")
        await self.select()
        await self.configure()
        await self.post("chat_share", token="", tree=[], files=[], sid="b")
        self.turn("使用项目的文字统计")
        ctx = mcp.prepare(self.path, "a", 1)
        alias, = ctx.catalog
        value = dict(ctx.catalog[alias], arguments={"text": "abc"})
        with ctx.store.db() as db:
            from backend import web_turn_sources as sources
            meta = json.loads(db.execute("SELECT meta FROM messages WHERE id=1").fetchone()[0])
            proof = sources.receipt(db, "api", "a", 1, meta, {"assembled":True})
            self.assertEqual(next(x for x in proof if x["kind"]=="project_tools")["count"], 1)
            self.assertIsNone(sources.receipt(db, "api", "b", 1, meta, {"assembled":True}))
            self.assertEqual(caps.chat(db, "b", 1), ({}, False))
            db.execute("""INSERT INTO messages SELECT 2,direction,kind,text,ts,json_set(meta,'$.api_session','b')
                        FROM messages WHERE id=1""")
            other, _ = caps.chat(db, "b", 2)
            self.assertNotIn(alias, other)
            self.assertEqual(other[next(iter(other))]["tool"]["name"], "text_stats")
            self.assertIsNone(caps.link(db, "unrelated"))
            for flag in ("whisper","private","ephemeral","group_chat","branch_origin","version_copy","private_room"):
                db.execute("UPDATE messages SET meta=json_set(meta,?,1) WHERE id=2", ("$."+flag,))
                self.assertEqual(caps.chat(db,"b",2), ({},False))
                db.execute("UPDATE messages SET meta=json_remove(meta,?) WHERE id=2", ("$."+flag,))
            self.assertEqual(caps.link(db, "a")[4], a)
        with self.assertRaises(mcp.McpError):
            ctx.store.propose("a", 1, dict(next(iter(other.values())), arguments={"text": "abc"}))
        aid = ctx.store.propose("a", 1, value)
        self.pid = a
        await self.post("read")
        with desk.transaction(self.path) as (db, _):
            old = workspace_mcp.proposal(db, a, self.uid, '{"text":"abc"}')
        await self.configure(enabled=False)
        self.assertFalse(mcp.prepare(self.path, "a", 1).catalog)
        await self.configure()
        with self.assertRaises(mcp.settings.SettingsError):
            ctx.store.decision("a", aid, {"revision": 0, "decision": "approve"})
        with desk.transaction(self.path) as (db, _):
            with self.assertRaises(workspace_mcp.Error):
                workspace_mcp.verify(db, a, old)
        fresh = mcp.prepare(self.path, "a", 1)
        token = (await self.post("read"))["token"]
        await self.post("share", token=token, enabled=False)
        with self.assertRaises(mcp.McpError):
            ctx.store.propose("a", 1, dict(fresh.catalog[alias], arguments={"text": "abc"}))

    async def test_skill_versions_and_no_fallback(self):
        await self.create()
        a = skills.save(self.path, "甲")
        b = skills.save(self.path, "乙")
        await self.post("chat_share", token="", tree=[])
        await self.configure(skills=[a["rev"]])
        with desk.transaction(self.path) as (db, _):
            self.assertEqual(core.freeze(db, "test", "a")["available"], [a["rev"]])
            self.assertEqual(set(core.freeze(db, "test", "b")["available"]), {a["rev"], b["rev"]})
            task = dict(project=self.pid, mem={})
            read = workspace_agent.apply(db, None, task, "skill_read", {"uid": str(a["rev"])}, None)
            self.assertEqual(read["data"]["title"], "甲")
            with self.assertRaises(workspace_mcp.Error):
                workspace_agent.apply(db, None, task, "skill_read", {"uid": str(b["rev"])}, None)
        await self.configure(enabled=False, skills=[a["rev"]])
        with desk.transaction(self.path) as (db, _):
            self.assertFalse(core.freeze(db, "test", "a"))
        await self.post("mcp_policy", 409, enabled=True, skills=[999999], short=False)
        await self.post("mcp_policy", 400, enabled=True, skills=[True], short=False)

    async def test_native_lookup_and_revoke(self):
        await self.setup_plugin()
        await self.select()
        await self.configure(short=True)
        await self.post("chat_share", token="", tree=[])
        self.turn("统计")
        manager, _ = await self.codex_tools()
        ctx = manager.context
        name, = ctx.catalog
        ctx.short = True
        for i in range(8):
            ctx.catalog["mcp_fixture_"+str(i)] = ctx.catalog[name]
        self.assertEqual(ctx.external()[0]["name"], mcp.LOADER)
        req = dict(threadId="t", turnId="r", callId="read", tool="guiting_plugin_call",
                   arguments={"name": mcp.LOADER, "arguments":{"name":name}})
        reply = await manager.handle(req)
        self.assertTrue(reply["success"], reply)
        await self.configure(enabled=False)
        self.assertFalse((await manager.handle(dict(req, callId="read2")))["success"])

    async def test_short_menu_lookup_no_invocation(self):
        await self.setup_plugin()
        await self.select()
        await self.configure(short=True)
        await self.post("chat_share", token="", tree=[])
        self.turn("统计")
        ctx = mcp.prepare(self.path, "a", 1)
        alias, = ctx.catalog
        # Force a large catalogue without contacting a remote provider.
        for i in range(8):
            ctx.catalog["mcp_fixture_"+str(i)] = ctx.catalog[alias]
        self.assertEqual(ctx.external()[0]["name"], mcp.LOADER)
        with patch.object(ctx.store, "propose") as propose:
            with self.assertRaises(mcp.McpError):
                await ctx.invoke(alias, {"text": "hi"})
            reply = json.loads(await ctx.invoke(mcp.LOADER, {"name":alias}))
            self.assertEqual(reply["tool"]["parameters"], ctx.catalog[alias]["tool"]["inputSchema"])
            self.assertIn(alias, [x["name"] for x in ctx.external()])
            with self.assertRaises(mcp.McpError):
                await ctx.invoke(alias, {"command":"test"})
            fallback = json.loads(await ctx.invoke(mcp.LOADER, {"name":"shell_exec"}))
            self.assertEqual(fallback["status"], "catalog_restored")
            self.assertFalse(fallback["executed"] or fallback["retry"])
            self.assertNotIn(mcp.LOADER, [x["name"] for x in ctx.external()])
            propose.assert_not_called()
