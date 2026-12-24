"""Only fake NetEase accounts. No sockets, model calls or real QR logins."""
import asyncio
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi import FastAPI, HTTPException

from backend import web_listening as music, web_session_context as context, web_session_context_routes as routes
from backend.listening.playback import Playback, parse
from backend.tests._support import NoNetworkMixin, load_app, request

HEADERS = {'Authorization':'Bearer test-relay-secret'}
PATH = '/app/listening'
ACCOUNT = dict(id='202',name='模拟听友')
COOKIE = 'dummy-cookie-for-test'
SONG = dict(song='345',status='PLAY',ms=11500,seq=7,next='346')
TRACK = dict(title='测试曲',artist='乐团',duration=210000,
             lrc='[00:00.0]前一句\n[00:10.00]当前句\n[00:25.33]下一句\n[00:35.00]更多内容',
             trans='[00:10]Translation')


class FakeAdapter:
    def __init__(self):
        self.calls = []
        self.song = SONG.copy()
        self.room = ''
        self.invite = 'chosen-room'
        self.ack = True
        self.code = 803

    def with_queue(self,**changes):
        queue=dict(ids=['345','346'],mode='ORDER_LOOP',version=2,random=['346','345'],versions={'202':2})
        self.song['queue']={**queue,**changes}

    async def call(self, op, cookie=None, **q):
        self.calls.append((op,q))
        if op=='qr':
            return dict(key='private-qr-key',image='data:image/png;base64,AA==')
        if op=='check':
            return dict(code=self.code,account=ACCOUNT,cookie={'MUSIC_U':COOKIE})
        assert cookie=={'MUSIC_U':COOKIE}
        if op=='follows':
            return [dict(name='测试主号',id='301')]
        if op=='status':
            return dict(room=self.room)
        if op=='invite':
            assert q['peer']=='301'
            return dict(room=self.invite,ts=int(time.time()*1000))
        if op=='join':
            self.room=q['room']
        elif op=='playing':
            snap=dict(self.song)
            if 'queue' in snap:
                queue=snap['queue']
                ids=queue['ids']
                snap['next']=ids[(ids.index(snap['song'])+1)%len(ids)] if (
                    queue['mode']=='ORDER_LOOP' and len(ids)>1 and snap['song'] in ids) else ''
            return snap
        elif op in ('search','details'):
            ids=['347','346'] if op=='search' else list(reversed(q['ids']))
            return [dict(id=s,title='模拟曲 '+s,artist='测试乐团',album='样例专辑',
                         duration=90000,url='private') for s in ids]
        elif op=='append':
            if self.ack:
                self.song['queue']=dict(self.song['queue'],ids=[*q['ids'],q['target']],
                                        version=q['version'],versions={q['own']:q['version']})
        elif op=='heartbeat':
            assert q['room']==self.room
        elif op=='meta':
            return TRACK if q['song']=='345' else dict(TRACK,title='另一首',lrc='',trans='')
        elif op=='control':
            if self.ack:
                self.song.update(status='PAUSE' if q['command']=='PAUSE' else 'PLAY',
                                 ms=q['ms'],song=q['target'],seq=self.song['seq']+1)
        elif op=='end':
            self.room=''
        else:
            raise AssertionError(op)
        return {}

    async def close(self):
        pass


