"""No production account, AI credentials, remote providers or real bills."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend import web_memo as memo
from backend.usage_ledger import Ledger
from backend.web_worlds import Error
from backend.tests.test_usage_ledger import record


class Notebook(TestCase):
    def setUp(self):
        d = TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.db = Path(d.name) / "relay.db"
        self.ledger = Ledger(Path(d.name) / "test-usage.db")
        self.a = dict(id="a"*32, rev=0, k=0, item=dict(date="2028-02-29", pin=True, body="one"))
        self.b = dict(id="b"*32, rev=0, k=1, item=dict(date="2026-01-31", name="cloud", c=250,
                      cc="USD", kind="m", nc=350, effect="2026-02-02", paused=False, col=0,
                      paid={"2026-01":dict(date="2026-01-31", c=250, cc="USD", kind="m")},
                      memo="2026-02-01", body=""))
        self.c = dict(id="c"*32, rev=0, k=2, item=dict(date="2026-01-30", name="tools", cc="USD",
                      c=301, body="", kind="reconciled"))

    def test_survives_reopen_and_delete_has_no_content(self):
        for row in (self.a,self.b,self.c):
            for _ in range(2):
                self.assertEqual(memo.save(self.db,row)["rev"], 1)
        self.assertEqual(memo.read(self.db)["items"],[dict(r, rev=1) for r in (self.c,self.b,self.a)])
        for row in (self.a,self.b,self.c):
            memo.save(self.db,dict(row,rev=1,item=None))
            with self.assertRaises(Error):
                memo.save(self.db,row)
        self.assertFalse(memo.read(self.db)["items"])

    def test_concurrent(self):
        memo.save(self.db,self.a)
        def submit(i):
            try:
                return memo.save(self.db,dict(self.a,rev=1,item=dict(self.a["item"],body=str(i))))["rev"]
            except Error as e:
                return e.status
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(submit, [1,2])), [2,409])
        with self.assertRaises(Error):
            memo.save(self.db,dict(self.a,rev=1,item=None))

    def test_avoid_duplicate_reconciliation(self):
        memo.save(self.db,self.c)
        with self.assertRaisesRegex(Error,"duplicate"):
            memo.save(self.db,dict(self.c,id="d"*32))
        memo.save(self.db,dict(self.c,id="e"*32,item=dict(self.c["item"],cc="CNY")))
        memo.save(self.db,dict(self.c,id="f"*32,item=dict(self.c["item"],kind="manual")))

    def test_strict_fields(self):
        for row,bad in [(self.a,dict(date="2026-02-29")),(self.a,dict(body=" ")),
                (self.a,dict(pin=1)),(self.c,dict(cc="us$")),(self.c,dict(c=True)),
                (self.c,dict(c=-3)),(self.b,dict(c=2.50)),(self.b,dict(name=" "*3)),
                (self.b,dict(effect="")),(self.b,dict(paid={"2026-03":self.b["item"]["paid"]["2026-01"]})),
                (self.c,dict(kind="est")),(self.c,dict(extra=True))]:
            with self.assertRaises(Error):
                memo.save(self.db,dict(row,item=dict(row["item"],**bad)))

    def test_rollup_uses_account_dates_and_retained_priced_api_only(self):
        for i,(at,cc) in enumerate([("2026-02-28T15:59:59Z","USD"),("2026-02-28T16:00:00Z","USD"),
                                   ("2026-03-01T00:01:00Z","CNY"),("2026-03-01T00:02:00Z",None),
                                   ("2026-03-01T00:03:00Z","USD"),("2026-03-31T16:00:00Z","USD")]):
            r=record(at=at,request_id="r"+str(i))
            r["price"]=dict(r["price"],currency=cc) if cc else None
            self.ledger.append(r)
        with self.ledger.connect() as db:
            db.execute("INSERT INTO usage_ledger SELECT 'codex',provider_id,request_id,session_id,at,payload FROM usage_ledger")
        result=memo.usage(self.ledger,"2026-03")
        self.assertEqual([(r["date"],r["cc"],r["amount"],r["requests"]) for r in result["rows"]],
                         [("2026-03-01","",None,1),("2026-03-01","CNY","0.000505",1),
                          ("2026-03-01","USD","0.001010",2)])
        self.assertNotIn("session",str(result))
        self.assertNotIn("model",str(result))

    def test_authenticated_end_to_end(self):
        def auth(req):
            if req.headers.get("X-Test") != "test":
                raise HTTPException(401)
        app=FastAPI()
        inner=FastAPI()
        memo.install_usage(inner,self.ledger,auth)
        with TestClient(inner) as client:
            self.assertEqual(client.get("/loop/memo-usage/2026-01").status_code,401)
            def loop(path):
                return client.get(path,headers={"X-Test":"test"}).json()
            relay=SimpleNamespace(app=app, DB_PATH=self.db,check_auth=auth,loop_json=loop)
            memo.install(relay)
            with TestClient(app) as web:
                self.assertEqual(web.post("/app/memo",json=self.a).status_code,401)
                for p in ("/app/memo","/app/memo/usage/2026-01"):
                    self.assertEqual(web.get(p).status_code,401)
                    self.assertIn("no-store",web.get(p,headers={"X-Test":"test"}).headers["cache-control"])
                web.headers["X-Test"]="test"
                self.assertTrue(web.post("/app/memo",json=self.b).json()["ok"])
                self.assertEqual(web.get("/app/memo").json()["items"][0]["item"],self.b["item"])
                self.assertEqual(web.get("/app/memo/usage/2026-01").json()["rows"],[])
                self.assertEqual(web.get("/app/memo/usage/2026-19").status_code,400)
                relay.loop_json=lambda p:None
                self.assertEqual(web.get("/app/memo/usage/2026-01").status_code,503)
