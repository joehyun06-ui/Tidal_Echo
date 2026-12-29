"""Only binding-checked, in-turn source metadata may reach reply details."""
import json
import sqlite3
import unittest
from contextlib import closing

from backend import web_public_process as process, web_turn_sources as proof, web_mcp_chat as mcp
from backend.tests import test_workspace_chat as fixture


class SourceTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.Chat.asyncSetUp
    post = fixture.Chat.post
    create = fixture.Chat.create
    save = fixture.Chat.save
    turn = fixture.Chat.turn
    codex_tools = fixture.Chat.codex_tools

    async def check_files(self, channel):
        await self.create()
        a = await self.save("A.md", "hidden-content"*350)
        b = await self.save("B.md", "hidden-content")
        c = await self.save("sk-private-credential.md", "do-not-expose")
        await self.save("other.md", "do-not-expose")
        await self.post("chat_share", files=[a,b,c], tree=[], token="")
        self.turn("请查看项目里的文件")
        if channel == "codex":
            manager, native = await self.codex_tools()
            await manager.handle(dict(threadId="t", turnId="r", callId="list", tool="guiting_plugin_list", arguments={}))
            async def call(args):
                self.assertTrue((await native(args))["success"])
        else:
            ctx = mcp.prepare(self.path,"a",1)
            async def call(args):
                self.assertEqual(json.loads(await ctx.invoke("guiting_workspace",args))["status"], "success")
        with closing(sqlite3.connect(self.path)) as db:
            source = json.loads(db.execute("SELECT meta FROM messages WHERE id=1").fetchone()[0])
            def report(done=False):
                return process.snapshot(db, channel, "a", 1, source, final=done, completed=done)
            def files(done=False):
                data = report(done)
                self.assertNotRegex(json.dumps(data), "hidden-content|credential|other.md|do-not-expose")
                return {f.get("label"): f["state"] for f in data["materials"] if f["kind"]=="file"}
            await call({"action":"inspect"})
            self.assertEqual(files()["A.md"], "available")
            await call({"action":"read","file":a,"offset":4000})
            self.assertEqual(files()["A.md"],"partial")
            await call({"action":"read","file":a,"offset":0})
            self.assertEqual(files()["A.md"],"read")
            self.assertNotIn("materials",process.snapshot(db,channel,"a",2,source))
            self.assertNotIn("materials",process.snapshot(db,channel,"a",1,dict(source,private=True)))
            self.assertEqual(files(True),{"A.md":"read","B.md":"unread",None:"unread"})
            self.assertFalse(db.execute("SELECT * FROM web_input_receipts").fetchall())

    async def test_api(self):
        await self.check_files("api")

    async def test_codex(self):
        await self.check_files("codex")

    def test_scene_is_separate_and_no_body(self):
        with closing(sqlite3.connect(":memory:")) as db:
            source = dict(web_context_v1=dict(version=1, world=dict(title="河",fields={"setting":"PRIVATE"},
                          scene={"facts":["PRIVATE"],"past":["PRIVATE"]})))
            data = proof.receipt(db,"api","a",1,source,{"assembled":True})
            self.assertEqual([x["kind"] for x in data],["world","field","lore","past"])
            self.assertNotIn("PRIVATE",str(data))

    def test_only_frozen_skill_versions(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE web_core_documents(rev,kind,title,used,skill_mode)")
            db.executemany("INSERT INTO web_core_documents VALUES(?, 'skill',?,1,?)",
                           [(1,"固定","resident"),(2,"备用","model"),(3,"无关","model")])
            source = dict(web_context_v1=dict(version=1,core_refs={"ids":[1],"available":[2]}))
            data = proof.receipt(db,"api","a",1,source,{"assembled":True})
            self.assertEqual([x["state"] for x in data[:2]],["read","available"])
            proof.update(db,("codex","a",1),lambda r:r.update(skills=[2],reused=True))
            data = proof.receipt(db,"codex","a",1,source,{})
            self.assertEqual([x["state"] for x in data[:2]],["unknown","read"])
            self.assertNotIn("无关",str(data))
