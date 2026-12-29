"""Both ordinary-chat adapters exercise the same three-line fixture. No paid services."""
import asyncio
import base64
import io
import json
import sqlite3
import threading
import unittest
from contextlib import closing
from unittest.mock import patch

from PIL import Image
from backend import web_workspace as desk, web_mcp_chat as mcp, workspace_studio as studio
from backend.tests import test_workspace_chat as fixture, test_workspace_lab as lab

SOURCE = "tide\nshore\ntide"
RESULT = "tide\nshore"
SCRIPT = studio.GUIDE["tool"]["example"]


class Cases:
    asyncSetUp = fixture.Chat.asyncSetUp
    create = fixture.Chat.create
    post = fixture.Chat.post
    save = fixture.Chat.save
    status = fixture.Chat.status
    decide = fixture.Chat.decide
    turn = fixture.Chat.turn
    codex_tools = fixture.Chat.codex_tools

    async def prepare(self, images=False):
        self.provider = self.channel
        await self.create("词表")
        self.fid = await self.save("词表.txt", SOURCE)
        self.hidden = await self.save("未选.txt", "tide\nsecret")
        self.tool = await self.save("工具.tool.txt", SCRIPT)
        await self.post("tree_write", path="other/未选.txt", digest="", body="secret")
        pictures = []
        if images:
            buf = io.BytesIO()
            Image.new("RGB", (90, 60), "blue").save(buf, "JPEG")
            for title in ("示例", "未选"):
                p = await self.post("hall_photo", title=title, jpeg=base64.b64encode(buf.getvalue()).decode())
                pictures.append(p["current"]["photos"][0]["id"])
        self.token = (await self.post("chat_share", files=[self.fid], tree=[], photos=pictures[:1], token=""))["token"]
        self.turn("请在项目里查找、修改图片和文件，运行工具给词表去重")
        if self.channel == "api":
            self.ctx = mcp.prepare(self.path, "a", 1)
            definitions = self.ctx.definitions()
        else:
            manager, self.invoke = await self.codex_tools()
            reply = await manager.handle(dict(threadId="t", turnId="r", callId="list",
                                              tool="guiting_plugin_list", arguments={}))
            definitions = json.loads(reply["contentItems"][0]["text"])["tools"]
        spec = next(t for t in definitions if t["name"] == desk.NAME)
        actions = set(spec["parameters"]["properties"]["action"]["enum"])
        self.assertTrue({"recipe", "ask", "photo", "glob", "replace", "ws_grep"} <= actions)
        self.assertFalse({"vm", "shell_exec"} & actions)
        return pictures

    async def call(self, action, **args):
        query = dict(action=action, **args)
        if self.channel == "api":
            return json.loads(await self.ctx.invoke(desk.NAME, query))
        result = await self.invoke(query)
        return json.loads(result["contentItems"][0]["text"])

    async def proposal(self, source=SCRIPT):
        req = await self.call("recipe", files=[self.fid], tree=[], source=source, name="去重.txt", sync=["词表.txt"])
        self.assertTrue(req["pending"] and not req["executed"])
        info = (await self.post("read"))["chat"]
        self.assertEqual(info["request"]["inputs"], ["词表.txt"])
        self.assertEqual(info["request"]["machine"]["source"], source)
        return info["ticket"]

    async def test_filter_preview_glob_and_search(self):
        photo, hidden = await self.prepare(True)
        view = await self.call("inspect")
        self.assertEqual(view["tree"], [])
        self.assertNotIn("未选", str(view))
        self.assertEqual([r["id"] for r in view["files"]], [self.fid])
        for pattern in ("*.txt", "**/词?.txt", "词[表].txt"):
            found = await self.call("glob", pattern=pattern)
            self.assertEqual(found["files"], view["files"])
            self.assertFalse(found["tree"])
        hits = (await self.call("ws_grep", query="tide"))["data"]
        self.assertEqual(hits, [["词表.txt", 1, "tide"], ["词表.txt", 3, "tide"]])
        self.assertEqual((await self.call("read", file=self.fid, offset=0))["text"], SOURCE)
        for action, kwargs in (
            ("read", dict(file=self.hidden, offset=0)), ("replace", dict(file=self.hidden, digest="", text="x")),
            ("develop", dict(files=[self.hidden], tree=[], budget=3, prompt="test")),
            ("recipe", dict(files=[self.hidden], tree=[], name="去重.txt", source=SCRIPT, sync=[])),
            ("run", dict(file=self.tool, files=[self.fid])), ("photo", dict(photo=hidden))
        ):
            self.assertEqual((await self.call(action, **kwargs))["error"], "tree_denied")
        if self.channel == "api":
            jpeg = (await self.call("photo", photo=photo))["preview"]
        else:
            items = (await self.invoke({"action": "photo", "photo": photo}))["contentItems"]
            self.assertNotIn("preview", items[0]["text"])
            self.assertEqual(items[1]["type"], "inputImage")
            jpeg = items[1]["imageUrl"].split(",")[1]
        self.assertEqual(Image.open(io.BytesIO(base64.b64decode(jpeg))).size, (90, 60))

    async def test_real_offline_script_recovery_and_second_approval(self):
        await self.prepare()
        ticket = await self.proposal()
        self.assertEqual(await self.status("b"), {})
        self.assertEqual((await self.status())["mid"], 1)
        await self.post("read", 409, ticket=desk.new_id())
        await self.decide()
        await self.decide(409)
        with patch.object(studio, "execute", wraps=studio.execute) as execute:
            for _ in range(4):
                await self.worker.tick()
            execute.assert_called_once_with({"source": SCRIPT, "files": [SOURCE]})
        state = (await self.post("read", ticket=ticket))["chat"]
        self.assertEqual(state["state"], "done")
        self.assertTrue(state["sync"])
        self.assertEqual(state["changes"][0]["file"], self.fid)
        self.assertIn("-tide", state["changes"][0]["diff"])
        for _ in range(2):
            self.assertEqual(await self.post("download", file=state["output"]), RESULT.encode())
        self.assertEqual(await self.post("download", file=self.fid), SOURCE.encode())
        await self.decide(op="chat_sync")
        await self.decide(409, op="chat_sync")
        self.assertEqual(await self.post("download", file=self.fid), RESULT.encode())
        self.assertEqual(len((await self.status())["history"]), 1)

    async def test_concurrent_edit_blocks_sync(self):
        await self.prepare()
        await self.proposal()
        await self.decide()
        for _ in range(3):
            await self.worker.tick()
        await self.post("read")
        await self.post("save", name="词表.txt", text="new", file=self.fid)
        self.assertEqual(await self.decide(409, op="chat_sync"), "tree_conflict")
        self.assertEqual(await self.post("download", file=self.fid), b"new")

    async def test_cancel_in_flight_without_late_output(self):
        await self.prepare()
        ticket = await self.proposal()
        await self.decide()
        await self.worker.tick()
        started, release = threading.Event(), threading.Event()
        execute = studio.execute

        def blocked(data):
            started.set()
            release.wait(timeout=6)
            return execute(data)

        with patch.object(studio, "execute", blocked):
            task = asyncio.create_task(self.worker.tick())
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 3))
                self.assertEqual((await self.status())["state"], "running")
                self.assertEqual(await self.status("b"), {})
                self.assertEqual((await self.post("read", ticket=ticket))["chat"]["state"], "running")
                await self.post("cancel", ticket=ticket)
            finally:
                release.set()
                await task
        state = await self.post("read", ticket=ticket)
        self.assertEqual(state["chat"]["state"], "cancelled")
        self.assertEqual(len(state["current"]["files"]), 3)
        self.assertEqual(await self.post("download", file=self.fid), SOURCE.encode())

    async def test_question_before_and_during_development(self):
        await self.prepare()
        request = await self.call("ask", question="如何排序？", prompt="整理词表", files=[], tree=[], budget=4)
        self.assertTrue(request["pending"])
        first = await self.status()
        self.assertTrue(first["question"])
        await self.decide(400, answer="")
        self.assertEqual(await self.status("b"), {})
        self.assertTrue((await self.post("read", ticket=first["ticket"]))["chat"]["question"])
        await self.decide(answer="保留原顺序")
        await self.decide(409, answer="不要重复")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE api_web_generations SET status='completed'")
        model = self.model if self.channel == "api" else self.native
        model.side_effect = [lab.decision("ask", text="保存到哪里？"), lab.decision("answer", text="已核对")]
        await self.worker.tick()
        self.assertIn("保留原顺序", str(model.call_args))
        self.assertTrue((await self.status())["question"])
        self.assertEqual(await self.status("b"), {})
        j = (await self.post("read", ticket=first["ticket"]))["current"]["jobs"][0]
        answer = dict(ticket=j["ticket"], nonce=j["approval"]["nonce"], target="", provider="", answer="先预览")
        await self.post("approve", 409, sid="b", **answer)
        await self.post("approve", **answer)
        await self.post("approve", 409, **answer)
        await self.worker.tick()
        self.assertEqual(model.await_count, 2)
        self.assertIn("先预览", str(model.call_args))
        self.assertEqual((await self.status())["state"], "done")

    async def test_failed_script_is_not_replayed(self):
        await self.prepare()
        await self.proposal("assert 1 == 0")
        await self.decide()
        for _ in range(4):
            await self.worker.tick()
        s = await self.status()
        self.assertEqual((s["state"], s["reason"]), ("failed", "assertion"))
        self.assertEqual(await self.post("download", file=self.fid), SOURCE.encode())


