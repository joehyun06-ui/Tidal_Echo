"""V107. A synthetic household, no providers, external stores or user messages."""
import base64
from concurrent.futures import ThreadPoolExecutor
import os
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from backend import web_nest as n, web_session_context_routes as routes
from backend.web_worlds import Error

A, B, C = ("a"*32, "b"*32, "c"*32)
REF = dict(conversationId="a", sessionId="a:2", messageId=3, textHash="0"*64,
           imageHash="", imageCount=0, title="四月", role="ai")
FILE = dict(name="读书笔记.txt", data=base64.b64encode("五月".encode()).decode())


def new(k=A, kind="note", **options):
    return dict(dict(op="create", id=k, kind=kind, tag=n.TAGS[kind][0], title="", text="周末去书店",
                     day="2026-12-13", url="", source=None, file=None, pin=""), **options)


def act(op, rev=1, value=True, k=A, pin=""):
    return dict(id=k, rev=rev, op=op, value=value, pin=pin)


class NestTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.db = os.path.join(d.name, "relay.db")

    def put(self, b):
        return n.save(self.db, b).get("item")

    def ids(self, tab):
        return [r["id"] for r in n.read(self.db, tab, "")["items"]]

    def test_pin_archive_favorite_and_timeline_independent(self):
        self.put(new())
        self.put(act("star"))
        self.put(act("timeline", 2))
        self.put(act("pin", 3, False))
        self.assertEqual(self.ids("home"), [])
        for t in ["star", "timeline", "note"]:
            self.assertEqual(self.ids(t), [A])
        self.put(act("pin", 4))
        self.put(new(B, pin=A))
        self.assertEqual(self.ids("home"), [B])
        self.assertEqual(self.ids("star"), [A])
        self.put(act("star", 6, False))
        self.assertEqual(self.ids("star"), [])
        self.assertEqual(self.ids("timeline"), [A])
        self.assertEqual(self.ids("note"), [B, A])

    def test_replay_cannot_overwrite_or_resurrect(self):
        self.assertEqual(self.put(new()), self.put(new()))
        self.put(new(B, pin=A))
        self.assertFalse(self.put(new())["pinned"])
        with self.assertRaisesRegex(Error, "changed"):
            self.put(new(text="another"))
        self.put(dict(op="delete", id=A, rev=2))
        with self.assertRaisesRegex(Error, "changed"):
            self.put(new())
        self.assertEqual(self.ids("home"), [B])

    def test_two_devices_same_pin(self):
        self.put(new())
        def write(k):
            try:
                return self.put(new(k, pin=A))["id"]
            except Error as exc:
                return exc.code
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(write, [B, C]))
        self.assertEqual(results.count("changed"), 1)
        self.assertCountEqual(self.ids("home") + ["changed"], results)
        with self.assertRaisesRegex(Error, "changed"):
            self.put(act("pin", 1, False))
        self.assertEqual(len(self.ids("note")), 2)

    def test_edit_preserves_exact_reference_and_conflicts(self):
        self.put(new(kind="media", source=REF, url="https://example.org/post?a=5"))
        edit = dict(op="edit", id=A, rev=1, title="一册书", tag="书", text="", day="2026-12-12", url="")
        self.assertEqual(self.put(edit)["source"], REF)
        with self.assertRaisesRegex(Error, "changed"):
            self.put(edit)
        with self.assertRaises(Error):
            self.put(dict(edit, rev=2, source=None))
        with self.assertRaises(Error):
            self.put(act("star", 2))
        self.assertEqual(self.ids("media"), [A])

    def test_paged_day_sort(self):
        with patch.object(n, "PAGE", 2):
            self.put(new(C, "timeline", day="2026-12-14"))
            self.put(new(A, "timeline"))
            self.put(new(B, "timeline"))
            page = n.read(self.db, "timeline", "")
            self.assertEqual([r["id"] for r in page["items"]], [C, B])
            self.assertEqual(n.read(self.db, "timeline", page["next"])["items"][0]["id"], A)
        self.assertEqual(self.ids("home"), [])
        for tab, cursor in [("?", ""), ("diary", "!!!"), ("star", "2026-11-31:12")]:
            with self.assertRaises(Error):
                n.read(self.db, tab, cursor)

    def test_validation(self):
        for option in [dict(day="2026-12-32"), dict(kind=[]), dict(op=[]), dict(id=".."),
                       dict(text=""), dict(text="x"*501), dict(title="\0"), dict(tag="none"),
                       dict(url="javascript:alert(1)"), dict(url="https://user:pw@host/"),
                       dict(url="http://[::"), dict(url="https://host/\nb"), dict(file=FILE),
                       dict(source=dict(REF, role="system")), dict(source=dict(REF, messageId=True)),
                       dict(source=dict(REF, imageCount=1)), dict(source=dict(REF, textHash="")),
                       dict(source=dict(REF, sessionId="../api")), dict(unknown=True)]:
            with self.assertRaises(Error):
                self.put(dict(new(), **option))
        self.assertEqual(self.ids("note"), [])

    def test_file_round_trip_limits_and_purge(self):
        for f in [dict(FILE, name="../bad"), dict(FILE, data="="), dict(FILE, data="")]:
            with self.assertRaises(Error):
                self.put(new(A, "material", file=f))
        with patch.object(n, "MAX_FILE", 3), self.assertRaisesRegex(Error, "too_large"):
            self.put(new(A, "material", file=FILE))
        row = self.put(new(A, "material", file=FILE, source=REF))
        self.assertEqual(row["size"], 6)
        self.assertNotIn(FILE["data"], str(n.read(self.db, "material", "")))
        self.assertEqual(n.get_file(self.db, A)["data"], FILE["data"])
        with patch.object(n, "MAX_STORE", 10), self.assertRaisesRegex(Error, "full"):
            self.put(new(B, "material", file=FILE))
        self.put(dict(id=A, op="delete", rev=1))
        with self.assertRaisesRegex(Error, "missing"):
            n.get_file(self.db, A)
        with sqlite3.connect(self.db) as c:
            self.assertEqual(c.execute("SELECT detail,filename,attachment FROM web_nest").fetchone(), ("{}", "", None))

    def test_auth_no_store_and_invalid_requests(self):
        def auth(request):
            if request.headers.get("authorization") != "Bearer synthetic":
                raise HTTPException(401)
        relay = SimpleNamespace(app=FastAPI(), check_auth=auth, DB_PATH=self.db, dispatch_human_message=None)
        routes.install_relay(relay)
        path, download = "/app/nest", "/app/nest/"+A+"/file"
        with TestClient(relay.app) as client:
            for r in [client.get(path), client.post(path, json=new()), client.get(download)]:
                self.assertEqual(r.status_code, 401)
            self.assertFalse(os.path.exists(self.db))
            client.headers["authorization"] = "Bearer synthetic"
            for value in [b"{}", b'{"id":[]}', b'{"op":"create"}', b"xx"]:
                self.assertEqual(client.post(path, content=value).status_code, 400)
            self.assertEqual(client.post(path, content=b" "*3000001).status_code, 413)
            for r in [client.post(path, json=new(kind="media", file=FILE)),
                      client.get(path+"?tab=media"), client.get(download)]:
                self.assertTrue(r.json()["ok"])
                self.assertIn("no-store", r.headers["cache-control"])
            self.assertEqual(client.get(path+"?tab=diary").json()["items"], [])
            self.assertEqual(client.get(path+"?tab=media").json()["items"][0]["id"], A)
            self.assertEqual(client.get(download).json()["data"], FILE["data"])
