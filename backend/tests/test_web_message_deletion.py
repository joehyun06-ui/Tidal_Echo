import base64
import json
import sqlite3
import unittest
import uuid
from contextlib import closing

from backend import codex_generation_store as native_store
from backend import web_codex_message_cutover as cutover
from backend import web_message_deletion as deletion
from backend import web_message_versions as versions
from backend.api_web_generation import Store
from backend.tests import test_web_message_versions as version_fixture
from backend.tests import test_web_codex_fork as codex_fixture
from backend.web_session_fork import ForkError, fork_conversation


class ApiMessageDeletionTests(unittest.TestCase):
    setUp = version_fixture.MessageVersionTests.setUp
    version = version_fixture.MessageVersionTests.version
    rows = version_fixture.MessageVersionTests.rows

    def visible(self, sid='a'):
        with closing(versions.connect(self.path)) as conn:
            return [r['text'] for r in versions.messages(conn, sid, visible_only=True)]

    def insert(self, sid, kind, text):
        with sqlite3.connect(self.path) as conn:
            return conn.execute('INSERT INTO messages(ts,direction,kind,text,meta) VALUES (?,?,?,?,?)',
                ('today', 'in' if kind == 'user' else 'out', kind, text, json.dumps({'api_session':sid}))).lastrowid

    def remove(self, mid, sid='a'):
        plan = deletion.preview(self.authority, self.path, sid, mid)
        result = deletion.commit(self.authority, self.path, sid, mid, str(uuid.uuid4()), plan['plan'])
        return plan, result

    def test_middle_truncates_selected_history_and_keeps_other_branches(self):
        edge, _ = self.version()
        sibling = edge['version_id']
        self.insert(sibling, 'user', 'sibling question')
        self.insert(sibling, 'reply', 'sibling answer')
        self.insert('a', 'thinking', 'hidden trace')
        old_rows = self.rows('a')
        plan, result = self.remove(3)
        self.assertEqual((plan['following'], plan['answer_alternatives']), (2, 0))
        self.assertEqual(self.visible(), ['before', 'old answer'])
        self.assertEqual(self.visible(sibling), ['before', 'old answer', 'sibling question', 'sibling answer'])
        self.assertEqual([text for text, _ in self.rows('a')], [text for text, _ in old_rows])
        self.assertEqual([bool(json.loads(m).get('web_deleted')) for _, m in self.rows('a')], [False, False, True, True, True, True])
        self.assertEqual([c['api_session'] for c in result['changes']], ['a'])
        with self.assertRaisesRegex(ForkError, 'fork_message_not_found'):
            fork_conversation(self.authority, 'a', self.body, relay_db=self.path)

    def test_tail_answer_retires_leaf_answers_and_preserves_prompt_and_continued_siblings(self):
        self.remove(5)
        leaf = self.version()[0]['version_id']
        continued = self.version()[0]['version_id']
        explicit = fork_conversation(self.authority, 'a', self.body, relay_db=self.path)['created']['id']
        for sid in (leaf, continued):
            self.insert(sid, 'user', 'typo')
            self.insert(sid, 'reply', 'alternate')
        self.insert(continued, 'user', 'continued question')
        self.insert(continued, 'reply', 'continued answer')
        plan, result = self.remove(4)
        self.assertEqual((plan['following'], plan['answer_alternatives']), (0, 1))
        self.assertEqual(self.visible(), ['before', 'old answer', 'typo'])
        self.assertEqual(self.visible(leaf), self.visible())
        self.assertEqual(self.visible(continued)[-3:], ['alternate', 'continued question', 'continued answer'])
        self.assertEqual(self.visible(explicit)[-1], 'answer')
        self.assertEqual({c['api_session'] for c in result['changes']}, {'a', leaf})
        state = versions.public_state(self.authority, relay_db=self.path)
        self.assertEqual({(c['api_session'], c['point_key']) for c in state['removed_answer_choices']}, {('a', 4), (leaf, 4)})
        with closing(versions.connect(self.path)) as conn:
            self.assertEqual(deletion.state(conn, 'a')['regenerate'], {'prompt_id':3, 'reply_id':4})
            self.assertFalse(deletion.generation_visible(conn, 'a', {'canonical_message_id':3, 'assistant_message_id':4}))
        edge, branch = self.version()
        self.assertEqual((edge['point_key'], edge['prompt_key']), (4, 3))
        self.assertEqual(self.visible(branch['created']['id']), ['before', 'old answer'])
        self.insert('a', 'user', 'different question')
        with self.assertRaisesRegex(ForkError, 'fork_message_role_invalid'):
            self.version()

    def test_stale_plan_busy_and_idempotent_replay(self):
        initial = deletion.preview(self.authority, self.path, 'a', 3)
        runtime_store = Store(self.path)
        runtime_store.initialize()
        msg = runtime_store.accept('a', 'later', {'api_session':'a','channel':'web','source':'relay'})
        with self.assertRaisesRegex(ForkError, 'message_delete_busy'):
            deletion.preview(self.authority, self.path, 'a', 3)
        runtime_store.stop('a', msg['id'])
        rid = str(uuid.uuid4())
        with self.assertRaisesRegex(ForkError, 'message_delete_changed'):
            deletion.commit(self.authority, self.path, 'a', 3, rid, initial['plan'])
        current = deletion.preview(self.authority, self.path, 'a', 3)
        self.assertEqual(current['following'], 3)
        result = deletion.commit(self.authority, self.path, 'a', 3, rid, current['plan'])
        next_id = self.insert('a','user','new after deletion')
        self.assertEqual(result, deletion.commit(self.authority, self.path, 'a', 3, rid, current['plan']))
        self.assertEqual(self.visible()[-1], 'new after deletion')
        with self.assertRaisesRegex(ForkError, 'message_delete_request_conflict'):
            deletion.commit(self.authority, self.path, 'a', next_id, rid, current['plan'])
        with self.assertRaisesRegex(ForkError, 'message_delete_source_not_found'):
            deletion.preview(self.authority, self.path, 'a', msg['id'])

    def test_delete_last_question_includes_the_answer_and_associated_reasoning(self):
        self.remove(5)
        self.insert('a', 'thinking', 'trace')
        plan, _ = self.remove(3)
        self.assertEqual(plan['following'], 1)
        self.assertEqual(self.visible(), ['before', 'old answer'])
        with closing(versions.connect(self.path)) as conn:
            self.assertNotIn('regenerate', deletion.state(conn, 'a'))