class Clock(unittest.TestCase):
    def test_seek_pause_no_rewind_missing_lyrics_offline(self):
        at=[100.]
        with patch('backend.listening.playback.time.monotonic',side_effect=lambda:at[0]):
            track=Playback()
            track.update(SONG)
            track.metadata(TRACK)
            self.assertEqual(track.capture()['line'],'当前句')
            self.assertEqual(track.capture()['translation'],'Translation')
            at[0]+=5
            track.update(SONG)
            self.assertEqual(track.position(),16500)
            self.assertFalse(track.update(dict(SONG,seq=6,ms=0)))
            self.assertEqual(track.position(),16500)
            track.update(dict(SONG,status='PAUSE',seq=8,ms=25600))
            at[0]+=4
            self.assertEqual(track.capture()['line'],'下一句')
            self.assertEqual(track.position(),25600)
            track.update(dict(SONG,seq=9,ms=1200))
            self.assertEqual(track.capture()['line'],'前一句')
            track.update(dict(SONG,seq=10,song='346'))
            self.assertIsNone(track.capture())
            track.metadata(dict(TRACK,lrc='',trans=''))
            self.assertNotIn('line',track.capture())
            at[0]+=13
            self.assertIsNone(track.capture())

    def test_lrc_empty_breaks_offsets_and_repeated_chorus(self):
        lines=parse('[offset:250]\n[00:00.50][01:02.5]repeat\n[01:04.125]\n[01:60]invalid')
        self.assertEqual(lines,{250:'repeat',62250:'repeat',63875:''})

    def test_reject_forged_context(self):
        value=dict(version=context.CURRENT_VERSION,revision=1,time=None,state=None,relationship=None)
        for bad in (None,dict(ms=12,title='t',artist='a',status='PLAY',cookie='private'),
                    dict(ms=10,title='z'*305,artist='aa',status='PLAY')):
            with self.assertRaises(context.ContextError):
                context.prompt_parts({context.META_KEY:dict(value,listening=bad)})


