"""Deleting an owner conversation must not make its derived memories portable."""
import dataclasses
import json
import tempfile
import unittest
import uuid
from pathlib import Path

from backend import channel_store, web_message_deletion, web_session_delete
from backend.tests.test_memory_candidate_persistence import (
    EXTRACTOR_VERSION, FORMATION_VERSION, bootstrap, candidate_config,
)
from backend.tests.test_web_session_provider_authority import FakeLegacy
from backend.web_session_provider_authority import WebSessionProviderAuthority


class PortableDeletionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = str(Path(folder.name) / "relay.db")
        with channel_store.connect(self.path) as conn:
            conn.execute(channel_store.RELAY_TABLE_DDL["messages"])
        channel_store.run_migrations(self.path)
        self.runtime = bootstrap(self.path, dataclasses.replace(
            candidate_config(writes=True),
            candidate_review_enabled=True,
            candidate_decisions_enabled=True,
        ))
        self.authority = WebSessionProviderAuthority(FakeLegacy({
            "sessions": [{"id": sid, "title": sid, "provider": "api"} for sid in ("a", "b")],
            "active_session": "a",
        }))

    def message(self, sid, text):
        meta = json.dumps({"channel": "web", "source": "relay", "api_session": sid})
        with channel_store.connect(self.path) as conn:
            return conn.execute(
                "INSERT INTO messages(ts,direction,kind,text,meta) VALUES(?,'in','user',?,?)",
                (channel_store.now_iso(), text, meta),
            ).lastrowid

    def remember(self, sid, text):
        mid = self.message(sid, text)
        self.runtime.privileged_actions.remember_explicit_user_message(
            kind="project", scope_type="global_user", scope_ref="",
            content=text, sensitivity="normal", canonical_message_id=mid,
        )
        return mid

    def approve_candidate(self, sid, text):
        from backend import memory_candidate_decision_ledger, memory_formation

        self.runtime.candidate_persistence.persist(
            canonical_message_id=self.message(sid, text), source_text=text,
            proposals=(memory_formation.AutoMemoryProposalV1("project_fact", 0, len(text)),),
            formation_contract_version=FORMATION_VERSION,
            extractor_contract_version=EXTRACTOR_VERSION,
        )
        with channel_store.connect(self.path) as conn:
            key = conn.execute("SELECT memory_key FROM memory_items WHERE status='candidate'").fetchone()[0]
        decision = memory_candidate_decision_ledger.CandidateDecisionLedgerBindingV1(
            request_id=uuid.uuid4().hex, origin="operator_cli", decision="approve", candidate_key=key,
        )
        self.assertEqual(self.runtime.candidate_decisions.decide(binding=decision).result_category, "approved")

    def export(self):
        return self.runtime.read_service.portable_page(after=0, through=0)

    def remove_session(self):
        result = web_session_delete.delete_conversation(
            self.authority, "a", relay_db=self.path, upload_dir=None, codex_store=None,
        )
        self.assertGreater(result["deleted"]["messages_redacted"], 0)

    def test_session_removal_hides_direct_candidate_and_mixed_sources(self):
        self.remember("a", "First project.")
        self.approve_candidate("a", "Project Atlas uses Python.")
        self.remember("a", "Shared project.")
        self.remember("b", "Shared project.")
        self.remember("b", "Other project.")
        before = self.export()
        self.assertEqual([i["source_sessions"] for i in before["items"]], [["a"], ["a"], ["a", "b"], ["b"]])
        self.remove_session()
        after = self.export()
        self.assertEqual(after["items"], [before["items"][-1]])
        self.assertEqual(after["omitted"], 3)

    def test_removing_session_after_message_never_restores_hidden_content(self):
        mid = self.remember("a", "Deleted project.")
        self.remember("b", "Unrelated project.")
        self.assertEqual(len(self.export()["items"]), 2)
        plan = web_message_deletion.preview(self.authority, self.path, "a", mid)
        web_message_deletion.commit(
            self.authority, self.path, "a", mid, str(uuid.uuid4()), plan["plan"],
        )
        hidden = self.export()
        self.assertEqual([i["content"] for i in hidden["items"]], ["Unrelated project."])
        self.assertEqual(hidden["omitted"], 1)
        self.remove_session()
        self.assertEqual(self.export(), hidden)
