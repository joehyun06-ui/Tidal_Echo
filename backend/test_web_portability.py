"""Synthetic owner export: no live service, model, or real memory database."""
import asyncio
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI, HTTPException, Request

from backend import memory_service, memory_store, web_portability


class PortableMemoryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "fixture.sqlite"
        self.conn = sqlite3.connect(self.path)
        self.addCleanup(self.conn.close)
        self.conn.executescript("""
            CREATE TABLE memory_items(id INTEGER PRIMARY KEY,status,sensitivity,kind,scope_type,
                scope_ref,normalized_content,explicitness,first_observed_at,last_confirmed_at,
                updated_at,memory_key,normalized_fingerprint);
            CREATE TABLE messages(id INTEGER PRIMARY KEY,meta,text,kind TEXT NOT NULL DEFAULT 'user');
            CREATE TABLE memory_sources(memory_id,canonical_message_id);
            CREATE TABLE memory_candidate_sources(memory_id,canonical_message_id);
        """)
        self.reader = memory_store.MemoryReader(str(self.path), expected_profile=None)
        self.service = memory_service.MemoryReadService(
            self.reader, enabled=True, configuration_valid=True, error_category="",
            explicit_writes_enabled=False, auto_candidate_persistence_enabled=False,
            policy=None,
        )

    def add(self, i, status="active", sensitivity="normal", scope="global_user", ref="", **meta):
        self.conn.execute("INSERT INTO memory_items VALUES (?,?,?,'relationship',?,?,?,"
                          "'explicit','a','b','c','internal-key','fingerprint')",
                          (i, status, sensitivity, scope, ref, "正文"+str(i)))
        self.conn.execute("INSERT INTO messages(id,meta,text) VALUES (?,?,?)",
                          (i, json.dumps({"api_session": "a", **meta}), "private-source-body"))
        table = "memory_sources" if i % 2 else "memory_candidate_sources"
        self.conn.execute("INSERT INTO "+table+" VALUES (?,?)", (i, i))
        self.conn.commit()

    def test_minimized_owner_projection(self):
        self.add(1)
        self.add(2, scope="channel", ref="web")
        for n, status in enumerate(("candidate", "forgotten", "superseded", "rejected"), 3):
            self.add(n, status=status)
        self.add(7, sensitivity="sensitive")
        self.add(8, sensitivity="restricted")
        self.add(9, scope="channel", ref="telegram")
        self.add(10, web_deleted={"rev": 1})
        self.add(11, whisper=True)
        self.add(12, private=True)
        self.add(13, scope="session", ref="a")
        self.add(14, scope="project", ref="p")
        self.conn.execute("INSERT INTO memory_sources VALUES (14,11)")
        self.conn.commit()
        before = self.path.read_bytes()
        page = self.reader.read_portable_page(0, 0)
        self.assertEqual(before, self.path.read_bytes())
        self.assertEqual([row["content"] for row in page["items"]], ["正文1","正文2","正文13"])
        self.assertEqual(page["omitted"], 4)
        self.assertEqual(page["items"][0]["source_sessions"], ["a"])
        for token in ("internal-key", "fingerprint", "private-source-body"):
            self.assertNotIn(token, json.dumps(page))

    def test_redaction_markers_and_missing_sources_exclude_entire_item(self):
        self.add(1, deleted=True)
        self.add(2, api_session="__deleted__")
        self.add(3)
        self.add(4, api_session=None, deleted=False)
        self.add(5)
        self.add(6)
        with self.conn:
            self.conn.execute("UPDATE messages SET kind='deleted' WHERE id=3")
            self.conn.execute("DELETE FROM messages WHERE id=5")
            self.conn.execute("INSERT INTO memory_sources VALUES (6,1)")
        page = self.reader.read_portable_page(0, 0)
        self.assertEqual(page["omitted"], 5)
        self.assertEqual([row["content"] for row in page["items"]], ["正文4"])
        self.assertEqual(page["items"][0]["source_sessions"], ["__legacy__"])

    def test_all_omitted_page_still_advances_and_rechecks_next_page(self):
        for i in range(1, 65):
            self.add(i, deleted=True)
        self.add(65)
        self.add(66)
        first = self.reader.read_portable_page(0, 0)
        self.assertEqual(first, {"items": [], "omitted": 64, "next": 64, "through": 66})
        with self.conn:
            self.conn.execute("UPDATE messages SET kind='deleted' WHERE id=65")
        second = self.reader.read_portable_page(first["next"], first["through"])
        self.assertEqual([row["content"] for row in second["items"]], ["正文66"])
        self.assertEqual((second["omitted"], second["next"]), (1, 0))

    def test_export_passes_retrieval_limit_and_excludes_new_arrivals(self):
        for i in range(1, 69):
            self.add(i)
        first = self.reader.read_portable_page(0, 0)
        self.add(69)
        second = self.reader.read_portable_page(first["next"], first["through"])
        self.assertEqual([row["content"] for row in first["items"]+second["items"]],
                         ["正文"+str(i) for i in range(1, 69)])
        self.assertEqual(second["next"], 0)

    def test_readiness_and_bounds(self):
        with patch.object(self.service, "readiness", return_value=(False, "unavailable")):
            for cursor in [(0, 0), (1, 0), (-1, 4), (1, 2**60), (False, 0)]:
                with self.assertRaises(memory_service.MemoryServiceError):
                    self.service.portable_page(after=cursor[0], through=cursor[1])

    def test_owner_only_bearer_and_no_cache(self):
        self.add(1)
        def auth(req):
            if req.headers.get("authorization") != "Bearer local-sample":
                raise HTTPException(401)
        app = FastAPI()
        relay = SimpleNamespace(check_auth=auth, MEMORY_SERVICE=self.service)
        web_portability.install(app, relay)
        web_portability.install(app, relay)
        routes = [r for r in app.routes if r.path == "/app/portability/memories"]
        self.assertEqual(len(routes), 1)
        self.assertEqual(routes[0].methods, {"GET"})

        def read(query=b"", headers=(b"Bearer local-sample",)):
            scope = {"type": "http", "method": "GET", "query_string": query,
                     "headers": [(b"authorization", h) for h in headers]}
            return asyncio.run(routes[0].endpoint(Request(scope)))

        for args in [(b"token=local-sample", ()), (b"", (b"Bearer invalid",)),
                     (b"", (b"Bearer local-sample",)*2), (b"token=local-sample",),
                     (b"through=-2",), (b"after=4&after=4&through=7",), (b"after=9&through=6",)]:
            with self.assertRaises(HTTPException) as raised:
                read(*args)
            self.assertIn(raised.exception.status_code, [400, 401])
        with patch.object(self.service, "readiness", return_value=(True, "")):
            result = read()
        self.assertIn("no-store", result.headers["cache-control"])
        self.assertEqual(json.loads(result.body)["items"][0]["content"], "正文1")
        with patch.object(self.service, "readiness", return_value=(False, "internal-detail")):
            with self.assertRaises(HTTPException) as error:
                read()
            self.assertEqual(error.exception.detail, "memory_unavailable")
