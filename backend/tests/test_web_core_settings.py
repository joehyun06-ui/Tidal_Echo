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

    def save(self, kind, title, body, enabled=True, previous=None):
        data = dict(op='save', id=previous['id'] if previous else uuid4().hex,
                    rev=previous['rev'] if previous else 0, kind=kind, title=title, body=body, enabled=enabled)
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
