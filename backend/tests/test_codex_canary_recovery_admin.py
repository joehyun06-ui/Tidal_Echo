from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from fastapi import FastAPI, HTTPException, Request

from backend import codex_canary_recovery_admin as admin
from backend import codex_generation_store as store


class RecoveryStoreTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store_path = self.root / "codex-generation.db"
        self.cwd = str(self.root / "workspace" / "sessions" / "api-canary" / "attempt-1")
        Path(self.cwd).mkdir(parents=True)
        store.initialize(self.store_path)
        store.pin_session(
            self.store_path,
            api_session="api-canary",
            model="gpt-5.6-sol",
            model_provider="openai",
            reasoning_effort="low",
            persona_hash="a" * 64,
        )
        job = store.enqueue_job(
            self.store_path,
            api_session="api-canary",
            canonical_message_id=41,
            input_digest="b" * 64,
            generation_id="codex-gen-41",
            client_message_id="codex-client-41",
            callback_identity="codex-callback-41",
        )
        claimed = store.claim_next_job(self.store_path)
        self.assertEqual(claimed["id"], job["id"])
        store.begin_thread_dispatch(
            self.store_path,
            job_id=job["id"],
            thread_attempt_id="attempt-1",
            cwd=self.cwd,
        )
        store.bind_session_thread(
            self.store_path,
            job_id=job["id"],
            thread_attempt_id="attempt-1",
            thread_id="thr-1",
            cwd=self.cwd,
        )
        session = store.get_session_readonly(self.store_path, job["api_session"])
        basis = store.TurnDispatchBasis.freeze(claimed, session, input_digest=job["input_digest"])
        store.begin_turn_dispatch(self.store_path, job_id=job["id"], claim=claimed.claim, basis=basis)
        store.record_turn_started(
            self.store_path, job_id=job["id"], turn_id="turn-1", claim=claimed.claim, basis=basis,
        )
        store.mark_failed(
            self.store_path,
            job_id=job["id"],
            category="codex_generation_empty_response",
        )
        self.job_id = job["id"]

    def test_repeated_requests_cannot_rearm_legacy_failed_turn(self):
        before = store.get_job(self.store_path, self.job_id)
        with patch.dict(os.environ, {"CODEX_GENERATION_ENABLED": "false"}, clear=False):
            for _ in range(2):
                with self.assertRaisesRegex(admin.CodexCanaryRecoveryAdminError, "blocked_by_upstream_capability"):
                    admin._arm_existing_completion_recovery("api-canary")
                self.assertEqual(store.get_job(self.store_path, self.job_id), before)

    def test_recovery_requires_generation_off(self):
        with (
            patch.dict(os.environ, {"CODEX_GENERATION_ENABLED": "true"}, clear=False),
            self.assertRaises(admin.CodexCanaryRecoveryAdminError) as raised,
        ):
            admin._arm_existing_completion_recovery("api-canary")
        self.assertEqual(
            raised.exception.category,
            "codex_canary_recovery_requires_disabled_generation",
        )
        self.assertEqual(store.get_job(self.store_path, self.job_id)["status"], "failed")

    def test_wrong_failure_category_cannot_bypass_ceiling(self):
        store.mark_failed(self.store_path, job_id=self.job_id, category="different_failure")
        with (
            patch.dict(os.environ, {"CODEX_GENERATION_ENABLED": "false"}, clear=False),
            self.assertRaises(admin.CodexCanaryRecoveryAdminError) as raised,
        ):
            admin._arm_existing_completion_recovery("api-canary")
        self.assertEqual(raised.exception.category, "codex_completion_blocked_by_upstream_capability")


class RecoveryRouteTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        app = FastAPI()

        def check_auth(request: Request):
            if request.headers.get("authorization") != "Bearer test-secret":
                raise HTTPException(status_code=401, detail="unauthorized")

        self.relay = SimpleNamespace(app=app, check_auth=check_auth)
        admin.install(self.relay)
        self.transport = httpx.ASGITransport(app=app)

    async def request(self, **kwargs):
        async with httpx.AsyncClient(transport=self.transport, base_url="http://test") as client:
            return await client.request(**kwargs)

    async def test_auth_is_required_before_recovery(self):
        with patch.object(admin, "_arm_existing_completion_recovery") as arm:
            response = await self.request(
                method="POST",
                url="/provider/canary/api-canary/recover-existing",
            )
        self.assertEqual(response.status_code, 401)
        arm.assert_not_called()

    async def test_route_returns_only_bounded_rejection(self):
        with patch.dict(os.environ, {"CODEX_GENERATION_ENABLED": "false"}, clear=False):
            response = await self.request(
                method="POST",
                url="/provider/canary/api-canary/recover-existing",
                headers={"Authorization": "Bearer test-secret"},
            )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json(), {"ok": False, "error": "codex_completion_blocked_by_upstream_capability"})
        self.assertNotIn("thread_id", response.text)
        self.assertNotIn("turn_id", response.text)
        self.assertNotIn("callback_identity", response.text)

    def test_install_is_idempotent(self):
        before = [(getattr(route, "path", None), tuple(sorted(getattr(route, "methods", set())))) for route in self.relay.app.routes]
        admin.install(self.relay)
        after = [(getattr(route, "path", None), tuple(sorted(getattr(route, "methods", set())))) for route in self.relay.app.routes]
        self.assertEqual(after, before)


if __name__ == "__main__":
    unittest.main()
