"""Round trips use only temporary accounts, fixture files and local SQLite."""
import base64
import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend import web_companion as companion, web_recovery as recovery, web_workspace as desk
from backend.web_worlds import Error, dump


class Recovery(unittest.TestCase):
    def setUp(self):
        self.root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path=self.root/"test.sqlite"
        self.query=dict(op="snapshot",sid="a",sessions=["a"],media=True,keeps=True,files=True)
        self.secret="fixture-credential"
        self.restore=dict(op="restore_project",sid="a",id="b"*32,title="学习",brief="目标",
                          files=[dict(name="词表.txt",text="tide 潮汐")])
        self.pid=""
        self.rev=0
        with companion.store(self.path) as db:
            db.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY,ts TEXT,direction TEXT,kind TEXT,text TEXT,meta TEXT)")
            db.execute("CREATE TABLE web_keepsakes(entry TEXT)")

    def msg(self,content,**kw):
        with companion.store(self.path) as db:
            return db.execute("INSERT INTO messages VALUES(NULL,'','in','user',?,?)",
                (content,dump({**dict(api_session="a",channel="web"),**kw}))).lastrowid

    def collect(self,**kw):
        return recovery.collect(self.path,self.root,{**self.query,**kw},(self.secret,))

    def work(self,op,**kw):
        base=dict(sid="a",id=self.pid,op=op)
        if op not in ("create","read","file"):
            base["rev"]=self.rev
        state=desk.owner(self.path,{**base,**kw})
        if p:=state.get("current"):
            self.pid=p["id"]
            self.rev=p["rev"]
        return state

    def test_snapshot_scope_existing_reference_and_skipped_items(self):
        self.msg("保留",keepsake_reference={"id":"manual"},private_key=self.secret)
        self.msg(self.secret)
        self.msg("apiKey: test-secret")
        self.msg("只属于另一个会话",api_session="b")
        for field in ("private","web_deleted","group_chat","synthetic","branch_origin","version_copy"):
            self.msg("不能导出",**{field:True})
        with companion.store(self.path) as db:
            for kid,space in (("manual","deep"),("hidden","chapel")):
                item=dict(id=kid,title=kid,note="",space=space,text="摘录",source={"kind":"manual"})
                db.execute("INSERT INTO web_keepsakes VALUES(?)",(dump(item),))
        result=self.collect()
        self.assertEqual(result["skipped"]["message"],8)
        self.assertEqual([x["key"] for x in result["items"]],["m/a/1","k/manual"])
        self.assertEqual(result["items"][0]["ref"],"k/manual")
        self.assertNotIn(self.secret,json.dumps(result))
        self.assertEqual(self.collect(keeps=False)["items"][0]["ref"],"")

    def test_missing_symlink_private_large_and_unsafe_attachment(self):
        (self.root/"ok.txt").write_bytes(b"demo")
        (self.root/"link.txt").symlink_to(self.root/"ok.txt")
        (self.root/"private.txt").write_text("Bearer x")
        with (self.root/"big.txt").open("wb") as f:
            f.truncate(8388609)
        self.msg("附件",attachments=[dict(url="/relay/uploads/"+f,mime="text/plain",name=f)
                 for f in ("ok.txt","link.txt","private.txt","../ok.txt","missing.txt","big.txt")])
        result=self.collect()
        self.assertEqual(result["skipped"]["media"],5)
        self.assertEqual(base64.b64decode(result["items"][1]["data"]),b"demo")
        self.assertEqual(len(self.collect(media=False)["items"]),1)

    def test_atomic_restore_rejects_duplicate_path_program_grants_and_overwrite(self):
        for f in ("../bad.txt","词表.txt","a.tool.txt","a.app.json","a.sh"):
            with self.assertRaises(Error):
                recovery.restore_project(self.path,{**self.restore,"files":self.restore["files"]+[dict(name=f,text="x")]})
        self.assertEqual(self.collect()["items"],[])
        with self.assertRaises(Error):
            recovery.restore_project(self.path,{**self.restore,"grant":True})
        self.assertEqual(recovery.restore_project(self.path,self.restore)["count"],1)
        with self.assertRaises(Error):
            recovery.restore_project(self.path,self.restore)
        self.assertEqual([x["kind"] for x in self.collect()["items"]],["project","file"])

    def test_preview_publish_rollback_progress_and_stale_source(self):
        self.work("create",title="学习",brief="")
        words="tide 潮汐\nshore 海岸"
        f=self.work("save",file="",name="词表.txt",text=words)["current"]["files"][0]
        deck="c"*32
        fields=dict(deck=deck,revision=0,title="练习",content=words,file=f["id"],stamp=f["updated"],
                    digest=hashlib.sha256(words.encode()).hexdigest())
        with self.assertRaises(Error):
            self.work("deck_save",**{**fields,"digest":"0"*64})
        first=self.work("deck_save",**fields)
        self.assertEqual(first["item"]["published"],0)
        self.work("deck_publish",deck=deck,revision=1,version=1)
        grade=dict(deck=deck,revision=2,card=first["cards"][0]["key"],known=True,studied=0,version=1)
        self.work("deck_grade",**grade)
        with self.assertRaises(Error):
            self.work("deck_grade",**grade)
        self.work("deck_preview",content="bay 海湾")
        self.assertEqual(self.work("deck_read",deck=deck,version=0)["content"],words)
        new=self.work("deck_save",**{**fields,"content":"bay 海湾","revision":2})
        self.assertEqual(new["item"]["published"],1)
        self.work("deck_publish",deck=deck,revision=3,version=2)
        with self.assertRaises(Error):
            self.work("deck_grade",**{**grade,"studied":1})
        old=self.work("deck_publish",deck=deck,revision=4,version=1)
        self.assertEqual(old["cards"][0]["studied"],1)
        self.assertTrue(old["cards"][0]["known"])
        self.assertEqual(self.work("file",file=f["id"])["text"],words)
        copies=[x for x in self.collect()["items"] if x["kind"]=="deck"]
        self.assertEqual(len(copies),2)
        self.assertEqual(next(x for x in copies if x["published"])["marks"],[[1,1],[0,0]])

        source_project=self.pid
        editions=[dict(deck=x["key"].split("/")[1],version=x["version"],title=x["title"],content=x["text"],
                       marks=x["marks"],published=x["published"]) for x in copies]
        with self.assertRaises(Error):
            recovery.restore_project(self.path,{**self.restore,"editions":editions+editions})
        recovered=recovery.restore_project(self.path,{**self.restore,"editions":editions})
        self.assertNotEqual(source_project,recovered["id"])
        self.pid=recovered["id"]
        current=self.work("read")["current"]
        self.assertNotEqual(current["files"][0]["id"],f["id"])
        new_deck=self.work("deck_list")["items"][0]
        self.assertNotEqual(deck,new_deck["id"])
        review=self.work("deck_read",deck=new_deck["id"],version=0)
        self.assertEqual(review["source"],{})
        self.assertEqual(review["version"],1)
        self.assertTrue(review["cards"][0]["known"])
        self.assertEqual(len(review["versions"]),2)
        self.assertEqual(self.work("read")["linked"],"")

    def test_post_only_authorization_and_no_store(self):
        app=FastAPI()
        def auth(req):
            if req.headers.get("authorization")!="Bearer "+self.secret:
                raise HTTPException(401)
        recovery.install(SimpleNamespace(app=app,DB_PATH=self.path,UPLOAD_DIR=self.root,SECRET=self.secret,check_auth=auth))
        self.msg(self.secret)
        with TestClient(app) as client:
            url="/app/recovery"
            self.assertEqual(client.get(url).status_code,405)
            self.assertEqual(client.post(url,json=self.query).status_code,401)
            r=client.post(url,json=self.query,headers={"Authorization":"Bearer "+self.secret})
            self.assertEqual(r.status_code,200)
            self.assertIn("no-store",r.headers["cache-control"])
            self.assertEqual(r.json()["items"],[])
