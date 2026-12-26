"""Server-side V106 acceptance with local SQLite and synthetic Notion only."""
import json
import os
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend import web_worlds as books, web_session_context as ctx, web_world_archive as export
from backend import web_session_context_routes as routes
from backend.tests import test_web_session_context as chat, test_usage_ledger_creation as creation
from backend.api_web_generation import input_messages
from backend.codex_generation_images import load_image_web_message

A, B = "a"*32, "b"*32
CONFIG = {"GUITING_AU_NOTION_TOKEN": "SYNTHETIC_ONLY", "GUITING_AU_NOTION_PARENT_ID": "c"*32}


def sample(key=A):
    return dict(id=key, rev=0, title="雾港", cover="tide", fields={**dict.fromkeys(books.FIELDS, ""),
                "setting": "灯塔每年熄灭一次", "first": "守灯人", "second": "摆渡人", "rules": "没有穿越"})


def draft(**updates):
    return dict(dict(kind="new", parent=0, start=0, end=0, title="潮汐", text="🌊前文。蓝。尾声", rev=1, tip=0), **updates)


class WorldTests(unittest.TestCase):
    setUp = chat.SessionContextTests.setUp
    message = chat.SessionContextTests.message

    def test_shelf_and_validation(self):
        books.save(self.db, sample())
        self.assertNotIn("灯塔", books.dump(books.shelf(self.db, "")))
        for changes in [dict(id="../bad"), dict(fields={}), dict(cover="red"), dict(rev=True),
                        dict(fields=dict.fromkeys(books.FIELDS, "x"*1200)),dict(sid="main")]:
            with self.assertRaises(books.Error):
                books.save(self.db, {**sample(B), **changes})
        self.assertEqual(len(books.shelf(self.db, "")["books"]), 1)

    def test_world_conflict_and_exact_repeat(self):
        saved = books.save(self.db, sample())
        self.assertEqual(saved, books.save(self.db, sample()))
        books.save(self.db, {**sample(), "title": "新版", "rev": 1})
        with self.assertRaisesRegex(books.Error, "changed"):
            books.save(self.db, {**sample(), "title": "过期", "rev": 1})

    def test_append_branch_and_unicode_range_preserve_original(self):
        books.save(self.db, sample())
        root = books.revise(self.db, A, draft())
        value = books.revise(self.db, A, draft(parent=1, tip=1, kind="rewrite", start=4, end=5, text="红"))
        self.assertEqual(value["text"], "🌊前文。红。尾声")
        child = books.revise(self.db, A, draft(parent=1, tip=2, kind="branch", text="另一个结尾"))
        latest = books.revise(self.db, A, draft(parent=3, tip=3, kind="append", text="\n归航"))
        self.assertEqual([v["parent"] for v in latest["versions"]], [0,1,1,3])
        self.assertEqual(books.read(self.db,A,1)["text"], root["text"])
        self.assertEqual(latest["text"], child["text"] + "\n归航")

    def test_save_race(self):
        books.save(self.db, sample())
        def write(i):
            try:
                return books.revise(self.db, A, draft(title=str(i)))["n"]
            except books.Error as e:
                return e.code
        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertCountEqual(list(pool.map(write, range(4))), [1, "changed", "changed", "changed"])

    def test_cross_book_and_invalid_edits(self):
        for k in [A,B]:
            books.save(self.db, sample(k))
        books.revise(self.db, A, draft())
        for bad in [dict(kind="rewrite",start=-1,end=3),dict(kind="rewrite",end=99),dict(kind="append",text="x"*60000),
                    dict(kind="branch", parent=2),dict(kind="append",text="")]:
            with self.assertRaises(books.Error):
                books.revise(self.db, A, draft(**{"tip":1,"parent":1,**bad}))
        with self.assertRaises(books.Error):
            books.revise(self.db, B, draft(kind="branch",parent=1))
        self.assertEqual(books.read(self.db,B)["text"], "")

    def test_real_and_fiction_freeze_independently_for_both_adapters(self):
        books.save(self.db, sample())
        books.save(self.db, {**sample(B), "title":"霜林"})
        sid = books.reserve(self.db, A, "api", 1)[0]
        second = books.reserve(self.db, B, "api", 1)[0]
        self.assertNotEqual(sid, second)
        self.assertEqual(books.reserve(self.db, A, "api", 1)[0], sid)
        self.assertNotIn("world",ctx.snapshot(self.db, "main"))
        prior = ctx.snapshot(self.db, sid)
        mid = self.message(sid=sid, snapshot=prior)
        books.save(self.db, {**sample(),"title":"改名","rev":1})
        self.assertEqual(ctx.snapshot(self.db,sid)["world"]["title"], "改名")
        self.assertEqual(ctx.snapshot(self.db,second)["world"]["title"], "霜林")
        legacy = SimpleNamespace(RELAY_DB=self.db,build_ingest_messages=lambda text,**kw:[{"role":"user","content":text}])
        messages=input_messages(legacy,sid,mid,"合成问题")
        native=load_image_web_message(self.db,canonical_message_id=mid,api_session=sid,upload_dir=self.uploads,
                                      expected_text="合成问题",include_context=True)
        for content in [messages[-2]["content"],native]:
            self.assertIn("雾港",content)
            self.assertNotIn("霜林",content)
            self.assertNotIn("改名",content)
        self.assertEqual(messages[-1]["content"],"合成问题")
        with self.assertRaises(ctx.ContextError):
            ctx.prompt({ctx.META_KEY:{**prior,"world":{}}})

    def test_version_fork_and_deletion(self):
        books.save(self.db, sample())
        sid=books.reserve(self.db,A,"codex",1)[0]
        with sqlite3.connect(self.db) as c:
            c.execute("CREATE TABLE web_message_versions(version_id TEXT,root_id TEXT)")
            c.execute("INSERT INTO web_message_versions VALUES('alt',?)",(sid,))
        ctx.copy_branch(self.db,"alt","fork")
        self.assertEqual(ctx.snapshot(self.db,"fork")["world"]["id"],A)
        with ctx.database(self.db) as c:
            ctx.delete(c,sid)
        self.assertNotIn("world",ctx.snapshot(self.db,sid))
        self.assertNotEqual(books.reserve(self.db,A,"codex",1)[0],sid)
        self.assertEqual(ctx.snapshot(self.db,"fork")["world"]["id"],A)

    def archive(self,send,n=1):
        return export.archive(self.db,A,{"n":n,"rev":1,"destination":"notion"},transport=httpx.MockTransport(send))

    @patch.dict(os.environ,CONFIG)
    def test_notion_exact_version_and_idempotency(self):
        books.save(self.db, sample())
        books.revise(self.db,A,draft(text="🌊"*60000))
        books.revise(self.db,A,draft(title="另一篇",text="不发送",tip=1))
        calls=[]
        def send(request):
            self.assertEqual(str(request.url),"https://api.notion.com/v1/pages")
            obj=json.loads(request.content)
            chunks=[b["paragraph"]["rich_text"][0]["text"]["content"] for b in obj["children"]]
            self.assertTrue(all(len(s.encode("utf-16-le"))<=3600 for s in chunks))
            self.assertLess(len(chunks),100)
            self.assertTrue("".join(chunks).endswith("🌊"*60000))
            self.assertNotIn("不发送","".join(chunks))
            self.assertIn("摆渡人","".join(chunks))
            calls.append(1)
            return httpx.Response(200,json={"object":"page","id":"d"*32,"parent":obj["parent"]})
        for _ in range(2):
            receipt=self.archive(send)["exports"][0]
            self.assertEqual(receipt["page"],"https://www.notion.so/"+"d"*32)
        self.assertEqual(len(calls),1)

    @patch.dict(os.environ,CONFIG)
    def test_ambiguous_result_not_replayed(self):
        books.save(self.db,sample())
        calls=[]
        def send(req):
            calls.append(1)
            raise httpx.ReadTimeout("synthetic")
        for _ in range(2):
            self.assertEqual(self.archive(send,0)["exports"][0]["status"],"unknown")
        self.assertEqual(calls,[1])

    @patch.dict(os.environ,CONFIG)
    def test_denied_or_unconfigured_never_fabricates_link(self):
        books.save(self.db,sample())
        with patch.dict(os.environ,{"GUITING_AU_NOTION_TOKEN":""}):
            self.assertEqual(self.archive(lambda req:self.fail(),0)["exports"][0]["status"],"unconfigured")
        denied=self.archive(lambda req:httpx.Response(403,text="sensitive"),0)
        self.assertNotIn("sensitive",books.dump(denied))
        self.assertEqual(denied["exports"][0]["status"],"rejected")
        self.assertEqual(denied["exports"][0]["page"],"")


