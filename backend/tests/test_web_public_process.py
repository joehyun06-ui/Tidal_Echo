"""Turn-local public evidence, history and streaming boundaries, without providers."""
import asyncio
import json
import sqlite3
import tempfile
import unittest

from backend.tests._support import NoNetworkMixin, load_app, request
from backend.web_public_process import add_live_facts, snapshot, timing


class ProcessFactsTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.source = dict(channel="web", source="relay", api_session="a", transcribed=True,
                           attachments=[dict(kind="image", url="secret")],
                           web_context_v1=dict(version=1, state="secret", time="secret", relationship=None))

    def test_scope_order_and_closed_fields(self):
        def facts():
            return snapshot(self.db, "api", "a", 42, self.source,
                            details=dict(history_messages=0, history_images=-2, corrections=True, text="secret"))
        self.assertNotIn("tools", facts())
        self.db.execute("CREATE TABLE web_mcp_actions(session_id,message_id,status,created_at,payload)")
        self.assertEqual(facts()["tools"], [])
        self.db.executemany("INSERT INTO web_mcp_actions VALUES(?,?,?,?,'secret')", [
            ("a", 41, "completed", 0), ("b", 42, "completed", 0),
            ("a", 42, "secret", 3), ("a", 42, "denied", 1), ("a", 42, "failed", 2)])
        self.assertEqual(facts(), dict(version=1, provider="api", question_id=42, images=1,
                                      transcript=True, context=["state", "time"], history_messages=0,
                                      tools=["denied", "failed", "unknown"], tools_truncated=False))
        for patch in (dict(api_session="b"), dict(web_deleted=1), dict(provider="codex"), dict(source="web_fork")):
            self.assertIsNone(snapshot(self.db, "api", "a", 42, {**self.source, **patch}))

    def test_canonical_observation_required_and_model_is_filtered(self):
        self.db.execute("CREATE TABLE web_context_observations(session_id,payload)")
        self.db.execute("INSERT INTO web_context_observations VALUES('a',?)", (json.dumps(dict(
            canonical_message_id=43, context_tokens=112, context_window=1000, model="other")),))
        self.db.execute("CREATE TABLE messages(id, direction, kind, meta)")
        self.db.execute("INSERT INTO messages VALUES(42,'in','user',?)", (json.dumps(self.source),))
        g = dict(canonical_message_id=42, terminal=False)
        add_live_facts(self.db, "codex", "b", g)
        self.assertNotIn("public_process", g)
        add_live_facts(self.db, "codex", "a", g)
        self.assertNotIn("model", g["public_process"])
        self.assertNotIn("context_tokens", g["public_process"])
        self.assertNotIn("secret", json.dumps(g))
        for model in ("sk-secret", "https://secret", "no model", None):
            self.assertEqual(timing(model, "2026-01-02", "2026-01-01"), {})

    def test_no_answer_status_keeps_only_visible_question_facts(self):
        self.db.execute("CREATE TABLE messages(id, direction, kind, meta)")
        self.db.execute("INSERT INTO messages VALUES(42,'in','user',?)", (json.dumps(self.source),))
        self.db.execute("INSERT INTO messages VALUES(43,'in','user',?)",
                        (json.dumps({**self.source, "web_deleted":"gone"}),))
        for provider in ("api", "codex"):
            for status in ("failed", "interrupted"):
                base = dict(canonical_message_id=42, terminal=True, status=status, assistant_message_id=None)
                g = base.copy()
                add_live_facts(self.db, provider, "a", g)
                self.assertEqual(g["public_process"]["question_id"], 42)
                self.assertTrue(g["public_process"]["transcript"])
                self.assertNotIn("secret", str(g))
                for patch in (dict(canonical_message_id=43), dict(assistant_message_id=44), dict(status="completed")):
                    g = {**base, **patch}
                    add_live_facts(self.db, provider, "a", g)
                    self.assertNotIn("public_process", g)


class ProcessStreamTests(NoNetworkMixin, unittest.IsolatedAsyncioTestCase):
    async def test_only_explicit_summaries_reach_stream_or_history(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        relay = load_app(temp.name, telegram=False, brain="desktop")
        queue = asyncio.Queue()
        relay.app_subs.add(queue)
        self.addCleanup(relay.app_subs.discard, queue)
        auth = {"Authorization": "Bearer test-relay-secret"}
        async def send(**patch):
            payload = dict(type="thinking_delta", stream_id="ID", api_session="a", text="secret", raw="secret")
            response = await request(relay, "POST", "/channel/out", json={**payload, **patch}, headers=auth)
            self.assertEqual(response.status_code, 200)
            return response.json()

        self.assertFalse((await send())["saved"])
        self.assertFalse((await send(type="thinking", public_summary=1))["saved"])
        self.assertTrue(queue.empty())
        await send(public_summary=True, text="summary ")
        delta = queue.get_nowait()
        self.assertIs(delta["public_summary"], True)
        self.assertNotIn("secret", str(delta))
        await send(public_summary=True, text="other", api_session="b")
        await send(public_summary=True, text="only", done=True)
        relay.save_message("out", "thinking", "secret", {"api_session":"a", "raw":"secret",
                           "stream_id":"secret", "channel":"secret", "public_summary":{"text":"secret"}})
        result = await request(relay, "GET", "/app/history?session_id=a", headers=auth)
        self.assertNotIn("secret", result.text)
        self.assertEqual([m["text"] for m in result.json()["messages"]], ["summary only", ""])
        self.assertEqual(result.json()["messages"][-1]["meta"], {"api_session":"a"})

    async def test_summaries_never_end_typing_or_forward_structured_payloads(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        relay = load_app(temp.name, telegram=False, brain="desktop")
        queue = asyncio.Queue()
        relay.app_subs.add(queue)
        self.addCleanup(relay.app_subs.discard, queue)
        async def send(kind, text):
            response = await request(relay, "POST", "/channel/out", headers={"Authorization":"Bearer test-relay-secret"},
                json=dict(type=kind, api_session="a", stream_id="abc", public_summary=True, text=text, done=True))
            self.assertEqual(response.status_code, 200)
        for kind in ("thinking", "thinking_delta"):
            await send(kind, {"hidden":"secret"})
            self.assertTrue(queue.empty())
            await send(kind, "summary")
            self.assertEqual(queue.get_nowait()["kind"], "thinking")
            self.assertTrue(queue.empty())
        await send("reply", "answer")
        self.assertEqual(queue.get_nowait(), {"type":"typing", "active":False})
        self.assertEqual(queue.get_nowait()["kind"], "reply")
