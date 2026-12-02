from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from backend import codex_generation_store as store
from backend.codex_generation_protocol import (
    CodexGenerationError,
    CodexProcessActivityGate,
    GenerationNotification,
    ThreadStartResult,
    TurnStartResult,
)
from backend.codex_generation_worker import CodexGenerationEventInbox, CodexGenerationWorker


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class FakeProtocol:
    def __init__(self, root: Path):
        self.config = SimpleNamespace(workspace_root=root)
        self.calls = []
        self.start_turn_error = None
        self.start_thread_error = None
        self.resume_page = {
            "data": [{
                "id": "turn-1",
                "status": "completed",
                "items": [
                    {"type": "userMessage", "id": "u1", "clientId": "codex-client-1", "content": []},
                    {"type": "agentMessage", "id": "a1", "text": "answer", "phase": "finalAnswer"},
                ],
            }]
        }

    async def start_thread(self, *, api_session, attempt_id, persona, selection=None, before_send=None):
        if before_send is not None:
            before_send()
        self.calls.append(("thread/start", api_session, attempt_id, persona))
        self.selected = selection
        if self.start_thread_error:
            raise self.start_thread_error
        cwd = self.config.workspace_root / "sessions" / api_session / attempt_id
        return ThreadStartResult(
            thread_id="thr-1",
            model=selection.model if selection else "gpt-5.6-sol",
            model_provider="openai",
            reasoning_effort=selection.reasoning_effort if selection else "high",
            cwd=cwd,
        )

    async def start_turn(self, **kwargs):
        self.calls.append(("turn/start", kwargs))
        if self.start_turn_error:
            raise self.start_turn_error
        return TurnStartResult("turn-1", "inProgress")

    async def resume_thread(self, **kwargs):
        self.calls.append(("thread/resume", kwargs))
        return self.resume_page

    async def interrupt(self, **kwargs):
        self.calls.append(("turn/interrupt", kwargs))

    async def unsubscribe(self, **kwargs):
        self.calls.append(("thread/unsubscribe", kwargs))


class CodexGenerationWorkerTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store_path = self.root / "codex-generation.db"
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        store.initialize(self.store_path)
        store.pin_session(
            self.store_path,
            api_session="api-canary",
            model="gpt-5.6-sol",
            model_provider="openai",
            reasoning_effort="high",
            persona_hash=sha("persona"),
        )
        self.job = store.enqueue_job(
            self.store_path,
            api_session="api-canary",
            canonical_message_id=1,
            input_digest=sha("hello"),
            generation_id="codex-gen-1",
            client_message_id="codex-client-1",
            callback_identity="codex-callback-1",
        )
        self.protocol = FakeProtocol(self.workspace)
        self.inbox = CodexGenerationEventInbox()
        self.callbacks = []

    def worker(self, *, persona="persona", text="hello", callback_error=None):
        async def callback(job, answer, usage):
            self.callbacks.append((dict(job), answer, usage))
            if callback_error:
                raise callback_error
            return 77

        return CodexGenerationWorker(
            store_path=self.store_path,
            protocol=self.protocol,
            activity_gate=CodexProcessActivityGate(),
            persona_loader=lambda: persona,
            canonical_message_loader=lambda _job: text,
            completion_callback=callback,
            event_inbox=self.inbox,
            turn_timeout_seconds=1,
        )

    async def seed_completed_event(self):
        await self.inbox.on_event(GenerationNotification(
            method="thread/tokenUsage/updated",
            thread_id="thr-1",
            turn_id="turn-1",
            terminal=False,
            usage={"input_tokens": 4, "output_tokens": 2},
        ))
        await self.inbox.on_event(GenerationNotification(
            method="turn/completed",
            thread_id="thr-1",
            turn_id="turn-1",
            terminal=True,
        ))

    async def test_new_job_dispatches_once_and_holds_unverified_turn(self):
        await self.seed_completed_event()
        worker = self.worker()
        self.assertTrue(await worker.run_once())
        job = store.get_job(self.store_path, self.job["id"])
        session = store.get_session(self.store_path, "api-canary")
        self.assertEqual((job["status"], job["assistant_message_id"]), ("dispatch_uncertain", None))
        self.assertEqual(session["thread_id"], "thr-1")
        self.assertEqual(self.callbacks, [])
        methods = [call[0] for call in self.protocol.calls]
        self.assertEqual(methods[:3], ["thread/start", "turn/start", "thread/resume"])
        self.assertNotIn("thread/unsubscribe", methods)

    async def test_worker_uses_saved_model_for_first_thread_and_every_turn(self):
        # This represents a choice saved before the user enqueued their first message.
        with store.connect(self.store_path) as conn:
            conn.execute("UPDATE codex_sessions SET model='selected-model',reasoning_effort='low'")
        await self.seed_completed_event()
        await self.worker().run_once()
        self.assertEqual(self.protocol.selected.model, "selected-model")
        self.assertEqual(self.protocol.selected.reasoning_effort, "low")
        turn = next(call[1] for call in self.protocol.calls if call[0] == "turn/start")
        self.assertEqual((turn["model"], turn["reasoning_effort"]), ("selected-model", "low"))
        self.assertEqual(store.get_job(self.store_path, self.job["id"])["status"], "dispatch_uncertain")

    async def test_turn_start_failure_is_uncertain_and_never_calls_completion(self):
        self.protocol.start_turn_error = RuntimeError("ambiguous transport failure")
        worker = self.worker()
        await worker.run_once()
        job = store.get_job(self.store_path, self.job["id"])
        self.assertEqual(job["status"], "dispatch_uncertain")
        self.assertEqual(self.callbacks, [])
        self.assertIsNone(store.claim_next_job(self.store_path))

    async def test_unbound_recovery_quarantines_without_reconciliation_or_callback(self):
        worker = self.worker()
        claimed = store.claim_next_job(self.store_path)
        cwd = str(self.workspace / "sessions" / "api-canary" / "attempt-1")
        store.begin_thread_dispatch(
            self.store_path,
            job_id=claimed["id"],
            thread_attempt_id="attempt-1",
            cwd=cwd,
        )
        store.bind_session_thread(
            self.store_path,
            job_id=claimed["id"],
            thread_attempt_id="attempt-1",
            thread_id="thr-1",
            cwd=cwd,
        )
        store.begin_turn_dispatch(self.store_path, job_id=claimed["id"])
        store.mark_dispatch_uncertain(self.store_path, job_id=claimed["id"])
        self.protocol.resume_page = {"data": []}
        await worker.run_once()
        job = store.get_job(self.store_path, claimed["id"])
        self.assertEqual(job["status"], "dispatch_uncertain")
        self.assertEqual(job["error_category"], store.TURN_START_UNCERTAIN)
        self.assertNotIn("thread/resume", [item[0] for item in self.protocol.calls])
        self.assertEqual(self.callbacks, [])
        self.assertIsNone(store.claim_next_job(self.store_path))

    async def test_unverified_history_never_attempts_callback(self):
        await self.seed_completed_event()
        worker = self.worker(callback_error=RuntimeError("ack lost"))
        await worker.run_once()
        job = store.get_job(self.store_path, self.job["id"])
        self.assertEqual(job["status"], "dispatch_uncertain")
        self.assertEqual(job["error_category"], store.BOUND_SNAPSHOT_UNVERIFIED)
        self.assertIsNone(job["assistant_message_id"])
        self.assertEqual(self.callbacks, [])
        self.assertFalse(await worker.run_once())

    async def test_persona_contract_drift_fails_before_codex_rpc(self):
        worker = self.worker(persona="changed persona")
        await worker.run_once()
        job = store.get_job(self.store_path, self.job["id"])
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["error_category"], "codex_generation_persona_contract_changed")
        self.assertEqual(self.protocol.calls, [])

    async def test_canonical_input_drift_fails_before_codex_rpc(self):
        worker = self.worker(text="mutated")
        await worker.run_once()
        job = store.get_job(self.store_path, self.job["id"])
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["error_category"], "codex_generation_input_contract_changed")
        self.assertEqual(self.protocol.calls, [])

    async def test_thread_start_transport_failure_preserves_ambiguous_attempt(self):
        self.protocol.start_thread_error = CodexGenerationError("codex_generation_unavailable")
        worker = self.worker()
        await worker.run_once()
        job = store.get_job(self.store_path, self.job["id"])
        self.assertEqual(job["status"], "dispatch_uncertain")
        self.assertEqual(job["error_category"], store.THREAD_START_UNCERTAIN)
        self.assertIsNotNone(job["thread_attempt_id"])
        self.assertIsNone(job["thread_id"])
        self.assertIsNone(store.get_session(self.store_path, "api-canary")["thread_id"])


if __name__ == "__main__":
    unittest.main()
