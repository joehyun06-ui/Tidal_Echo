import asyncio
import hashlib
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import httpx
from fastapi import FastAPI, HTTPException

from backend import web_album, web_session_context_routes
from backend.tests._support import NoNetworkMixin, load_app, request


def key(path):
    return hashlib.sha256(("album:v1\n" + path).encode()).hexdigest()


A, B = key("/uploads/test.jpg"), key("/uploads/other.jpg")


class Album(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name) / "relay.db"
        self.original = Path(root.name) / "uploads" / "test.jpg"
        self.original.parent.mkdir()
        self.original.write_bytes(b"immutable file")
        with closing(sqlite3.connect(self.path)) as db:
            for table in ("messages", "attachments", "web_nest", "web_keepsakes"):
                db.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, payload TEXT)")
                db.execute(f"INSERT INTO {table} VALUES(1, 'immutable original')")
            db.commit()
        self.client = self.new_client()

    def new_client(self):
        app = FastAPI()

        def auth(request):
            if request.headers.get("authorization") != "Bearer fixture":
                raise HTTPException(401)

        web_album.install_relay(SimpleNamespace(app=app, DB_PATH=self.path, check_auth=auth))
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture")
        self.addAsyncCleanup(client.aclose)
        return client

    async def post(self, data, status=200, client=None):
        r = await (client or self.client).post("/app/album", json=data, headers={"Authorization": "Bearer fixture"})
        self.assertEqual(r.status_code, status, r.text[:200])
        self.assertIn("no-store", r.headers["cache-control"])
        self.assertEqual(r.json()["ok"], status == 200)
        return r.json()

    def originals_unchanged(self):
        with closing(sqlite3.connect(self.path)) as db:
            for table in ("messages", "attachments", "web_nest", "web_keepsakes"):
                self.assertEqual(db.execute(f"SELECT * FROM {table}").fetchall(), [(1, "immutable original")])
        self.assertEqual(self.original.read_bytes(), b"immutable file")

    async def test_cross_device_edit_remove_and_undo_preserve_originals(self):
        lookup = {"op": "lookup", "ids": [A, B]}
        self.assertEqual((await self.post(lookup))["items"], [])
        fields = {"id": A, "title": "夜晚", "note": "纸上有光\n🌙"}
        edited = (await self.post(dict(fields, op="edit", rev=0)))["item"]
        self.assertEqual(edited, dict(fields, rev=1, removed=False))
        other = self.new_client()
        self.assertEqual((await self.post(lookup, client=other))["items"], [edited])
        await self.post({"op": "remove", "id": A, "rev": 1}, client=other)
        removed = {"id": A, "rev": 2, "removed": True, "title": "", "note": ""}
        self.assertEqual((await self.post(lookup, client=self.new_client()))["items"], [removed])
        self.originals_unchanged()
        await self.post(dict(fields, op="edit", rev=1), 409)
        await self.post(dict(fields, op="edit", rev=2), 409)
        restored = (await self.post(dict(fields, op="restore", rev=2)))["item"]
        self.assertEqual(restored, dict(fields, rev=3, removed=False))
        await self.post(dict(fields, op="restore", rev=2), 409)
        self.originals_unchanged()

    async def test_remove_unedited_and_lookup_scope(self):
        await self.post({"op": "remove", "id": B, "rev": 0})
        self.assertEqual((await self.post({"op": "lookup", "ids": [A]}))["items"], [])
        self.assertTrue((await self.post({"op": "lookup", "ids": [B]}))["items"][0]["removed"])
        self.originals_unchanged()

    async def test_competing_updates_are_version_checked(self):
        first = {"op": "remove", "id": A, "rev": 0}
        second = {"op": "edit", "id": A, "rev": 0, "title": "edited", "note": ""}
        results = await asyncio.gather(*(self.client.post("/app/album", json=x,
                                       headers={"Authorization": "Bearer fixture"}) for x in (first, second)))
        self.assertEqual(sorted(r.status_code for r in results), [200, 409])
        self.originals_unchanged()

    async def test_no_file_session_or_message_delete_api(self):
        remove = {"op": "remove", "id": A, "rev": 0}
        for h in ({}, {"Authorization": "Bearer wrong"}):
            r = await self.client.post("/app/album?token=fixture", headers=h, json=remove)
            self.assertEqual(r.status_code, 401)
        self.assertEqual((await self.client.delete("/app/album")).status_code, 405)
        for bad in (dict(remove, id="../uploads/test.jpg"), dict(remove, messageId=1),
                    dict(remove, url="/uploads/test.jpg"), dict(remove, sessionId="a"),
                    dict(remove, rev=True), dict(remove, op="delete"), dict(remove, op="edit", title="x", note=1),
                    dict(remove, op="edit", title="🌙"*33, note=""), dict(remove, op="edit", title="", note="X"*601),
                    {"op": "lookup", "ids": [A, A]}, {"op": "lookup", "ids": [A]*129}):
            await self.post(bad, 400)
        await self.post({"op": "edit", "note": "a"*16400}, 413)
        self.assertEqual((await self.post({"op": "lookup", "ids": [A]}))["items"], [])
        self.originals_unchanged()


class AlbumWithRelay(NoNetworkMixin, unittest.IsolatedAsyncioTestCase):
    async def test_two_original_files_and_history_survive_removal_and_restart(self):
        with tempfile.TemporaryDirectory() as root:
            def start():
                relay = load_app(root, telegram=False, brain="desktop")
                web_session_context_routes.install_relay(relay)
                return relay

            relay = start()
            auth = {"Authorization": "Bearer test-relay-secret"}
            originals = [b"first image", b"second image"]
            attachments = []
            for content in originals:
                upload = await request(relay, "POST", "/app/upload?name=test.jpg", content=content,
                                       headers={**auth, "Content-Type": "image/jpeg"})
                self.assertEqual(upload.status_code, 200)
                attachments.append(upload.json())
            relay.save_message("in", "user", "two originals", {"api_session": "a", "attachments": attachments})
            history = "/app/history?session_id=a"
            before = (await request(relay, "GET", history, headers=auth)).json()
            self.assertEqual(before["messages"][0]["text"], "two originals")
            paths = [a["url"].removeprefix("/relay") for a in attachments]
            ids = [key(p) for p in paths]
            for op in (dict(op="edit", id=ids[0], rev=0, title="album only", note="test"),
                       dict(op="remove", id=ids[0], rev=1)):
                result = await request(relay, "POST", "/app/album", json=op, headers=auth)
                self.assertEqual(result.status_code, 200)

            relay = start()
            lookup = await request(relay, "POST", "/app/album", json={"op": "lookup", "ids": ids}, headers=auth)
            self.assertEqual(lookup.json()["items"], [
                {"id": ids[0], "rev": 2, "removed": True, "title": "", "note": ""}])
            self.assertEqual((await request(relay, "GET", history, headers=auth)).json(), before)
            for path, content in zip(paths, originals):
                self.assertEqual((await request(relay, "GET", path, headers=auth)).content, content)