class NativeMessageDeletionTests(unittest.IsolatedAsyncioTestCase):
    setUp = codex_fixture.WebCodexForkTests.setUp
    rows = codex_fixture.WebCodexForkTests.rows
    fork = codex_fixture.WebCodexForkTests.fork
    native_calls = codex_fixture.WebCodexForkTests.native_calls

    async def cut(self, mid):
        rid = str(uuid.uuid4())
        with closing(versions.connect(self.relay)) as conn:
            preview, _, cuts = deletion.plan(conn, self.authority, 'source', mid)
        prepared = await cutover.prepare(self.runtime, self.relay, cuts, rid)
        # The fixture's branch helper derives names from the target session.
        prepared = [(sid, old, 'retained-native' if new else None, cwd, prompt)
                    for sid, old, new, cwd, prompt in prepared]
        cutover.fence(self.db, rid, prepared)
        return rid, preview, prepared

    async def test_native_tail_retains_question_and_recovers_cutover_without_rpc_replay(self):
        async def append(thread, question):
            self.calls.append(('user', question))
        self.runtime.foundation.generation.append_user_message = append
        rid, preview, prepared = await self.cut(6)
        self.assertEqual(self.native_calls()[0]['last_turn_id'], 'turn-3')
        self.assertEqual(self.calls[-1], ('user', 'later'))
        self.assertEqual(native_store.get_session(self.db, 'source')['thread_id'], 'native-source')
        with self.assertRaisesRegex(native_store.CodexGenerationStoreError, 'codex_message_cutover_pending'):
            native_store.enqueue_job(self.db, api_session='source', canonical_message_id=100, input_digest='a'*64,
                generation_id='new', client_message_id='new', callback_identity='new')
        deletion.commit(self.authority, self.relay, 'source', 6, rid, preview['plan'], native=prepared)
        native_store.initialize(self.db)
        cutover.recover(self.relay, self.db)
        cutover.recover(self.relay, self.db)
        self.assertEqual(len(self.native_calls()), 1)
        self.assertEqual(native_store.get_session(self.db, 'source')['thread_id'], 'retained-native')
        self.assertTrue(json.loads(self.rows('source')[-1]['meta'])['web_deleted'])
        branch = await self.fork(message_id=6, mode='regenerate')
        self.assertEqual(self.native_calls()[-1]['last_turn_id'], 'turn-3')
        self.assertEqual(self.native_calls()[-1]['thread_id'], 'retained-native')
        self.assertEqual([r['text'] for r in self.rows(branch['created']['id'])], ['first','answer1','typo','answer2'])

    async def test_crash_before_relay_commit_clears_fence_and_preserves_native_history(self):
        await self.cut(3)
        cutover.recover(self.relay, self.db)
        with closing(native_store.connect(self.db)) as conn:
            self.assertFalse(native_store.message_cutover_pending(conn, 'source'))
        self.assertEqual(native_store.get_session(self.db, 'source')['thread_id'], 'native-source')
        self.assertEqual(len(self.rows('source')), 6)
        self.assertTrue(all('web_deleted' not in json.loads(r['meta']) for r in self.rows('source')))

    def attach(self, data):
        self.runtime.upload_dir = self.root / 'uploads'
        self.runtime.upload_dir.mkdir(exist_ok=True)
        name = 'att-abcdefghijklmn.png'
        if data:
            (self.runtime.upload_dir / name).write_bytes(data)
        attachments = [dict(url='/uploads/' + name, kind='image', mime='image/png', size=len(data) or 1)]
        with sqlite3.connect(self.relay) as conn:
            conn.execute("UPDATE messages SET text='',meta=json_set(meta,'$.attachments',json(?)) WHERE id=5",
                         (json.dumps(attachments),))
        return attachments

    async def test_image_only_question_remains_visible_and_can_regenerate(self):
        original = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAEklEQVR4nGO4t/3YtrMHGCAUAEEWCT3AjKoyAAAAAElFTkSuQmCC')
        attachments = self.attach(original)

        async def append(thread, question, *, image_content):
            self.assertEqual(question, '')
            self.assertEqual(image_content, [{"type": "input_image", "detail": "auto", "image_url":
                                             'data:image/png;base64,' + base64.b64encode(original).decode()}])
            self.calls.append(('user', thread))

        self.runtime.foundation.generation.append_user_message = append
        rid, preview, prepared = await self.cut(6)
        deletion.commit(self.authority, self.relay, 'source', 6, rid, preview['plan'], native=prepared)
        cutover.recover(self.relay, self.db)
        self.assertEqual(self.calls[-1][0], 'user')
        with closing(versions.connect(self.relay)) as conn:
            visible = versions.messages(conn, 'source', visible_only=True)
            self.assertEqual(visible[-1]['text'], '')
            self.assertEqual(json.loads(visible[-1]['meta'])['attachments'], attachments)
            self.assertEqual(deletion.retained_prompt(conn, 'source', 6), 5)
        regenerated = await self.fork(message_id=6, mode='regenerate')
        self.assertEqual([r['text'] for r in self.rows(regenerated['created']['id'])], ['first', 'answer1', 'typo', 'answer2'])

    async def test_missing_native_image_preserves_the_answer_and_source_thread(self):
        self.attach(b'')
        with self.assertRaisesRegex(ForkError, 'message_delete_attachment_unavailable'):
            await self.cut(6)
        self.assertEqual(len(self.rows('source')), 6)
        self.assertNotIn('web_deleted', json.loads(self.rows('source')[-1]['meta']))
        self.assertEqual(native_store.get_session(self.db, 'source')['thread_id'], 'native-source')
        with closing(native_store.connect(self.db)) as conn:
            self.assertFalse(native_store.message_cutover_pending(conn, 'source'))
