from contextlib import closing
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
import uuid

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend import codex_generation_store as store
from backend.codex_generation_protocol import CodexGenerationProtocol
from backend.codex_generation_routes import install_loop, install_relay
from backend.codex_generation_streaming import GenerationControls


class SteerTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name, "codex.sqlite")
        store.initialize(self.path)
        store.pin_session(self.path, api_session="native", model="fixture", model_provider="openai",
                          reasoning_effort="low", persona_hash="0"*64)
        self.calls = []
        self.ack = "turn-original"

        async def rpc(method, params):
            self.calls.append((method, params))
            return {"turnId": self.ack}

        self.protocol = CodexGenerationProtocol(SimpleNamespace(enabled=True), SimpleNamespace(request=rpc))
        self.runtime = SimpleNamespace(generation_enabled=True)
        self.runtime.controls = GenerationControls(self.path, self.protocol, None)
        self.job = store.enqueue_job(self.path, api_session="native", canonical_message_id=1,
            input_digest="0"*64, generation_id="codex-gen-1", client_message_id="client-original",
            callback_identity="callback-original")
        with closing(store.connect(self.path)) as db:
            db.execute("UPDATE codex_sessions SET thread_id='thread-original',thread_attempt_id='attempt',cwd=? WHERE api_session='native'", (root.name,))
            db.execute("UPDATE codex_generation_jobs SET status='in_progress',thread_id='thread-original',"
                       "turn_id='turn-original' WHERE id=?", (self.job["id"],))

        def auth(request):
            if request.headers.get("Authorization") != "Bearer fixture":
                raise HTTPException(401)

        loop = FastAPI()
        authority = SimpleNamespace(row_for_session=lambda sid: {"provider": {"native":"codex", "api":"api"}[sid]}
                                    if sid in {"native", "api"} else None)
        install_loop(loop, SimpleNamespace(check_internal_auth=auth), SimpleNamespace(session_authority=authority),
                     self.runtime, api_runtime=object())
        internal = self.enterContext(TestClient(loop, headers={"Authorization": "Bearer fixture"}))

        def forward(path, method, body):
            response = internal.request(method, path, json=body)
            if not response.is_success:
                raise HTTPException(response.status_code, detail=response.text)
            return response.json()

        relay = SimpleNamespace(app=FastAPI(), check_auth=auth, loop_json=forward, handle_stream_delta=None)
        install_relay(relay)
        self.client = self.enterContext(TestClient(relay.app, headers={"Authorization": "Bearer fixture"}))
        self.command = {"generation_id":"codex-gen-1", "request_id":str(uuid.uuid4()), "text":"先说结论"}

    def submit(self, sid="native", **changes):
        return self.client.post(f"/app/sessions/{sid}/generation/steer", json={**self.command, **changes})

    def test_exact_turn_and_completed_receipt_survive_controls_restart(self):
        first = self.submit()
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["state"], "acknowledged")
        self.assertEqual(self.calls, [("turn/steer", {"threadId":"thread-original", "expectedTurnId":"turn-original",
            "clientUserMessageId":self.command["request_id"], "input":[{"type":"text","text":"先说结论"}]})])
        with closing(store.connect(self.path)) as db:
            db.execute("UPDATE codex_generation_jobs SET status='completed'")
        self.runtime.controls = GenerationControls(self.path, self.protocol, None)
        self.assertEqual(self.submit().json(), first.json())
        self.assertEqual(self.submit(text="改用英文").json()["error"], "generation_steer_conflict")
        self.assertEqual(self.submit(request_id=str(uuid.uuid4())).json()["error"], "generation_not_steerable")
        self.assertEqual(len(self.calls), 1)

    def test_uncertain_native_ack_blocks_replays_and_new_corrections_for_that_turn(self):
        self.ack = "different-turn"
        self.assertEqual(self.submit().json()["error"], "generation_steer_uncertain")
        self.runtime.controls = GenerationControls(self.path, self.protocol, None)
        self.assertEqual(self.submit().json()["error"], "generation_steer_uncertain")
        self.assertEqual(self.submit(request_id=str(uuid.uuid4())).json()["error"], "generation_steer_uncertain")
        self.assertEqual(len(self.calls), 1)

    def test_api_foreign_invalid_and_unauthenticated_requests_never_dispatch(self):
        self.assertEqual(self.submit("api").json()["error"], "generation_provider_mismatch")
        self.assertEqual(self.submit("missing").status_code, 404)
        self.assertEqual(self.submit(generation_id="codex-gen-2").status_code, 404)
        self.assertEqual(self.submit(text="x"*801).status_code, 400)
        self.assertEqual(self.submit(request_id="bad").status_code, 400)
        self.assertEqual(self.client.post("/app/sessions/native/generation/steer", json=self.command,
                                          headers={"Authorization":"Bearer invalid"}).status_code, 401)
        self.assertEqual(self.calls, [])
