import asyncio
import base64
import io
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import patch, AsyncMock
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from PIL import Image
from backend import web_marginalia as m, marginalia_coach as coach, marginalia_mcp as mm
from backend.web_worlds import Error


def edit(data, rev=0, key="en:abandon", photo=None):
    return dict(id=key, op="save", rev=rev, data=data, request=uuid4().hex, photo=photo)


class Marginalia(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "private.db"
        self.note = dict(gloss="放弃", tags=["雅思"], saved="2028-02-28", note="[[give up]]",
                         source=dict(kind="chat", sessionId="a", conversationId="a", messageId=17))

    def save(self, *args, **kwargs):
        return m.save(self.path, edit(*args, **kwargs))

    def test_new_review_idempotency(self):
        first = edit(dict(rating="good", date="2028-02-28"))
        for _ in range(2):
            self.assertEqual(m.save(self.path, first)["row"][2]["due"], "2028-02-29")
        self.assertEqual(m.snapshot(self.path)["days"], [("2028-02-28", 1, 0, 1, 0, 0)])
        self.save(self.note, 1)
        with self.assertRaisesRegex(Error, "not_due"):
            self.save(first["data"], 2)
        for i, (d, rating, gap) in enumerate([("02-29","good",3), ("03-03","good",7.5),
                                               ("03-11","hard",9), ("03-20","again",1)]):
            value = self.save(dict(date="2028-"+d, rating=rating), i+2)["row"][2]
            self.assertEqual(value["gap"], gap)
        self.assertEqual((value["lapses"], value["reps"], value["ease"]), (1, 0, 2.15))
        self.assertEqual(value["note"], "[[give up]]")
        self.assertEqual(value["source"], self.note["source"])

    def test_limits_and_isolation(self):
        self.save(dict(m.DEFAULTS, goal=1, cap=1), key="prefs")
        first = dict(rating="hard", date="2026-12-31")
        self.save(first, key="en:God")
        with self.assertRaisesRegex(Error, "limit"):
            self.save(first, key="en:god")
        self.save(dict(first, date="2027-01-01"), key="en:god")
        self.save(dict(line=2, done=False), key="it:001")
        self.save(dict(line=5, done=True), key="de:001")
        self.assertEqual(len(m.snapshot(self.path)["items"]), 5)
        self.save(dict(line=0, done=False), 1, "de:001")
        self.assertTrue(self.save(dict(line=1, done=False), 2, "de:001")["row"][2]["done"])

    def test_conflict(self):
        def send(n):
            try:
                return self.save(dict(star=n))["row"][1]
            except Error as e:
                return e.status
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(send, (True, False))), [1,409])

    def test_notebook_photo(self):
        im = io.BytesIO()
        Image.new("RGB", (4,4), color="red").save(im, "JPEG")
        encoded = base64.b64encode(im.getvalue()).decode()
        entry = dict(self.note, source=dict(kind="book", book="id", title="book", page=2, top=3, quote="a line"))
        self.save(entry, photo=encoded)
        snap = m.snapshot(self.path)
        self.assertNotIn(encoded, str(snap))
        self.assertTrue(snap["items"][0][3])
        self.assertTrue(m.read_photo(self.path, dict(op="photo", id="en:abandon", rev=1))["photo"])
        self.save(entry, 1, photo="")
        self.assertFalse(m.snapshot(self.path)["items"][0][3])

    def test_invalid(self):
        for b in [edit(dict(m.DEFAULTS, cap=2), key="prefs"), edit({"star":1}),
                  edit(self.note, photo="bad-data"), edit(dict(self.note, source={"url":"file:///"})),
                  edit(dict(rating="good", date="2026-02-29")), edit(dict(rating="great", date="2028-02-29")),
                  edit({"star":True},key="en:xx\n#LIST"), edit(dict(self.note, extra=1))]:
            with self.assertRaises(Error):
                m.save(self.path,b)

    def test_routes(self):
        def auth(r):
            if "authorization" not in r.headers:
                raise HTTPException(401)
        relay = NS(app=FastAPI(), check_auth=auth, DB_PATH=self.path)
        m.install(relay)
        endpoint="/app/marginalia"
        with TestClient(relay.app) as c:
            self.assertEqual(c.get(endpoint).status_code,401)
            self.assertEqual(c.post(endpoint,json=edit(self.note)).status_code,401)
            c.headers.update({"Authorization":"test"})
            self.assertEqual(c.get(endpoint).json()["items"],[])
            self.assertTrue(c.post(endpoint,json=edit(self.note)).json()["ok"])
            read = c.get(endpoint)
            self.assertEqual(read.headers["cache-control"],"private, no-store")
            self.assertEqual(read.json()["items"][0][2]["gloss"],"放弃")
            self.assertEqual(c.post(endpoint,json=dict(op="targets")).json()["targets"],[])
            self.assertEqual(c.post(endpoint,json=edit(self.note)).status_code,409)

    def test_private_coach(self):
        response=dict(outcome="success", text="用法")
        for provider in ("api","codex"):
            with patch("backend.web_codex_rewrite.generate", new=AsyncMock(return_value=response)) as native:
                legacy=NS(RELAY_DB=self.path, run_model=AsyncMock(return_value=response))
                integration=NS(_session_lock=threading.Lock(),session_authority=NS(
                    row_for_session=lambda sid:dict(provider=provider)))
                b=dict(op="coach",task="grade",word="abandon",passage="I abandoned it.",
                       sid="session",provider=provider,request=uuid4().hex)
                def ask():
                    return asyncio.run(coach.generate(b,legacy,integration,NS(),None))
                self.assertEqual(ask(),{"text":"用法"})
                with self.assertRaisesRegex(Error,"busy"):
                    ask()
                self.assertEqual(native.await_count,int(provider=="codex"))
                self.assertEqual(legacy.run_model.await_count,int(provider=="api"))

    def test_export_requires_approval_and_never_replays(self):
        p=dict(id="mm", name="墨墨", serverId="maimemo", enabled=True,
               transport="streamable-http",url="https://example.org/mcp",options={})
        mm.mcp.settings.save(self.path,dict(revision=0, plugins=[p]))
        b=dict(op="export",approved=False,words=["trust"],request=uuid4().hex,plugin="mm",revision=1)
        calls=[]
        def exchange(plugin, **kwargs):
            if "call" not in kwargs:
                return dict(truncated=False, tools=[dict(name="create_notepad",inputSchema={"type":"object"})])
            kwargs["before_call"]()
            calls.append(kwargs["call"][1])
            return {"content":[{"type":"text","text":"mock"}]}
        with patch.object(mm.mcp.wire, "exchange", side_effect=exchange):
            with self.assertRaises(Error):
                mm.transfer(self.path,b)
            b["approved"]=True
            self.assertEqual(mm.transfer(self.path,b)["count"],1)
            with self.assertRaisesRegex(Error,"unknown"):
                mm.transfer(self.path,b)
        self.assertEqual(calls,[dict(status="UNPUBLISHED",title="页边集 · 生词",content="#LIST\ntrust")])
