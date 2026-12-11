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
from backend.codex_generation_protocol import CodexGenerationConfig, ModelSelection
from backend.codex_shared_provider_foundation import SharedCodexProviderFoundation
from backend.tests import test_web_codex_fork as fixture
from backend.web_codex_fork import fork_codex_conversation


PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAEklEQVR4nGO4t/3YtrMHGCAUAEEWCT3AjKoyAAAAAElFTkSuQmCC')


def padded_png(label, size):
    chunk = b'tEXt' + b'Fixture\0' + label * (size - len(PNG) - 20)
    return PNG[:-12] + struct.pack('>I', len(chunk)-4) + chunk + struct.pack('>I', zlib.crc32(chunk)) + PNG[-12:]


class NativeImageDeletionTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixture.WebCodexForkTests.setUp

    async def native_fixture(self):
        observed = []

        async def provider(reader, writer):
            try:
                headers = await reader.readuntil(b'\r\n\r\n')
                fields = dict(line.split(b':', 1) for line in headers.lower().split(b'\r\n')[1:] if b':' in line)
                request = json.loads(await reader.readexactly(int(fields[b'content-length'])))
                observed.append([
                    (entry['role'], [(part['type'], part.get('text') if part['type'] != 'input_image' else
                                      hashlib.sha256(base64.b64decode(part['image_url'].split(',', 1)[1])).hexdigest())
                                     for part in entry['content']])
                    for entry in request['input'] if entry.get('role') in {'user', 'assistant'}
                ])
                n = len(observed)
                reply = {'type':'message','id':f'item-{n}','role':'assistant','status':'completed',
                         'content':[{'type':'output_text','text':f'answer{n}','annotations':[]}]}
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

        def start_foundation():
            config = CodexSharedTransportConfig(True, home, workspace, 8)
            transport = CodexSharedAppServerRuntime(config, _process_launcher=launch)
            foundation = SharedCodexProviderFoundation(config, CodexGenerationConfig(True, workspace), _runtime=transport)
            self.addAsyncCleanup(foundation.close)
            self.runtime.foundation = foundation
            foundation.generation.qualify = AsyncMock(return_value=selection)
            return foundation, transport.scope(methods=frozenset({'thread/turns/list'}),
                notifications=frozenset({'turn/completed'}), handler=lambda _method, params: statuses.put_nowait(params))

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
                                                runtime=self.runtime, lock=RLock())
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
