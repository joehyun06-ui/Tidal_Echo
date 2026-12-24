"""Web admission -> native plugin bridge -> relay -> synthetic room. No network or model."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import httpx

from backend import api_web_generation_relay, codex_mcp_chat as native, codex_generation_store as jobs
from backend import web_listening as music, web_session_context_routes as routes
from backend.listening import codex as tools
from backend.tests._support import NoNetworkMixin, load_app, request
from backend.tests.test_web_listening import FakeAdapter, HEADERS, PATH, ACCOUNT, COOKIE


class NativeRoom(NoNetworkMixin,unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.app=load_app(tmp.name,telegram=False,brain='loop')
        api_web_generation_relay.install(self.app)
        self.gen=self.root/'codex.db'
        os.environ.update(CODEX_GENERATION_DB=str(self.gen),RELAY_PORT='3011')
        self.fake=FakeAdapter()
        self.fake.with_queue()
        self.room=music.Listener(self.app.DB_PATH,self.fake)
        self.room.initialized=True
        self.room.account=dict(cookie={'MUSIC_U':COOKIE},account=ACCOUNT,peer='301')
        self.addAsyncCleanup(self.room.close)
        with patch.object(music,'Listener',return_value=self.room):
            routes.install_relay(self.app)
        self.app.loop_json=lambda path:{'sessions':[dict(id='chat',provider='codex')]}
        async def no_forward(msg):
            pass
        self.app.forward_to_loop=no_forward
        jobs.initialize(self.gen)
        jobs.pin_session(self.gen,api_session='chat',model='fixture',model_provider='openai',
                         reasoning_effort=None,persona_hash=hashlib.sha256(b'persona').hexdigest())
        self.manager=native.Manager(self.app.DB_PATH,self.gen)
        self.addAsyncCleanup(self.manager.finish)
        self.calls=0
        original=httpx.AsyncClient
        def local_client(**kw):
            if 'transport' not in kw:
                self.assertIs(kw['trust_env'],False)
                self.assertIs(kw['follow_redirects'],False)
                kw['transport']=httpx.ASGITransport(app=self.app.app)
            return original(**kw)
        client=patch.object(httpx,'AsyncClient',side_effect=local_client)
        client.start()
        self.addCleanup(client.stop)

    async def owner(self,op,**kwargs):
        r=await request(self.app,'POST',PATH,headers=HEADERS,json=dict(op=op,rev=self.room.revision,**kwargs))
        self.assertEqual(r.status_code,200,r.text)
        return r.json()

    async def join(self):
        await self.owner('wait',peer='301',session='chat')
        for _ in range(100):
            if self.room.phase=='live' and self.room.track.fresh():
                return
            await asyncio.sleep(.01)
        self.fail('room did not start')

    async def begin(self,*,grant=True,live=True):
        if live:
            await self.join()
        if grant:
            await self.owner('codex',session='chat')
        sent=await request(self.app,'POST','/app/send',headers=HEADERS,json={'text':'选一首模拟曲','session_id':'chat'})
        self.assertEqual(sent.status_code,200,sent.text)
        self.mid=sent.json()['id']
        jobs.enqueue_job(self.gen,api_session='chat',canonical_message_id=self.mid,input_digest='a'*64,
                         generation_id='gen',client_message_id='client',callback_identity='callback')
        job=jobs.claim_next_job(self.gen)
        key=job['id']
        jobs.begin_thread_dispatch(self.gen,job_id=key,thread_attempt_id='attempt',cwd=str(self.root))
        jobs.bind_session_thread(self.gen,job_id=key,thread_attempt_id='attempt',thread_id='thread',cwd=str(self.root))
        self.manager.record_thread('thread/start',{}, {'thread':{'id':'thread'}})
        jobs.begin_turn_dispatch(self.gen,job_id=key)
        jobs.record_turn_started(self.gen,job_id=key,turn_id='turn')
        self.job=jobs.get_job(self.gen,key)
        await self.manager.begin(job)

    def params(self,name=None,**args):
        self.calls+=1
        return dict(threadId='thread',turnId='turn',callId='call-'+str(self.calls),namespace=None,
                    tool='guiting_plugin_call' if name else 'guiting_plugin_list',
                    arguments={'name':name,'arguments':args} if name else {})

    async def run_tool(self,name=None,**args):
        reply=await self.manager.handle(self.params(name,**args))
        raw=reply['contentItems'][0]['text']
        for forbidden in ('MUSIC_U',COOKIE,'chosen-room','test-internal-', '测试主号','模拟听友','当前句','private-qr-key'):
            self.assertNotIn(forbidden,raw)
        result=json.loads(raw)
        self.assertEqual(reply['success'],not name or result.get('status')=='success',result)
        return result

    def writes(self):
        return [(op,q['target']) for op,q in self.fake.calls if op in ('append','control')]

    async def test_receipt_across_pages_and_later_rollback(self):
        ids=[str(i) for i in range(400,432)]
        ids[10:12]=['345','346']
        self.fake.with_queue(ids=ids)
        await self.begin()
        await self.run_tool()
        await self.run_tool(tools.SEARCH,keywords='模拟')
        for page in (1,2):
            result=await self.run_tool(tools.QUEUE,page=page)
            self.assertEqual((result['can_add'],result['total'],result['last_enqueue']),(True,32,None))
        self.assertFalse(self.writes())
        # Playback moved both during deliberation and at the final room read.
        self.fake.song.update(seq=8,ms=13600)
        await self.room.refresh()
        self.fake.song.update(seq=9,ms=16800)
        added=await self.run_tool(tools.ADD,song='347')
        receipt=added['last_enqueue']
        self.assertEqual((added['executed'],added['current'],added['queue_size']),(True,'345',33))
        self.assertEqual((receipt['state'],receipt['by'],receipt['song'],receipt['title']),
                         ('confirmed','codex','347','模拟曲 347'))
        self.assertEqual((receipt['confirmed'],receipt['position'],receipt['page']),(True,33,2))
        for page in (1,2):
            after=await self.run_tool(tools.QUEUE,page=page)
            self.assertEqual(after['last_enqueue'],receipt)
            self.assertEqual(len(after['items']),20 if page==1 else 13)
        self.assertEqual(after['items'][-1]['id'],'347')
        self.fake.with_queue(ids=ids,version=4)
        after=await self.run_tool(tools.QUEUE,page=1)
        lost=after['last_enqueue']
        self.assertEqual((after['total'],lost['state'],lost['position'],lost['confirmed']),(32,'missing',None,False))
        self.fake.with_queue(ids=[*ids,'347'],version=5)
        again=await self.run_tool(tools.QUEUE,page=2)
        self.assertEqual(again['last_enqueue']['state'],'present')
        self.assertFalse(again['last_enqueue']['confirmed'])
        self.assertEqual(self.writes(),[('append','347')])
        await self.owner('end')
        self.assertIsNone(self.room.receipt)

    async def test_delayed_switch_single_write_room_recheck_and_same_sequence(self):
        await self.begin()
        await self.run_tool()
        await self.run_tool(tools.QUEUE,page=0)
        original=self.fake.call
        revision=self.room.revision
        sent,release=asyncio.Event(),asyncio.Event()
        reports=['','?']
        async def delayed(op,*args,**kw):
            if op=='control':
                sent.set()
                await release.wait()
                await original(op,*args,**kw)
                self.fake.song.update(seq=7)
                raise music.ListenError('network',502)
            if op=='status' and sent.is_set() and reports:
                return dict(room=reports.pop(0))
            return await original(op,*args,**kw)
        self.fake.call=delayed
        with patch.object(music,'SWITCH_CHECKS',(.01,.01,.01,.32)):
            task=asyncio.create_task(self.run_tool(tools.SWITCH,target='next'))
            await asyncio.wait_for(sent.wait(),3)
            state=(await request(self.app,'GET',PATH,headers=HEADERS)).json()
            self.assertEqual((state['phase'],state['switching'],state['playing']),('live',True,None))
            self.assertIsNone(self.room.capture('chat'))
            release.set()
            result=await task
        self.assertEqual((result['current'],result['play_status']),('346','PLAY'))
        self.assertEqual(self.writes(),[('control','346')])
        self.assertEqual(self.room.revision,revision)
        self.assertEqual(self.room.controller.session,'chat')
        self.assertEqual((await self.run_tool(tools.QUEUE,page=0))['current'],'346')
        self.assertTrue(any(op=='heartbeat' and q['song']=='346' for op,q in self.fake.calls))
        self.assertFalse(any(op=='end' for op,_ in self.fake.calls))
        self.assertNotIn('当前句',str(self.room.capture('chat')))

    async def test_unrelated_room_during_switch_clears_grant_without_rejoining(self):
        await self.begin()
        await self.run_tool()
        await self.run_tool(tools.QUEUE,page=0)
        original=self.fake.call
        async def changed(op,*args,**kw):
            result=await original(op,*args,**kw)
            if op=='control':
                self.fake.room='another-room'
            return result
        self.fake.call=changed
        result=await self.run_tool(tools.SWITCH,target='346')
        self.assertEqual(result['status'],'unconfirmed')
        self.assertEqual((self.room.phase,self.room.controller.session),('idle',''))
        self.assertEqual(self.writes(),[('control','346')])
        self.assertEqual([op for op,_ in self.fake.calls if op in ('end','join')],['join'])

    async def test_progress_without_sequence_allows_append_but_never_stale_skip(self):
        self.fake.song.update(seq=None)
        await self.begin()
        await self.run_tool()
        await self.run_tool(tools.SEARCH,keywords='模拟')
        await self.run_tool(tools.QUEUE,page=0)
        original=self.fake.call
        async def ticking(op,*args,**kw):
            if op=='playing':
                self.fake.song['ms']+=950
            return await original(op,*args,**kw)
        self.fake.call=ticking
        self.assertEqual((await self.run_tool(tools.SWITCH,target='next'))['status'],'changed')
        result=await self.run_tool(tools.ADD,song='347')
        self.assertTrue(result['executed'] and result['last_enqueue']['confirmed'])
        self.assertEqual(result['current'],'345')
        self.assertEqual(self.writes(),[('append','347')])

    async def test_revoked_permission_before_append_preserves_no_write(self):
        await self.begin()
        await self.run_tool()
        await self.run_tool(tools.SEARCH,keywords='模拟')
        await self.run_tool(tools.QUEUE,page=0)
        original=self.fake.call
        async def revoke(op,*args,**kw):
            if op=='playing':
                self.fake.song.update(seq=8,ms=17000)
                self.room.controller.select('')
            return await original(op,*args,**kw)
        self.fake.call=revoke
        result=await self.run_tool(tools.ADD,song='347')
        self.assertEqual((result['status'],result['reason'],result['executed']),('changed','permission_changed',False))
        self.assertEqual(result['last_enqueue']['state'],'not_sent')
        self.assertFalse(self.writes())

    async def test_unsent_and_uncertain_do_not_claim_success_or_retry(self):
        await self.begin()
        await self.run_tool()
        await self.run_tool(tools.SEARCH,keywords='模拟')
        await self.run_tool(tools.QUEUE,page=0)
        self.fake.with_queue(ids=['345','346','350'])
        stale=await self.run_tool(tools.ADD,song='347')
        self.assertEqual((stale['executed'],stale['last_enqueue']['state']),(False,'not_sent'))
        self.assertEqual((stale['reason'],stale['last_enqueue']['reason']),('queue_changed','queue_changed'))
        self.assertFalse(self.writes())
        await self.run_tool(tools.QUEUE,page=0)
        self.fake.ack=False
        with patch.object(music,'ADD_CHECKS',(0,0)):
            result=await self.run_tool(tools.ADD,song='347')
        self.assertEqual((result['status'],result['executed'],result['check_with']),('unconfirmed','unknown',tools.QUEUE))
        self.assertEqual(result['last_enqueue']['state'],'unconfirmed')
        self.assertFalse(result['last_enqueue']['confirmed'])
        again=await self.run_tool(tools.QUEUE,page=1)
        self.assertEqual(again['last_enqueue'],result['last_enqueue'])
        self.assertEqual((await self.run_tool(tools.ADD,song='347'))['status'],'unconfirmed')
        self.assertEqual(self.writes(),[('append','347')])

    async def test_no_external_selection_can_discover_search_append_and_pick(self):
        await self.begin()
        self.assertEqual(self.manager.store.read('chat')['plugin_ids'],[])
        self.assertIn('一起听',self.manager.turn_guide({'clientUserMessageId':'client'}))
        listing=await self.run_tool()
        self.assertEqual(listing['listening']['mode'],'room')
        self.assertTrue(set(tools.NAMES)<={d['name'] for d in listing['tools']})
        hits=await self.run_tool(tools.SEARCH,keywords='模拟')
        self.assertEqual(hits['results'][0]['id'],'347')
        self.assertEqual((await self.run_tool(tools.ADD,song='347'))['status'],'read_queue_first')
        page=await self.run_tool(tools.QUEUE,page=0)
        self.assertEqual([item['id'] for item in page['items']],['345','346'])
        added=await self.run_tool(tools.ADD,song='347')
        self.assertEqual((added['added'],added['current'],added['queue_size']),('347','345',3))
        self.assertEqual(self.writes(),[('append','347')])
        for target,current in [('347','347'),('next','345'),('previous','347')]:
            changed=await self.run_tool(tools.SWITCH,target=target)
            self.assertEqual(changed['current'],current)
        self.assertEqual(self.writes(),[('append','347'),('control','347'),('control','345'),('control','347')])
        self.assertEqual(self.manager.store.actions('chat')['actions'],[])
        with self.app.db() as conn:
            meta=conn.execute('SELECT meta FROM messages WHERE id=?',(self.mid,)).fetchone()[0]
            self.assertNotIn('listening_tools',json.loads(meta))
            self.assertNotIn('模拟曲 347',meta)
            self.assertNotIn('chosen-room',meta)

    async def test_bridge_works_without_relationship_or_external_context(self):
        with patch.object(native.mcp,'prepare',return_value=None):
            await self.begin()
        self.assertIsNone(self.manager.context)
        self.assertIn('一起听', self.manager.turn_guide({'clientUserMessageId':'client'}))
        async with self.room.lock:
            listing=await self.run_tool()
        self.assertEqual(listing['listening']['mode'],'room')
        self.assertEqual([d['name'] for d in listing['tools']],list(tools.NAMES))
        self.assertEqual((await self.run_tool(tools.QUEUE,page=0))['total'],2)
        self.assertEqual((await self.run_tool(tools.SWITCH,target='next'))['current'],'346')

    async def test_search_only_before_join_and_no_grants_across_room_start(self):
        await self.begin(live=False)
        self.assertEqual((await self.run_tool())['listening']['mode'],'search')
        self.assertEqual((await self.run_tool(tools.SEARCH,keywords='模拟'))['status'],'success')
        self.assertEqual((await self.run_tool(tools.QUEUE,page=0))['status'],'no_room')
        await self.join()
        self.assertEqual((await self.run_tool(tools.SEARCH,keywords='模拟'))['status'],'changed')
        self.assertFalse(self.writes())

    async def test_lyrics_sharing_is_not_control_and_late_enable_is_not_retroactive(self):
        await self.begin(grant=False)
        self.assertEqual((await self.run_tool())['listening']['mode'],'off')
        self.assertEqual((await self.run_tool(tools.SEARCH,keywords='模拟'))['status'],'off')
        await self.owner('codex',session='chat')
        self.assertEqual((await self.run_tool(tools.SEARCH,keywords='模拟'))['status'],'changed')
        self.assertFalse(any(op=='search' for op,q in self.fake.calls))
        await self.owner('codex',session='')
        self.assertEqual(self.room.session,'chat')
        self.assertIsNotNone(self.room.capture('chat'))

    async def test_revocation_while_rechecking_queue_aborts_before_write(self):
        await self.begin()
        await self.run_tool()
        await self.run_tool(tools.QUEUE,page=0)
        original=self.fake.call
        checked,release=asyncio.Event(),asyncio.Event()
        async def delay(op,*args,**kw):
            if op=='playing':
                checked.set()
                await release.wait()
            return await original(op,*args,**kw)
        self.fake.call=delay
        op=asyncio.create_task(self.run_tool(tools.SWITCH,target='next'))
        await asyncio.wait_for(checked.wait(),3)
        revoke=asyncio.create_task(self.owner('codex',session=''))
        for _ in range(40):
            if not self.room.controller.session:
                break
            await asyncio.sleep(.01)
        release.set()
        self.assertEqual((await op)['status'],'changed')
        await revoke
        self.assertFalse(self.writes())

    async def test_bad_scope_and_untrusted_arguments_never_reach_sdk(self):
        await self.begin()
        secret=self.app.API_LOOP_INTERNAL_TOKEN
        for headers in ({},HEADERS,{'X-Internal-Token':'invalid'}):
            res=await request(self.app,'POST',tools.ROUTE,headers=headers,json={})
            self.assertEqual(res.status_code,401)
        res=await request(self.app,'POST',tools.ROUTE,headers={'X-Internal-Token':secret},json={})
        self.assertEqual(res.json()['status'],'invalid')
        self.assertFalse((await self.manager.handle(self.params(tools.QUEUE,page=0)))['success'])
        await self.run_tool()
        await self.run_tool(tools.QUEUE,page=0)
        for name,args in [(tools.SEARCH,dict(keywords='模拟',cookie='x')),(tools.QUEUE,dict(page=True)),
                          (tools.ADD,dict(song='348')),(tools.SWITCH,dict(target='347')),
                          (tools.SWITCH,dict(target='next',room='another'))]:
            self.assertFalse((await self.run_tool(name,**args))['executed'])
        for key in tools.BINDING:
            wrong={**self.job,key:self.mid+1 if key=='canonical_message_id' else 'other'}
            result=await tools.invoke(wrong,'wrong',tools.SWITCH,{'target':'next'})
            self.assertEqual(result['status'],'inactive',key)
        self.assertFalse(self.writes())
        await self.owner('session',session='elsewhere')
        self.assertFalse(self.room.controller.session)
        self.assertEqual((await self.run_tool(tools.SWITCH,target='next'))['status'],'off')
        self.assertFalse(self.writes())

    async def test_expired_state_and_replayed_or_unconfirmed_commands(self):
        await self.begin()
        await self.run_tool()
        await self.run_tool(tools.QUEUE,page=0)
        self.fake.with_queue(ids=['345','346','348'])
        self.assertEqual((await self.run_tool(tools.SWITCH,target='next'))['status'],'changed')
        self.assertFalse(self.writes())
        await self.run_tool(tools.QUEUE,page=0)
        self.fake.ack=False
        result=await self.run_tool(tools.SWITCH,target='next')
        self.assertEqual(result,dict(status='unconfirmed',executed='unknown',retry=False))
        replay=await tools.invoke(self.job,'call-'+str(self.calls),tools.SWITCH,{'target':'next'})
        self.assertEqual(replay['status'],'replay')
        await self.run_tool(tools.SWITCH,target='next')
        self.assertEqual(self.writes(),[('control','346')])
        await self.owner('end')
        self.assertFalse(self.room.controller.session)

    async def test_private_deleted_and_unrelated_messages_cannot_drive_music(self):
        await self.begin()
        await self.run_tool()
        await self.run_tool(tools.QUEUE,page=0)
        with self.app.db() as conn:
            raw=json.loads(conn.execute('SELECT meta FROM messages WHERE id=?',(self.mid,)).fetchone()[0])
            for change in ({'private':True},{'whisper':True},{'channel':'telegram'},{'web_deleted':True},{'api_session':'other'}):
                conn.execute('UPDATE messages SET meta=? WHERE id=?',(json.dumps({**raw,**change}),self.mid))
                conn.commit()
                self.assertFalse(tools.trusted(self.app.DB_PATH,'chat',self.mid))
                self.assertEqual((await self.run_tool(tools.SWITCH,target='next'))['status'],'inactive')
        self.assertFalse(self.writes())
