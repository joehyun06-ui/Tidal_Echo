import json
import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path
from backend.web_session_fork import fork_conversation, ForkError
from backend.web_session_provider_authority import WebSessionProviderAuthority
from backend.tests.test_web_session_provider_authority import FakeLegacy

class WebSessionForkTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.path=str(Path(self.temp.name)/'relay.db')
        self.legacy=FakeLegacy({'sessions':[{'id':'a','title':'原会话','provider':'api'}],'active_session':'a'})
        self.authority=WebSessionProviderAuthority(self.legacy)
        with sqlite3.connect(self.path) as conn:
            conn.execute('CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, direction TEXT, kind TEXT, text TEXT, meta TEXT)')
            for direction,kind,text in [('in','user','before'),('out','reply','old answer'),('in','user','typo'),('out','reply','answer'),('in','user','after')]:
                conn.execute('INSERT INTO messages (ts,direction,kind,text,meta) VALUES (?,?,?,?,?)',('2026-10-04',direction,kind,text,json.dumps({'api_session':'a','generation_id':'old','api':{'usage':{'total_tokens':100}}})))
        self.body={'request_id':str(uuid.uuid4()),'message_id':4,'mode':'branch'}
    def rows(self,sid):
        with sqlite3.connect(self.path) as conn:
            return conn.execute("SELECT text,meta FROM messages WHERE json_extract(meta,'$.api_session')=? ORDER BY id",(sid,)).fetchall()
    def fork(self,**updates):
        return fork_conversation(self.authority,'a',{**self.body,**updates},relay_db=self.path)
    def test_context_commits_before_publication_and_rolls_back_on_failure(self):
        from backend import web_session_context as context
        config={**context.defaults(), 'tone':'source tone'}
        context.save(self.path,'a',{'revision':0,'config':config})
        publish=self.authority.publish_row
        def inspect(row, **kwargs):
            self.assertEqual(context.get(self.path,row['id'])['config']['tone'],'source tone')
            raise OSError('publication failure')
        self.authority.publish_row=inspect
        with self.assertRaises(OSError):self.fork()
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM web_session_context').fetchone()[0],1)
            self.assertEqual(conn.execute('SELECT count(*) FROM messages').fetchone()[0],5)
        self.authority.publish_row=publish
        result=self.fork();sid=result['created']['id']
        self.assertEqual(context.get(self.path,sid)['config']['tone'],'source tone')
        context.save(self.path,sid,{'revision':1,'config':{**config,'tone':'branch tone'}})
        self.fork()
        self.assertEqual(context.get(self.path,sid)['config']['tone'],'branch tone')
    def test_branch_remaps_both_sides_of_quotes(self):
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE messages SET meta=json_set(meta,'$.web_quote_id',id-1) WHERE id IN (3,4)")
        result = self.fork()
        with sqlite3.connect(self.path) as db:
            rows = db.execute("SELECT id,json_extract(meta,'$.web_quote_id') FROM messages "
                              "WHERE json_extract(meta,'$.api_session')=? ORDER BY id",
                              (result["created"]["id"],)).fetchall()
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[2][1], rows[1][0])
        self.assertEqual(rows[3][1], rows[2][0])

    def test_branch_copies_prefix_only_without_usage_generation_or_active_mutation(self):
        result=self.fork();sid=result['created']['id']
        self.assertEqual([r[0] for r in self.rows(sid)],['before','old answer','typo','answer'])
        self.assertEqual(len(self.rows('a')),5);self.assertEqual(self.legacy.cfg['active_session'],'a')
        for _,meta in self.rows(sid):
            value=json.loads(meta);self.assertNotIn('api',value);self.assertNotIn('generation_id',value);self.assertIn('branch_origin',value)
    def test_edit_and_regenerate_exclude_original_prompt_and_subsequent_answers(self):
        for mode,message_id in [('edit',3),('regenerate',4)]:
            result=self.fork(request_id=str(uuid.uuid4()),mode=mode,message_id=message_id)
            self.assertEqual([r[0] for r in self.rows(result['created']['id'])],['before','old answer'])
        self.assertEqual(len(self.rows('a')),5)
    def test_transport_replay_is_idempotent_and_conflicting_reuse_rejected(self):
        first=self.fork();second=self.fork();self.assertTrue(second['duplicate']);self.assertEqual(first['created']['id'],second['created']['id'])
        self.assertEqual(len(self.rows(first['created']['id'])),4)
        with self.assertRaises(ForkError):self.fork(message_id=2)
    def test_invalid_roles_foreign_message_and_codex_fail_without_publication(self):
        for args in [{'mode':'edit','message_id':2},{'mode':'regenerate','message_id':3},{'message_id':999},{'message_id':True}]:
            with self.assertRaises(ForkError):self.fork(**args)
        self.legacy.cfg['sessions'][0]['provider']='codex'
        with self.assertRaisesRegex(ForkError,'codex_message_fork_unavailable'):self.fork()
        self.assertEqual(len(self.authority.session_rows()),1)
    def test_publication_failure_rolls_back_copy_and_receipt(self):
        original=self.authority.publish_row
        self.authority.publish_row=lambda *a,**k:(_ for _ in ()).throw(OSError('disk'))
        with self.assertRaises(OSError):self.fork()
        self.authority.publish_row=original
        self.assertFalse(self.fork()['duplicate'])
        with sqlite3.connect(self.path) as conn:self.assertEqual(conn.execute('SELECT count(*) FROM messages').fetchone()[0],9)
    def test_first_prompt_edit_creates_empty_prefix_and_retains_attachment_references_on_branch(self):
        result=self.fork(mode='edit',message_id=1);self.assertEqual(self.rows(result['created']['id']),[])
        attachment={'url':'/uploads/picture.png','kind':'image'}
        with sqlite3.connect(self.path) as conn:conn.execute("UPDATE messages SET meta=? WHERE id=3",(json.dumps({'api_session':'a','attachments':[attachment]}),))
        result=self.fork(request_id=str(uuid.uuid4()))
        self.assertEqual(json.loads(self.rows(result['created']['id'])[2][1])['attachments'],[attachment])
        with self.assertRaisesRegex(ForkError,'fork_attachment_resend_unavailable'):self.fork(request_id=str(uuid.uuid4()),mode='regenerate')

    def test_image_version_checks_original_upload_before_publishing(self):
        directory = Path(self.temp.name)
        filename = 'att-abcdefghijklmn.png'
        raw = b'\x89PNG\r\n\x1a\n' + bytes(16)
        attachments = [{'kind':'image','url':f'/uploads/{filename}','mime':'image/png','size':len(raw)}]
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE messages SET meta=json_set(meta,'$.attachments',json(?)) WHERE id=3",
                         (json.dumps(attachments),))
        edit = {**self.body, 'mode':'edit', 'message_id':3}
        with self.assertRaisesRegex(ForkError, 'fork_history_attachment_unavailable'):
            fork_conversation(self.authority, 'a', edit, relay_db=self.path, upload_dir=directory)
        self.assertEqual(len(self.authority.session_rows()), 1)
        (directory / filename).write_bytes(raw)
        regenerate = {**self.body, 'mode':'regenerate', 'request_id':str(uuid.uuid4())}
        for body in (edit, regenerate):
            result = fork_conversation(self.authority, 'a', body, relay_db=self.path, upload_dir=directory)
            self.assertEqual([r[0] for r in self.rows(result['created']['id'])], ['before','old answer'])
        self.assertEqual(len(self.rows('a')), 5)
        self.assertEqual(json.loads(self.rows('a')[2][1])['attachments'], attachments)
