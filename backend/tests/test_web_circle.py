"""Temporary single-owner relay and paired model fixtures only."""
from contextlib import closing
import hashlib
import io
import json
from pathlib import Path
import secrets
import sqlite3
import tempfile
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from fastapi import FastAPI, HTTPException
import httpx
from PIL import Image

from backend import web_circle as circle, web_session_context as ctx, web_relationship as rel
from backend import api_mcp_model, web_mcp_chat as mcp, codex_mcp_chat as native, codex_generation_store as jobs


def photo():
    output = io.BytesIO()
    pic = Image.new("RGB", (620, 360), "coral")
    exif = Image.Exif()
    exif[270] = "do-not-retain"
    pic.save(output, format="JPEG", exif=exif)
    return output.getvalue()


def command(op, pid=0, text="", parent=0, slot=0):
    return dict(action=op, post_id=pid, text=text, reply_to=parent, photo_index=slot)


class Circle(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name) / "relay.db"
        app = FastAPI()

        def auth(req):
            if req.headers.get("authorization") != "Bearer fixture":
                raise HTTPException(401)
        circle.install(SimpleNamespace(app=app, DB_PATH=self.path, check_auth=auth))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                        base_url="https://local", headers={"Authorization": "Bearer fixture"})
        self.addAsyncCleanup(self.client.aclose)
        self.endpoint = "/app/circle"
        self.read = dict(op="feed", before=0, author="")

    async def send(self, **data):
        r = await self.client.post(self.endpoint, json=data)
        self.assertIn("no-store", r.headers["Cache-Control"])
        return r

    async def publish(self):
        r = await self.client.post(self.endpoint, data={"request": "f"*32, "text": "今天的日落"},
                                   files=[("photo", ("x.jpg", photo(), "image/jpeg"))])
        self.assertEqual(r.status_code, 200, r.text[:120])
        return r.json()["id"]

    def turn(self, **extra):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY,direction,kind,meta)")
            db.execute("CREATE TABLE IF NOT EXISTS api_web_generations(session_id,message_id,status)")
            db.execute("INSERT INTO api_web_generations VALUES('a',1,'running')")
            meta = dict(channel="web", source="relay", api_session="a", **extra)
            meta[ctx.META_KEY] = dict(version=ctx.CURRENT_VERSION, remarks=rel.freeze(db))
            if extra.get("world"):
                meta[ctx.META_KEY]["world"] = {"id": "demo"}
            db.execute("INSERT OR REPLACE INTO messages VALUES(1,'in','user',?)", (json.dumps(meta),))

    async def test_only_header_auth_no_scope_override_or_alternate_audiences(self):
        for headers, suffix in [({"authorization": ""}, "?token=fixture"), ({"authorization": "Bearer bad"}, "")]:
            self.assertEqual((await self.client.post(self.endpoint+suffix, json=self.read, headers=headers)).status_code, 401)
        self.assertEqual((await self.client.get(self.endpoint)).status_code, 405)
        self.assertFalse(circle.database(self.path).exists())
        for field in ["author", "scope", "relationship_id", "audience", "url", "friend"]:
            self.assertEqual((await self.send(op="post", text="a", request="f"*32, **{field:"ai"})).status_code, 400)
        for op in ["invite", "share", "follow", "forward"]:
            self.assertEqual((await self.send(op=op)).status_code, 400)
        self.assertEqual((await self.send(**self.read)).json()["posts"], [])

    async def test_private_photo_cleanup_and_safe_rejection(self):
        p = await self.publish()
        self.assertEqual(await self.publish(), p)
        data = dict(op="photo", post=p, slot=1, thumb=False)
        r = await self.send(**data)
        self.assertEqual(r.headers["content-type"], "image/jpeg")
        self.assertNotIn(b"do-not-retain", r.content)
        self.assertFalse(Image.open(io.BytesIO(r.content)).getexif())
        self.assertEqual((await self.client.post(self.endpoint, json=data, headers={"authorization":""})).status_code,401)
        for body in [b"<svg></svg>", b"not an image"]:
            r = await self.client.post(self.endpoint, data={"request":"1"*32, "text":"x"},
                                       files={"photo": ("x.jpg",body,"image/jpeg")})
            self.assertEqual(r.status_code, 400)
        self.assertTrue((await self.send(op="remove", post=p, comment=0)).json()["removed"])
        self.assertEqual((await self.send(**data)).status_code,404)
        self.assertEqual(await self.publish(),p)
        self.assertFalse((await self.send(**self.read)).json()["posts"])
        with closing(sqlite3.connect(circle.database(self.path))) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM photos").fetchone()[0],0)

    async def test_two_authors_and_exactly_once_comments(self):
        p = await self.publish()
        self.turn()
        tools = mcp.prepare(self.path,"a",1)
        self.assertIn(circle.NAME, [x["name"] for x in tools.definitions()])

        async def call(op, *args):
            return json.loads(await tools.invoke(circle.NAME, command(op,*args)))
        self.assertEqual((await call("like",p))["status"],"read_first")
        self.assertEqual((await call("feed"))["posts"][0]["author"],"user")
        for _ in range(2):
            self.assertTrue((await call("like",p))["liked"])
        self.assertTrue((await call("photo",p,"",0,1))["preview"])
        await self.send(op="like",post=p,liked=True)
        parent = (await self.send(op="comment",post=p,parent=0,request="c"*32,text="风很轻")).json()["id"]
        self.assertEqual((await call("comment",p,"看到了",parent))["status"],"success")
        self.assertNotEqual((await call("comment",p,"看到了",parent))["status"],"success")
        mine = (await call("post",0,"从窗口望出去"))["id"]
        self.assertEqual((await self.send(op="comment",post=mine,parent=parent,request="d"*32,text="错位")).status_code,404)
        rows = (await self.send(**self.read)).json()["posts"]
        self.assertEqual([r["author"] for r in rows],["ai","user"])
        self.assertEqual(set(rows[1]["likes"]),{"user","ai"})
        self.assertEqual([c["author"] for c in rows[1]["comments"]],["user","ai"])
        self.assertEqual(rows[1]["comments"][1]["parent"],parent)
        await self.send(op="remove",post=p,comment=parent)
        await self.send(op="like",post=p,liked=False)
        older = (await self.send(op="feed",before=mine,author="user")).json()["posts"][0]
        self.assertEqual(older["likes"],["ai"])
        self.assertIsNone(older["comments"][0]["parent"])
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE api_web_generations SET status='done'")
        self.assertEqual((await call("feed"))["status"],"stale")

    async def test_private_scope_and_turn_revocation(self):
        p = await self.publish()
        for marker in ["private","ephemeral","whisper","world","autonomous","sensitive"]:
            self.turn(**{marker:True})
            self.assertIsNone(mcp.prepare(self.path,"a",1).circle)
        self.turn()
        tools = mcp.prepare(self.path,"a",1)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE web_relationship SET relationship_id=?", (secrets.token_hex(16),))
        self.assertEqual((await self.send(**self.read)).json()["posts"],[])
        self.assertEqual((await self.send(op="photo",post=p,slot=1,thumb=True)).status_code,404)
        self.assertEqual(json.loads(await tools.invoke(circle.NAME,command("feed")))["status"],"stale")

    async def test_api_image_only_on_request_in_this_turn(self):
        post = await self.publish()
        self.turn()
        for responses_mode in [False, True]:
            tools = mcp.prepare(self.path, "a", 1)
            legacy = SimpleNamespace(_uses_responses_api=lambda _: responses_mode, LOOP_ASSISTANT_MAX_CHARS=1024)
            rounds, original = [], [{"role":"user","content":"look"}]

            async def trip(_, route, history, definitions, sink, *, responses):
                rounds.append(list(history))
                if len(rounds) == 3:
                    return "done", {}, [], []
                cmd = command("feed") if len(rounds) == 1 else command("photo", post, slot=1)
                return "", {}, [] if responses else {}, [(str(len(rounds)), circle.NAME, cmd)]

            with patch.object(api_mcp_model, "round_trip", trip):
                result = await api_mcp_model.run(legacy, {"model":"fixture"}, original, tools, None)
            self.assertEqual(result["outcome"], "success")
            self.assertNotIn("base64", str(rounds[:2]))
            self.assertNotIn("base64", str(rounds[2][:-1]))
            self.assertTrue(rounds[2][-1]["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,"))
            self.assertEqual(original, [{"role":"user","content":"look"}])

    async def test_native_owner_bound_image_and_text(self):
        p = await self.publish()
        self.turn()
        gen = self.path.with_name("native.db")
        jobs.initialize(gen)
        jobs.pin_session(gen, api_session="a", model="fixture", model_provider="openai", reasoning_effort=None,
                         persona_hash=hashlib.sha256(b"fixture").hexdigest())
        jobs.enqueue_job(gen, api_session="a", canonical_message_id=1, input_digest="a"*64,
                         generation_id="codex-gen-1", client_message_id="client-1", callback_identity="callback-1")
        job = jobs.claim_next_job(gen)
        jobs.begin_thread_dispatch(gen,job_id=job["id"],thread_attempt_id="try",cwd=str(self.path.parent))
        jobs.bind_session_thread(gen,job_id=job["id"],thread_attempt_id="try",thread_id="t",cwd=str(self.path.parent))
        jobs.begin_turn_dispatch(gen,job_id=job["id"])
        jobs.record_turn_started(gen,job_id=job["id"],turn_id="r")
        manager = native.Manager(self.path,gen)
        manager.record_thread("thread/start",{},{"thread":{"id":"t"}})
        await manager.begin(job)
        self.addAsyncCleanup(manager.finish)

        async def invoke(args, thread="t"):
            return await manager.handle(dict(threadId=thread,turnId="r",callId=secrets.token_hex(8),
                tool="guiting_plugin_call",arguments={"name":circle.NAME,"arguments":args}))
        self.assertFalse((await invoke(command("feed"),"other"))["success"])
        self.assertTrue((await invoke(command("feed")))["success"])
        response = await invoke(command("photo",p,slot=1))
        self.assertEqual(response["contentItems"][1]["type"],"inputImage")
        self.assertNotIn("preview",response["contentItems"][0]["text"])
        self.assertTrue((await invoke(command("comment",p,"晚霞很漂亮")))["success"])
        self.assertEqual((await self.send(**self.read)).json()["posts"][0]["comments"][0]["author"],"ai")