class Connections(unittest.IsolatedAsyncioTestCase):
    setUp = creation.CreationTests.setUp
    make = creation.CreationTests.make

    async def test_bound_continuation(self):
        books.save(self.relay,sample())
        sid=books.reserve(self.relay,A,"api",1)[0]
        self.authority.create_api_session(session_id=sid,activate=False)
        res=await self.creator.create(sid,{**self.body,"source_version_id":sid})
        self.assertEqual(books.shelf(self.relay,res["created"]["id"])["active"],A)

    async def test_auth_integration_and_per_provider_rooms(self):
        def auth(r):
            if r.headers.get("authorization")!="fixture":
                raise HTTPException(401)
        hdr={"authorization":"fixture"}
        self.legacy.check_internal_auth=auth
        loop=FastAPI()
        routes.install_loop(loop,self.legacy,self.integration)
        with TestClient(loop) as internal:
            def via(path,method,body):
                result=internal.request(method,path,json=body,headers=hdr)
                if not result.is_success:
                    raise HTTPException(result.status_code)
                return result.json()
            relay=SimpleNamespace(app=FastAPI(),check_auth=auth,DB_PATH=self.relay,loop_json=via,dispatch_human_message=None)
            routes.install_relay(relay)
            with TestClient(relay.app) as api:
                self.assertEqual(internal.post("/loop/au/open").status_code,401)
                self.assertEqual(internal.post("/loop/au/draft").status_code,401)
                self.assertEqual(api.get("/app/au/"+A+"/scenes").status_code,401)
                for path in ["/app/au","/app/au/open","/app/au/draft","/app/au/"+A+"/branch","/app/au/"+A+"/versions","/app/au/"+A+"/archive"]:
                    self.assertEqual(api.post(path).status_code,401)
                self.assertEqual(api.get("/app/au/"+A).status_code,401)
                self.assertEqual(api.post("/app/au",json=sample(),headers=hdr).status_code,200)
                sids=[]
                for p in ["api","api","codex"]:
                    r=api.post("/app/au/open",json=dict(id=A,rev=1,provider=p),headers=hdr)
                    self.assertEqual(r.status_code,200,r.text)
                    self.assertIn("no-store",r.headers["cache-control"])
                    sids.append(r.json()["sid"])
                self.assertEqual(sids[0],sids[1])
                self.assertNotEqual(sids[0],sids[2])
                scenes = api.get("/app/au/"+A+"/scenes?provider=api",headers=hdr)
                self.assertEqual(scenes.json()["sid"],sids[0])
                self.assertEqual(scenes.json()["points"],[])
                self.assertIn("no-store",scenes.headers["cache-control"])
                self.assertIsNone(api.get("/app/au?sid=a",headers=hdr).json()["active"])
                self.assertEqual(api.post("/app/au/open",json=dict(id=A,rev=1,provider="api",sid="a"),headers=hdr).status_code,400)
                self.assertEqual(api.post("/app/au/"+A+"/versions",json=draft(),headers=hdr).status_code,200)
                self.assertEqual(api.post("/app/au/"+A+"/versions",json=draft(),headers=hdr).status_code,409)
                self.assertEqual(api.get("/app/au/"+A+"?n=1",headers=hdr).json()["text"],draft()["text"])
        self.controller.pin_session.assert_awaited_once()
