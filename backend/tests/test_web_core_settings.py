"""Real SQLite and authenticated relay, with synthetic documents and threads."""
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend import web_session_context as context, web_session_context_routes as routes
from backend import web_core_settings as core
from backend.api_web_generation import input_messages
from backend.codex_generation_images import load_image_web_message
from backend.codex_generation_protocol import input_digest
from backend.tests._support import NoNetworkMixin, load_app, request

PATH = '/app/core-settings'
HEADERS = {'authorization':'Bearer fixture-core'}


class Core(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name) / 'relay.db'
        with sqlite3.connect(self.path) as conn:
            conn.execute('CREATE TABLE messages(id INTEGER PRIMARY KEY,ts TEXT,direction TEXT,kind TEXT,text TEXT,meta TEXT)')
        def auth(request):
            if request.headers.get('authorization') != HEADERS['authorization']:
                raise HTTPException(401)
        self.relay = SimpleNamespace(app=FastAPI(), DB_PATH=self.path, check_auth=auth, dispatch_human_message=None)
        routes.install_relay(self.relay)
        self.a = TestClient(self.relay.app, headers=HEADERS)
        self.b = TestClient(self.relay.app, headers=HEADERS)
        self.legacy = SimpleNamespace(RELAY_DB=self.path,
            build_ingest_messages=lambda text, **kw:[{'role':'system','content':'base'}, {'role':'user','content':text}])

    def save(self, kind, title, body, enabled=True, previous=None, triggers=None, turns=None, skill_mode=None):
        data = dict(op='save', id=previous['id'] if previous else uuid4().hex,
                    rev=previous['rev'] if previous else 0, kind=kind, title=title, body=body, enabled=enabled)
        if triggers is not None:
            data['triggers'] = triggers
        if turns is not None:
            data['turns'] = turns
        if skill_mode is not None:
            data['skill_mode'] = skill_mode
        r = self.a.post(PATH, json=data)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()['file']

    def turn(self, sid, text='hello', images=None):
        snap = context.snapshot(self.path, sid, text=text)
        meta = {'api_session':sid, 'channel':'web', 'source':'relay', 'attachments':images or [],
                context.META_KEY:snap}
        with sqlite3.connect(self.path) as conn:
            mid = conn.execute("INSERT INTO messages(ts,direction,kind,text,meta) VALUES (datetime('now'),'in','user',?,?)",
                               (text,json.dumps(meta))).lastrowid
        def codex():
            return load_image_web_message(self.path, canonical_message_id=mid, api_session=sid, expected_text=text,
                                          upload_dir=self.path.parent, include_context=True)
        def api():
            messages = input_messages(self.legacy, sid, mid, text)
            self.assertEqual(messages[0], {'role':'system','content':'base'})
            self.assertEqual(messages[-1]['role'], 'user')
            return json.dumps(messages, ensure_ascii=False)
        return meta, codex, api

    def test_authenticated_reopen_two_devices_stale_edits_and_removal(self):
        guest = TestClient(self.relay.app)
        self.assertEqual(guest.get(PATH).status_code,401)
        self.assertEqual(guest.post(PATH,json={}).status_code,401)
        self.assertEqual(self.a.get(PATH).json()['files'],[])
        f = self.save('profile','资料','# Original\r\n一段文字',False)
        p = PATH+'/'+f['id']
        self.assertEqual(guest.get(p).status_code,401)
        self.assertNotIn('Original', self.b.get(PATH).text)
        self.assertEqual(self.b.get(p).json()['file']['body'],'# Original\n一段文字')
        self.assertIn('no-store',self.b.get(p).headers['cache-control'])
        update = dict(op='toggle',id=f['id'],rev=f['rev'],enabled=True)
        live = self.b.post(PATH,json=update).json()['file']
        self.assertEqual(self.a.post(PATH,json=update).status_code,409)
        self.assertEqual(self.b.post(PATH,json=dict(op='delete',id=f['id'],rev=f['rev'])).status_code,409)
        self.assertTrue(core.read(self.path,f['id'])['file']['enabled'])
        self.assertEqual(self.a.post(PATH,json=dict(op='delete',id=f['id'],rev=live['rev'])).status_code,200)
        self.assertEqual(self.b.get(p).status_code,404)

    def test_validation_maximum_budget_and_duplicate_names(self):
        base = dict(op='save',id='a'*32,rev=0,kind='prompt',title='测试',body='a',enabled=True)
        for extra in ({'body':' '},{'body':'x\x00y'},{'title':'../a'},{'rev':False},{'kind':'tool'},
                      {'enabled':1},{'path':'x'},{'title':'bad]name'},{'body':'图'*25000}):
            self.assertIn(self.a.post(PATH,json={**base,**extra}).status_code,(400,413))
        self.assertEqual(self.a.post(PATH,content=b'{'*250000,headers={'Content-Type':'application/json'}).status_code,413)
        self.save('profile','档案','x'*65536)
        self.assertEqual(self.a.post(PATH,json=base).json()['error'],'budget')
        self.assertTrue(self.a.post(PATH,json={**base,'enabled':False}).json()['ok'])
        self.save('skill','Daily','写日记')
        again = self.a.post(PATH,json={**base,'id':'b'*32,'kind':'skill','title':'daily'})
        self.assertEqual(again.json()['error'],'duplicate')

    def test_global_new_and_existing_turns_frozen_on_edit_toggle_and_delete(self):
        old, cold, _ = self.turn('old')
        before = cold()
        self.assertNotIn('core_refs',old[context.META_KEY])
        f = self.save('prompt','声音','最初的文字')
        prof = self.save('profile','关于我','人物资料')
        self.save('profile','秘密','未启用的内容',False)
        for sid in ('old','brand-new'):
            meta, codex, api = self.turn(sid)
            self.assertNotIn('最初的文字',json.dumps(meta,ensure_ascii=False))
            for value in (codex(),api()):
                self.assertIn('最初的文字',value)
                self.assertIn('人物资料',value)
                self.assertNotIn('未启用的内容',value)
        digest = input_digest(codex())
        self.save('prompt','声音','修改后的文字',previous=f)
        core.change(self.path,dict(op='delete',id=prof['id'],rev=prof['rev']))
        self.assertEqual(input_digest(codex()),digest)
        self.assertIn('人物资料',api())
        self.assertEqual(before,cold())
        _, later, later_api = self.turn('old')
        for value in (later(),later_api()):
            self.assertIn('修改后的文字',value)
            self.assertNotIn('人物资料',value)
            self.assertNotIn('最初的文字',value)

    def test_explicit_skill_only_for_one_turn_and_no_tool_execution(self):
        skill = self.save('skill','读书 笔记','仅此一轮的摘录')
        self.save('skill','日记','日记模板')
        self.save('skill','休息','不该出现',False)
        for text,expected in (('/[读书 笔记] 读第一章','仅此一轮的摘录'),('/日记 晚安','日记模板'),
                              ('日记',None),('普通问句 /日记',None),('/休息',None),('/日记本',None)):
            _,codex,api = self.turn('new',text)
            for data in (codex(),api()):
                for fragment in ('仅此一轮的摘录','日记模板','不该出现'):
                    self.assertEqual(fragment in data,fragment==expected)
        core.change(self.path,dict(op='toggle',id=skill['id'],rev=skill['rev'],enabled=False))
        self.assertNotIn('仅此一轮的摘录', self.turn('new','/[读书 笔记]')[1]())

    def test_captionless_image_keeps_attachment_and_local_preferences(self):
        self.save('prompt','设定','全局风格')
        context.save(self.path,'pic',dict(revision=0,config={**context.defaults(),'tone':'本窗语气'}))
        p = self.path.parent/'att-abcdefghijklmn.png'
        p.write_bytes(b'\x89PNG\r\n\x1a\n'+bytes(32))
        att = dict(kind='image',url='/uploads/'+p.name,mime='image/png',size=p.stat().st_size)
        with patch.dict(os.environ,{'RELAY_UPLOAD_DIR':str(p.parent)}):
            _,codex,api=self.turn('pic','',[att])
            incoming=codex()
            self.assertEqual(incoming.images[0].path,p)
            for data in (incoming.text,api()):
                self.assertIn('全局风格',data)
                self.assertIn('本窗语气',data)
            self.assertIn('image_url',api())

    def test_voice_history_and_regeneration_after_profile_edit(self):
        from backend import web_codex_voice as voice
        import hashlib
        profile = self.save('profile','称呼','语音旧称呼')
        text = '今天好呀'
        path = self.path.parent / 'voice-abcdefghijklmn.wav'
        path.write_bytes(b'RIFF' + bytes(32))
        att = dict(kind='audio',url='/uploads/'+path.name,mime='audio/wav',size=path.stat().st_size)
        meta = {context.META_KEY: context.snapshot(self.path,'talk',text=text),
                'voice':True,'transcribed':True,'attachments':[att]}
        row = {'text':'🎤 '+text, 'meta':json.dumps(meta)}
        original = context.prompt(meta,self.path) + '\n\n【当前用户消息】\n' + text
        digest = hashlib.sha256(original.encode()).hexdigest()
        self.save('profile','称呼','新称呼',previous=profile)
        self.assertIn('语音旧称呼',voice.history_text(row,meta,digest,path.parent,self.path))
        receipt = voice.recording_for_resend(row,{voice.DIGEST_KEY:digest},path.parent,'regenerate',self.path)
        self.assertEqual(receipt['transcript_hash'],hashlib.sha256(text.encode()).hexdigest())

    def test_matching_and_preview_share_the_real_api_and_codex_turn(self):
        self.save('prompt','常驻','常驻正文')
        self.save('profile','书单','书单正文',triggers=['读书','Book Club','扩展词'])
        self.save('prompt','语气','按需正文',triggers=['日记','C++','us'])
        self.save('profile','未开','禁用正文',False,triggers=['读书'])
        self.save('skill','日记','技能正文')
        for text, expected in (
                ('busy',set()), ('今天读书吗',{'书单'}), ('写日记聊读书',{'书单','语气'}),
                ('ＢＯＯＫ  club',{'书单'}), ('聊聊US吧',{'语气'}), ('C++',{'语气'}),
                ('/[日记] 读书',{'日记','书单'}), ('/日记',{'日记'}), ('早上好',set())):
            with self.subTest(text=text):
                projection = self.b.post(PATH,json={'op':'preview','text':text})
                self.assertEqual(projection.status_code,200)
                self.assertNotIn('正文',projection.text)
                self.assertNotIn('扩展词',projection.text)
                rows = projection.json()['preview']
                self.assertEqual({r['title'] for r in rows if r['included']},expected|{'常驻'})
                meta, codex, api = self.turn('case',text)
                self.assertNotIn('正文',json.dumps(meta,ensure_ascii=False))
                fixed, tail = context.prompt_parts(meta,self.path)
                self.assertIn('常驻正文',fixed)
                self.assertNotIn('书单正文',fixed)
                self.assertNotIn('按需正文',fixed)
                for value in (tail,api(),codex()):
                    for title,body in [('书单','书单正文'),('语气','按需正文'),('日记','技能正文'),('未开','禁用正文')]:
                        self.assertEqual(body in value,title in expected)
                self.assertIn('常驻正文',api())
                self.assertIn('常驻正文',codex())
        for text in ('',None):
            snap = context.snapshot(self.path,'case',text=text)
            full = context.prompt({context.META_KEY:snap},self.path)
            self.assertIn('常驻正文',full)
            self.assertNotIn('书单正文',full)

    def test_read_only_preview_no_turn_no_used_revision(self):
        f = self.save('profile','资料','偏好列表',triggers=['Check','check','  记录  '])
        self.assertTrue(f['on_demand'])
        self.assertEqual(self.b.get(PATH+'/'+f['id']).json()['file']['triggers'],['Check','记录'])
        self.assertNotIn('Check',self.b.get(PATH).text)
        self.assertEqual(TestClient(self.relay.app).post(PATH,json={'op':'preview','text':'Check'}).status_code,401)
        for data in ({'text':None},{'text':'a'*12001},{'text':'hi','enabled':False}):
            self.assertEqual(self.a.post(PATH,json={'op':'preview',**data}).status_code,400)
        for text, included in (('Check',True),('',False)):
            row, = self.a.post(PATH,json={'op':'preview','text':text}).json()['preview']
            self.assertEqual(row['included'],included)
            self.assertEqual(row['bytes'],len('偏好列表'.encode()))
            self.assertNotIn('used',row)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM messages").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT sum(used) FROM web_core_documents").fetchone()[0],0)

    def test_legacy_documents_and_older_clients_keep_their_effective_mode(self):
        key = '1'*32
        with sqlite3.connect(self.path) as db:
            db.execute("""CREATE TABLE web_core_documents (
              rev INTEGER PRIMARY KEY AUTOINCREMENT,id TEXT NOT NULL,kind TEXT NOT NULL,
              title TEXT NOT NULL,body TEXT NOT NULL,bytes INTEGER NOT NULL,enabled INTEGER NOT NULL,
              updated TEXT NOT NULL,live INTEGER NOT NULL DEFAULT 1,used INTEGER NOT NULL DEFAULT 0)""")
            db.execute("INSERT INTO web_core_documents VALUES(1,?,'prompt','原有','原文',6,1,'now',1,0)",(key,))
        old = self.b.get(PATH+'/'+key).json()['file']
        self.assertFalse(old['on_demand'])
        _, initial, _ = self.turn('a')
        before = initial()
        self.assertIn('原文',before)
        f = self.save('prompt','原有','新版本',previous=old,triggers=['读书'])
        for state in (False, True):
            f = self.a.post(PATH,json=dict(op='toggle',id=key,rev=f['rev'],enabled=state)).json()['file']
            self.assertTrue(f['on_demand'])
        # Legacy edits omit the new field. An empty array explicitly switches to resident.
        f = self.save('prompt','原有','改稿',previous=f)
        self.assertTrue(f['on_demand'])
        _, hit, _ = self.turn('a','读书')
        frozen = hit()
        self.assertIn('改稿',frozen)
        self.assertNotIn('改稿',self.turn('a','聊聊')[1]())
        self.assertEqual(before,initial())
        f = self.save('prompt','原有','新版常驻',previous=f,triggers=[])
        self.assertFalse(f['on_demand'])
        self.assertIn('新版常驻',self.turn('a','闲聊')[1]())
        self.assertEqual(hit(),frozen)
        self.assertEqual(initial(),before)

    def test_keyword_contract_is_bounded_and_skills_require_explicit_mode(self):
        base = dict(op='save',id='a'*32,rev=0,kind='prompt',title='sample',body='123',enabled=True)
        for value in (True, None, {}, [''], ['a,b'], ['x\nq'], ['x'*49], ['a']*17, [5], ['\u200b']):
            self.assertEqual(self.b.post(PATH,json={**base,'triggers':value}).json()['error'],'triggers')
        self.assertEqual(self.b.post(PATH,json={**base,'kind':'skill','triggers':['start']}).json()['error'],'triggers')
        self.assertEqual(self.a.get(PATH).json()['files'],[])

    def test_skill_modes_share_matching_preview_and_deduplicate_on_both_providers(self):
        self.save('skill','常用','常驻说明甲',skill_mode='resident')
        self.save('skill','摘录','临时说明乙',skill_mode='on_demand',triggers=['摘录','Book Club'],turns=3)
        self.save('skill','另一份','临时说明丙',skill_mode='on_demand',triggers=['共读'])
        self.save('skill','手选 技能','手选说明丁',skill_mode='manual')
        self.save('skill','未开','禁用说明戊',False,skill_mode='resident')
        self.save('profile','同名词','档案正文己',triggers=['摘录'])
        steps = [
            ('普通消息', {'常用':1}),
            ('/[手选 技能] 共读 ＢＯＯＫ club', {'常用':1,'手选 技能':1,'摘录':1,'另一份':1}),
            ('继续', {'常用':1,'摘录':2}),
            ('/摘录', {'常用':1,'摘录':1}),
            ('/[摘录] 摘录', {'常用':1,'摘录':1,'同名词':1}),
            ('/常用', {'常用':1,'摘录':2}),
            ('好', {'常用':1,'摘录':3}),
            ('下一条', {'常用':1})]
        for text, expected in steps:
            result = self.b.post(PATH,json=dict(op='preview',text=text,api_session='a'))
            self.assertNotIn('说明', result.text)
            self.assertNotIn('Book Club', result.text)
            rows = result.json()['preview']
            self.assertEqual({f['title']:f['position'] for f in rows if f['included']},expected)
            self.assertEqual(self.preview('other')['摘录'],0)
            meta, codex, api = self.turn('a', text)
            self.assertNotIn('说明',json.dumps(meta,ensure_ascii=False))
            fixed, tail = context.prompt_parts(meta,self.path)
            self.assertIn('常驻说明甲',fixed)
            self.assertNotIn('常驻说明甲',tail)
            self.assertNotIn('临时说明',fixed)
            for value in (api(),codex()):
                for name,body in [('常用','常驻说明甲'),('摘录','临时说明乙'),('另一份','临时说明丙'),
                                  ('手选 技能','手选说明丁'),('未开','禁用说明戊'),('同名词','档案正文己')]:
                    self.assertEqual(value.count(body),int(name in expected),text)
        with sqlite3.connect(self.path) as db:
            self.assertTrue(core.has_resident(db,meta[context.META_KEY]['core_refs']))
        self.assertNotIn('常驻说明甲', context.prompt({context.META_KEY:context.snapshot(self.path,'a')},self.path))

    def test_pre_mode_skills_stay_manual_and_old_edits_preserve_new_rules_and_snapshots(self):
        with sqlite3.connect(self.path) as db:
            db.execute(core.TABLE.replace(', '+core.SKILL_COLUMN,''))
            db.execute("""INSERT INTO web_core_documents(id,kind,title,body,bytes,enabled,updated)
                          VALUES (?,'skill','笔记','原版说明',12,1,'now')""",('e'*32,))
        old = self.b.get(PATH).json()['files'][0]
        self.assertEqual(old['skill_mode'],'manual')
        self.assertEqual(self.preview('a','笔记'),{})
        _, codex, api = self.turn('a','/笔记')
        before = (codex(),api())
        self.assertIn('原版说明',before[0])
        with sqlite3.connect(self.path) as db:
            self.assertNotIn('skill_mode',core.columns(db))
        f = self.save('skill','笔记','自动内容',previous=old,skill_mode='on_demand',triggers=['共读'],turns=5)
        _, auto, _ = self.turn('a','共读')
        frozen = auto()
        self.assertEqual(self.preview('a'),{'笔记':2})
        f = self.save('skill','笔记','旧客户端修改',previous=f)
        self.assertEqual(self.preview('a'),{'笔记':0})
        for state in (False,True):
            f = self.b.post(PATH,json=dict(op='toggle',id=f['id'],rev=f['rev'],enabled=state)).json()['file']
            self.assertEqual(f['skill_mode'],'on_demand')
            self.assertEqual(f['turns'],5)
            self.assertEqual(self.preview('a','共读'),{'笔记':1} if state else {})
        f = self.save('skill','笔记','常驻内容',previous=f,skill_mode='resident')
        self.assertEqual(self.preview('a'),{'笔记':1})
        self.assertEqual(self.b.get(PATH+'/'+f['id']).json()['file']['triggers'],[])
        f = self.save('skill','笔记','手动内容',previous=f,skill_mode='manual')
        self.assertEqual(self.preview('a'),{})
        self.assertEqual(self.b.post(PATH,json=dict(op='delete',id=f['id'],rev=f['rev'])).status_code,200)
        self.assertEqual((codex(),api()),before)
        self.assertEqual(auto(),frozen)

    def test_skill_mode_validation_and_separate_per_turn_budget(self):
        base = dict(op='save',id='c'*32,rev=0,kind='skill',title='规则',body='Hi',enabled=True)
        for extra in ({'skill_mode':'other'}, {'skill_mode':True}, {'kind':'profile','skill_mode':'resident'},
                      {'skill_mode':'on_demand','triggers':[]}, {'skill_mode':'resident','turns':3},
                      {'skill_mode':'manual','triggers':['abc']}, {'skill_mode':'resident','triggers':['abc']}):
            self.assertEqual(self.a.post(PATH,json={**base,**extra}).status_code,400)
        self.save('prompt','提示','p'*65536)
        self.save('skill','甲','x'*40000)
        self.save('skill','乙','y'*40000)
        self.save('skill','丙','z'*25000,skill_mode='resident')
        f = self.save('skill','丁','w'*536,skill_mode='on_demand',triggers=['读'])
        late = self.save('skill','戊','w',False,skill_mode='resident')
        for data in ({**base,'skill_mode':'resident'},dict(op='toggle',enabled=True,id=late['id'],rev=late['rev']),
                     {**base,'id':f['id'],'rev':f['rev'],'body':'z'*537}):
            self.assertEqual(self.b.post(PATH,json=data).json()['error'],'skill_budget')
        self.assertEqual(self.preview('a','/甲 读'),{'提示':1,'甲':1,'丙':1,'丁':1})

    def test_codex_uses_only_verified_resident_prefix_and_keeps_new_tail(self):
        from backend.web_codex_context import resumed_input
        resident = self.save('prompt','常驻','长篇常驻'*700)
        self.save('profile','阅读','阅读偏好',triggers=['共读'])
        _, original, _ = self.turn('a','你好')
        _, next_turn, _ = self.turn('a','共读')
        first, second = original(), next_turn()
        item = dict(type='userMessage',clientId='c1',content=[dict(type='text',text=first)])
        page = dict(data=[dict(id='t1',status='completed',items=[item])])
        job = dict(id=2,thread_id='thread',api_session='a',canonical_message_id=2)
        jobs = self.path.parent/'jobs.db'
        with sqlite3.connect(jobs) as db:
            db.execute("""CREATE TABLE codex_generation_jobs
                (id,api_session,thread_id,status,turn_id,client_message_id,canonical_message_id,created_at)""")
            db.execute("INSERT INTO codex_generation_jobs VALUES(1,'a','thread','completed','t1','c1',1,'2026-01-01')")
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TABLE web_context_observations(session_id,payload)")
            budget = dict(canonical_message_id=1,context_window=100000,context_tokens=800)
            db.execute("INSERT INTO web_context_observations VALUES('a',?)",(json.dumps(budget),))
        def resume(value):
            return resumed_input(self.path,jobs,job,job,value,page)
        short = resume(second)
        self.assertNotIn('长篇常驻',short)
        self.assertIn('阅读偏好',short)
        self.assertIn('沿用常驻',short)
        self.assertLess(len(short),len(second))
        item['content'][0]['text'] = 'unverified'
        self.assertEqual(resume(second),second)
        item['content'][0]['text'] = first
        page['data'][0]['items'].append(dict(type='contextCompaction'))
        self.assertEqual(resume(second),second)
        page['data'][0]['items'].pop()
        self.save('prompt','常驻','另一个版本',previous=resident)
        _, newer, _ = self.turn('a','共读')
        job['canonical_message_id'] = 3
        self.assertEqual(resume(newer()),newer())

    def preview(self, sid, text=''):
        r = self.b.post(PATH, json={'op':'preview','api_session':sid,'text':text})
        self.assertEqual(r.status_code, 200, r.text)
        return {f['title']: f['position'] for f in r.json()['preview']}

    def test_duration_inclusive_independent_reset_and_no_preview_side_effects(self):
        for n in (1, 3, 5, 10):
            self.save('profile' if n == 5 else 'prompt', str(n), f'正文-{n}轮',
                      triggers=['开始', f'触发{n}'], turns=n)
        self.save('skill','开始','手选正文')
        for k in range(1, 12):
            text = {1:'开始', 3:'触发3', 4:'触发5'}.get(k, '继续')
            expected = {}
            for n in (1, 3, 5, 10):
                start = 3 if n == 3 and k >= 3 else 4 if n == 5 and k >= 4 else 1
                expected[str(n)] = k - start + 1 if k - start < n else 0
            for _ in range(2):
                self.assertEqual(self.preview('s', text), expected)
                self.assertEqual(self.preview('other', '好'), dict.fromkeys(expected, 0))
            self.turn('other','好')
            meta, codex, api = self.turn('s',text)
            self.assertNotIn('正文',json.dumps(meta,ensure_ascii=False))
            self.assertNotIn('触发',json.dumps(meta,ensure_ascii=False))
            for value in [api(), codex()]:
                for n, position in expected.items():
                    self.assertEqual(value.count(f'正文-{n}轮'), int(bool(position)), (k, n))
                self.assertNotIn('手选正文', value)
        self.assertIn('手选正文', self.turn('s','/开始')[1]())
        self.assertEqual(self.preview('s','继续'), dict.fromkeys(expected, 0))

    def test_only_live_revisions_carry_and_older_edits_keep_turns(self):
        f = self.save('profile','主题','旧资料',triggers=['共读'],turns=5)
        _, original, _ = self.turn('s','共读')
        _, continuation, _ = self.turn('s','好')
        before = original(), continuation()
        self.assertTrue(all('旧资料' in x for x in before))
        f = self.save('profile','主题','改稿',previous=f)
        self.assertEqual(f['turns'],5)
        self.assertEqual(self.preview('s'),{'主题':0})
        self.turn('s','共读')
        for enabled in (False, True):
            f = self.b.post(PATH,json=dict(op='toggle',id=f['id'],rev=f['rev'],enabled=enabled)).json()['file']
            self.assertEqual(f['turns'],5)
            self.assertEqual(self.preview('s'),{'主题':0} if enabled else {})
        self.turn('s','共读')
        f = self.save('profile','主题','改稿',previous=f,triggers=[])
        self.assertEqual(f['turns'],1)
        self.assertFalse(f['on_demand'])
        self.assertEqual(self.a.post(PATH,json=dict(op='delete',id=f['id'],rev=f['rev'])).status_code,200)
        self.assertEqual((original(), continuation()),before)
        self.assertEqual(self.preview('s'),{})

    def test_private_and_copied_turns_and_deleted_sources(self):
        self.save('prompt','读书','阅读专用正文',triggers=['读书'],turns=3)
        meta, _, _ = self.turn('s','读书')
        def insert(direction, kind, **flags):
            with sqlite3.connect(self.path) as db:
                db.execute('INSERT INTO messages(direction,kind,meta) VALUES (?,?,?)',
                           (direction,kind,json.dumps({**meta, **flags})))
        self.turn('s','好')
        insert('out','reply')
        for key in ('private','whisper','branch_origin','version_copy'):
            insert('in','user',**{key:True})
        insert('in','user',api_session='fork',branch_origin={'session_id':'s'})
        self.assertEqual(self.preview('fork'),{'读书':0})
        self.assertEqual(self.preview('s'),{'读书':3})
        self.assertNotIn('阅读专用正文',context.prompt({context.META_KEY: context.snapshot(self.path,'s',text=None)},self.path))
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE messages SET meta=json_set(meta,'$.web_deleted',1) WHERE id=2")
        self.assertEqual(self.preview('s'),{'读书':3})
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE messages SET meta=json_set(meta,'$.web_deleted',1) WHERE id=1")
        self.assertEqual(self.preview('s'),{'读书':0})

    def test_two_prepared_sends_use_insert_order_and_only_accepted_messages_count(self):
        from backend.api_web_generation import Store, ApiGenerationError
        from backend.web_model_routing import attach
        self.save('prompt','阅读','合成阅读资料',triggers=['共读'],turns=3)
        def prepare(text):
            return dict(api_session='s',channel='web',source='relay',user='human',attachments=[],
                        web_context_v1=context.snapshot(self.path,'s',text=text,defer_documents=True))
        first, second, third = (prepare(text) for text in ['共读','嗯','继续'])
        self.assertEqual(self.preview('s'),{'阅读':0})
        store = Store(self.path)
        store.initialize()
        first = store.accept('s','共读',first)
        self.assertNotIn('core_pending',first['meta'][context.META_KEY])
        with self.assertRaises(ApiGenerationError):
            store.accept('s','嗯',second)
        self.assertEqual(self.preview('s'),{'阅读':2})
        with store.db() as db:
            db.execute("UPDATE api_web_generations SET status='completed'")
        second = store.accept('s','嗯',second)
        self.assertIn('合成阅读资料',context.prompt(second['meta'],self.path))
        self.assertEqual(self.preview('s'),{'阅读':3})
        with store.db() as db:
            hidden = attach(db,'s','共读',{**third,'whisper':True},'codex')
            self.assertNotIn('合成阅读资料',context.prompt(hidden,db))
            accepted = attach(db,'s','继续',third,'codex')
            self.assertIn('合成阅读资料',context.prompt(accepted,db))
            db.execute("INSERT INTO messages(direction,kind,meta) VALUES ('in','user',?)",(json.dumps(accepted),))
        self.assertEqual(self.preview('s'),{'阅读':0})

    def test_valid_turns_only_and_no_implicit_multi_turn_skills(self):
        base = dict(op='save',id='b'*32,rev=0,kind='profile',title='主题',body='内容',enabled=True,
                    triggers=['共读'])
        for n in [True, None, 0, -1, 2, 4, 10.0, 11, '5', {}, []]:
            self.assertEqual(self.a.post(PATH,json={**base,'turns':n}).json()['error'],'turns')
        for kind in ('skill','prompt','profile'):
            self.assertEqual(self.a.post(PATH,json={**base,'kind':kind,'triggers':[],'turns':3}).status_code,400)
        for sid in [None, 42, 'x'*257, 'x\ny']:
            self.assertEqual(self.a.post(PATH,json={'op':'preview','text':'','api_session':sid}).status_code,400)
        self.assertEqual(self.a.get(PATH).json()['files'],[])

    def test_existing_keywords_stay_one_turn_before_and_after_first_write(self):
        key = 'a' * 32
        with sqlite3.connect(self.path) as db:
            db.execute(core.TABLE.replace(', ' + core.TURNS_COLUMN, ''))
            db.execute("""INSERT INTO web_core_documents (id,kind,title,body,bytes,enabled,updated,triggers)
                          VALUES (?,'prompt','原文件','旧内容',9,1,'now','["共读"]')""", (key,))
        self.assertEqual(self.a.get(PATH).json()['files'][0]['turns'], 1)
        old = self.b.get(PATH+'/'+key).json()['file']
        self.assertEqual(old['triggers'], ['共读'])
        _, codex, _ = self.turn('s','共读')
        before = codex()
        self.assertEqual(self.preview('s'),{'原文件':0})
        with sqlite3.connect(self.path) as db:
            self.assertNotIn('turns',core.columns(db))
        updated = self.save('prompt','原文件','新内容',previous=old,turns=10)
        self.assertEqual(updated['turns'],10)
        self.assertEqual(self.preview('s'),{'原文件':0})
        self.assertEqual(codex(),before)
        self.turn('s','共读')
        self.assertEqual(self.preview('s'),{'原文件':2})


