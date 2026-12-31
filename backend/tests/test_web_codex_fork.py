import asyncio
import base64
import hashlib
import json
import sqlite3
import tempfile
import unittest
import uuid
from contextlib import closing
from pathlib import Path
from threading import RLock
from types import SimpleNamespace

from backend import codex_generation_store as store
from backend.codex_generation_protocol import CodexProcessActivityGate, CodexGenerationError
from backend.web_codex_fork import fork_codex_conversation
from backend.web_session_fork import ForkError
from backend.web_session_provider_authority import WebSessionProviderAuthority
from backend.tests.test_web_session_provider_authority import FakeLegacy


class WebCodexForkTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name); self.relay = self.root / 'relay.db'; self.db = self.root / 'jobs.db'
        self.legacy = FakeLegacy({'sessions':[{'id':'source','title':'原会话','provider':'codex'}], 'active_session':'source'})
        self.authority = WebSessionProviderAuthority(self.legacy); self.calls = []; self.fork_fails = False
        store.initialize(self.db)
        store.pin_session(self.db, api_session='source', model='fixture-model', model_provider='openai', reasoning_effort='high', persona_hash=hashlib.sha256(b'persona').hexdigest())
        with closing(store.connect(self.db)) as conn:
            conn.execute("UPDATE codex_sessions SET thread_id='native-source',thread_attempt_id='original',cwd=?", (str(self.root),))
        with sqlite3.connect(self.relay) as conn:
            conn.execute('CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, direction TEXT, kind TEXT, text TEXT, meta TEXT)')
            for direction, kind, text in [('in','user','first'),('out','reply','answer1'),('in','user','typo'),('out','reply','answer2'),('in','user','later'),('out','reply','answer3')]:
                conn.execute('INSERT INTO messages (ts,direction,kind,text,meta) VALUES (?,?,?,?,?)', ('2026-10-04',direction,kind,text,json.dumps({'api_session':'source','provider':'codex','usage':{'totalTokens':20}})))
        for message_id in (1,3,5):
            job = store.enqueue_job(self.db,api_session='source',canonical_message_id=message_id,input_digest='a'*64,generation_id=f'g-{message_id}',client_message_id=f'c-{message_id}',callback_identity=f'r-{message_id}')
            with closing(store.connect(self.db)) as conn:
                conn.execute("UPDATE codex_generation_jobs SET status='completed',turn_id=?,assistant_message_id=? WHERE id=?", (f'turn-{message_id}',message_id+1,job['id']))
        async def qualify(*args, pinned_provider=None):
            self.calls.append(('qualify', (*args, pinned_provider)))
        async def native_fork(**kwargs):
            self.calls.append(('fork',kwargs))
            if self.fork_fails: raise CodexGenerationError('codex_generation_unavailable')
            return SimpleNamespace(thread_id='native-'+kwargs['api_session'],cwd=self.root/kwargs['api_session'])
        self.runtime = SimpleNamespace(generation_enabled=True,config=SimpleNamespace(store_path=self.db),persona_loader=lambda:'persona',foundation=SimpleNamespace(activity_gate=CodexProcessActivityGate(),generation=SimpleNamespace(qualify=qualify,fork_thread=native_fork)))
        self.body = {'request_id':str(uuid.uuid4()),'message_id':4,'mode':'branch'}
    async def fork(self, source='source', **changes):
        return await fork_codex_conversation(self.authority,source,{**self.body,**changes},relay_db=self.relay,runtime=self.runtime,lock=RLock())
    def rows(self, sid):
        with sqlite3.connect(self.relay) as conn:
            conn.row_factory=sqlite3.Row
            return [dict(r) for r in conn.execute("SELECT * FROM messages WHERE json_extract(meta,'$.api_session')=? ORDER BY id", (sid,))]
    def native_calls(self): return [args for name,args in self.calls if name=='fork']

    def delete_session(self, sid):
        from backend.web_session_delete import delete_conversation
        store.retire_session(self.db, api_session=sid)
        return delete_conversation(self.authority, sid, relay_db=self.relay,
            upload_dir=self.runtime.upload_dir, codex_store=self.db)["deleted"]

    async def test_delete_source_preserves_unsent_recording_until_last_branch_is_deleted(self):
        from backend.web_codex_recording import _retained_recording
        self.runtime.upload_dir = self.root
        audio = self.root / "voice-abcdefghijklmn.ogg"
        audio.write_bytes(b"OggS-test")
        item = dict(url="/uploads/"+audio.name, kind="audio", mime="audio/ogg", size=audio.stat().st_size)
        text = "原来的转写"
        digest = hashlib.sha256(text.encode()).hexdigest()
        raw_hash = hashlib.sha256(audio.read_bytes()).hexdigest()
        meta = dict(api_session="source", provider="codex", transcribed=True, voice=True,
                    codex_recording=True, recording_sha256=raw_hash, attachments=[item])
        with sqlite3.connect(self.relay) as db:
            db.execute("UPDATE messages SET text=?,meta=? WHERE id=1", (text, json.dumps(meta)))
        with closing(store.connect(self.db)) as db:
            db.execute("UPDATE codex_generation_jobs SET input_digest=? WHERE canonical_message_id=1", (digest,))
        targets = []
        for _ in range(2):
            result = await self.fork(message_id=1, request_id=str(uuid.uuid4()),
                voice_draft=dict(text_sha256=digest, attachments=[item]))
            targets.append(result["created"]["id"])
        self.assertEqual(self.delete_session("source")["attachments_deleted"], 0)
        self.assertEqual(self.delete_session(targets[0])["attachments_deleted"], 0)
        with sqlite3.connect(self.relay) as db:
            db.row_factory = sqlite3.Row
            self.assertEqual(_retained_recording(db, targets[1], item, text, self.root), raw_hash)
        self.assertEqual(self.delete_session(targets[1])["attachments_deleted"], 1)
        self.assertFalse(audio.exists())

    async def test_context_is_saved_before_native_branch_is_published(self):
        from backend import web_session_context as context
        context.save(self.relay,'source',{'revision':0,'config':{**context.defaults(),'tone':'codex tone'}})
        publish=self.authority.publish_row
        def inspect(row, **kwargs):
            self.assertEqual(context.get(self.relay,row['id'])['config']['tone'],'codex tone')
            return publish(row,**kwargs)
        self.authority.publish_row=inspect
        result=await self.fork()
        self.assertEqual(context.get(self.relay,result['created']['id'])['config']['tone'],'codex tone')
    async def test_branch_remaps_both_sides_of_quotes(self):
        with sqlite3.connect(self.relay) as db:
            db.execute("UPDATE messages SET meta=json_set(meta,'$.web_quote_id',id-1) WHERE id IN (3,4)")
        result = await self.fork()
        with sqlite3.connect(self.relay) as db:
            rows = db.execute("SELECT id,json_extract(meta,'$.web_quote_id') FROM messages "
                              "WHERE json_extract(meta,'$.api_session')=? ORDER BY id",
                              (result["created"]["id"],)).fetchall()
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[2][1], rows[1][0])
        self.assertEqual(rows[3][1], rows[2][0])

    async def test_branch_native_boundary_provider_model_usage_and_original_preserved(self):
        result=await self.fork(); sid=result['created']['id']
        self.assertEqual(self.native_calls()[0]['last_turn_id'],'turn-3')
        self.assertEqual(self.native_calls()[0]['thread_id'],'native-source')
        self.assertEqual([r['text'] for r in self.rows(sid)],['first','answer1','typo','answer2'])
        self.assertEqual(len(self.rows('source')),6); self.assertEqual(self.legacy.cfg['active_session'],'source')
        pin=store.get_session(self.db,sid)
        self.assertEqual((pin['provider'],pin['model'],pin['reasoning_effort']),('codex','fixture-model','high'))
        self.assertEqual(pin['thread_id'],'native-'+sid)
        self.assertTrue(all('usage' not in json.loads(r['meta']) for r in self.rows(sid)))
        with closing(store.connect(self.db)) as conn:self.assertEqual(conn.execute('SELECT count(*) FROM codex_generation_jobs').fetchone()[0],3)
        store.initialize(self.db)  # No incompatible generation-store schema change.
    async def test_edit_regenerate_and_user_branch_have_exact_previous_turn(self):
        for mode, mid in [('edit',3),('regenerate',4),('branch',3)]:
            result=await self.fork(mode=mode,message_id=mid,request_id=str(uuid.uuid4()))
            self.assertEqual(self.native_calls()[-1]['last_turn_id'],'turn-1')
            self.assertEqual([r['text'] for r in self.rows(result['created']['id'])],['first','answer1'])
            self.assertEqual(result.get('draft'),'typo' if mode=='branch' else None)
    async def test_first_image_only_question_creates_one_empty_branch_with_an_unsent_draft(self):
        self.runtime.upload_dir = self.root / 'uploads'
        self.runtime.upload_dir.mkdir()
        raw = b'\x89PNG\r\n\x1a\n' + bytes(16)
        image = self.runtime.upload_dir / 'att-abcdefghijklmn.png'
        attachments = [{'kind':'image', 'mime':'image/png', 'url':'/uploads/'+image.name, 'size':len(raw)}]
        with sqlite3.connect(self.relay) as conn:
            conn.execute("UPDATE messages SET text='', meta=json_set(meta,'$.attachments',json(?)) WHERE id=1",
                         (json.dumps(attachments),))
        manifest = {'text_sha256':hashlib.sha256(b'').hexdigest(), 'attachments':attachments}
        with self.assertRaisesRegex(ForkError, 'fork_attachment_resend_unavailable'):
            await self.fork(message_id=1)
        with self.assertRaisesRegex(ForkError, 'fork_draft_changed'):
            await self.fork(message_id=1, image_draft={**manifest, 'text_sha256':'a'*64})
        with self.assertRaisesRegex(ForkError, 'fork_draft_changed'):
            await self.fork(message_id=1, image_draft={**manifest, 'attachments':[{'url':'/uploads/other.png'}]})
        with self.assertRaisesRegex(ForkError, 'fork_history_attachment_unavailable'):
            await self.fork(message_id=1, image_draft=manifest)
        self.assertFalse(self.calls)
        self.assertEqual(len(self.authority.session_rows()), 1)
        image.write_bytes(raw)
        first = await self.fork(message_id=1, image_draft=manifest)
        repeat = await self.fork(message_id=1, image_draft=manifest)
        self.assertEqual(first['draft_attachments'], attachments)
        self.assertEqual(repeat, {**first, 'duplicate':True})
        self.assertEqual(self.rows(first['created']['id']), [])
        self.assertEqual(len(self.rows('source')), 6)
        self.assertEqual(self.native_calls(), [])
        with self.assertRaisesRegex(ForkError, 'fork_request_conflict'):
            await self.fork(message_id=1)
        # Simulate an unsent branch created before draft ownership was recorded.
        with sqlite3.connect(self.relay) as conn:
            conn.execute("DROP TABLE web_branch_uploads")
        self.assertEqual(self.delete_session("source")["attachments_deleted"], 0)
        self.assertEqual(image.read_bytes(), raw)
        self.assertEqual(self.delete_session(first["created"]["id"])["attachments_deleted"], 1)
        self.assertFalse(image.exists())

    async def test_retained_voice_checks_legacy_transcript_and_draft_on_a_copied_turn(self):
        self.runtime.upload_dir = self.root
        audio = self.root / 'voice-abcdefghijklmn.ogg'
        audio.write_bytes(b'OggS-test')
        attachment = dict(url='/uploads/'+audio.name, kind='audio', mime='audio/ogg', size=audio.stat().st_size)
        transcript = '旧的转写\n第二行'
        display = '🎤 ' + transcript
        with sqlite3.connect(self.relay) as db:
            db.execute("UPDATE messages SET kind='voice',text=?,meta=? WHERE id=3",
                       (display, json.dumps(dict(api_session='source', transcribed=True, attachments=[attachment]))))
        with self.assertRaisesRegex(ForkError, 'rewrite_voice_transcript_unavailable'):
            await self.fork(message_id=3, mode='edit')
        with closing(store.connect(self.db)) as db:
            db.execute("UPDATE codex_generation_jobs SET input_digest=? WHERE canonical_message_id=3",
                       (hashlib.sha256(transcript.encode()).hexdigest(),))
        copied = (await self.fork(message_id=4))['created']['id']
        prompt, reply = self.rows(copied)[-2:]
        manifest = dict(text_sha256=hashlib.sha256(display.encode()).hexdigest(), attachments=[attachment])
        request = dict(source=copied, message_id=prompt['id'], request_id=str(uuid.uuid4()))
        with self.assertRaisesRegex(ForkError, 'fork_draft_changed'):
            await self.fork(**request, voice_draft={**manifest, 'text_sha256': 'f'*64})
        with self.assertRaisesRegex(ForkError, 'fork_attachment_resend_unavailable'):
            await self.fork(**request)
        saved = await self.fork(**request, voice_draft=manifest)
        self.assertEqual(saved['draft_attachments'], [attachment])
        regenerated = await self.fork(source=copied, mode='regenerate', message_id=reply['id'], request_id=str(uuid.uuid4()))
        with sqlite3.connect(self.relay) as db:
            native = db.execute('SELECT native FROM web_codex_forks WHERE target=?',
                                (regenerated['created']['id'],)).fetchone()[0]
        self.assertEqual(json.loads(native)['recording']['transcript_hash'], hashlib.sha256(transcript.encode()).hexdigest())
        self.assertNotIn(audio.name, native)
        self.assertEqual([r['text'] for r in self.rows(saved['created']['id'])], ['first', 'answer1'])

    async def test_text_edit_retries_only_on_explicit_save_without_reusing_partial_thread(self):
        from unittest.mock import AsyncMock
        generation = self.runtime.foundation.generation
        generation.start_thread = AsyncMock(side_effect=[
            SimpleNamespace(thread_id=tid, cwd=self.root / tid, model_provider='openai')
            for tid in ('partial', 'complete')])
        generation.append_text_history = AsyncMock(side_effect=[CodexGenerationError('codex_generation_unavailable'), None])
        body = {**self.body, 'mode':'edit', 'message_id':3}
        async def save():
            return await fork_codex_conversation(self.authority, 'source', body, relay_db=self.relay,
                                                   runtime=self.runtime, lock=RLock(), message_version=True)

        with self.assertRaisesRegex(ForkError, 'codex_fork_unavailable'):
            await save()
        self.assertEqual(generation.start_thread.await_count, 1)
        sid = 'codex-fork-' + body['request_id'].replace('-', '')
        self.assertIsNone(self.authority.row_for_session(sid))
        self.assertIsNone(store.get_session(self.db, sid))
        self.assertEqual(self.rows(sid), [])
        self.assertEqual((await save())['created']['id'], sid)
        self.assertTrue((await save())['duplicate'])
        self.assertEqual([call.args[0] for call in generation.append_text_history.await_args_list], ['partial', 'complete'])
        attempts = [call.kwargs['attempt_id'] for call in generation.start_thread.await_args_list]
        self.assertEqual(len(set(attempts)), 2)
        self.assertEqual(store.get_session(self.db, sid)['thread_attempt_id'], attempts[-1])
        self.assertEqual([r['text'] for r in self.rows(sid)], ['first', 'answer1'])

    async def test_text_edit_does_not_publish_a_changed_prefix_or_replay_it(self):
        from unittest.mock import AsyncMock
        generation = self.runtime.foundation.generation
        generation.start_thread = AsyncMock(return_value=SimpleNamespace(
            thread_id='new-thread', cwd=self.root / 'new', model_provider='openai'))
        async def change_source(thread, exchanges):
            with sqlite3.connect(self.relay) as conn:
                conn.execute("UPDATE messages SET text='changed' WHERE id=1")
        generation.append_text_history = change_source
        body = {**self.body, 'mode':'edit', 'message_id':3}
        for _ in range(2):
            with self.assertRaisesRegex(ForkError, 'fork_draft_changed'):
                await fork_codex_conversation(self.authority, 'source', body, relay_db=self.relay,
                                               runtime=self.runtime, lock=RLock(), message_version=True)
        self.assertEqual(generation.start_thread.await_count, 1)
        sid = 'codex-fork-' + body['request_id'].replace('-', '')
        self.assertIsNone(self.authority.row_for_session(sid))
        self.assertIsNone(store.get_session(self.db, sid))
        self.assertFalse(self.rows(sid))

    async def test_first_turn_edit_is_empty_and_never_copies_the_old_answer(self):
        result=await self.fork(mode='edit',message_id=1)
        self.assertEqual(self.rows(result['created']['id']),[]); self.assertEqual(self.native_calls(),[])
        self.assertIsNone(store.get_session(self.db,result['created']['id'])['thread_id'])

    async def test_version_edit_inherits_a_bound_provider_and_rechecks_the_source(self):
        from unittest.mock import AsyncMock
        await self.fork(mode='branch', message_id=3)
        self.assertEqual(self.calls[0], ('qualify', ('fixture-model', 'high', None)))
        self.calls.clear()
        generation = self.runtime.foundation.generation
        generation.start_thread = AsyncMock(return_value=SimpleNamespace(
            thread_id='independent', cwd=self.root / 'new', model_provider='openai'))

        async def switch_during_copy(*args):
            with closing(store.connect(self.db)) as conn:
                conn.execute("UPDATE codex_sessions SET model='changed' WHERE api_session='source'")
        generation.append_text_history = switch_during_copy
        body = dict(request_id=str(uuid.uuid4()), mode='edit', message_id=3)
        for _ in range(2):
            with self.assertRaisesRegex(ForkError, 'fork_draft_changed'):
                await fork_codex_conversation(self.authority, 'source', body, relay_db=self.relay,
                                               runtime=self.runtime, lock=RLock(), message_version=True)
        self.assertEqual(self.calls, [('qualify', ('fixture-model', 'high', 'openai'))])
        self.assertEqual(generation.start_thread.await_count, 1)
        target = 'codex-fork-' + uuid.UUID(body['request_id']).hex
        self.assertIsNone(store.get_session(self.db, target))
        self.assertIsNone(self.authority.row_for_session(target))
        self.assertEqual(self.rows(target), [])

    async def test_regenerate_does_not_retry_uncertain_preparation_or_publish_partial_history(self):
        from unittest.mock import AsyncMock
        generation = self.runtime.foundation.generation
        generation.start_thread = AsyncMock(return_value=SimpleNamespace(
            thread_id='partial', cwd=self.root / 'partial', model_provider='openai'))
        generation.append_text_history = AsyncMock(side_effect=CodexGenerationError('codex_generation_unavailable'))
        body = dict(self.body, mode='regenerate')
        for error in ('codex_fork_unavailable', 'codex_fork_result_unknown'):
            with self.assertRaisesRegex(ForkError, error):
                await fork_codex_conversation(self.authority, 'source', body, relay_db=self.relay,
                                               runtime=self.runtime, lock=RLock(), message_version=True)
        self.assertEqual(self.calls, [('qualify', ('fixture-model', 'high', 'openai'))])
        generation.start_thread.assert_awaited_once()
        generation.append_text_history.assert_awaited_once()
        target = 'codex-fork-' + uuid.UUID(body['request_id']).hex
        self.assertIsNone(self.authority.row_for_session(target))
        self.assertIsNone(store.get_session(self.db, target))
        self.assertEqual(self.rows(target), [])
        self.assertEqual(len(self.rows('source')), 6)

    async def test_regenerate_rechecks_prompt_even_when_all_earlier_turns_are_still_identical(self):
        from unittest.mock import AsyncMock
        generation = self.runtime.foundation.generation
        generation.start_thread = AsyncMock(return_value=SimpleNamespace(
            thread_id='prepared', cwd=self.root / 'prepared', model_provider='openai'))

        async def change_prompt(thread_id, exchanges):
            self.assertEqual(list(exchanges), [('first', 'answer1')])
            with sqlite3.connect(self.relay) as conn:
                conn.execute("UPDATE messages SET text='different' WHERE id=3")

        generation.append_text_history = change_prompt
        body = dict(self.body, mode='regenerate')
        for _ in range(2):
            with self.assertRaisesRegex(ForkError, 'fork_draft_changed'):
                await fork_codex_conversation(self.authority, 'source', body, relay_db=self.relay,
                                               runtime=self.runtime, lock=RLock(), message_version=True)
        generation.start_thread.assert_awaited_once()
        target = 'codex-fork-' + uuid.UUID(body['request_id']).hex
        self.assertIsNone(self.authority.row_for_session(target))
        self.assertIsNone(store.get_session(self.db, target))
        self.assertEqual(self.rows(target), [])

    async def test_branch_of_branch_uses_native_turn_binding_without_extra_usage_jobs(self):
        first=await self.fork(); sid=first['created']['id']; copied=self.rows(sid)
        second=await self.fork(source=sid,message_id=copied[-1]['id'],mode='regenerate',request_id=str(uuid.uuid4()))
        self.assertEqual(self.native_calls()[-1]['thread_id'],'native-'+sid)
        self.assertEqual(self.native_calls()[-1]['last_turn_id'],'turn-1')
        self.assertEqual([r['text'] for r in self.rows(second['created']['id'])],['first','answer1'])
    async def test_replay_conflict_and_uncertain_rpc_are_not_retried(self):
        first=await self.fork(); replay=await self.fork()
        self.assertTrue(replay['duplicate']); self.assertEqual(first['created'],replay['created']); self.assertEqual(len(self.native_calls()),1)
        with self.assertRaisesRegex(ForkError,'fork_request_conflict'):await self.fork(message_id=2)
        self.body['request_id']=str(uuid.uuid4()); self.fork_fails=True
        with self.assertRaisesRegex(ForkError,'codex_fork_unavailable'):await self.fork()
        with self.assertRaisesRegex(ForkError,'codex_fork_result_unknown'):await self.fork()
        self.assertEqual(len(self.native_calls()),2)
    async def test_publication_failure_is_recoverable_without_repeating_native_fork_or_copy(self):
        publish=self.authority.publish_row
        self.authority.publish_row=lambda *args,**kwargs: (_ for _ in ()).throw(OSError('disk'))
        with self.assertRaises(OSError):await self.fork()
        self.authority.publish_row=publish
        result=await self.fork(); self.assertTrue(result['duplicate']); self.assertEqual(len(self.native_calls()),1)
        self.assertEqual(len(self.rows(result['created']['id'])),4)
    async def test_foreign_message_busy_missing_turn_and_disabled_fail_closed(self):
        with self.assertRaisesRegex(ForkError,'fork_message_not_found'):await self.fork(message_id=99)
        with closing(store.connect(self.db)) as conn:conn.execute("UPDATE codex_generation_jobs SET status='failed',assistant_message_id=NULL WHERE canonical_message_id=3")
        with self.assertRaisesRegex(ForkError,'codex_fork_history_unavailable'):await self.fork()
        self.runtime.generation_enabled=False
        with self.assertRaisesRegex(ForkError,'codex_generation_disabled'):await self.fork()
        self.assertEqual(self.calls,[])
    async def test_active_generation_blocks_fork_and_deleted_target_cannot_reappear(self):
        async with self.runtime.foundation.activity_gate.generation():
            with self.assertRaisesRegex(ForkError,'codex_generation_busy'):await self.fork()
        first=await self.fork()
        self.authority.tombstone_for_session=lambda sid: {'id':sid} if sid==first['created']['id'] else None
        with self.assertRaisesRegex(ForkError,'web_session_deleted'):await self.fork()
        self.assertEqual(len(self.native_calls()),1)

    async def test_saved_rewrite_and_its_child_rebuild_exact_native_prefix(self):
        from backend import web_message_rewrite as rewrite, web_message_versions as versions
        async def append(thread, question, answer):
            self.calls.append(('append', (question, answer)))
        self.runtime.foundation.generation.append_exchange = append
        original = 'answer2'
        command = dict(request_id=self.body['request_id'], message_id=4,
                       source_sha256=hashlib.sha256(original.encode()).hexdigest(),
                       start=2, end=4, replacement='  好\r\n')
        request, edge, rewritten = rewrite.prepare_save(self.authority, 'source', command,
                                                       relay_db=self.relay, provider='codex')
        async def save():
            return await fork_codex_conversation(self.authority, 'source', {**request, 'mode':'branch'},
                        relay_db=self.relay, runtime=self.runtime, lock=RLock(), rewritten=rewritten)
        result = await save()
        target = result['created']['id']
        versions.finish(self.authority, target, relay_db=self.relay)
        self.assertEqual(self.native_calls()[0]['last_turn_id'], 'turn-1')
        self.assertEqual(self.calls[-1], ('append', ('typo', 'an  好\r\ner2')))
        self.assertEqual(self.rows(target)[-1]['text'], 'an  好\r\ner2')
        self.assertEqual(self.rows('source')[-1]['text'], 'answer3')
        self.assertTrue((await save())['duplicate'])
        self.assertEqual(len(self.native_calls()), 1)
        self.assertEqual(versions.public_state(self.authority, relay_db=self.relay)['versions'], [edge])
        await self.fork(source=target, message_id=self.rows(target)[-1]['id'], request_id=str(uuid.uuid4()))
        self.assertEqual(self.native_calls()[-1]['last_turn_id'], 'turn-1')
        self.assertEqual(self.calls[-1], ('append', ('typo', 'an  好\r\ner2')))

    async def test_rewrite_of_image_only_prompt_can_retry_after_upload_is_restored(self):
        from backend import web_message_rewrite as rewrite, web_message_versions as versions
        from unittest.mock import AsyncMock

        raw = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAEklEQVR4nGO4t/3YtrMHGCAUAEEWCT3AjKoyAAAAAElFTkSuQmCC')
        self.runtime.upload_dir = self.root / 'uploads'
        self.runtime.upload_dir.mkdir()
        filename = 'att-abcdefghijklmn.png'
        attachments = [{'kind':'image','url':f'/uploads/{filename}','mime':'image/png','size':len(raw)}]
        with sqlite3.connect(self.relay) as conn:
            conn.execute("UPDATE messages SET text='',meta=json_set(meta,'$.attachments',json(?)) WHERE id=3",
                         (json.dumps(attachments),))
        self.runtime.foundation.generation.append_exchange = AsyncMock()
        body = {'request_id':self.body['request_id'],'message_id':4,'start':2,'end':4,
                'source_sha256':hashlib.sha256(b'answer2').hexdigest(),'replacement':'新词'}

        async def save():
            req, edge, rewritten = rewrite.prepare_save(self.authority, 'source', body, relay_db=self.relay, provider='codex')
            result = await fork_codex_conversation(self.authority, 'source', {**req, 'mode':'branch'},
                relay_db=self.relay, runtime=self.runtime, lock=RLock(), rewritten=rewritten)
            versions.finish(self.authority, edge['version_id'], relay_db=self.relay)
            return result

        with self.assertRaisesRegex(ForkError, 'fork_history_attachment_unavailable'):
            await save()
        self.assertEqual(self.calls, [])
        self.assertEqual(versions.public_state(self.authority, relay_db=self.relay)['versions'], [])
        self.assertEqual(self.rows('source')[3]['text'], 'answer2')
        (self.runtime.upload_dir / filename).write_bytes(raw)
        result = await save()
        target = result['created']['id']
        copied = self.rows(target)
        self.assertEqual([r['text'] for r in copied], ['first','answer1','','an新词er2'])
        self.assertEqual(json.loads(copied[-2]['meta'])['attachments'], attachments)
        self.runtime.foundation.generation.append_exchange.assert_awaited_once_with(
            'native-'+target, '', 'an新词er2', image_content=[{
                'type':'input_image','detail':'auto','image_url':'data:image/png;base64,'+base64.b64encode(raw).decode()}])
        self.assertTrue((await save())['duplicate'])
        self.assertEqual(len(self.native_calls()), 1)

    async def test_voice_rewrite_requires_verified_transcript_and_original_recording(self):
        from backend import web_message_rewrite as rewrite, web_message_versions as versions
        from backend import web_session_context as context
        from unittest.mock import AsyncMock

        self.runtime.upload_dir = self.root
        recording = self.root / 'voice-abcdefghijklmn.webm'
        recording.write_bytes(b'recorded bytes')
        attachment = dict(url='/relay/uploads/'+recording.name, kind='audio', mime='audio/webm;codecs=opus',
                          size=recording.stat().st_size)
        snapshot = context.snapshot(self.relay, 'source')
        text = '🎤 第一句。\n第二句。'
        meta = dict(api_session='source', voice=True, transcribed=True, attachments=[attachment],
                    **{context.META_KEY:snapshot})
        submitted = context.prompt(meta) + '\n\n【当前用户消息】\n' + text.removeprefix('🎤 ')
        digest = hashlib.sha256(submitted.encode()).hexdigest()
        def replace_meta(**changes):
            with sqlite3.connect(self.relay) as conn:
                conn.execute("UPDATE messages SET kind='voice',text=?,meta=? WHERE id=3",
                             (text, json.dumps({**meta, **changes})))
        replace_meta()
        self.runtime.foundation.generation.append_exchange = AsyncMock()
        body = dict(request_id=self.body['request_id'], message_id=4, start=2, end=4,
                    source_sha256=hashlib.sha256(b'answer2').hexdigest(), replacement='新词')
        async def save():
            req, edge, rewritten = rewrite.prepare_save(self.authority, 'source', body, relay_db=self.relay, provider='codex')
            result = await fork_codex_conversation(self.authority, 'source', {**req,'mode':'branch'},
                relay_db=self.relay, runtime=self.runtime, lock=RLock(), rewritten=rewritten)
            versions.finish(self.authority, edge['version_id'], relay_db=self.relay)
            return result['created']['id']

        # A visible transcript or a digest supplied on a source message alone
        # cannot establish which input this session actually sent.
        replace_meta(voice_input_sha256=digest)
        with self.assertRaisesRegex(ForkError, 'rewrite_voice_transcript_unavailable'):
            await save()
        with closing(store.connect(self.db)) as conn:
            conn.execute("UPDATE codex_generation_jobs SET input_digest=? WHERE canonical_message_id=3", (digest,))
        replace_meta(transcribed=False)
        with self.assertRaisesRegex(ForkError, 'rewrite_voice_transcript_unavailable'):
            await save()
        for attachments in ([], [dict(attachment, size=1)], [dict(attachment, url='https://other.invalid/voice.wav')],
                            [dict(attachment, url='/uploads/../'+recording.name)], [attachment, attachment]):
            replace_meta(attachments=attachments)
            with self.assertRaisesRegex(ForkError, 'rewrite_voice_recording_unavailable'):
                await save()
        self.assertFalse(self.calls)
        self.assertEqual(versions.public_state(self.authority, relay_db=self.relay)['versions'], [])
        self.assertEqual(self.rows('source')[3]['text'], 'answer2')
        replace_meta()
        target = await save()
        self.runtime.foundation.generation.append_exchange.assert_awaited_once_with('native-'+target, submitted, 'an新词er2')
        copied = self.rows(target)
        self.assertEqual(json.loads(copied[-2]['meta'])['attachments'], [attachment])
        hidden = recording.with_suffix('.hidden')
        recording.rename(hidden)
        branch_request = str(uuid.uuid4())
        with self.assertRaisesRegex(ForkError, 'rewrite_voice_recording_unavailable'):
            await self.fork(source=target, message_id=copied[-1]['id'], request_id=branch_request)
        hidden.rename(recording)
        child = await self.fork(source=target, message_id=copied[-1]['id'], request_id=branch_request)
        self.runtime.foundation.generation.append_exchange.assert_awaited_with(
            'native-'+child['created']['id'], submitted, 'an新词er2')

    async def test_rewrite_recovers_old_copy_only_from_the_bound_matching_recording(self):
        from unittest.mock import AsyncMock
        from backend import web_message_rewrite as rewrite

        self.runtime.upload_dir = self.root
        self.runtime.foundation.generation.append_exchange = AsyncMock()
        recording = self.root / 'voice-abcdefghijklmn.wav'
        recording.write_bytes(b'audio')
        attachment = dict(url='/uploads/'+recording.name, kind='audio', mime='audio/wav', size=5)
        with sqlite3.connect(self.relay) as conn:
            conn.execute("UPDATE messages SET kind='voice',meta=json_set(meta,'$.transcribed',json('true'),"
                         "'$.attachments',json(?)) WHERE id=3", (json.dumps([attachment]),))
        with closing(store.connect(self.db)) as conn:
            conn.execute("UPDATE codex_generation_jobs SET input_digest=? WHERE canonical_message_id=3",
                         (hashlib.sha256(b'typo').hexdigest(),))
        source = (await self.fork())['created']['id']
        question, reply = self.rows(source)[-2:]
        with sqlite3.connect(self.relay) as conn:
            conn.execute("UPDATE messages SET meta=json_remove(meta,'$.transcribed','$.voice_input_sha256') WHERE id=?",
                         (question['id'],))
        body = dict(message_id=reply['id'], request_id=str(uuid.uuid4()), start=0, end=2,
                    source_sha256=hashlib.sha256(b'answer2').hexdigest(), replacement='新')
        request, _, changed = rewrite.prepare_save(self.authority, source, body, relay_db=self.relay, provider='codex')
        async def save():
            return await fork_codex_conversation(self.authority, source, {**request, 'mode':'branch'},
                relay_db=self.relay, runtime=self.runtime, lock=RLock(), rewritten=changed)
        with sqlite3.connect(self.relay) as conn:
            conn.execute("UPDATE messages SET text='other' WHERE id=?", (question['id'],))
        with self.assertRaisesRegex(ForkError, 'rewrite_voice_transcript_unavailable'):
            await save()
        with sqlite3.connect(self.relay) as conn:
            conn.execute("UPDATE messages SET text='typo' WHERE id=?", (question['id'],))
        target = (await save())['created']['id']
        self.runtime.foundation.generation.append_exchange.assert_awaited_once_with('native-'+target, 'typo', '新swer2')

    async def test_isolated_preview_only_sends_selection_and_correlates_early_completion(self):
        from backend import web_message_rewrite as rewrite
        from unittest.mock import AsyncMock
        self.legacy.RELAY_DB = self.relay
        self.runtime.foundation.generation.config = SimpleNamespace(enabled=True, workspace_root=self.root)
        with sqlite3.connect(self.relay) as conn:
            conn.execute("UPDATE messages SET meta=json_set(meta,'$.attachments',json(?)) WHERE id=3",
                         (json.dumps([{'kind':'image','url':'/uploads/att-abcdefghijklmn.png'}]),))
        final = '   新句\r\n'
        def scope(**options):
            async def request(method, params):
                if method == 'account/read':
                    return {'account': {'type':'chatgpt'}}
                if method == 'model/list':
                    return {'data':[{'model':'fixture-model','defaultReasoningEffort':'high'}]}
                if method == 'config/read':
                    return {'config': {}}
                if method == 'thread/start':
                    self.assertTrue(params['ephemeral'])
                    self.assertEqual(params['dynamicTools'], [])
                    self.assertEqual(params['approvalPolicy'], 'never')
                    return {'model':'fixture-model','modelProvider':'openai','cwd':params['cwd'],
                            'thread':{'id':'preview','ephemeral':True,'historyMode':'paginated'},
                            'sandbox':{'type':'readOnly'},'approvalPolicy':'never'}
                if method == 'turn/start':
                    self.assertEqual(params['threadId'], 'preview')
                    self.assertEqual(len(params['input']), 1)
                    self.assertEqual(params['input'][0]['type'], 'text')
                    self.assertEqual(json.loads(params['input'][0]['text']),
                                     {'selected_passage':'sw','editing_request':'简洁'})
                    options['handler']('item/completed', {'threadId':'preview','turnId':'turn-preview',
                        'item':{'type':'agentMessage','phase':'final_answer','text':final}})
                    options['handler']('turn/completed', {'threadId':'preview','turn':{'id':'turn-preview','status':'completed'}})
                    return {'turn':{'id':'turn-preview','status':'inProgress'}}
                self.assertEqual(method, 'thread/unsubscribe')
                return {}
            return SimpleNamespace(request=request, close=AsyncMock())
        self.runtime.foundation.runtime = SimpleNamespace(scope=scope)
        body = {'request_id':str(uuid.uuid4()),'message_id':4,'start':2,'end':4,
                'source_sha256': hashlib.sha256(b'answer2').hexdigest(),'instructions':'简洁'}
        result = await rewrite.preview(self.legacy, self.authority, RLock(), 'source', body, native=self.runtime)
        self.assertEqual(result['replacement'], final)
        self.assertEqual(len(self.rows('source')), 6)
        with self.assertRaisesRegex(ForkError, 'rewrite_request_already_sent'):
            await rewrite.preview(self.legacy,self.authority,RLock(),'source',body,native=self.runtime)
