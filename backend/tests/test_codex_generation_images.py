"""Canonical uploads -> durable admission -> production worker -> App Server input."""
import base64
import datetime as dt
import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
from fastapi import FastAPI

from backend import codex_generation_store as store, continuity_context
from backend.codex_canary_ingress import CodexCanaryIngressError
from backend.codex_canary_loop_integration import CodexCanaryLoopIntegration, CodexCanaryLoopIntegrationError
from backend.codex_generation_images import ImageMessageInput, MAX_IMAGE_BYTES, load_image_web_message
from backend.codex_generation_live_reliability import enrich_generation_notification
from backend.codex_generation_protocol import CodexGenerationConfig, CodexGenerationProtocol, input_digest
from backend.codex_generation_streaming import StreamingCodexGenerationRuntime
from backend.codex_generation_routes import install_loop
from backend.tests.test_codex_canary_loop_integration import FakeLegacy
from backend.tests.test_codex_generation_live_reliability import FakeProtocol
from backend.tests import test_codex_generation_runtime as runtime_fixture

PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAEklEQVR4nGO4t/3YtrMHGCAUAEEWCT3AjKoyAAAAAElFTkSuQmCC')


class CodexImageInputTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.root = Path(temp.name); self.uploads = self.root / 'uploads'; self.uploads.mkdir()
        self.relay = self.root / 'relay.db'; self.path = self.uploads / 'att-abcdefghijklmA.png'; self.path.write_bytes(PNG)
        self.attachment = {'url':'/relay/uploads/' + self.path.name, 'kind':'image', 'mime':'image/png', 'size':len(PNG), 'name':'sample.png'}
        with sqlite3.connect(self.relay) as conn:
            conn.execute("""CREATE TABLE messages (id INTEGER PRIMARY KEY, direction TEXT, kind TEXT,
                         text TEXT, meta TEXT, ts TEXT DEFAULT '2026-01-01T00:00:00+00:00')""")
        helper = runtime_fixture.CodexGenerationRuntimeTest(); self.config = helper.config(self.root, True)
        self.callback = AsyncMock(return_value=90)
        self.runtime = StreamingCodexGenerationRuntime(
            control_config=helper.control(self.root), generation_config=self.config, relay_db=self.relay,
            persona_loader=lambda:'persona', completion_callback=self.callback,
            progress_callback=AsyncMock(), upload_dir=self.uploads,
        )
        self.addAsyncCleanup(self.runtime.close)
        store.initialize(self.config.store_path)
        store.pin_session(self.config.store_path, api_session='api-canary', model='gpt-5.6-sol', model_provider='openai', reasoning_effort='high', persona_hash=hashlib.sha256(b'persona').hexdigest())
        legacy = FakeLegacy(); legacy.RELAY_DB = str(self.relay); legacy.add_session('api-canary', 'codex')
        self.integration = CodexCanaryLoopIntegration(legacy, self.runtime)
        self.calls = []
        owner = self
        class Transport:
            async def request(self, method, params):
                owner.calls.append((method, params))
                turn_id = 'turn-' + str(len(owner.calls))
                await owner.runtime.event_inbox.on_event(enrich_generation_notification('turn/completed', {
                    'threadId':'thr-1', 'turn':{'id':turn_id, 'status':'completed', 'items':[
                        {'type':'agentMessage', 'id':'reply', 'text':'fixture image received', 'phase':'final_answer'}
                    ]},
                }))
                return {'turn':{'id':turn_id, 'status':'inProgress'}}
        protocol = FakeProtocol(self.root / 'workspace')
        wire = CodexGenerationProtocol(CodexGenerationConfig(True, self.root / 'workspace'), Transport())
        protocol.start_turn = wire.start_turn
        self.runtime.worker.protocol = protocol

    def save(self, text='', attachments=None, mid=1, **meta_overrides):
        meta = {'api_session':'api-canary', 'channel':'web', 'source':'relay', 'attachments':attachments if attachments is not None else [self.attachment], **meta_overrides}
        with sqlite3.connect(self.relay) as conn:
            conn.execute('INSERT OR REPLACE INTO messages(id,direction,kind,text,meta) VALUES (?, ?, ?, ?, ?)',
                         (mid, 'in', 'user', text, json.dumps(meta)))

    def load(self, **kwargs):
        return load_image_web_message(self.relay, canonical_message_id=1, api_session='api-canary', upload_dir=self.uploads, **kwargs)

    async def test_image_only_and_caption_followup_reach_real_protocol_once(self):
        # Production enables the cross-channel check, unlike FakeLegacy defaults.
        self.integration.legacy.TRANSIENT_CONTINUITY_ENABLED = True
        self.integration.legacy.continuity_context = continuity_context
        for mid, text in enumerate(('', '看这张图'), 1):
            self.save(text, mid=mid)
            ack = await self.integration.handle_ingest({'id':mid, 'text':text, 'session_id':'api-canary'})
            duplicate = await self.integration.handle_ingest({'id':mid, 'text':text, 'session_id':'api-canary'})
            self.assertEqual(ack['generation_id'], duplicate['generation_id'])
            self.assertTrue(await self.runtime.worker.run_once())
            items = self.calls[-1][1]['input']
            self.assertEqual(items[-1], {'type':'localImage', 'path':str(self.path)})
            self.assertEqual(len(items), 2 if text else 1)
            if text: self.assertEqual(items[0], {'type':'text', 'text':text})
            self.assertEqual(self.calls[-1][1]['clientUserMessageId'], f'codex-client-{mid}')
            self.assertEqual(store.get_job(self.config.store_path, mid)['status'], 'completed')
            self.assertFalse(await self.runtime.worker.run_once())
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.callback.await_count, 2)

    async def test_only_canonical_web_image_can_have_an_empty_caption(self):
        self.integration.legacy.TRANSIENT_CONTINUITY_ENABLED = True
        self.integration.legacy.continuity_context = continuity_context
        for extra in ({'attachments': []}, {'channel': 'telegram', 'source': 'telegram'},
                      {'attachments': [{'kind':'audio', 'mime':'audio/wav'}]}, {'web_deleted': True}):
            self.save(**extra)
            with self.assertRaises(continuity_context.ContinuityContextUnavailable):
                continuity_context.derive_continuity_context(self.relay, 1, '')
        self.save(attachments=[{**self.attachment, 'mime':'image/jpeg'}])
        with self.assertRaisesRegex(CodexCanaryLoopIntegrationError, 'codex_image_metadata_invalid'):
            await self.integration.handle_ingest({'id':1, 'text':'', 'session_id':'api-canary'})
        self.save('other channel', [], channel='telegram', source='telegram')
        self.save(mid=2)
        with self.assertRaisesRegex(CodexCanaryLoopIntegrationError, 'continuity_unsupported'):
            await self.integration.handle_ingest({'id':2, 'text':'', 'session_id':'api-canary'})
        self.assertFalse(await self.runtime.worker.run_once())
        self.assertEqual(self.calls, [])

    async def test_old_receipt_without_job_recovers_but_live_handoff_and_active_turn_win(self):
        sid = 'api-canary'
        legacy = self.integration.legacy
        legacy.check_internal_auth = lambda request: None
        legacy.TRANSIENT_CONTINUITY_ENABLED = True
        legacy.continuity_context = continuity_context
        app = FastAPI()
        install_loop(app, legacy, self.integration, self.runtime)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://loop') as client:
            async def status():
                response = await client.get('/loop/sessions/api-canary/generation')
                self.assertEqual(response.status_code, 200, response.text)
                return response.json()['generation']

            self.save(mid=1, client_request_id='a56b1a82-5e21-4e55-b192-b6c9dd9a9942')
            stale = await status()
            self.assertEqual(stale['id'], 'codex-gen-1')
            self.assertEqual(stale['error'], 'codex_image_not_queued')
            self.assertTrue(stale['terminal'])
            self.assertFalse(stale['can_stop'])
            self.assertFalse(await self.runtime.worker.run_once())
            self.assertEqual(self.calls, [])
            self.save(mid=2, client_request_id='other', api_session='other')
            self.assertEqual((await status())['id'], 'codex-gen-1')
            for flag in ('web_deleted','branch_origin','version_copy'):
                self.save(mid=3, client_request_id='copy', **{flag: True})
                self.assertIsNone(await status())

            self.save(mid=3, client_request_id='new')
            with sqlite3.connect(self.relay) as conn:
                conn.execute("UPDATE messages SET ts='2100-01-01T00:00:00Z' WHERE id=3")
            self.assertIsNone(await status())
            await self.integration.handle_ingest({'id':3, 'text':'', 'session_id':sid})
            self.save(mid=4, client_request_id='old')
            self.assertEqual((await status())['status'], 'queued')
            await self.runtime.controls.stop(sid, 'codex-gen-3')
            self.assertEqual((await status())['id'], 'codex-gen-4')
            self.assertFalse(await self.runtime.worker.run_once())

            self.save(mid=5, client_request_id='current', attachments=[{**self.attachment, 'size': 1}])
            with sqlite3.connect(self.relay) as conn:
                conn.execute("UPDATE messages SET ts='2100-01-01T00:00:00Z' WHERE id=5")
            self.assertEqual((await status())['id'], 'codex-gen-3')
            with self.assertRaisesRegex(CodexCanaryLoopIntegrationError, 'codex_image_metadata_invalid'):
                await self.integration.handle_ingest({'id':5, 'text':'', 'session_id':sid})
            refused = await status()
            self.assertEqual((refused['id'], refused['status']), ('codex-gen-5','failed'))
            self.assertFalse(await self.runtime.worker.run_once())
            self.assertEqual(self.calls, [])

    def stamp(self, mid, seconds_ago):
        when = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=seconds_ago)
        with sqlite3.connect(self.relay) as conn:
            conn.execute('UPDATE messages SET ts=? WHERE id=?', (when.isoformat(), mid))

    async def test_lost_handoff_recovers_in_same_process_and_late_delivery_cannot_start(self):
        sid = 'api-canary'
        legacy = self.integration.legacy
        legacy.check_internal_auth = lambda request: None
        legacy.TRANSIENT_CONTINUITY_ENABLED = True
        legacy.continuity_context = continuity_context
        app = FastAPI()
        install_loop(app, legacy, self.integration, self.runtime)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://loop') as client:
            async def status():
                result = await client.get('/loop/sessions/api-canary/generation')
                self.assertEqual(result.status_code, 200)
                return result.json()['generation']

            for mid, caption in enumerate(('', '带配文'), 1):
                # No handle_ingest or rejection: the forwarding request never arrived.
                self.save(caption, mid=mid, client_request_id='web-request-'+str(mid))
                self.stamp(mid, 55)
                self.assertIsNone(await status())
                self.stamp(mid, 61)
                state = await status()
                self.assertEqual((state['id'], state['status'], state['error']),
                                 (f'codex-gen-{mid}', 'failed', 'codex_image_not_queued'))
                self.assertTrue(state['terminal'])
                with self.assertRaisesRegex(CodexCanaryLoopIntegrationError, 'codex_image_not_queued'):
                    await self.integration.handle_ingest({'id':mid,'session_id':sid,'text':caption})
                self.assertFalse(await self.runtime.worker.run_once())
                self.assertEqual(self.calls, [])

            # A new send can proceed. The deadline must not affect an
            # accepted job, even when its worker has not yet picked it up.
            self.save(mid=3, client_request_id='next')
            self.stamp(3, 0)
            body = {'id':3, 'session_id':sid, 'text':''}
            ack = await self.integration.handle_ingest(body)
            self.stamp(3, 120)
            self.assertEqual((await status())['status'], 'queued')
            self.assertEqual((await self.integration.handle_ingest(body))['generation_id'], ack['generation_id'])
            self.assertTrue(await self.runtime.worker.run_once())
            self.assertEqual(len(self.calls), 1)
            self.assertFalse(await self.runtime.worker.run_once())
            self.assertEqual((await status())['status'], 'completed')
            with sqlite3.connect(self.relay) as conn:
                self.assertEqual(conn.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 3)

    async def test_web_text_ack_without_job_recovers_after_cutoff_and_blocks_late_enqueue(self):
        sid = "api-canary"
        self.integration.legacy.check_internal_auth = lambda request: None
        app = FastAPI()
        install_loop(app, self.integration.legacy, self.integration, self.runtime)
        request_id = 'a56b1a82-5e21-4e55-b192-b6c9dd9a9942'
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://loop') as client:
            async def state():
                result = await client.get('/loop/sessions/api-canary/generation')
                self.assertEqual(result.status_code, 200)
                return result.json()['generation']
            self.save("hello", [], client_request_id=request_id)
            self.stamp(1, 45)
            self.assertIsNone(await state())
            self.stamp(1, 1320)
            stalled = await state()
            self.assertEqual((stalled["id"], stalled["error"], stalled["terminal"]),
                             ("codex-gen-1", "codex_text_not_queued", True))
            with self.assertRaisesRegex(CodexCanaryLoopIntegrationError, 'codex_text_not_queued'):
                await self.integration.handle_ingest({'id':1,'session_id':sid,'text':'hello'})
            self.assertFalse(await self.runtime.worker.run_once())
            self.save("next", [], mid=2, client_request_id='b56b1a82-5e21-4e55-b192-b6c9dd9a9942')
            self.stamp(2, 1)
            await self.integration.handle_ingest({'id':2,'session_id':sid,'text':'next'})
            self.stamp(2, 1320)
            self.assertEqual((await state())["status"], "queued")
            self.assertEqual(self.calls, [])

    async def test_no_cutoff_for_text_copies_or_unrelated_inputs(self):
        from backend.codex_generation_images import image_handoff_deadline
        meta = dict(channel='web', source='relay', client_request_id='prompt', attachments=[self.attachment])
        for extra in (dict(attachments=[]), dict(provider='api'), dict(api_generation_id='api-gen-1'),
                      dict(client_request_id=None), dict(web_deleted=True), dict(version_copy=True),
                      dict(branch_origin=1), dict(channel='telegram')):
            self.assertIsNone(image_handoff_deadline('2026-01-01T00:00:00Z', {**meta, **extra}))
        for timestamp in ('bad', None, '2026-01-01T00:00:00'):
            self.assertIsNone(image_handoff_deadline(timestamp, meta))
        self.save('test', attachments=[], client_request_id='plain')
        ack = await self.integration.handle_ingest({'id':1,'session_id':'api-canary','text':'test'})
        self.assertTrue(ack['queued'])

    async def test_image_replaced_or_missing_after_admission_never_dispatches(self):
        self.save('caption')
        await self.integration.handle_ingest({'id':1, 'text':'caption', 'session_id':'api-canary'})
        self.path.write_bytes(PNG[:-1] + b'x')
        await self.runtime.worker.run_once()
        self.assertEqual(self.calls, [])
        self.assertEqual(store.get_job(self.config.store_path, 1)['error_category'], 'codex_canary_input_contract_changed')
        self.path.unlink(); self.save(mid=2)
        with self.assertRaisesRegex(CodexCanaryLoopIntegrationError, 'codex_image_unavailable'):
            await self.integration.handle_ingest({'id':2, 'text':'', 'session_id':'api-canary'})

    async def test_remote_url_traversal_symlink_bad_mime_and_oversize_rejected(self):
        for url in ('https://example.com/relay/uploads/'+self.path.name, '/relay/uploads/../secret.png', '/relay/uploads/%2e%2e/secret.png', '/relay/uploads/'+self.path.name+'?token=private'):
            self.save(attachments=[{**self.attachment, 'url':url}])
            with self.assertRaisesRegex(CodexCanaryIngressError, 'codex_image_reference_invalid'): self.load()
        self.save(attachments=[{**self.attachment, 'mime':'image/jpeg'}])
        with self.assertRaisesRegex(CodexCanaryIngressError, 'codex_image_metadata_invalid'): self.load()
        self.save(); self.path.unlink(); self.path.symlink_to(self.relay)
        with self.assertRaisesRegex(CodexCanaryIngressError, 'codex_image_unavailable'): self.load()
        self.path.unlink()
        with self.path.open('wb') as handle: handle.truncate(MAX_IMAGE_BYTES + 1)
        with self.assertRaisesRegex(CodexCanaryIngressError, 'codex_image_too_large'): self.load()
        self.assertEqual(self.calls, [])

    async def test_canonical_scope_text_only_compatibility_and_large_rpc_bound(self):
        self.save('ordinary text', [])
        self.assertEqual(self.load(), 'ordinary text')
        self.assertEqual(input_digest(self.load()), hashlib.sha256(b'ordinary text').hexdigest())
        for override in ({'api_session':'other'}, {'channel':'telegram'}, {'source':'external'}):
            self.save(**override)
            with self.assertRaises(CodexCanaryIngressError): self.load()
        self.save('caption')
        with self.assertRaisesRegex(CodexCanaryIngressError, 'contract_changed'): self.load(expected_text='changed')
        self.path.write_bytes(PNG + b'\0' * (2 * 1024 * 1024))
        self.save(attachments=[{**self.attachment, 'size':self.path.stat().st_size}])
        loaded = self.load(); self.assertIsInstance(loaded, ImageMessageInput)
        self.assertLess(len(json.dumps(loaded.wire_items()).encode()), 1024)
        self.assertEqual(loaded.images[0].sha256, hashlib.sha256(self.path.read_bytes()).hexdigest())
