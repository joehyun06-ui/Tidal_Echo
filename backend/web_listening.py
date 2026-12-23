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

from .listening.playback import Playback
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
        'follows':set(), 'wait':{'peer','session'}, 'stop':set(), 'session':{'session'},
        'pause':{'frame'}, 'resume':{'frame'}, 'next':{'frame'}, 'end':set(),
    }
    require(isinstance(data, dict) and all(isinstance(v,str) and len(v)<=160 for v in data.values()))
    op = data.get('op')
    require(op in fields and set(data)==fields[op] | {'op','rev'})
    if data.get('session'):
        require(ID.fullmatch(data['session']))
    if op=='wait':
        require(UID.fullmatch(data['peer']), 'peer')
    return op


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
        self.join_check = 0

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
                      issue=self.problem, session=self.session, playing=None)
        if self.phase=='waiting':
            result['remaining'] = max(0, int(self.deadline-time.monotonic()))
        if self.phase=='live':
            result['playing'] = self.track.public() if not self.problem else None
            if not self.track.fresh() and not self.problem:
                result['issue']='sync'
        return result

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
        self.control_seq = 0
        self.revision = nonce()

    async def start(self, peer, sid):
        require(self.phase=='idle','changed',409)
        require(peer!=self.account['account']['id'],'same_account')
        require(not (await self.call('status'))['room'], 'other_room',409)
        account = dict(self.account,peer=peer)
        await asyncio.to_thread(store,self.path,account)
        self.account, self.peer, self.session = account,peer,sid
        self.phase, self.problem = 'waiting',''
        self.deadline, self.since = time.monotonic()+WAIT, int(time.time()*1000)
        self.revision = nonce()
        self.task = asyncio.create_task(self.run())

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
        if room!=self.room:
            if room:
                self.reset('other_room')
            elif self.phase=='live':
                self.reset('ended')
            elif time.monotonic()>self.join_check:
                self.reset('join_failed')
            return
        if self.phase!='live':
            self.phase, self.revision = 'live', nonce()
        await self.refresh()
        track = self.track
        if self.last_beat is None or time.monotonic()-self.last_beat >= 10:
            await self.call('heartbeat',room=self.room,song=track.song,status=track.status,ms=track.position())
            self.last_beat=time.monotonic()
        if track.song and (track.metadata_at is None or
                (not track.title or not track.lines) and time.monotonic()-track.metadata_at > 60):
            track.metadata(await self.call('meta',song=track.song))

    async def refresh(self):
        fresh = await self.call('playing',room=self.room)
        require(self.track.update(fresh),'sync',409)

    async def run(self):
        failures = 0
        while self.phase!='idle':
            async with self.lock:
                if self.task is not asyncio.current_task():
                    return
                try:
                    await self.poll()
                    failures = 0
                    if self.phase!='idle':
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

    async def control(self, op, frame):
        require(self.phase=='live' and self.track.fresh() and not self.problem,'sync',409)
        require((await self.call('status'))['room']==self.room,'changed',409)
        await self.refresh()
        track = self.track
        require(track.frame==frame and track.song and track.status in ('PLAY','PAUSE'),'changed',409)
        command = {'pause':'PAUSE','resume':'PLAY','next':'GOTO'}[op]
        require(command!=track.status, 'changed',409)
        target = track.next if op=='next' else track.song
        require(target,'order',409)
        expected = 'PAUSE' if command=='PAUSE' else 'PLAY'
        self.control_seq+=1
        self.problem='sync'
        await self.call('control',room=self.room,command=command,song=track.song,target=target,
                        ms=0 if op=='next' else track.position(),seq=self.control_seq)
        # A successful command POST alone is not confirmation. Await a new authoritative state.
        for delay in (.3,.65,1.25):
            await asyncio.sleep(delay)
            await self.refresh()
            if track.frame!=frame and track.song==target and track.status==expected:
                self.problem=''
                return
        raise ListenError('unconfirmed',409)

    async def operate(self, body):
        op = validate(body)
        revision = body['rev']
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
            elif op=='wait':
                await self.start(body['peer'],body['session'])
            elif op=='stop':
                require(self.phase=='waiting','changed',409)
                self.reset()
            elif op=='session':
                require(self.phase!='idle','changed',409)
                self.session, self.revision = body['session'], nonce()
            elif op=='end':
                require(self.phase=='live','changed',409)
                current = (await self.call('status'))['room']
                if current==self.room:
                    await self.call('end',room=self.room)
                    require((await self.call('status'))['room']!=self.room,'unconfirmed',409)
                self.reset('ended')
            else:
                await self.control(op,body['frame'])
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