class Room(NoNetworkMixin,unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root=TemporaryDirectory()
        self.addCleanup(root.cleanup)
        def auth(req):
            if req.headers.get('authorization')!=HEADERS['Authorization']:
                raise HTTPException(401)
        self.fake=FakeAdapter()
        self.relay=SimpleNamespace(DB_PATH=Path(root.name)/'relay.db',app=FastAPI(),check_auth=auth)
        with patch.object(music,'Adapter',return_value=self.fake):
            self.listener=music.install_relay(self.relay)
        self.addAsyncCleanup(self.listener.close)

    async def call(self,op=None,status=200,**kw):
        if op:
            body={'op':op,'rev':self.listener.revision,**kw}
            r=await request(self.relay,'POST',PATH,headers=HEADERS,json=body)
        else:
            r=await request(self.relay,'GET',PATH,headers=HEADERS)
        self.assertEqual(r.status_code,status,r.text)
        self.assertIn('no-store',r.headers['cache-control'])
        for secret in (COOKIE,'private-qr-key','MUSIC_U','chosen-room'):
            self.assertNotIn(secret,r.text)
        return r.json()

    async def pair(self):
        flow=(await self.call('qr'))['flow']
        result=await self.call('check',flow=flow)
        self.assertEqual(result['candidate'],ACCOUNT)
        self.assertIsNone(music.load(self.relay.DB_PATH))
        await self.call('bind',flow=flow)
        self.assertEqual((await self.call())['account'],ACCOUNT)

    async def armed(self):
        await self.pair()
        await self.call('wait',session='example',peer='301')
        await asyncio.sleep(.04)
        self.assertEqual((await self.call())['phase'],'live')

    async def test_lookup_only_returns_metadata_and_never_shares_search_in_chat(self):
        await self.call('search',409,keywords='测试')
        await self.pair()
        for term in ('', ' ', 'x'*65, 'x\ny'):
            await self.call('search',400,keywords=term)
        await self.call('search',400,keywords='测试',cookie='external')
        result=await self.call('search',keywords='  测试三  ')
        self.assertEqual(result['results'][0],dict(id='347',title='模拟曲 347',artist='测试乐团',
                         album='样例专辑',duration=90000,queued=False))
        self.assertNotIn('private',str(result))
        self.assertEqual(self.fake.calls[-1],('search',dict(keywords='测试三')))
        self.assertNotIn('results',await self.call())
        await self.call('enqueue',409,song='347',frame='no-room')
        await self.call('unlink')
        self.assertFalse(self.listener.matches)

    async def open_queue(self,**changes):
        self.fake.with_queue(**changes)
        await self.armed()
        return (await self.call())['playing']

    async def test_queue_add_without_interrupt_and_one_write_on_double_click(self):
        playing=await self.open_queue()
        self.assertTrue(playing['can_previous'] and playing['can_add'])
        self.assertEqual(playing['queue_size'],2)
        result=await self.call('search',keywords='测试三')
        self.assertEqual([r['queued'] for r in result['results']],[False,True])
        self.assertNotIn('347',str(self.listener.capture('example')))
        frame=playing['frame']
        self.assertEqual((await self.call('enqueue',409,song='346',frame=frame))['error'],'duplicate')
        added=await self.call('enqueue',song='347',frame=frame)
        self.assertEqual(added['added'],'347')
        updated=added['playing']
        self.assertEqual(updated['song_id'],playing['song_id'])
        self.assertNotEqual(updated['frame'],frame)
        self.assertGreaterEqual(updated['ms'],playing['ms'])
        self.assertEqual(updated['queue_size'],3)
        self.assertNotEqual(updated['queue_revision'],playing['queue_revision'])
        self.assertEqual((await self.call('enqueue',409,song='347',frame=frame))['error'],'changed')
        self.assertEqual((await self.call('enqueue',409,song='347',frame=updated['frame']))['error'],'duplicate')
        writes=[q for op,q in self.fake.calls if op in ('append','control')]
        self.assertEqual(writes,[dict(room='chosen-room',own='202',target='347',ids=['345','346'],
                                      random=['346','345'],version=3)])

    async def test_second_observation_required_after_a_transient_update(self):
        playing=await self.open_queue()
        await self.call('search',keywords='临时')
        original=self.fake.call
        async def rollback(op,*args,**kwargs):
            result=await original(op,*args,**kwargs)
            if op=='playing' and '347' in result['queue']['ids']:
                self.fake.with_queue(version=4)
            return result
        self.fake.call=rollback
        with patch.object(music,'ADD_CHECKS',(.01,1.05)):
            await self.call('enqueue',409,song='347',frame=playing['frame'])
        status=await self.call()
        self.assertEqual(status['playing']['queue_size'],2)
        self.assertEqual(status['last_enqueue']['state'],'missing')
        self.assertFalse(status['last_enqueue']['confirmed'])
        self.assertEqual([op for op,q in self.fake.calls if op in ('append','control')],['append'])

    async def test_slow_sync_after_lost_reply_observed_without_resending(self):
        playing=await self.open_queue()
        await self.call('search',keywords='模拟')
        original=self.fake.call
        self.fake.ack=False
        async def late(op,*args,**kwargs):
            result=await original(op,*args,**kwargs)
            if op=='append':
                asyncio.get_running_loop().call_later(2.3, lambda:
                    self.fake.with_queue(ids=['345','346','347'],version=3))
                raise music.ListenError('network',502)
            return result
        self.fake.call=late
        added=await self.call('enqueue',song='347',frame=playing['frame'])
        self.assertEqual(added['playing']['song_id'],'345')
        self.assertEqual(added['last_enqueue']['by'],'user')
        self.assertTrue(added['last_enqueue']['confirmed'])
        self.assertEqual([op for op,q in self.fake.calls if op in ('append','control')],['append'])
        self.listener.problem='sync'
        self.assertFalse((await self.call())['last_enqueue']['confirmed'])

    async def test_previous_next_and_pick_only_queue_members(self):
        first=await self.open_queue(ids=['345','346','348'])
        frame=first['frame']
        await self.call('jump',409,song='347',frame=frame)
        await self.call('jump',409,song='345',frame=frame)
        await self.call('jump',400,song='346,348',frame=frame)
        for op,target in [('previous','348'),('next','345'),('jump','346')]:
            payload={'song':target} if op=='jump' else {}
            playing=(await self.call(op,frame=frame,**payload))['playing']
            self.assertEqual(playing['song_id'],target)
            self.assertEqual(playing['queue_revision'],first['queue_revision'])
            frame=playing['frame']
        self.assertEqual([(q['command'],q['target'],q['ms']) for op,q in self.fake.calls if op=='control'],
                         [('GOTO','348',0),('GOTO','345',0),('GOTO','346',0)])

    async def test_read_queue_in_server_order_paginated_at_current_song(self):
        ids=list(map(str,range(320,346)))+['346']
        frame=(await self.open_queue(ids=ids))['frame']
        for offset,start in [('current',20),('0',0),('20',20)]:
            page=(await self.call('queue',frame=frame,offset=offset))['queue']
            self.assertEqual((page['offset'],page['total']),(start,len(ids)))
            self.assertEqual([r['id'] for r in page['items']],ids[start:start+20])
            self.assertNotIn('versions',str(page))
        for offset in ['1','40']:
            await self.call('queue',409,frame=frame,offset=offset)
        for offset in ['-1','1.0','10000']:
            await self.call('queue',400,frame=frame,offset=offset)
        self.assertEqual(len([op for op,q in self.fake.calls if op=='details']),3)

    async def test_append_retains_latest_track_and_pause_while_queue_is_unchanged(self):
        frame=(await self.open_queue())['frame']
        await self.call('search',keywords='模拟')
        self.fake.song.update(seq=8,song='346',ms=0)
        await self.listener.refresh()
        self.fake.song.update(seq=9,status='PAUSE',ms=1540)
        result=await self.call('enqueue',frame=frame,song='347')
        self.assertEqual((result['playing']['song_id'],result['playing']['status']),('346','PAUSE'))
        self.assertTrue(result['last_enqueue']['confirmed'])
        self.assertEqual([op for op,_ in self.fake.calls if op in ('control','append')],['append'])

    async def test_prior_append_frames_expire_on_reorder_undo_and_mode_or_version_change(self):
        ids=['345','346','348','349']
        frame=(await self.open_queue(ids=ids))['frame']
        await self.call('search',keywords='模拟')
        for change in [dict(ids=['345','346','349','348']),dict(mode='SHUFFLE'),
                       dict(version=3),dict(random=['345','346']),dict(versions={'202':2,'301':1})]:
            self.fake.song['seq']+=1
            await self.listener.refresh()
            self.fake.with_queue(**{'ids':ids,**change})
            await self.listener.refresh()
            self.fake.with_queue(ids=ids)
            await self.call('enqueue',409,frame=frame,song='347')
            self.assertEqual((await self.call())['last_enqueue']['reason'],'queue_changed')
            frame=self.listener.track.frame
        await self.call('enqueue',409,frame='unknown',song='347')
        self.assertFalse(any(op in ('append','control') for op,q in self.fake.calls))

    async def test_stale_room_or_remote_change_without_song_change_blocks_writes(self):
        frame=(await self.open_queue())['frame']
        await self.call('search',keywords='测试')
        self.fake.room='other'
        await self.call('enqueue',409,frame=frame,song='347')
        self.assertEqual((await self.call())['last_enqueue']['reason'],'room_changed')
        self.fake.room='chosen-room'
        self.fake.with_queue(versions={'202':2,'301':10})
        await self.call('enqueue',409,frame=frame,song='347')
        self.assertNotEqual(frame,self.listener.track.frame)
        frame=self.listener.track.frame
        self.fake.with_queue(ids=['345','346','348'],versions={'202':2,'301':10})
        await self.call('previous',409,frame=frame)
        await self.call('enqueue',409,frame=frame,song='347')
        self.assertFalse(any(op in ('append','control') for op,q in self.fake.calls))

    async def test_no_mutation_for_expired_results_unknown_version_or_shuffle(self):
        first=await self.open_queue(version=None)
        self.assertFalse(first['can_add'])
        frame=first['frame']
        await self.call('search',keywords='测试')
        for song in ('347','999'):
            await self.call('enqueue',409,frame=frame,song=song)
        self.fake.with_queue(mode='SHUFFLE')
        await self.listener.refresh()
        state=(await self.call())['playing']
        self.assertFalse(state['can_previous'] or state['can_next'] or state['can_add'])
        frame=state['frame']
        await self.call('previous',409,frame=frame)
        await self.call('enqueue',409,frame=frame,song='347')
        self.listener.matches['347']=time.monotonic()-1
        result=await self.call('enqueue',409,frame=frame,song='347')
        self.assertEqual(result['error'],'search_again')
        self.assertFalse(any(op in ('append','control') for op,q in self.fake.calls))

    async def test_no_false_success_or_repost_when_append_not_confirmed(self):
        frame=(await self.open_queue())['frame']
        await self.call('search',keywords='测试')
        self.fake.ack=False
        result=await self.call('enqueue',409,frame=frame,song='347')
        self.assertEqual(result['error'],'unconfirmed')
        self.assertEqual([op for op,q in self.fake.calls if op=='append'],['append'])

    async def test_default_off_bearer_only_and_strict_fields(self):
        for url in (PATH,PATH+'?token=test-relay-secret'):
            r=await request(self.relay,'GET',url)
            self.assertEqual(r.status_code,401)
        r=await request(self.relay,'GET',PATH+'?token=not-used',headers=HEADERS)
        self.assertEqual(r.status_code,400)
        self.assertIsNone((await self.call())['account'])
        await self.call('qr',400,cookie='no')
        await self.call('raw',400)
        await self.call('qr',409,rev='stale')
        self.assertFalse(self.fake.calls)

    async def test_expiry_scan_confirm_restart_unlink(self):
        flow=(await self.call('qr'))['flow']
        self.fake.code=801
        self.assertFalse((await self.call('check',flow=flow))['scanned'])
        await self.call('bind',409,flow=flow)
        self.fake.code=802
        self.assertTrue((await self.call('check',flow=flow))['scanned'])
        self.fake.code=800
        await self.call('check',409,flow=flow)
        self.fake.code=803
        await self.pair()
        await self.call('bind',409,flow=flow)
        self.assertNotIn(COOKIE.encode(),self.relay.DB_PATH.read_bytes())
        another=music.Listener(self.relay.DB_PATH,self.fake)
        await another.init()
        self.assertEqual(another.public()['account'],ACCOUNT)
        self.assertEqual(another.phase,'idle')
        self.assertNotIn('invite',[v[0] for v in self.fake.calls])
        await self.call('unlink')
        self.assertIsNone(music.load(self.relay.DB_PATH))
        self.assertIsNone(self.listener.capture('example'))

    async def test_do_not_join_unselected_room_or_self(self):
        await self.pair()
        self.assertEqual((await self.call('follows'))['follows'][0]['id'],'301')
        await self.call('wait',400,session='x',peer='202')
        await self.call('wait',400,session='x',peer='empty')
        self.fake.room='different'
        await self.call('wait',409,session='x',peer='301')
        self.assertFalse([v for v in self.fake.calls if v[0]=='join'])

    async def test_stop_or_timeout_does_not_keep_polling(self):
        await self.pair()
        self.fake.invite=''
        await self.call('wait',session='',peer='301')
        self.assertEqual((await self.call('stop'))['phase'],'idle')
        await self.call('wait',session='',peer='301')
        self.listener.deadline=time.monotonic()-1
        await self.listener.poll()
        self.assertEqual(self.listener.problem,'elapsed')
        self.assertEqual(self.listener.phase,'idle')

    async def test_transient_room_absence_preserves_grant_but_confirmed_end_clears_it(self):
        await self.open_queue()
        await self.call('codex',session='example')
        revision=self.listener.revision
        async with self.listener.lock:
            for _ in range(2):
                self.fake.room=''
                await self.listener.poll()
                pending=await self.call()
                self.assertTrue(pending['checking_room'])
                self.assertEqual((pending['phase'],pending['codex_session'],pending['playing']),('live','example',None))
                self.assertIsNone(self.listener.capture('example'))
            self.fake.room='chosen-room'
            await self.listener.poll()
            live=await self.call()
            self.assertEqual((live['phase'],live['rev'],live['playing']['song_id']),('live',revision,'345'))
            self.assertFalse(live['checking_room'])
            self.fake.room=''
            for _ in range(music.ROOM_ABSENCES):
                await self.listener.poll()
        self.assertEqual((self.listener.phase,self.listener.problem),('idle','ended'))
        self.assertFalse(self.listener.controller.session)
        self.assertEqual([op for op,_ in self.fake.calls if op in ('end','join')],['join'])

    async def test_switch_never_accepts_single_conflicting_snapshot_or_replays_command(self):
        first=await self.open_queue()
        original=self.fake.call
        async def stale(op,*args,**kw):
            result=await original(op,*args,**kw)
            if op=='control':
                self.fake.song.update(seq=7)
            return result
        self.fake.call=stale
        with patch.object(music,'SWITCH_CHECKS',(.01,)):
            await self.call('next',409,frame=first['frame'])
        self.assertTrue(self.listener.public()['switching'])
        self.assertIsNone(self.listener.capture('example'))
        self.assertEqual(self.listener.track.song,'345')
        await asyncio.sleep(.3)
        async with self.listener.lock:
            await self.listener.poll()
        self.assertEqual(self.listener.public()['playing']['song_id'],'346')
        self.assertFalse(self.listener.public()['switching'])
        self.assertEqual([op for op,_ in self.fake.calls if op in ('control','join','end')],['join','control'])

    async def test_metadata_timeout_after_paused_switch_does_not_drop_room(self):
        first=await self.open_queue()
        original=self.fake.call
        async def paused(op,*args,**kw):
            if op=='meta':
                raise music.ListenError('network',502)
            result=await original(op,*args,**kw)
            if op=='control':
                self.fake.song.update(status='PAUSE')
            return result
        self.fake.call=paused
        result=await self.call('next',frame=first['frame'])
        self.assertEqual(result['playing']['status'],'PAUSE')
        async with self.listener.lock:
            await self.listener.poll()
        state=self.listener.public()
        self.assertEqual((state['phase'],state['issue'],state['playing']['song_id']),('live','','346'))
        self.assertFalse(state['playing']['lyric'])
        self.assertIsNone(self.listener.capture('example'))

    async def test_receipts_and_no_cross_window_lyrics(self):
        await self.armed()
        self.assertIsNone(self.listener.capture('elsewhere'))
        self.assertEqual(self.listener.capture('example')['line'],'当前句')
        await self.call('session',session='other')
        self.assertIsNone(self.listener.capture('example'))
        self.assertIsNotNone(self.listener.capture('other'))
        old=self.listener.track.frame
        paused=await self.call('pause',frame=old)
        self.assertEqual(paused['playing']['status'],'PAUSE')
        await self.call('resume',409,frame=old)
        await self.call('resume',frame=self.listener.track.frame)
        await self.call('next',frame=self.listener.track.frame)
        self.assertIsNone(self.listener.capture('other'))
        await self.listener.poll()
        self.assertEqual(self.listener.capture('other')['title'],'另一首')
        self.assertNotIn('line',self.listener.capture('other'))
        await self.call('end')
        self.assertIsNone(self.listener.capture('other'))
        self.assertEqual(self.listener.phase,'idle')
        self.assertEqual([op for op,q in self.fake.calls].count('join'),1)

    async def test_no_success_on_unconfirmed_command(self):
        await self.armed()
        self.fake.ack=False
        out=await self.call('pause',409,frame=self.listener.track.frame)
        self.assertEqual(out['error'],'unconfirmed')
        self.assertIsNone(self.listener.capture('example'))
        self.assertEqual(sum(op=='control' for op,q in self.fake.calls),1)
        self.fake.room='unrelated'
        await self.listener.poll()
        self.assertEqual(self.listener.phase,'idle')
        self.assertFalse(any(op=='end' for op,q in self.fake.calls))

    async def test_qr_cancel_or_expiry_invalidates_old_confirmation(self):
        for scanned in (False,True):
            flow=(await self.call('qr'))['flow']
            if scanned:
                await self.call('check',flow=flow)
            await self.call('cancel',flow=flow)
            self.assertIsNone(self.listener.pending)
            await self.call('check',409,flow=flow)
            await self.call('bind',409,flow=flow)
        flow=(await self.call('qr'))['flow']
        self.fake.code=800
        await self.call('check',409,flow=flow)
        self.assertIsNone(self.listener.pending)
        self.assertIsNone(music.load(self.relay.DB_PATH))

    async def test_stop_while_invitation_read_is_inflight(self):
        await self.pair()
        started,blocked = asyncio.Event(),asyncio.Event()
        original=self.fake.call
        async def hold(op,*args,**kw):
            if op=='invite':
                started.set()
                await blocked.wait()
            return await original(op,*args,**kw)
        self.fake.call=hold
        await self.call('wait',session='',peer='301')
        await asyncio.wait_for(started.wait(),1)
        await asyncio.wait_for(self.call('stop'),1)
        blocked.set()
        self.assertEqual(self.listener.phase,'idle')
        self.assertNotIn('join',[op for op,_ in self.fake.calls])

    async def test_no_replay_or_late_accept_after_slow_status(self):
        await self.pair()
        self.listener.phase='waiting'
        self.listener.peer='301'
        self.listener.since=int(time.time()*1000)+60000
        self.listener.deadline=time.monotonic()+30
        await self.listener.poll()
        self.assertFalse(self.fake.room)
        self.listener.since=0
        original=self.fake.call
        async def delayed(op,*args,**kw):
            if op=='status':
                self.listener.deadline=time.monotonic()-1
            return await original(op,*args,**kw)
        self.fake.call=delayed
        await self.listener.poll()
        self.assertEqual(self.listener.problem,'elapsed')
        self.assertFalse(self.fake.room)

    async def test_unlink_disk_failure_never_leaves_a_cancelled_wait_active(self):
        await self.pair()
        self.fake.invite=''
        await self.call('wait',session='example',peer='301')
        prior = self.listener.revision
        with patch.object(music,'store',side_effect=sqlite3.OperationalError('test only')):
            self.assertEqual((await self.call('unlink',503))['error'],'storage')
        self.assertIsNone(self.listener.task)
        self.assertEqual(self.listener.phase,'idle')
        self.assertEqual(self.listener.session,'')
        await self.call('session',409,rev=prior,session='elsewhere')
        self.assertEqual((await self.call())['account'],ACCOUNT)
        await self.call('unlink')
        self.assertIsNone(music.load(self.relay.DB_PATH))

    async def test_unknown_join_result_reconciles_without_repeating_write(self):
        await self.pair()
        original=self.fake.call
        async def missing_ack(op,*args,**kw):
            response=await original(op,*args,**kw)
            if op=='join':
                raise music.ListenError('network')
            return response
        self.fake.call=missing_ack
        await self.call('wait',session='example',peer='301')
        await asyncio.sleep(.04)
        self.assertEqual(self.listener.phase,'joining')
        await self.listener.poll()
        self.assertEqual(self.listener.phase,'live')
        self.assertEqual([x for x,_ in self.fake.calls].count('join'),1)

    async def test_two_devices_and_stale_playlist_action(self):
        await self.armed()
        old=self.listener.revision
        frame=self.listener.track.frame
        await self.call('session',session='b')
        await self.call('end',409,rev=old)
        self.fake.song['next']='500'
        await self.call('next',409,frame=frame)
        self.assertNotIn('control',[op for op,_ in self.fake.calls])
        self.assertEqual(self.listener.room,'chosen-room')
        await self.call('unlink')
        self.assertFalse(self.listener.account)
        self.assertIsNone(self.listener.capture('b'))
        self.assertNotIn('end',[op for op,_ in self.fake.calls])

    async def test_reject_duplicate_auth_and_fields_limit_response(self):
        r=await request(self.relay,'GET',PATH,headers=list(HEADERS.items())*2)
        self.assertEqual(r.status_code,401)
        self.assertIn('no-store',r.headers['cache-control'])
        for raw,status in [(b'{"op":"qr","op":"wait"}',400),(b' '*17000,413)]:
            r=await request(self.relay,'POST',PATH,headers={**HEADERS,'content-type':'application/json'},content=raw)
            self.assertEqual(r.status_code,status)
            self.assertNotIn('private',r.text)
        self.assertFalse(self.fake.calls)


class Generation(NoNetworkMixin,unittest.IsolatedAsyncioTestCase):
    async def test_web_turn_only_private_filter_history_redaction_api_and_codex(self):
        from backend import api_web_generation_relay
        root=TemporaryDirectory()
        self.addCleanup(root.cleanup)
        app=load_app(root.name,telegram=False,brain='loop')
        api_web_generation_relay.install(app)
        sdk=FakeAdapter()
        listener=music.Listener(app.DB_PATH,sdk)
        self.addAsyncCleanup(listener.close)
        with patch.object(music,'Listener',return_value=listener):
            routes.install_relay(app)
        app.loop_json=lambda path:{'sessions':[dict(id=s,provider=s) for s in ('api','codex')]}
        async def local_only(msg):
            pass
        app.forward_to_loop=local_only
        listener.phase='live'
        listener.track.update(SONG)
        listener.track.metadata(TRACK)
        from backend.api_web_generation import input_messages
        from backend.codex_generation_images import load_image_web_message
        legacy=SimpleNamespace(RELAY_DB=app.DB_PATH,build_ingest_messages=lambda text,**kw:[
            {'role':'system','content':'local'}, {'role':'user','content':text}])
        frozen=[]
        for sid in ('api','codex'):
            for share in (False,True):
                listener.session=sid if share else 'unrelated'
                r=await request(app,'POST','/app/send',headers=HEADERS,json={'text':'听到了吗','session_id':sid})
                self.assertEqual(r.status_code,200,r.text)
                with app.db() as db:
                    raw=db.execute('SELECT meta FROM messages WHERE id=?',(r.json()['id'],)).fetchone()[0]
                    fixed,tail=context.prompt_parts(json.loads(raw),db)
                    self.assertNotIn('当前句',fixed)
                    self.assertEqual('当前句' in tail,share)
                    self.assertNotIn('更多内容',tail)
                    if share:
                        frozen.append(raw)
                    if sid=='api':
                        db.execute("UPDATE api_web_generations SET status='completed'")
                        db.commit()
                mid=r.json()['id']
                if sid=='api':
                    body=json.dumps(input_messages(legacy,sid,mid,'听到了吗'),ensure_ascii=False)
                else:
                    body=load_image_web_message(app.DB_PATH,canonical_message_id=mid,api_session=sid,
                        upload_dir=Path(root.name),expected_text='听到了吗',include_context=True)
                self.assertEqual('当前句' in body,share)
                self.assertNotIn('更多内容',body)
                self.assertNotIn(COOKIE,body)
            history=await request(app,'GET','/app/history?session_id='+sid,headers=HEADERS)
            self.assertEqual(history.status_code,200)
            self.assertNotIn('当前句',history.text)
            self.assertNotIn('"listening"',history.text)
        listener.reset()
        for raw in frozen:
            self.assertIn('当前句', context.prompt(json.loads(raw),app.DB_PATH))
        self.assertFalse(sdk.calls)

    async def test_private_and_other_sources_never_get_a_snapshot(self):
        received=[]
        async def dispatch(text,**kw):
            received.append(kw['extra_meta'])
        with TemporaryDirectory() as root:
            relay=load_app(root,telegram=False,brain='loop')
            relay.dispatch_human_message=dispatch
            listener=music.Listener(relay.DB_PATH,FakeAdapter())
            with patch.object(music,'Listener',return_value=listener):
                routes.install_relay(relay)
            listener.phase='live'
            listener.session='here'
            listener.track.update(SONG)
            listener.track.metadata(TRACK)
            for attrs in ({'private':True},{'whisper':True},{'source':'outside'},{'channel':'telegram'}):
                await relay.dispatch_human_message('hi',api_session='here',
                    extra_meta={'channel':'web','source':'relay',**attrs})
                self.assertNotIn('listening',received[-1].get(context.META_KEY,{}))
            await listener.close()