class DurationAdmission(NoNetworkMixin, unittest.IsolatedAsyncioTestCase):
    async def test_send_finalizes_settings_in_both_providers_and_redacts_history(self):
        from backend import api_web_generation_relay
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        app = load_app(root.name, telegram=False, brain='loop')
        api_web_generation_relay.install(app)
        routes.install_relay(app)
        app.loop_json = lambda path: {'sessions':[dict(id=s, provider=s) for s in ('api','codex')]}
        async def local_only(msg):
            pass
        app.forward_to_loop = local_only
        headers = {'Authorization':'Bearer test-relay-secret'}
        core.change(app.DB_PATH, dict(op='save', id='a'*32, rev=0, kind='profile', enabled=True,
                                    title='阅读规则', body='合成阅读内容', triggers=['共读'], turns=3))
        core.change(app.DB_PATH, dict(op='save', id='b'*32, rev=0, kind='skill', enabled=True,
                                    title='写作', body='合成写作指引', skill_mode='resident'))
        core.change(app.DB_PATH, dict(op='save', id='c'*32, rev=0, kind='skill', enabled=True,
                                    title='书摘', body='合成摘录指引', skill_mode='on_demand', triggers=['共读'], turns=3))
        for sid in ('api','codex'):
            for i, text in enumerate(['早上好', '共读', '嗯', '好', '晚安']):
                r = await request(app,'POST','/app/send',headers=headers,json={'text':text,'session_id':sid})
                self.assertEqual(r.status_code,200,r.text)
                with app.db() as db:
                    row = db.execute('SELECT meta FROM messages WHERE id=?',(r.json()['id'],)).fetchone()
                    self.assertNotIn('core_pending',row[0])
                    prompt = context.prompt(json.loads(row[0]),db)
                    self.assertEqual('合成阅读内容' in prompt, i in (1,2,3))
                    self.assertEqual('合成摘录指引' in prompt, i in (1,2,3))
                    self.assertEqual(prompt.count('合成写作指引'),1)
                    if sid == 'api':
                        db.execute("UPDATE api_web_generations SET status='completed'")
                        db.commit()
            history = await request(app,'GET','/app/history?session_id='+sid,headers=headers)
            self.assertEqual(history.status_code,200)
            self.assertEqual(len(history.json()['messages']),5)
            for hidden in ('core_pending','core_refs','合成阅读内容','阅读规则','合成写作指引','合成摘录指引','书摘'):
                self.assertNotIn(hidden,history.text)