class Api(Cases, unittest.IsolatedAsyncioTestCase):
    channel = "api"


class Codex(Cases, unittest.IsolatedAsyncioTestCase):
    channel = "codex"


class SharedProject(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.Chat.asyncSetUp
    create = fixture.Chat.create
    post = fixture.Chat.post
    save = fixture.Chat.save
    turn = fixture.Chat.turn
    status = fixture.Chat.status
    codex_tools = fixture.Chat.codex_tools

    async def test_same_project_distinct_authorizations_and_stale_second_writer(self):
        await self.create()
        fid = await self.save("words.txt", SOURCE)
        await self.save("other.txt", "private")
        a = (await self.post("chat_share", sid="a", token="", tree=[], files=[fid]))["token"]
        b = (await self.post("chat_share", sid="b", token="", tree=[], files=[fid]))["token"]
        self.assertNotEqual(a, b)
        self.turn("请修改项目词表，去掉重复行")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""INSERT INTO messages SELECT 2,direction,kind,text,ts,
                        json_set(meta,'$.api_session','b','$.client_request_id',?) FROM messages WHERE id=1""",
                       (desk.new_id(),))
            db.execute("INSERT INTO api_web_generations VALUES('b',2,'running')")
        _, native = await self.codex_tools()
        api = mcp.prepare(self.path, "b", 2)

        async def call(channel, action, **more):
            args = dict(action=action, **more)
            if channel == "api":
                return json.loads(await api.invoke(desk.NAME, args))
            return json.loads((await native(args))["contentItems"][0]["text"])

        for channel in ("api", "codex"):
            items = (await call(channel, "inspect"))["files"]
            self.assertEqual([f["id"] for f in items], [fid])
            doc = await call(channel, "read", file=fid, offset=0)
            self.assertEqual(doc["text"], SOURCE)
            req = await call(channel, "replace", file=fid, digest=doc["digest"], text=RESULT)
            self.assertTrue(req["pending"])
        one, two = await self.status("a"), await self.status("b")
        self.assertNotEqual(one["ticket"], two["ticket"])
        self.assertEqual((one["mid"], two["mid"]), (1, 2))
        await self.post("read", 409, sid="b", ticket=one["ticket"])
        for sid, state in (("a", one), ("b", two)):
            review = (await self.post("read", sid=sid, ticket=state["ticket"]))["chat"]
            self.assertIn("-tide", review["request"]["diff"])
        await self.post("chat_decide", sid="b", token=b, ticket=two["ticket"], approved=True)
        self.assertEqual((await self.status("a"))["state"], "expired")
        await self.post("chat_decide", 409, sid="a", token=a, ticket=one["ticket"], approved=True)
        self.assertEqual(await self.post("download", file=fid), RESULT.encode())
