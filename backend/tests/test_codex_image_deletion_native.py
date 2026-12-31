"""Exercise retained-image history with the pinned App Server and a loopback model."""
import asyncio
import base64
from contextlib import closing
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import struct
from threading import RLock
import unittest
from unittest.mock import AsyncMock
import uuid
import wave
import zlib

from backend import codex_generation_store as store
from backend import web_codex_message_cutover as cutover
from backend import web_message_deletion as deletion
from backend import web_message_rewrite as rewrite
from backend import web_message_versions as versions
from backend.codex_app_server_shared_transport import CodexSharedAppServerRuntime, CodexSharedTransportConfig
from backend.codex_generation_images import MAX_IMAGE_BYTES, MAX_IMAGES, load_image_web_message
from backend.web_session_fork import ForkError
from backend.codex_generation_protocol import CodexGenerationConfig, CodexGenerationError, ModelSelection
from backend.codex_shared_provider_foundation import SharedCodexProviderFoundation
from backend.tests import test_web_codex_fork as fixture
from backend.web_codex_fork import fork_codex_conversation


PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAEklEQVR4nGO4t/3YtrMHGCAUAEEWCT3AjKoyAAAAAElFTkSuQmCC')


def padded_png(label, size):
    chunk = b'tEXt' + b'Fixture\0' + label * (size - len(PNG) - 20)
    return PNG[:-12] + struct.pack('>I', len(chunk)-4) + chunk + struct.pack('>I', zlib.crc32(chunk)) + PNG[-12:]


class NativeImageDeletionTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixture.WebCodexForkTests.setUp

    async def native_fixture(self, *, respond=None):
        observed = []
        self.request_models = []
        self.catalog_reads = []

        async def provider(reader, writer):
            try:
                headers = await reader.readuntil(b'\r\n\r\n')
                fields = dict(line.split(b':', 1) for line in headers.lower().split(b'\r\n')[1:] if b':' in line)
                request = json.loads(await reader.readexactly(int(fields[b'content-length'])))
                self.request_models.append(request['model'])
                observed.append([
                    (entry['role'], [(part['type'], part.get('text') if part['type'] != 'input_image' else
                                      hashlib.sha256(base64.b64decode(part['image_url'].split(',', 1)[1])).hexdigest())
                                     for part in entry['content']])
                    for entry in request['input'] if entry.get('role') in {'user', 'assistant'}
                ])
                n = len(observed)
                reply = {'type':'message','id':f'item-{n}','role':'assistant','status':'completed',
                         'content':[{'type':'output_text','text':f'answer{n}','annotations':[]}]}
                if respond is not None:
                    reply = respond(request, n, reply)
                response = {'id':f'response-{n}','status':'completed','output':[reply],
                            'usage':{'input_tokens':5,'output_tokens':2,'total_tokens':7}}
                events = [{'type':'response.output_item.done','item':reply,'output_index':0},
                          {'type':'response.completed','response':response}]
                writer.write(b'HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n')
                for event in events:
                    writer.write(('data: ' + json.dumps(event) + '\n\n').encode())
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(provider, '127.0.0.1', 0)
        self.addCleanup(server.close)
        port = server.sockets[0].getsockname()[1]
        home = self.root / 'native-home'
        workspace = self.root / 'native-workspace'
        uploads = self.root / 'uploads'
        for directory in (home, workspace, uploads):
            directory.mkdir()
        (home / 'config.toml').write_text(
            f'project_doc_max_bytes=0\nmodel_provider="fixture"\n[model_providers.fixture]\nname="fixture"\n'
            f'base_url="http://127.0.0.1:{port}/v1"\nwire_api="responses"\n', encoding='utf-8',
        )

        async def launch(*args, **kwargs):
            kwargs['env'] = {**kwargs['env'], 'HTTP_PROXY':'http://127.0.0.1:1',
                             'HTTPS_PROXY':'http://127.0.0.1:1', 'NO_PROXY':'127.0.0.1,localhost'}
            return await asyncio.create_subprocess_exec(*args, **kwargs)

        statuses = asyncio.Queue()
        selection = ModelSelection('fixture-model', 'high')

        def start_foundation(event_handler=None, *, listed=True):
            config = CodexSharedTransportConfig(True, home, workspace, 8)
            transport = CodexSharedAppServerRuntime(config, _process_launcher=launch)
            request = transport._request

            async def local_account(method, params):
                # No credentials. The old catalog advertised the local model.
                # After restart use the unmodified CLI catalog, which omits it.
                if method == 'account/read':
                    return {'account': {'type': 'chatgpt'}}
                result = await request(method, params)
                if method == 'model/list':
                    self.catalog_reads.append(listed)
                    if listed:
                        result['data'].append({'model': selection.model, 'defaultReasoningEffort': 'high'})
                return result

            transport._request = local_account
            foundation = SharedCodexProviderFoundation(config, CodexGenerationConfig(True, workspace), _runtime=transport,
                generation_event_handler=event_handler)
            self.addAsyncCleanup(foundation.close)
            self.runtime.foundation = foundation
            return foundation, transport.scope(methods=frozenset({'thread/turns/list'}),
                notifications=frozenset() if event_handler else frozenset({'turn/completed'}),
                handler=lambda _method, params: statuses.put_nowait(params))

        async def turn(generation, thread, question):
            started = await generation.start_turn(thread_id=thread, client_message_id=uuid.uuid4().hex,
                text=question, model=selection.model, reasoning_effort=selection.reasoning_effort)
            completed = await asyncio.wait_for(statuses.get(), 10)
            self.assertEqual((completed['threadId'], completed['turn']['id'], completed['turn']['status']),
                             (thread, started.turn_id, 'completed'))
            return started.turn_id

        async def resume(generation, pin):
            await generation.resume_thread(thread_id=pin['thread_id'], model=pin['model'],
                model_provider=pin['model_provider'], reasoning_effort=pin['reasoning_effort'], cwd=Path(pin['cwd']),
                persona='persona')

        self.runtime.upload_dir = uploads
        return observed, uploads, start_foundation, turn, resume, selection

    async def test_edit_stale_turn_restores_visible_prefix_and_sends_only_new_text(self):
        await self.check_version_after_catalog_change(3)

    async def start_web_chat(self, sid, respond=None):
        from types import SimpleNamespace
        from backend import codex_mcp_chat, codex_web_completion, web_session_context as ctx
        from backend.codex_canary_controller import CodexCanaryController
        from backend.codex_generation_worker import CodexGenerationEventInbox
        from backend.codex_generation_streaming import StreamingCodexGenerationRuntime
        observed, uploads, start, _, _, selection = await self.native_fixture(respond=respond)
        inbox = CodexGenerationEventInbox()
        foundation, _ = start(inbox.on_event)
        store.pin_session(self.db, api_session=sid, model=selection.model, model_provider="fixture",
                          reasoning_effort="high", persona_hash=hashlib.sha256(b"persona").hexdigest())
        self.runtime.relay_db = self.relay
        controller = CodexCanaryController(store_path=self.db, relay_db=self.relay,
            protocol=foundation.generation, persona_loader=self.runtime.persona_loader, upload_dir=uploads)

        def complete(job, text, usage):
            return codex_web_completion.complete_codex_web_generation(self.relay,
                api_session=sid, generation_id=job["generation_id"], reply_to=job["canonical_message_id"],
                client_message_id=job["client_message_id"], callback_identity=job["callback_identity"],
                text=text, ts=store.now_iso(), usage=usage, web_quote_id=job.get("web_quote_id"))["message"]["id"]

        self.runtime.event_inbox = inbox
        self.runtime.worker = SimpleNamespace(store_path=self.db, protocol=foundation.generation,
            activity_gate=foundation.activity_gate, persona_loader=self.runtime.persona_loader,
            completion_callback=complete, turn_timeout_seconds=10,
            canonical_message_loader=lambda job: StreamingCodexGenerationRuntime._load_canonical_message(self.runtime, job))
        codex_mcp_chat.install(self.runtime)

        async def dispatch(text, *, time_sense=None, still_allowed=None, quote=None):
            snapshot = ctx.snapshot(self.relay, sid, "Asia/Singapore", text=text)
            meta = dict(api_session=sid, provider="codex", channel="web", source="relay", **{ctx.META_KEY: snapshot})
            if still_allowed is not None:
                meta["still_allowed"] = still_allowed
            with sqlite3.connect(self.relay) as db:
                if time_sense or quote is not None:
                    from backend.web_model_routing import attach
                    db.execute("BEGIN IMMEDIATE")
                    meta.update(client_request_id=str(uuid.uuid4()))
                    if time_sense:
                        meta["_time_request"] = time_sense
                    if quote is not None:
                        meta["web_quote_enabled"] = True
                        if quote:
                            meta["_quote_id"] = quote
                    meta = attach(db, sid, text, meta, "codex")
                mid = db.execute("INSERT INTO messages(ts,direction,kind,text,meta) VALUES(?,'in','user',?,?)",
                                 (store.now_iso(), text, json.dumps(meta))).lastrowid
            controller.admit_if_pinned(canonical_message_id=mid, api_session=sid,
                ingress_text=text, continuity_status="empty")
            self.assertTrue(await self.runtime.worker.run_once())
            return mid
        return foundation, selection, observed, dispatch

    async def test_resumed_core_duration_restarts_only_on_direct_match(self):
        from backend import web_core_settings as core
        from backend.web_context_budget import CodexBudgetObserver, NOTIFICATIONS
        sid = 'duration-context-fixture'
        foundation, _, observed, dispatch = await self.start_web_chat(sid)
        budget = CodexBudgetObserver(self.relay, self.db)
        foundation.runtime.scope(methods=frozenset(), notifications=NOTIFICATIONS, handler=budget.receive)
        core.change(self.relay, dict(op='save', id='a'*32, rev=0, enabled=True, kind='prompt',
                    title='固定设定', body='固定规则'*250))
        core.change(self.relay, dict(op='save', id='b'*32, rev=0, enabled=True, kind='profile',
                    title='三轮示例', body='限定的阅读偏好', triggers=['共读'], turns=3))
        for n, text in enumerate(['共读', '嗯', '继续共读', '好', '下一章', '早安'], start=1):
            await dispatch(text)
            self.assertEqual(len(observed), n)
            latest = observed[-1][-1][1][0][1]
            self.assertEqual('限定的阅读偏好' in latest, n <= 5)
            self.assertEqual('沿用常驻' in latest, n in (2,3,4,6))

    async def test_resumed_core_layers_keep_conditional_input_turn_local(self):
        from backend import web_core_settings as core
        from backend.web_context_budget import CodexBudgetObserver, NOTIFICATIONS
        sid = 'resident-context-fixture'
        foundation, _, observed, dispatch = await self.start_web_chat(sid)
        budget = CodexBudgetObserver(self.relay, self.db)
        foundation.runtime.scope(methods=frozenset(), notifications=NOTIFICATIONS, handler=budget.receive)
        for i, (text, terms) in enumerate([('常驻规则' * 320, []), ('读书资料' * 100, ['共读'])]):
            core.change(self.relay, dict(op='save', id=str(i)*32, rev=0, enabled=True,
                title='fixture'+str(i), body=text, kind='prompt', triggers=terms))
        for n, text in enumerate(['你好', '开始共读', '晚安', '继续共读', '早安'], start=1):
            await dispatch(text)
            self.assertEqual(len(observed), n)
            latest = observed[-1][-1][1][0][1]
            self.assertTrue(latest.endswith('【当前用户消息】\n' + text))
            self.assertEqual('常驻规则' in latest, n in (1,5))
            self.assertEqual('沿用常驻' in latest, n in (2,3,4))
            self.assertEqual('读书资料' in latest, '共读' in text)

    async def test_correct_typo_resumes_thread_and_injects_only_on_next_web_turn(self):
        from backend.web_message_correction import correct
        from types import SimpleNamespace
        sid = "typo-fixture"
        _, _, observed, dispatch = await self.start_web_chat(sid)
        authority = SimpleNamespace(row_for_session=lambda key: {"provider":"codex"} if key == sid else None)
        mid = await dispatch("周五见")
        thread = store.get_session(self.db, sid)["thread_id"]
        async with self.runtime.foundation.activity_gate.control():
            for index, text in enumerate(("周六见", "改成周日见")):
                correct(authority, self.relay, sid, mid, dict(text=text, revision=index), "codex", self.runtime)
        self.assertEqual(len(observed), 1)
        await dispatch("几点见？")
        self.assertEqual(len(observed), 2)
        self.assertEqual(store.get_session(self.db, sid)["thread_id"], thread)
        latest = observed[-1][-1][1][0][1]
        self.assertIn("改成周日见", latest)
        self.assertNotIn("周六见", latest)
        self.assertTrue(latest.endswith("几点见？"))
        await dispatch("好呀")
        self.assertNotIn("改成周日见", observed[-1][-1][1][0][1])
        self.assertEqual(store.get_session(self.db, sid)["thread_id"], thread)

    async def test_resumed_web_context_reuses_only_recent_matching_settings(self):
        from backend import web_session_context as ctx
        from backend.web_context_budget import CodexBudgetObserver, NOTIFICATIONS
        sid = "context-fixture"
        foundation, selection, observed, dispatch = await self.start_web_chat(sid)
        budget = CodexBudgetObserver(self.relay, self.db)
        foundation.runtime.scope(methods=frozenset(), notifications=NOTIFICATIONS, handler=budget.receive)
        ctx.save(self.relay, sid, {"revision": 0, "config": {**ctx.defaults(), "tone": "合成偏好"}})

        async def send(n):
            text = "样例消息" + str(n)
            await dispatch(text)
            self.assertEqual(len(observed), n)
            self.assertEqual(observed[-1][-1][0], "user")
            actual = observed[-1][-1][1][0][1]
            self.assertTrue(actual.endswith("【当前用户消息】\n" + text))
            return actual

        self.assertIn("合成偏好", await send(1))
        for n in range(2, 5):
            self.assertIn("沿用上方设置#1", await send(n))
            self.assertEqual(str(observed[-1]).count("合成偏好"), 1)
        self.assertIn("合成偏好", await send(5))
        ctx.save(self.relay, sid, {"revision": 1, "config": {**ctx.defaults(), "tone": "新偏好"}})
        self.assertIn("新偏好", await send(6))
        ctx.save(self.relay, sid, {"revision": 2, "config": ctx.defaults()})
        self.assertIn("旧设置停用", await send(7))
        self.assertEqual(self.request_models, [selection.model] * 7)

    async def test_first_edit_uses_original_model_when_worker_starts_empty_version(self):
        await self.check_version_after_catalog_change(1)

    async def test_regenerate_with_stale_turn_after_catalog_change(self):
        await self.check_version_after_catalog_change(3, mode='regenerate')

    async def test_regenerate_first_reply_after_catalog_change(self):
        await self.check_version_after_catalog_change(1, mode='regenerate')

    async def check_version_after_catalog_change(self, point, *, mode='edit'):
        import httpx
        from fastapi import FastAPI
        from backend import codex_web_completion, web_session_fork_routes, web_codex_fork
        from backend.codex_canary_controller import CodexCanaryController
        from backend.codex_generation_worker import CodexGenerationEventInbox
        from backend.codex_generation_subscription_reliability import ResubscribingCodexGenerationWorker
        from backend.codex_generation_streaming import StreamingCodexGenerationRuntime

        observed, uploads, start, turn, resume, selection = await self.native_fixture()
        foundation, scope = start()
        original = await foundation.generation.start_thread(api_session='source', attempt_id='original',
                                                           persona='persona', selection=selection)
        for value in ('first', 'typo', 'later'):
            await turn(foundation.generation, original.thread_id, value)
        with closing(store.connect(self.db)) as jobs:
            jobs.execute("UPDATE codex_sessions SET thread_id=?,cwd=?,model_provider=? WHERE api_session='source'",
                         (original.thread_id, str(original.cwd), original.model_provider))
            jobs.execute("UPDATE codex_generation_jobs SET turn_id='no-longer-present' WHERE canonical_message_id=1")
        await scope.close()
        await foundation.close()

        # Regeneration selects the answer and resends its original prompt.
        text = '晚安' if mode == 'edit' else {1:'first', 3:'typo'}[point]
        body = dict(mode=mode, message_id=point if mode == 'edit' else point+1, request_id=str(uuid.uuid4()))
        edge = versions.prepare(self.authority, 'source', body, relay_db=self.relay)
        sid = edge['version_id']
        if mode == 'edit' and point == 3:
            # Only an explicit edit can recover an unbound legacy preparation.
            fingerprint = hashlib.sha256(json.dumps(['source', point, 'edit']).encode()).hexdigest()
            with sqlite3.connect(self.relay) as conn:
                web_codex_fork._tables(conn)
                conn.execute("INSERT INTO web_codex_forks VALUES (?,?,'dispatching','{}')", (sid, fingerprint))
        inbox = CodexGenerationEventInbox()
        foundation, _ = start(inbox.on_event, listed=False)
        with self.assertRaisesRegex(CodexGenerationError, 'codex_generation_model_unavailable'):
            await foundation.generation.qualify(selection.model, selection.reasoning_effort)
        self.catalog_reads.clear()
        source = store.get_session(self.db, 'source')
        self.legacy.RELAY_DB = self.relay
        self.legacy.check_internal_auth = lambda req: None
        self.legacy.read_internal_json = lambda req: req.json()
        loop = FastAPI()
        web_session_fork_routes.install(loop, self.legacy, self.authority, RLock(), runtime=self.runtime)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=loop), base_url='http://loop') as client:
            for _ in range(2):
                response = await client.post('/loop/sessions/source/versions', json=body)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()['version'], edge)
                self.assertEqual(response.json()['created']['id'], sid)
        self.assertEqual(len(observed), 3)
        self.assertIn(False, self.catalog_reads)
        pin = store.get_session(self.db, sid)
        self.assertNotEqual(pin['thread_id'], original.thread_id)
        self.assertEqual(pin['thread_id'] is None, point == 1)
        for key in ('model', 'model_provider', 'reasoning_effort', 'persona_hash'):
            self.assertEqual(pin[key], source[key])
        prefix = ['first', 'answer1'] if point == 3 else []
        with closing(versions.connect(self.relay)) as conn, conn:
            copied = versions.messages(conn, sid)
            self.assertEqual([r['text'] for r in copied], prefix)
            self.assertTrue(all(json.loads(r['meta'])['version_copy'] for r in copied))
            meta = dict(api_session=sid, provider='codex', channel='web', source='relay',
                        client_request_id=body['request_id'])
            mid = conn.execute("INSERT INTO messages (ts,direction,kind,text,meta) VALUES (?,'in','user',?,?)",
                               (store.now_iso(), text, json.dumps(meta))).lastrowid
        self.runtime.relay_db = self.relay
        controller = CodexCanaryController(store_path=self.db, relay_db=self.relay, protocol=foundation.generation,
            persona_loader=self.runtime.persona_loader, upload_dir=uploads)
        controller.admit_if_pinned(canonical_message_id=mid, api_session=sid, ingress_text=text, continuity_status='empty')

        def complete(job, text, usage):
            return codex_web_completion.complete_codex_web_generation(self.relay,
                api_session=job['api_session'], generation_id=job['generation_id'], reply_to=job['canonical_message_id'],
                client_message_id=job['client_message_id'], callback_identity=job['callback_identity'], text=text,
                ts=store.now_iso(), usage=usage)['message']['id']

        worker = ResubscribingCodexGenerationWorker(store_path=self.db, protocol=foundation.generation,
            activity_gate=foundation.activity_gate, persona_loader=self.runtime.persona_loader, event_inbox=inbox,
            completion_callback=complete, turn_timeout_seconds=15,
            canonical_message_loader=lambda job: StreamingCodexGenerationRuntime._load_canonical_message(self.runtime, job))
        self.assertTrue(await worker.run_once())
        self.assertFalse(await worker.run_once())
        self.assertEqual(len(observed), 4)
        self.assertEqual(self.request_models, [selection.model] * 4)
        self.assertEqual(store.get_session(self.db, 'source'), source)
        history = [('user', [('input_text', 'first')]), ('assistant', [('output_text', 'answer1')])]
        self.assertEqual(observed[-1], [*observed[0][:-1], *(history if prefix else []),
                                        ('user', [('input_text', text)])])
        with closing(versions.connect(self.relay)) as conn:
            self.assertEqual([r['text'] for r in versions.messages(conn, sid)], [*prefix, text, 'answer4'])
            self.assertEqual([r['text'] for r in versions.messages(conn, 'source')],
                             ['first', 'answer1', 'typo', 'answer2', 'later', 'answer3'])

    async def test_text_edit_keeps_stopped_prompt_without_guessing_a_reply(self):
        observed, _, start, turn, resume, _ = await self.native_fixture()
        foundation, _ = start()
        with closing(store.connect(self.db)) as jobs:
            jobs.execute("UPDATE codex_sessions SET model_provider='fixture'")
            jobs.execute("UPDATE codex_generation_jobs SET status='failed',assistant_message_id=NULL,turn_id=NULL "
                         "WHERE canonical_message_id=3")
        with sqlite3.connect(self.relay) as conn:
            conn.execute('DELETE FROM messages WHERE id=4')
        body = dict(mode='edit', message_id=5, request_id=str(uuid.uuid4()))
        result = await fork_codex_conversation(self.authority, 'source', body, relay_db=self.relay,
                                               runtime=self.runtime, lock=RLock(), message_version=True)
        pin = store.get_session(self.db, result['created']['id'])
        self.assertFalse(observed)
        await resume(foundation.generation, pin)
        await turn(foundation.generation, pin['thread_id'], '新内容')
        self.assertEqual(observed[-1][-4:], [('user', [('input_text', 'first')]),
            ('assistant', [('output_text', 'answer1')]), ('user', [('input_text', 'typo')]),
            ('user', [('input_text', '新内容')])])

    async def test_rewrite_delete_and_regenerate_preserve_images_through_native_restart(self):
        observed, uploads, start_foundation, turn, resume, selection = await self.native_fixture()
        original_images = [padded_png(bytes([ord('A') + i]), MAX_IMAGE_BYTES) for i in range(MAX_IMAGES)]
        attachments = []
        for index, data in enumerate(original_images):
            name = f'att-{index:014}.png'
            (uploads / name).write_bytes(data)
            attachments.append({'kind':'image','url':f'/uploads/{name}','mime':'image/png','size':len(data)})
        question = '原提问含图'
        with sqlite3.connect(self.relay) as conn:
            conn.execute('UPDATE messages SET text=?,meta=? WHERE id=5', (question, json.dumps(
                {'api_session':'source','channel':'web','source':'relay','provider':'codex','attachments':attachments})))
        self.runtime.upload_dir = uploads
        image_input = load_image_web_message(self.relay, canonical_message_id=5, api_session='source', upload_dir=uploads)

        foundation, _ = start_foundation()
        native = await foundation.generation.start_thread(api_session='source', attempt_id='original',
                                                           persona='persona', selection=selection)
        turns = [await turn(foundation.generation, native.thread_id, value) for value in ('first', 'typo', image_input)]
        with closing(store.connect(self.db)) as conn:
            conn.execute('UPDATE codex_sessions SET thread_id=?,cwd=?,model_provider=? WHERE api_session=?',
                         (native.thread_id, str(native.cwd), native.model_provider, 'source'))
            for mid, tid in zip((1,3,5), turns):
                conn.execute('UPDATE codex_generation_jobs SET turn_id=? WHERE canonical_message_id=?', (tid, mid))

        # Use an independent copy so the tail-delete assertion still exercises
        # the original conversation and the two branches can diverge.
        original_copy = await fork_codex_conversation(self.authority, 'source',
            {'message_id':6,'mode':'branch','request_id':str(uuid.uuid4())},
            relay_db=self.relay, runtime=self.runtime, lock=RLock())
        copied_session = original_copy['created']['id']
        with closing(versions.connect(self.relay)) as conn:
            copied_reply = versions.messages(conn, copied_session)[-1]['id']
        request, edge, replacement = rewrite.prepare_save(self.authority, copied_session,
            {'request_id':str(uuid.uuid4()),'message_id':copied_reply,'start':0,'end':6,
             'source_sha256':hashlib.sha256(b'answer3').hexdigest(),'replacement':'修订段落\r\n'},
            relay_db=self.relay, provider='codex')
        saved = await fork_codex_conversation(self.authority, copied_session, {**request,'mode':'branch'},
            relay_db=self.relay, runtime=self.runtime, lock=RLock(), rewritten=replacement)
        rewritten_session = saved['created']['id']
        versions.finish(self.authority, rewritten_session, relay_db=self.relay)
        self.assertEqual(rewritten_session, edge['version_id'])
        with closing(versions.connect(self.relay)) as conn:
            saved_question, saved_reply = versions.messages(conn, rewritten_session)[-2:]
            self.assertEqual(json.loads(saved_question['meta'])['attachments'], attachments)
            self.assertEqual(saved_reply['text'], '修订段落\r\n3')
            self.assertEqual(versions.messages(conn, copied_session)[-1]['text'], 'answer3')
        copied_rewrite = await fork_codex_conversation(self.authority, rewritten_session,
            {'message_id':saved_reply['id'],'mode':'branch','request_id':str(uuid.uuid4())},
            relay_db=self.relay, runtime=self.runtime, lock=RLock())
        self.assertEqual(len(observed), 3, 'saving or copying a rewrite does not start a model request')

        rid = str(uuid.uuid4())
        with closing(versions.connect(self.relay)) as conn:
            preview, _, cuts = deletion.plan(conn, self.authority, 'source', 6)
        async with foundation.activity_gate.control():
            prepared = await cutover.prepare(self.runtime, self.relay, cuts, rid)
            cutover.fence(self.db, rid, prepared)
            deletion.commit(self.authority, self.relay, 'source', 6, rid, preview['plan'], native=prepared)
            cutover.recover(self.relay, self.db)
        self.assertEqual(len(observed), 3, 'deletion does not start a model request')
        self.assertEqual(preview['following'], 0)
        retained = store.get_session(self.db, 'source')
        self.assertNotEqual(native.thread_id, retained['thread_id'])
        await foundation.close()

        restarted, scope = start_foundation()
        await resume(restarted.generation, retained)
        kept_turns = await scope.request('thread/turns/list', {'threadId':retained['thread_id'],'itemsView':'summary'})
        self.assertEqual({v['id'] for v in kept_turns['data']}, set(turns[:2]))
        body = {'message_id':6, 'mode':'regenerate', 'request_id':str(uuid.uuid4())}
        edge = versions.prepare(self.authority, 'source', body, relay_db=self.relay)
        result = await fork_codex_conversation(self.authority, 'source', body, relay_db=self.relay,
                                                runtime=self.runtime, lock=RLock(), message_version=True)
        branch = result['created']['id']
        versions.finish(self.authority, branch, relay_db=self.relay)
        self.assertEqual(branch, edge['version_id'])
        await turn(restarted.generation, store.get_session(self.db, branch)['thread_id'], image_input)
        await turn(restarted.generation, retained['thread_id'], '删回答后的追问')

        def question_parts(request):
            return [parts for role, parts in request if role == 'user' and ('input_text', question) in parts]

        self.assertEqual(len(question_parts(observed[2])), 1)
        self.assertEqual(question_parts(observed[3]), question_parts(observed[2]))
        exact_question = [('input_text', question), *[('input_image', hashlib.sha256(data).hexdigest())
                                                     for data in original_images]]
        self.assertEqual(question_parts(observed[4]), [exact_question])
        for sid in (rewritten_session, copied_rewrite['created']['id']):
            pin = store.get_session(self.db, sid)
            await resume(restarted.generation, pin)
            await turn(restarted.generation, pin['thread_id'], '改写后的追问')
            self.assertEqual(observed[-1][-3:], [('user', exact_question),
                ('assistant', [('output_text', '修订段落\r\n3')]), ('user', [('input_text', '改写后的追问')])])
        self.assertTrue(all(('output_text', 'answer3') not in parts for request in observed[3:] for _, parts in request))

        with closing(versions.connect(self.relay)) as conn:
            copied_question = versions.messages(conn, copied_session)[-2]['id']
        prefix = observed[2][:-1]
        version_histories = []

        async def make_version(body):
            return await fork_codex_conversation(self.authority, copied_session, body,
                relay_db=self.relay, runtime=self.runtime, lock=RLock())

        for mode, point, caption in [('edit', copied_question, ''), ('regenerate', copied_reply, question),
                                     ('branch', copied_question, '分支里修改的说明')]:
            body = {'message_id':point, 'mode':mode, 'request_id':str(uuid.uuid4())}
            if mode == 'branch':
                body['image_draft'] = {'text_sha256':hashlib.sha256(question.encode()).hexdigest(), 'attachments':attachments}
            else:
                edge = versions.prepare(self.authority, copied_session, body, relay_db=self.relay)
            calls_before_version = len(observed)
            original = uploads / 'att-00000000000000.png'
            unavailable = original.with_suffix('.missing')
            original.rename(unavailable)
            try:
                with self.assertRaisesRegex(ForkError, 'fork_history_attachment_unavailable'):
                    await make_version(body)
                self.assertIsNone(self.authority.row_for_session('codex-fork-' + body['request_id'].replace('-', '')))
            finally:
                unavailable.rename(original)
            saved = await make_version(body)
            sid = saved['created']['id']
            if mode == 'branch':
                self.assertEqual(saved['draft_attachments'], attachments)
            else:
                self.assertEqual(sid, edge['version_id'])
                versions.finish(self.authority, sid, relay_db=self.relay, select=True)
            self.assertTrue((await make_version(body))['duplicate'])
            self.assertEqual(len(observed), calls_before_version)
            with closing(versions.connect(self.relay)) as conn, conn:
                self.assertEqual([row['text'] for row in versions.messages(conn, sid)],
                                 ['first','answer1','typo','answer2'])
                pending = conn.execute('INSERT INTO messages (ts,direction,kind,text,meta) VALUES (?,?,?,?,?)',
                    ('2026-12-12','in','user',caption,json.dumps({'api_session':sid, 'channel':'web', 'source':'relay',
                        'provider':'codex','attachments':attachments}))).lastrowid
            prompt = load_image_web_message(self.relay, canonical_message_id=pending, api_session=sid, upload_dir=uploads)
            await turn(restarted.generation, store.get_session(self.db,sid)['thread_id'], prompt)
            expected = ([('input_text', caption)] if caption else []) + exact_question[1:]
            self.assertEqual(observed[-1][:-1], prefix)
            role, parts = observed[-1][-1]
            # The App Server wraps local images with path annotations of its own.
            actual = [(kind, value) for kind, value in parts if not (
                kind == 'input_text' and (value.startswith('<image name=[Image #') or value == '</image>'))]
            self.assertEqual((role, actual), ('user', expected))
            version_histories.append((sid, observed[-1], f'answer{len(observed)}'))
        with closing(versions.connect(self.relay)) as conn:
            self.assertEqual([row['text'] for row in versions.messages(conn,copied_session)][-2:], [question,'answer3'])

        await restarted.close()
        after_versions, _ = start_foundation()
        for sid, history, answer in version_histories:
            pin = store.get_session(self.db, sid)
            await resume(after_versions.generation, pin)
            await turn(after_versions.generation, pin['thread_id'], '继续看这组原图')
            self.assertEqual(observed[-1], [
                *history, ('assistant', [('output_text', answer)]),
                ('user', [('input_text', '继续看这组原图')]),
            ])

    async def test_recorded_question_keeps_verified_transcript_after_rewrite_fork_and_restart(self):
        observed, uploads, start_foundation, turn, resume, selection = await self.native_fixture()
        transcript = '听我说，保留 **这句**。\n再听一句。'
        wav = io.BytesIO()
        with wave.open(wav, 'wb') as writer:
            writer.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
            writer.writeframes(bytes(3200))
        recording = uploads / 'voice-abcdefghijklmn.wav'
        recording.write_bytes(wav.getvalue())
        attachment = {'url':'/relay/uploads/'+recording.name, 'kind':'audio', 'mime':'audio/wav',
                      'name':'提问.wav', 'size':recording.stat().st_size}
        foundation, _ = start_foundation()
        native = await foundation.generation.start_thread(api_session='source', attempt_id='original',
                                                           persona='persona', selection=selection)
        turn_id = await turn(foundation.generation, native.thread_id, transcript)
        with closing(store.connect(self.db)) as conn:
            conn.execute('UPDATE codex_sessions SET thread_id=?,cwd=?,model_provider=? WHERE api_session=?',
                         (native.thread_id, str(native.cwd), native.model_provider, 'source'))
            conn.execute('UPDATE codex_generation_jobs SET turn_id=?,input_digest=? WHERE canonical_message_id=1',
                         (turn_id, hashlib.sha256(transcript.encode()).hexdigest()))
        meta = {'api_session':'source','voice':True,'transcribed':True,'attachments':[attachment]}
        with sqlite3.connect(self.relay) as conn:
            conn.execute("UPDATE messages SET kind='voice',text=?,meta=? WHERE id=1",
                         ('🎤 ' + transcript, json.dumps(meta)))
        command = dict(request_id=str(uuid.uuid4()), message_id=2, start=2, end=4, replacement='**新句**\r\n',
                       source_sha256=hashlib.sha256(b'answer1').hexdigest())
        request, edge, replacement = rewrite.prepare_save(self.authority, 'source', command,
                                                         relay_db=self.relay, provider='codex')
        async def save():
            return await fork_codex_conversation(self.authority, 'source', {**request, 'mode':'branch'},
                relay_db=self.relay, runtime=self.runtime, lock=RLock(), rewritten=replacement)

        hidden = recording.with_suffix('.missing')
        recording.rename(hidden)
        with self.assertRaisesRegex(ForkError, 'rewrite_voice_recording_unavailable'):
            await save()
        self.assertEqual(versions.public_state(self.authority, relay_db=self.relay)['versions'], [])
        hidden.rename(recording)
        target = (await save())['created']['id']
        versions.finish(self.authority, target, relay_db=self.relay)
        self.assertEqual(versions.public_state(self.authority, relay_db=self.relay)['versions'], [edge])
        self.assertTrue((await save())['duplicate'])
        new_answer = 'an**新句**\r\ner1'
        with closing(versions.connect(self.relay)) as conn:
            question, answer = versions.messages(conn, target)
            self.assertEqual(question['text'], '🎤 ' + transcript)
            self.assertEqual(json.loads(question['meta'])['attachments'], [attachment])
            self.assertEqual(answer['text'], new_answer)
            self.assertEqual(versions.messages(conn, 'source')[1]['text'], 'answer1')
        self.assertEqual(recording.read_bytes(), wav.getvalue())
        await foundation.close()
        restarted, _ = start_foundation()
        child = await fork_codex_conversation(self.authority, target, dict(message_id=answer['id'], mode='branch',
            request_id=str(uuid.uuid4())), relay_db=self.relay, runtime=self.runtime, lock=RLock())
        self.assertEqual(len(observed), 1)
        for sid in (target, child['created']['id']):
            pin = store.get_session(self.db, sid)
            await resume(restarted.generation, pin)
            await turn(restarted.generation, pin['thread_id'], '继续')
            self.assertEqual(observed[-1][:-3], observed[0][:-1])
            self.assertEqual(observed[-1][-3:], [('user', [('input_text', transcript)]),
                ('assistant', [('output_text', new_answer)]), ('user', [('input_text', '继续')])])

    async def test_new_recording_routes_to_selected_version_and_survives_rewrite(self):
        import httpx
        from fastapi import FastAPI, HTTPException
        from types import SimpleNamespace
        from unittest.mock import Mock
        from backend import web_codex_recording as recording, codex_web_completion, web_session_fork_routes
        from backend.codex_canary_controller import CodexCanaryController
        from backend.codex_generation_worker import CodexGenerationEventInbox
        from backend.codex_generation_subscription_reliability import ResubscribingCodexGenerationWorker
        from backend.codex_generation_streaming import StreamingCodexGenerationRuntime
        from backend.web_session_context import prompt

        observed, uploads, start, turn, resume, selection = await self.native_fixture()
        inbox = CodexGenerationEventInbox()
        foundation, _ = start(inbox.on_event)
        sid = 'codex-fork-' + uuid.uuid4().hex
        self.authority.publish_row(self.authority.new_row(title='录音目标版本', provider='codex', session_id=sid),
                                   activate=False)
        store.pin_session(self.db, api_session=sid, model=selection.model, model_provider='fixture',
            reasoning_effort='high', persona_hash=hashlib.sha256(b'persona').hexdigest())
        self.runtime.relay_db = self.relay
        self.runtime.controller = CodexCanaryController(store_path=self.db, relay_db=self.relay,
            protocol=foundation.generation, persona_loader=self.runtime.persona_loader, upload_dir=uploads)
        def complete(job, text, usage):
            return codex_web_completion.complete_codex_web_generation(self.relay,
                api_session=job['api_session'], generation_id=job['generation_id'], reply_to=job['canonical_message_id'],
                client_message_id=job['client_message_id'], callback_identity=job['callback_identity'], text=text,
                ts=store.now_iso(), usage=usage)['message']['id']
        worker = ResubscribingCodexGenerationWorker(store_path=self.db, protocol=foundation.generation, activity_gate=foundation.activity_gate,
            persona_loader=self.runtime.persona_loader, event_inbox=inbox, completion_callback=complete, turn_timeout_seconds=15,
            canonical_message_loader=lambda job:StreamingCodexGenerationRuntime._load_canonical_message(self.runtime,job))
        self.legacy.RELAY_DB = self.relay
        loop = FastAPI()
        self.legacy.check_internal_auth = lambda req: None
        self.legacy.read_internal_json = lambda req:req.json()
        integration = SimpleNamespace(session_authority=self.authority, _session_lock=RLock(), _continuity_status=lambda **kw:'empty')
        recording.install_loop(loop,self.legacy,integration,self.runtime)
        web_session_fork_routes.install(loop, self.legacy, self.authority, integration._session_lock, runtime=self.runtime)
        event_loop = asyncio.get_running_loop()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=loop),base_url='http://loop') as internal:
            def loop_json(path, *, method, body):
                future = asyncio.run_coroutine_threadsafe(internal.request(method,path,json=body),event_loop)
                result = future.result(timeout=10)
                if result.is_error:
                    raise HTTPException(result.status_code, result.text)
                return result.json()
            def db():
                conn=sqlite3.connect(self.relay)
                conn.row_factory=sqlite3.Row
                return conn
            public = FastAPI()
            relay = SimpleNamespace(app=public, brain_target=lambda:'loop', check_auth=lambda req:None, db=db,
                VOICE_MAX_BYTES=8*1024*1024, MAX_UPLOAD_BYTES=10*1024*1024, UPLOAD_DIR=uploads,
                transcribe_with_command=Mock(return_value=''), PUBLIC_PREFIX='/relay', loop_json=loop_json,
                rows_to_messages=lambda rows:rows, app_payload=lambda row:row, broadcast=AsyncMock(), app_subs=[])
            recording.install_relay(relay)
            wav=io.BytesIO()
            with wave.open(wav,'wb') as writer:
                writer.setparams((1,2,8000,0,'NONE','not compressed'))
                writer.writeframes(bytes(3200))
            files={'audio':('question.wav',wav.getvalue(),'audio/wav')}
            rid=str(uuid.uuid4())
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=public),base_url='http://relay') as ui:
                async def send(target=sid, transcript='', request_id=rid):
                    return await ui.post('/app/sessions/'+target+'/voice',files=files,
                        data={'request_id':request_id,'transcript':transcript,'timezone':'Asia/Singapore'})
                self.assertEqual((await send('missing')).status_code,409)
                self.assertEqual((await send()).status_code,422)
                self.assertEqual(list(uploads.iterdir()),[])
                transcript='请记住这个窗口的提问。'
                relay.transcribe_with_command.return_value=transcript
                integration._continuity_status=lambda **kw:'unavailable'
                self.assertEqual((await send()).status_code,409)
                self.assertEqual(list(uploads.iterdir()),[])
                with closing(versions.connect(self.relay)) as conn:
                    self.assertEqual(versions.messages(conn,sid),[])
                integration._continuity_status=lambda **kw:'empty'
                first, repeat = await asyncio.gather(send(), send())
                self.assertEqual((first.status_code,repeat.status_code),(200,200),(first.text,repeat.text))
                mid=first.json()['id']
                self.assertEqual(repeat.json()['id'],mid)
                self.assertEqual(first.json()['api_session'],sid)
                self.assertEqual((await send('source')).status_code,409)
                self.assertEqual((await send(transcript='换个问题')).status_code,409)
                self.assertTrue(await worker.run_once())
                with closing(store.connect(self.db)) as jobs:
                    job=jobs.execute("SELECT * FROM codex_generation_jobs WHERE canonical_message_id=?",(mid,)).fetchone()
                    self.assertEqual(job['status'],'completed',dict(job))
                with closing(versions.connect(self.relay)) as conn:
                    question, answer=versions.messages(conn,sid)
                    meta=json.loads(question['meta'])
                    self.assertEqual(question['text'],transcript)
                    self.assertEqual(int(json.loads(answer['meta'])['reply_to']),mid)
                    self.assertEqual(versions.messages(conn,'source')[0]['text'],'first')
                self.assertEqual(len(list(uploads.iterdir())),1)
                self.assertEqual(next(uploads.iterdir()).read_bytes(),wav.getvalue())
                actual=prompt(meta)+'\n\n【当前用户消息】\n'+transcript
                self.assertEqual(observed[0][-1],('user',[('input_text',actual)]))
                self.assertTrue((await send()).json()['duplicate'])
                self.assertFalse(await worker.run_once())
                request, edge, changed=rewrite.prepare_save(self.authority,sid,dict(request_id=str(uuid.uuid4()),
                    message_id=answer['id'],start=0,end=6,replacement='修改后',
                    source_sha256=hashlib.sha256(answer['text'].encode()).hexdigest()),relay_db=self.relay, provider='codex')
                forked=await fork_codex_conversation(self.authority,sid,{**request,'mode':'branch'},relay_db=self.relay,
                    runtime=self.runtime,lock=RLock(),rewritten=changed)
                self.assertEqual(forked['created']['id'],edge['version_id'])
                self.assertEqual(len(observed),1)
                relay.transcribe_with_command.reset_mock()
                manual = await send(transcript='手动核对的转写', request_id=str(uuid.uuid4()))
                self.assertEqual(manual.status_code, 200, manual.text)
                relay.transcribe_with_command.assert_not_called()
                with closing(versions.connect(self.relay)) as conn:
                    question = versions.messages(conn, sid)[-1]
                    self.assertEqual(question['id'], manual.json()['id'])
                    self.assertEqual(question['text'], '手动核对的转写')
                    self.assertEqual(json.loads(question['meta'])['transcript_source'], 'user')
                self.assertTrue(await worker.run_once())
                alternatives = await self.exercise_recording_versions(ui, internal, worker, sid, observed)
                relay.transcribe_with_command.assert_not_called()
                await foundation.close()
                restarted, _ = start()
                pin = store.get_session(self.db, edge['version_id'])
                await resume(restarted.generation, pin)
                await turn(restarted.generation, pin['thread_id'], '继续')
                self.assertEqual(observed[-1][-3:], [('user', [('input_text', actual)]),
                    ('assistant', [('output_text', '修改后1')]), ('user', [('input_text', '继续')])])
                for target, history, reply in alternatives:
                    pin = store.get_session(self.db, target)
                    await resume(restarted.generation, pin)
                    await turn(restarted.generation, pin['thread_id'], '继续')
                    self.assertEqual(observed[-1], [*history, ('assistant', [('output_text', reply)]),
                                                   ('user', [('input_text', '继续')])])

    async def exercise_recording_versions(self, ui, internal, worker, source, observed):
        from backend.web_session_context import prompt
        with closing(versions.connect(self.relay)) as db:
            original = versions.messages(db, source)
            question, answer = original[-2:]
        attachment = json.loads(question['meta'])['attachments'][0]
        path = self.runtime.upload_dir / Path(attachment['url']).name
        audio = path.read_bytes()
        prefix = observed[-1][:-1]
        alternatives = []
        for mode, selected, text in [('edit', question, '校正后的转写\n第二行'),
                                     ('regenerate', answer, question['text']),
                                     ('branch', question, '分支里的提问')]:
            command = dict(mode=mode, request_id=str(uuid.uuid4()), message_id=selected['id'])
            route = '/loop/sessions/' + source + ('/fork' if mode == 'branch' else '/versions')
            if mode == 'branch':
                command['voice_draft'] = dict(attachments=[attachment],
                    text_sha256=hashlib.sha256(question['text'].encode()).hexdigest())
            before = len(observed)
            path.rename(path.with_suffix('.missing'))
            try:
                failed = await internal.post(route, json=command)
                self.assertEqual(failed.json()['error'], 'rewrite_voice_recording_unavailable')
                self.assertIsNone(self.authority.row_for_session('codex-fork-' + command['request_id'].replace('-', '')))
            finally:
                path.with_suffix('.missing').rename(path)
            created = await internal.post(route, json=command)
            self.assertEqual(created.status_code, 200, created.text)
            target = created.json()['created']['id']
            if mode == 'branch':
                self.assertEqual(created.json()['draft_attachments'], [attachment])
            else:
                self.assertEqual(created.json()['version']['root_id'], source)
            self.assertTrue((await internal.post(route, json=command)).json()['duplicate'])
            self.assertFalse(await worker.run_once())
            self.assertEqual(len(observed), before)
            route = '/app/sessions/' + target + '/voice/reuse'
            body = dict(request_id=str(uuid.uuid4()), text=text, attachment=attachment, timezone='Asia/Singapore')
            wrong = {**attachment, 'url': '/relay/uploads/voice-abcdefghijklmn.wav'}
            self.assertEqual((await ui.post(route, json={**body, 'attachment': wrong})).status_code, 409)
            self.assertEqual((await ui.post('/app/sessions/'+source+'/voice/reuse', json=body)).status_code, 409)
            if mode == 'regenerate':
                self.assertEqual((await ui.post(route, json={**body, 'text': '其他内容'})).status_code, 409)
            path.write_bytes(audio[:-1] + b'X')
            try:
                self.assertEqual((await ui.post(route, json=body)).status_code, 409)
            finally:
                path.write_bytes(audio)
            accepted, repeated = await asyncio.gather(ui.post(route, json=body), ui.post(route, json=body))
            self.assertEqual(accepted.status_code, 200, accepted.text)
            self.assertEqual(accepted.json()['id'], repeated.json()['id'])
            self.assertTrue(await worker.run_once())
            self.assertFalse(await worker.run_once())
            self.assertEqual((await ui.post(route, json={**body, 'request_id':str(uuid.uuid4())})).status_code, 409)
            with closing(versions.connect(self.relay)) as db:
                copied = versions.messages(db, target)
                self.assertEqual([r['text'] for r in copied[:-2]], [r['text'] for r in original[:-2]])
                self.assertEqual([dict(r) for r in versions.messages(db,source)], [dict(r) for r in original])
            meta = json.loads(copied[-2]['meta'])
            self.assertEqual(meta['attachments'], [attachment])
            self.assertEqual(copied[-2]['text'], text)
            self.assertEqual(int(json.loads(copied[-1]['meta'])['reply_to']), copied[-2]['id'])
            actual = prompt(meta) + '\n\n【当前用户消息】\n' + text
            self.assertEqual(observed[-1], [*prefix, ('user', [('input_text', actual)])])
            self.assertEqual(path.read_bytes(), audio)
            self.assertEqual(len(list(self.runtime.upload_dir.iterdir())), 2)
            alternatives.append((target, observed[-1], copied[-1]['text']))
        return alternatives

    async def test_recall_rebuilds_without_inference_and_next_request_preserves_unpaired_answers(self):
        from backend import web_message_recall
        sid = 'codex-recall-fixture'
        self.authority.publish_row(self.authority.new_row(session_id=sid, provider='codex'), activate=True)
        foundation, _, observed, dispatch = await self.start_web_chat(sid)
        first = await dispatch('before-001')
        middle = await dispatch('remove-002')
        await dispatch('after-003')
        self.assertEqual(len(observed), 3)
        original = store.get_session(self.db, sid)
        async def withdraw(mid):
            return await web_message_recall.recall_codex(self.authority, self.relay, sid, mid,
                {'confirm': True}, runtime=self.runtime, lock=RLock())

        await withdraw(middle)
        pin = store.get_session(self.db, sid)
        self.assertNotEqual(original['thread_id'], pin['thread_id'])
        self.assertEqual(pin['model_provider'], original['model_provider'])
        self.assertEqual(pin['model'], original['model'])
        await withdraw(middle)
        self.assertEqual(pin, store.get_session(self.db, sid))
        self.assertEqual(len(observed), 3)
        await dispatch('continue-004')
        self.assertEqual(len(observed), 4)
        def items():
            # The app server prepends its own environment message on a fresh thread.
            return [(role, parts[0][1]) for role, parts in observed[-1]
                    if not parts[0][1].startswith('<environment_context>')]
        self.assertNotIn('remove-002', str(observed[-1]))
        self.assertNotIn(web_message_recall.NOTICE, str(observed[-1]))
        self.assertEqual(items()[:-1], [('user','before-001'), ('assistant','answer1'),
            ('assistant','answer2'), ('user','after-003'), ('assistant','answer3')])
        self.assertIn('continue-004', items()[-1][1])
        await withdraw(first)
        self.assertEqual(len(observed), 4)
        await dispatch('continue-005')
        self.assertEqual(len(observed), 5)
        self.assertEqual(items()[:-1], [('assistant','answer1'), ('assistant','answer2'),
            ('user','after-003'), ('assistant','answer3'), ('user','continue-004'), ('assistant','answer4')])
        self.assertNotIn('before-001', str(observed[-1]))
        self.assertNotIn('remove-002', str(observed[-1]))
        self.assertNotIn(web_message_recall.NOTICE, str(observed[-1]))

    async def test_recall_survives_native_restart_with_images_and_a_standalone_reply(self):
        from backend import web_message_recall
        observed, uploads, start, turn, resume, selection = await self.native_fixture()
        foundation, scope = start()
        original = await foundation.generation.start_thread(api_session='source', attempt_id='old',
                                                           persona='persona', selection=selection)
        for value in ('first', 'typo', 'later'):
            await turn(foundation.generation, original.thread_id, value)
        with closing(store.connect(self.db)) as jobs:
            jobs.execute("UPDATE codex_sessions SET thread_id=?,cwd=?,model_provider=? WHERE api_session='source'",
                         (original.thread_id, str(original.cwd), original.model_provider))
        photo = uploads / "att-abcdefghijklmn.png"
        photo.write_bytes(PNG)
        item = {'kind':'image', 'mime':'image/png', 'url':'/uploads/'+photo.name, 'size':len(PNG)}
        with sqlite3.connect(self.relay) as db:
            db.execute("UPDATE messages SET meta=json_set(meta,'$.attachments',json(?)) WHERE id=1",
                       (json.dumps([item]),))
            # Missing media on the withdrawn message must not be read.
            item['url'] = '/uploads/att-abcdefghijklmo.png'
            db.execute("UPDATE messages SET meta=json_set(meta,'$.attachments',json(?)) WHERE id=3",
                       (json.dumps([item]),))
        await web_message_recall.recall_codex(self.authority, self.relay, 'source', 3,
            {'confirm':True}, runtime=self.runtime, lock=RLock())
        pin = store.get_session(self.db,'source')
        self.assertNotEqual(pin['thread_id'],original.thread_id)
        self.assertEqual(len(observed),3)
        await scope.close()
        await foundation.close()
        foundation, _ = start(listed=False)
        await resume(foundation.generation,pin)
        await turn(foundation.generation,pin['thread_id'],'new-question')
        self.assertNotIn('typo',str(observed[-1]))
        self.assertNotIn(web_message_recall.NOTICE,str(observed[-1]))
        self.assertIn(('user',[('input_text','first'), ('input_image',hashlib.sha256(PNG).hexdigest())]), observed[-1])
        self.assertIn(('assistant',[('output_text','answer2')]),observed[-1])
        self.assertIn(('user',[('input_text','later')]),observed[-1])
