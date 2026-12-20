"""Private, synthetic two-device relay. No provider, production DB or credentials."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import os
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend import web_keepsakes as k, web_session_context_routes as routes
from backend.web_worlds import dump, Error

PATH = "/app/keepsakes"
TOKEN = {"authorization": "Bearer synthetic"}
DATE = "2026-12-01T00:00:00.000Z"


def uid():
    return str(uuid4())


def entry(level=None):
    src = "local:" + uid()
    return dict(id=uid(), revision=uid(), schema=1, level=level, space="chapel" if level else "deep",
                title="归途", text="沿着河走", note="", source_id=src, source_ids=[src],
                source=dict(kind="manual", id=src), createdAt=DATE, updatedAt=DATE)


def create(item):
    return dict(op="create", item=item)


def act(row, op="remove", **fields):
    return dict(op=op, revision=row["revision"], id=row["id"], **fields)


def relay(db):
    def auth(request):
        if request.headers.get("authorization") != TOKEN["authorization"]:
            raise HTTPException(401)
    r = SimpleNamespace(app=FastAPI(), check_auth=auth, DB_PATH=db, dispatch_human_message=None)
    routes.install_relay(r)
    return r.app


class Keepsakes(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.path = os.path.join(d.name, "household.db")

    def save(self, body):
        return k.save(self.path, body)["item"]

    def test_login_logout_other_device_and_restart(self):
        item = entry("sealed")
        with TestClient(relay(self.path)) as phone:
            for resp in [phone.get(PATH), phone.get(PATH+"?token=synthetic"),
                         phone.post(PATH, json=create(item)), phone.get(PATH, headers={"authorization":"Bearer other"})]:
                self.assertEqual(resp.status_code, 401)
            self.assertFalse(os.path.exists(self.path))
            r = phone.post(PATH, headers=TOKEN, json=create(item))
            self.assertEqual(r.json()["item"], item)
            self.assertIn("no-store", r.headers["cache-control"])
            self.assertEqual(phone.get(PATH).status_code, 401)
        with TestClient(relay(self.path)) as tablet:
            r = tablet.get(PATH, headers=TOKEN)
            self.assertIn("private, no-store", r.headers["cache-control"])
            self.assertEqual(r.json()["items"], [item])
            self.assertEqual(tablet.get("/app/nest", headers=TOKEN).json()["items"], [])
            self.assertEqual(tablet.post(PATH, headers=TOKEN, json=act(item)).status_code, 409)
            self.assertEqual(tablet.get(PATH, headers=TOKEN).json()["items"], [item])
        self.assertEqual(k.read(self.path+"-other")["items"], [])

    def test_source_identity_retries_and_erasure(self):
        one = entry()
        two = dict(one, space="chapel", level="protected", id=uid(), revision=uid())
        for item in (one, two, one):
            self.assertEqual(self.save(create(item)), item)
        for new in (dict(one, id=uid()), dict(one, note="rewrite")):
            with self.assertRaisesRegex(Error, "changed"):
                self.save(create(new))
        self.assertIsNone(self.save(act(one)))
        with self.assertRaisesRegex(Error, "changed"):
            self.save(create(one))
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT address,entry,size FROM web_keepsakes WHERE id=?",
                                        (one["id"],)).fetchone(), (None, None, 0))
        self.assertEqual(k.read(self.path)["items"], [two])
        self.save(create(dict(one, id=uid(), revision=uid())))

    def test_permissions_and_stale_devices(self):
        row = self.save(create(entry("sealed")))
        for b in [act(row, "level", level="core"), act(row, "edit", fields={"note":"x"}), act(row)]:
            with self.assertRaisesRegex(Error, "restricted"):
                self.save(b)
        protected = self.save(act(row, "level", level="protected"))
        changed = self.save(act(protected, "edit", fields={"note":"好"}))
        for data in [{"text":"x"}, {"title":"x"}, {"source_ids":["x"]}]:
            with self.assertRaisesRegex(Error, "restricted"):
                self.save(act(changed, "edit", fields=data))
        with self.assertRaisesRegex(Error, "changed"):
            self.save(act(protected, "level", level="core"))
        core = self.save(act(changed, "level", level="core"))
        def try_edit(b):
            try:
                return self.save(b)["id"]
            except Error as exc:
                return exc.code
        with ThreadPoolExecutor(2) as workers:
            results = list(workers.map(try_edit, [act(core, "level", level="sealed"),
                                                  act(core, "edit", fields={"text":"走远了"})]))
        self.assertCountEqual(results, [core["id"], "changed"])

    def test_source_references_read_only_and_private(self):
        ids = ["m1", "m2"]
        mem = dict(kind="memory", sessionId="s", conversationId="s", asOf="2026-12-01",
                   id=dump(["s", "snapshot", ids]))
        item = dict(entry(), source_id=ids[0], source_ids=ids, source=mem)
        self.save(create(item))
        with self.assertRaisesRegex(Error, "restricted"):
            self.save(act(item, "edit", fields={"text":"no"}))
        self.assertEqual(self.save(act(item, "edit", fields={"title":"新题"}))["source_ids"], ids)
        ref = dict(title="引用", savedAt=DATE, version=1, role="ai", text="雪🌙", messageAt="",
                   hasAttachments=False, id=dump(["s", 1, "0"*64, 8, 11]),
                   source=dict(sessionId="s", conversationId="s", messageId=1, textHash="0"*64,
                               range=dict(start=8, end=11)))
        pic = dict(ref, role="human", text="", hasAttachments=True, version=2,
                   id=dump(["s", 1, "0"*64, None, None, "1"*64]),
                   source=dict(ref["source"], range=None, imageCount=1, imageHash="1"*64))
        book = dict(title="远岸", savedAt=DATE, version=3, chapter="一", id="au:"+"a"*32+":1",
                    source=dict(n=1, bookId="a"*32, textHash="2"*64))
        for reference in (ref, pic, book):
            src = dict(kind="favorite", id=reference["id"], reference=reference)
            r = dict(entry(), text="", source=src)
            self.assertEqual(self.save(create(r))["source"], src)
            invalid = deepcopy(r)
            invalid["source"]["reference"]["source"]["url"] = "never save URLs"
            with self.assertRaisesRegex(Error, "invalid"):
                self.save(create(invalid))

    def test_paged_snapshot_detects_concurrent_changes_and_quota(self):
        one, two = entry(), entry()
        self.save(create(one))
        self.save(create(two))
        with patch.object(k, "PAGE_BYTES", 1):
            first = k.read(self.path)
            self.assertEqual(first["items"], [one])
            self.assertEqual(k.read(self.path, first["cursor"])["items"], [two])
            self.save(act(one))
            with self.assertRaisesRegex(Error, "changed"):
                k.read(self.path, first["cursor"])
        with patch.object(k, "MAX_BYTES", 2), self.assertRaisesRegex(Error, "full"):
            self.save(act(two, "edit", fields={"note":"x"}))
        self.assertEqual(k.read(self.path)["items"], [two])

    def test_bad_requests_return_no_content(self):
        with TestClient(relay(self.path), headers=TOKEN) as c:
            for b in [{}, create(None), create(dict(entry(), level="core")), create(dict(entry(), note="x"*2001)),
                      create(dict(entry(), id="xx")), create(dict(entry(), extra=True)), {"op":[]}]:
                r = c.post(PATH, json=b)
                self.assertEqual(r.status_code, 400)
                self.assertNotIn("沿着河走", r.text)
            self.assertEqual(c.get(PATH+"?cursor=bad").status_code, 400)
            with patch.object(k, "MAX_REQUEST", 2):
                self.assertEqual(c.post(PATH, json=create(entry())).status_code, 413)
            self.assertEqual(c.get(PATH).json()["items"], [])
