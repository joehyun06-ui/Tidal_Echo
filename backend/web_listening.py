"""A single, owner-armed NetEase room for the single-owner Web relay."""
import asyncio
from contextlib import asynccontextmanager, closing
import json
import re
import secrets
import sqlite3
import time

from cryptography.fernet import InvalidToken
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from .listening import codex as music_tools
from .listening.playback import Playback, clean
from .listening.receipt import EnqueueReceipt
from .listening.sdk import Adapter, ListenError, require
from .web_mcp_chat_routes import ID
from .web_mcp_credentials import cipher
from .web_mcp_settings import SettingsError
from .web_relationship_routes import body_of
from .web_session_context import ContextError

HEADERS = {'Cache-Control':'private, no-store, no-transform',
           'X-Content-Type-Options':'nosniff', 'Referrer-Policy':'no-referrer'}
UID = re.compile(r'[1-9][0-9]{0,19}')
WAIT = 600
POLL = 3
SWITCH_CHECKS = (.3, .65, 1.1, 1.5, 1.7)
ROOM_ABSENCES = 3
# Read only after a single write. Leave room for propagation and a second observation.
ADD_CHECKS = (.35, 1.1, 1.4, 1.7, 1.8, 1.65)


def load(path):
    with closing(sqlite3.connect(path, timeout=3)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_listening'").fetchone():
            return None
        row = db.execute('SELECT sealed FROM web_listening WHERE id=1').fetchone()
    if row:
        return json.loads(cipher(str(path)+'.listening').decrypt(row[0]))


def store(path, value):
    sealed = None
    if value:
        sealed = cipher(str(path)+'.listening', create=True).encrypt(json.dumps(value).encode())
    with closing(sqlite3.connect(path, timeout=3)) as db, db:
        db.execute('CREATE TABLE IF NOT EXISTS web_listening (id INTEGER PRIMARY KEY CHECK(id=1), sealed BLOB NOT NULL)')
        if sealed:
            db.execute('INSERT OR REPLACE INTO web_listening VALUES(1,?)', (sealed,))
        else:
            db.execute('DELETE FROM web_listening WHERE id=1')


def nonce():
    return secrets.token_hex(12)


def validate(data):
    fields = {
        'qr':set(), 'check':{'flow'}, 'bind':{'flow'}, 'cancel':{'flow'}, 'unlink':set(),
        'follows':set(), 'wait':{'peer','session'}, 'stop':set(), 'session':{'session'}, 'codex':{'session'},
        'pause':{'frame'}, 'resume':{'frame'}, 'next':{'frame'}, 'previous':{'frame'}, 'end':set(),
        'search':{'keywords'}, 'queue':{'frame','offset'},
        'enqueue':{'frame','song'}, 'jump':{'frame','song'},
    }
    require(isinstance(data, dict) and all(isinstance(v,str) and len(v)<=160 for v in data.values()))
    op = data.get('op')
    require(op in fields and set(data)==fields[op] | {'op','rev'})
    if data.get('session'):
        require(ID.fullmatch(data['session']))
    if op=='wait':
        require(UID.fullmatch(data['peer']), 'peer')
    if op=='search':
        require(0 < len(data['keywords']) <= 64 and data['keywords'].strip()
                and all(c.isprintable() or c == '　' for c in data['keywords']))
    if op=='queue':
        require(re.fullmatch(r'current|0|[1-9][0-9]{0,3}',data['offset']))
    if op in ('enqueue','jump'):
        require(UID.fullmatch(data['song']))
    return op


def labels(rows):
    # Keep only display metadata at the HTTP boundary, including on SDK upgrades.
    result = {}
    for row in rows[:20]:
        song = row['id']
        if not UID.fullmatch(song) or not row['title']:
            continue
        result[song] = dict(id=song, title=clean(row['title'],96), artist=clean(row.get('artist'),96),
                            album=clean(row.get('album'),96), duration=max(0,min(86400000,int(row.get('duration',0)))))
    return result


class Listener:
    def __init__(self, path, sdk=None):
        self.path = path
        self.sdk = sdk or Adapter()
        self.lock = asyncio.Lock()
        self.initialized = False
        self.account = self.pending = self.task = self.expiry = None
        self.phase = 'idle'
        self.revision = nonce()
        self.peer = self.session = self.room = self.problem = ''
        self.track = Playback()
        self.last_beat = None
        self.since = self.deadline = 0
        self.control_seq = 0
        self.matches = {}
        self.titles = {}
        self.receipt = None
        self.controller = music_tools.Controller(self)
        self.join_check = 0
        self.room_absences = 0
        self.checking_room = False
        self.clear_switch()

    async def init(self):
        if not self.initialized:
            async with self.lock:
                if not self.initialized:
                    self.account = await asyncio.to_thread(load, self.path)
                    self.initialized = True

    def public(self):
        result = dict(ok=True, version=1, rev=self.revision, phase=self.phase,
                      account=self.account['account'] if self.account else None,
                      peer=self.account.get('peer','') if self.account else '',
                      issue=self.problem, session=self.session, codex_session=self.controller.session, playing=None)
        if self.phase=='waiting':
            result['remaining'] = max(0, int(self.deadline-time.monotonic()))
        if self.phase=='live':
            result['playing'] = self.track.public() if not self.problem else None
            result['last_enqueue'] = self.last_enqueue()
            result['switching'] = bool(self.switch_target)
            result['checking_room'] = self.checking_room
            if not self.track.fresh() and not self.problem:
                result['issue']='sync'
        return result

    def last_enqueue(self):
        if self.receipt and self.phase=='live':
            return self.receipt.public(self.track,not self.problem)

    def capture(self, sid):
        # Synchronous, never waits for network or reads secrets during a message send.
        if sid and sid==self.session and self.phase=='live' and not self.problem:
            return self.track.capture()

    def forget_qr(self):
        self.pending = None
        if self.expiry:
            self.expiry.cancel()
            self.expiry = None

    async def login(self, op, body):
        require(not self.account and self.phase=='idle', 'changed',409)
        if op=='qr':
            self.forget_qr()
            raw = await self.sdk.call('qr')
            self.pending = dict(flow=nonce(),key=raw['key'],until=time.monotonic()+180)
            self.expiry = asyncio.get_running_loop().call_later(180,self.forget_qr)
            return dict(flow=self.pending['flow'], image=raw['image'])
        pending = self.pending
        require(pending and body['flow']==pending['flow'] and time.monotonic()<pending['until'],
                'qr_expired',409)
        if op=='cancel':
            self.forget_qr()
            return {}
        if op=='check':
            if 'identity' not in pending:
                raw = await self.sdk.call('check',key=pending['key'])
                require(self.pending is pending and time.monotonic()<pending['until'],'qr_expired',409)
                if raw['code']==800:
                    self.forget_qr()
                    raise ListenError('qr_expired',409)
                require(raw['code'] in (801,802,803), 'network',502)
                if raw['code']!=803:
                    return dict(scanned=raw['code']==802)
                pending['identity'] = dict(cookie=raw['cookie'],account=raw['account'])
            return dict(candidate=pending['identity']['account'])
        require('identity' in pending,'qr_expired',409)
        await asyncio.to_thread(store, self.path, pending['identity'])
        self.account = pending['identity']
        self.forget_qr()
        self.revision = nonce()
        self.problem = ''
        return {}

    async def call(self, op, **args):
        return await self.sdk.call(op,self.account['cookie'],**args)

    def reset(self, problem=''):
        if self.task and self.task is not asyncio.current_task():
            self.task.cancel()
        self.task = None
        self.phase, self.room, self.peer, self.session = 'idle','','',''
        self.track, self.last_beat, self.problem = Playback(),None,problem
        self.room_absences = 0
        self.checking_room = False
        self.clear_switch()
        self.matches.clear()
        self.titles.clear()
        self.receipt = None
        self.controller.select('')
        self.control_seq = 0
        self.revision = nonce()

    async def start(self, peer, sid):
        require(self.phase=='idle','changed',409)
        require(peer!=self.account['account']['id'],'same_account')
        require(not (await self.call('status'))['room'], 'other_room',409)
        account = dict(self.account,peer=peer)
        await asyncio.to_thread(store,self.path,account)
        self.account, self.peer, self.session = account,peer,sid
        if sid!=self.controller.session:
            self.controller.select('')
        self.phase, self.problem = 'waiting',''
        self.deadline, self.since = time.monotonic()+WAIT, int(time.time()*1000)
        self.revision = nonce()
        self.task = asyncio.create_task(self.run())

    def clear_switch(self):
        self.switch_target = ''
        self.switch_candidate = None
        self.switch_until = 0

    def same_room(self, remote, *, poll=False):
        # Only normal, spaced polls count as evidence of room termination.
        # Rapid control confirmations must never consume the grace period.
        if remote==self.room:
            self.room_absences = 0
            self.checking_room = False
            return True
        if remote and remote!='?':
            self.reset('other_room')
            return False
        self.problem = 'sync'
        self.checking_room = True
        self.switch_candidate = None
        if remote=='?':
            self.room_absences = 0
            raise ListenError('sync',409)
        if poll:
            self.room_absences += 1
            if self.room_absences >= ROOM_ABSENCES:
                self.reset('ended')
        return False

    async def heartbeat(self):
        track = self.track
        if self.last_beat is None or time.monotonic()-self.last_beat >= 10:
            await self.call('heartbeat',room=self.room,song=track.song,status=track.status,ms=track.position())
            self.last_beat=time.monotonic()

    async def poll(self):
        if self.phase=='waiting':
            if time.monotonic() >= self.deadline:
                self.reset('elapsed')
                return
            invite = await self.call('invite',peer=self.peer,own=self.account['account']['id'],since=self.since)
            if self.phase!='waiting' or not invite.get('room') or invite.get('ts',0)<self.since:
                return
            current = (await self.call('status'))['room']
            if self.phase!='waiting':
                return
            if current:
                self.reset('other_room')
                return
            if time.monotonic() >= self.deadline:
                self.reset('elapsed')
                return
            # After an uncertain response, only observe status. Never submit the same invite twice.
            self.room, self.phase = invite['room'],'joining'
            self.revision, self.join_check = nonce(), time.monotonic()+25
            await self.call('join', room=self.room, peer=self.peer)
        room = (await self.call('status'))['room']
        if self.phase=='live':
            if not self.same_room(room,poll=True):
                return
        elif room!=self.room:
            if room and room!='?':
                self.reset('other_room')
            elif time.monotonic()>self.join_check:
                self.reset('join_failed')
            return
        else:
            self.phase, self.revision = 'live', nonce()
        await self.refresh()
        track = self.track
        await self.heartbeat()
        self.problem = ''
        if track.song and (track.metadata_at is None or
                (not track.title or not track.lines) and time.monotonic()-track.metadata_at > 60):
            try:
                track.metadata(await self.call('meta',song=track.song))
            except ListenError as error:
                # A title or lyric timeout is not a failed room poll.
                if error.code not in ('network','limited','sync'):
                    raise
                track.metadata_at = time.monotonic()

    async def refresh(self):
        fresh = await self.call('playing',room=self.room,own=self.account['account']['id'])
        now = time.monotonic()
        if self.switch_target and now>self.switch_until:
            self.clear_switch()
        target = self.switch_target
        previous = self.track.song
        if target and (fresh['song']!=target or fresh['status'] not in ('PLAY','PAUSE')):
            # Never expose a stale command or an empty in-between frame as a
            # completed transfer. Polls after a timeout still read the room.
            self.switch_candidate = None
            raise ListenError('sync',409)
        if not self.track.update(fresh):
            # Some transitions reuse the command sequence. Only the exact
            # requested song, confirmed twice in the same room and playlist,
            # can start a new playback clock. Never rewind a normal poll.
            queue = fresh.get('queue')
            require(target and target!=previous and queue and target in queue['ids'],'sync',409)
            candidate = self.switch_candidate
            observed = (queue,fresh['status'],fresh['seq'])
            if not candidate or candidate[0]!=observed or now-candidate[1]>6:
                self.switch_candidate = (observed,now)
                raise ListenError('sync',409)
            require(now-candidate[1]>=.25,'sync',409)
            track = Playback()
            require(track.update(fresh),'sync',409)
            self.track = track
        if target:
            self.clear_switch()
        if self.track.song!=previous:
            self.last_beat = None
            if self.track.song in self.titles:
                self.track.title,self.track.artist = self.titles[self.track.song]
        if self.receipt:
            self.receipt.observe(self.track)

    async def run(self):
        failures = 0
        while self.phase!='idle':
            async with self.lock:
                if self.task is not asyncio.current_task():
                    return
                try:
                    await self.poll()
                    failures = 0
                    if self.phase!='idle' and not self.checking_room:
                        self.problem = ''
                except Exception as exc:
                    failures += 1
                    self.problem = exc.code if isinstance(exc,ListenError) else 'network'
                    if self.problem in {'expired','other_room','setup'} or failures>=8:
                        self.reset(self.problem)
                if self.phase=='idle':
                    return
            delay = 6 if self.phase=='waiting' else POLL
            delay = max(delay,min(30,2**failures) if failures else 0)
            if self.phase=='waiting':
                delay = min(delay,max(0,self.deadline-time.monotonic()))
            await asyncio.sleep(delay)

    async def search(self, keywords):
        require(self.phase in ('idle','live'),'changed',409)
        items = labels(await self.call('search',keywords=keywords.strip()))
        now = time.monotonic()
        # Authorize only recent results from this connected account. Never retain a query.
        for song in items:
            self.matches.pop(song,None)
            self.matches[song] = now+300
        self.matches = dict(list(self.matches.items())[-80:])
        self.titles = {song:(items[song]['title'],items[song]['artist']) if song in items else self.titles.get(song,('曲目 '+song,''))
                       for song in self.matches}
        return dict(results=[dict(row,queued=song in self.track.ids) for song,row in items.items()])

    async def read_track(self):
        require(self.phase=='live' and self.track.fresh() and not self.problem,'sync',409)
        require((await self.call('status'))['room']==self.room,'changed',409,reason='room_changed')
        await self.refresh()
        track = self.track
        require(track.song and track.status in ('PLAY','PAUSE'),'changed',409,reason='playback_unavailable')
        return track

    async def checked_track(self, frame):
        track = await self.read_track()
        require(track.frame==frame,'changed',409)
        return track

    async def queue_page(self, offset):
        # A read may discover a newer queue. Only writes require the previous frame.
        track = await self.read_track()
        ids = track.ids
        require(track.queue is not None,'queue_unknown',409)
        current = ids.index(track.song) if track.song in ids else 0
        start = current//20*20 if offset=='current' else int(offset)
        require(start % 20 == 0 and start < max(1,len(ids)),'changed',409)
        page = ids[start:start+20]
        info = labels(await self.call('details',ids=page)) if page else {}
        rows = [info.get(song,dict(id=song,title='曲目 '+song,artist='',album='',duration=0)) for song in page]
        return dict(queue=dict(items=rows,total=len(ids),offset=start,frame=track.frame))

    async def enqueue(self, frame, song, *, guard=None):
        title, artist = self.titles.get(song,('曲目 '+song,''))
        receipt = EnqueueReceipt(song,title,artist,'codex' if guard else 'user')
        try:
            require(self.matches.get(song,0)>time.monotonic(),'search_again',409)
            # Always re-read the room before constructing the single REPLACE.
            # A newer playback command alone does not change its inputs.
            track = await self.read_track()
            require(track.frame==frame or track.matches_queue(frame),'changed',409,reason='queue_changed')
            require(song not in track.ids,'duplicate',409)
            require(track.queue and track.queue['mode']=='ORDER_LOOP','order',409)
            require(track.writable(),'queue_unknown',409)
            version = track.queue['version']+1
            expected = [*track.ids,song]
            if guard:
                await guard()
        except ListenError as error:
            if song in self.titles and song not in self.track.ids and error.code!='inactive':
                receipt.state, receipt.reason = 'not_sent', error.reason
                self.receipt = receipt
            raise
        self.receipt = receipt
        # The relay lock serializes writes. Keep the existing player visible while
        # waiting, and never treat an SDK acknowledgement as proof of membership.
        reason = 'not_observed'
        try:
            try:
                await self.call('append',room=self.room,own=self.account['account']['id'],
                                target=song,ids=track.ids,random=track.queue['random'],version=version)
            except ListenError as error:
                reason = error.code
                if reason not in ('network','sync'):
                    raise
            for delay in ADD_CHECKS:
                await asyncio.sleep(delay)
                try:
                    await self.refresh()
                except ListenError as error:
                    receipt.first_seen = None
                    reason = error.code
                    if reason not in ('network','sync'):
                        raise
                    continue
                if receipt.stable(track,version,expected):
                    require(self.same_room((await self.call('status'))['room']),'changed',409)
                    require(track.fresh(),'sync',409)
                    receipt.state = 'confirmed'
                    return dict(added=song)
            if receipt.observed:
                reason = 'unstable'
            raise ListenError('unconfirmed',409)
        finally:
            receipt.finish(reason)

    async def control(self, op, frame, song=None, *, guard=None):
        track = await self.checked_track(frame)
        command = {'pause':'PAUSE','resume':'PLAY','next':'GOTO','previous':'GOTO','jump':'GOTO'}[op]
        require(command!=track.status, 'changed',409)
        if op=='jump':
            require(song in track.ids and song!=track.song,'changed',409)
        target = {'next':track.next, 'previous':track.previous, 'jump':song}.get(op,track.song)
        require(target,'order',409)
        expected = 'PAUSE' if command=='PAUSE' else 'PLAY'
        if guard:
            await guard()
        self.control_seq+=1
        self.problem='sync'
        switching = command=='GOTO'
        if switching:
            self.switch_target = target
            self.switch_candidate = None
            self.switch_until = time.monotonic()+15
        try:
            await self.call('control',room=self.room,command=command,song=track.song,target=target,
                            ms=0 if switching else track.position(),seq=self.control_seq)
        except ListenError as error:
            if not switching or error.code not in ('network','sync'):
                self.clear_switch()
                raise
        # Exactly one command. All retries are observations, never a second skip.
        for delay in SWITCH_CHECKS if switching else (.3,.65,1.25):
            await asyncio.sleep(delay)
            try:
                if switching and not self.same_room((await self.call('status'))['room']):
                    if self.phase!='live':
                        break
                    continue
                await self.refresh()
            except ListenError as error:
                if not switching or error.code not in ('network','sync'):
                    raise
                continue
            track = self.track
            if track.frame!=frame and track.song==target and (track.status==expected or
                    (switching and track.status=='PAUSE')):
                self.problem=''
                if switching:
                    try:
                        await self.heartbeat()
                    except ListenError as error:
                        if error.code not in ('network','limited','sync'):
                            raise
                        self.last_beat = None
                return
        raise ListenError('unconfirmed',409)

    async def operate(self, body):
        op = validate(body)
        revision = body['rev']
        # Revoke immediately, including while a tool is checking the remote room.
        if revision==self.revision and self.controller.session and (
                op in ('stop','unlink','end') or op in ('codex','session') and body['session']!=self.controller.session):
            self.controller.select('')
        # Invalidate the wait synchronously before interrupting the read. A
        # queued session change or a failed unlink must not strand a cancelled
        # waiter or let a late invitation through. Joining is already a write.
        if (op in ('stop','unlink') and self.phase=='waiting' and
                revision==self.revision and self.task):
            self.reset()
            if op=='stop':
                return {}
            revision = self.revision
        async with self.lock:
            require(revision==self.revision,'changed',409)
            if op in ('qr','check','bind','cancel'):
                return await self.login(op,body)
            require(self.account, 'changed',409)
            if op=='unlink':
                await asyncio.to_thread(store,self.path,None)
                self.reset()
                self.account = None
            elif op=='follows':
                require(self.phase=='idle','changed',409)
                return dict(follows=await self.call('follows',own=self.account['account']['id']))
            elif op=='search':
                return await self.search(body['keywords'])
            elif op=='queue':
                return await self.queue_page(body['offset'])
            elif op=='enqueue':
                return await self.enqueue(body['frame'],body['song'])
            elif op=='wait':
                await self.start(body['peer'],body['session'])
            elif op=='stop':
                require(self.phase=='waiting','changed',409)
                self.reset()
            elif op=='codex':
                # Optional control is separate from the existing read-only sharing preference.
                sid = body['session']
                require(self.phase in ('idle','waiting','live'),'changed',409)
                if sid and self.phase!='idle':
                    self.session=sid
                self.controller.select(sid)
                self.revision=nonce()
            elif op=='session':
                require(self.phase!='idle','changed',409)
                if body['session']!=self.controller.session:
                    self.controller.select('')
                self.session, self.revision = body['session'], nonce()
            elif op=='end':
                require(self.phase=='live','changed',409)
                current = (await self.call('status'))['room']
                if current==self.room:
                    await self.call('end',room=self.room)
                    require((await self.call('status'))['room']!=self.room,'unconfirmed',409)
                self.reset('ended')
            else:
                await self.control(op,body['frame'],body.get('song'))
            return {}

    async def close(self):
        self.forget_qr()
        task = self.task
        self.reset()
        if task:
            await asyncio.gather(task,return_exceptions=True)
        await self.sdk.close()


def install_relay(relay):
    listener = Listener(relay.DB_PATH)
    music_tools.install(relay, listener.controller)
    original_lifespan = relay.app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(app):
        async with original_lifespan(app) as state:
            try:
                yield state
            finally:
                await listener.close()

    relay.app.router.lifespan_context = lifespan

    def failed(code,status):
        return JSONResponse(dict(ok=False,error=code),status_code=status,headers=HEADERS)

    @relay.app.api_route('/app/listening',methods=['GET','POST'])
    async def handle(request:Request):
        values = request.headers.getlist('authorization')
        if len(values)!=1 or not values[0].isascii() or not values[0].startswith('Bearer '):
            return failed('unauthorized',401)
        try:
            relay.check_auth(request)
        except HTTPException:
            return failed('unauthorized',401)
        try:
            require(not request.query_params)
            await listener.init()
            extra = {}
            if request.method=='POST':
                require(request.headers.get('content-type','').partition(';')[0].strip().lower()=='application/json')
                body = await body_of(request)
                extra = await asyncio.wait_for(listener.operate(body),timeout=26)
            return JSONResponse({**listener.public(),**extra},headers=HEADERS)
        except ListenError as err:
            return failed(err.code,err.status)
        except ContextError as err:
            return failed('invalid',err.status)
        except TimeoutError:
            return failed('unconfirmed',504)
        except (OSError,sqlite3.Error,InvalidToken,SettingsError,ValueError,KeyError,TypeError):
            return failed('storage',503)

    return listener
