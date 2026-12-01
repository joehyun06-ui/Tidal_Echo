"""Exercise V through real loopback HTTP and restart the actual route owner."""
from contextlib import closing
from http import client as tcp
import json
import os
from pathlib import Path
import select
import socket
import sqlite3
import subprocess
import sys
import tempfile
from threading import RLock
import unittest
from unittest.mock import Mock, patch

from fastapi import Request

from backend import session_lifecycle_http_global_config as wire
from backend import session_lifecycle_http_sessions as session_wire
from backend import session_lifecycle_http_structural_sessions as http
from backend import web_message_versions as versions, web_session_context as context
from backend.channel_store import RELAY_TABLE_DDL
from backend.session_lifecycle_config_writer import WriteRequest
from backend.session_lifecycle_coordination import fcntl
from backend.session_lifecycle_private_fork_selection import PrivateVersionSelection
from backend.tests import test_session_lifecycle_http_sessions as u
from backend.tests import test_session_lifecycle_private_fork_selection as p
from backend.tests import test_session_lifecycle_private_create_delete as q
from backend.tests.test_session_lifecycle_api_fork import fixture_authority
from backend.tests.test_session_lifecycle_http_global_config import LOOP_TOKEN, RELAY_BEARER
from backend.tests.test_session_lifecycle_private_publish_metadata import bindings_at, store_at
from backend.web_session_fork import fork_conversation


ID = 'api-remove'
SOURCE = 'api-source'
OTHER = 'api-other'
RID = '3b4e9b39-1421-41dd-8d04-3a12bf2b56e2'
FORKED = 'api-fork-3b4e9b39142141dd8d043a12bf2b56e2'
STAMP = '2026-12-01T05:11:15.120Z'
TOKEN = http.candidate_internal_token(LOOP_TOKEN)
T_TOKEN = wire.candidate_internal_token(LOOP_TOKEN)
U_TOKEN = session_wire.candidate_internal_token(LOOP_TOKEN)
IDENTITY = {'principal': 'alice', 'auth_context': 'epoch-1'}
PATH = '/app/sessions'
BODY = {'message_id': 3}
SOURCE_TITLE = '源' * 119
BRANCH_TITLE = SOURCE_TITLE[:120 - len(' · 分支')] + ' · 分支'
INITIAL = {
    'sessions': [{'id': ID, 'title': 'Removal', 'provider': 'api'},
                 {'id': SOURCE, 'title': SOURCE_TITLE, 'provider': 'api'},
                 {'id': OTHER, 'title': 'Other', 'provider': 'api'}],
    'active_session': ID,
    'history_n': 22,
    'deleted_sessions': [{'id': 'api-retired', 'provider': 'api', 'deleted_at': STAMP}],
    'main_chain': [{'url': u.ROUTE_URL, 'key': u.ROUTE_KEY, 'model': 'fixture'}],
}


WORKER = """
from contextlib import ExitStack
import json, os, socket, sys
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI, Request
import uvicorn

from backend import session_lifecycle_http_global_config as wire
from backend.session_lifecycle_private_fork_selection import PrivateApiFork
from backend.tests.test_session_lifecycle_http_global_config import RELAY_BEARER
from backend.tests.test_session_lifecycle_http_structural_sessions import IDENTITY, TOKEN
from backend.tests.test_session_lifecycle_private_create_delete import NETWORK_CALLS, open_adapter
from backend.tests.test_session_lifecycle_private_publish_metadata import bindings_at, store_at
from backend.web_session_provider_authority import WebSessionProviderAuthority

role, mode, fd = sys.argv[1:]
folder = Path(os.environ['LOOP_CONFIG']).parent
sock = socket.socket(fileno=int(fd))

def denied(*_args, **_kwargs):
    raise AssertionError('unexpected prepare, canonical effect, legacy route, or outgoing network')

def fault(step):
    if mode == 'commit-exit' and step == 'after_canonical_commit':
        os._exit(79)

class Server(uvicorn.Server):
    async def startup(self, sockets=None):
        await super().startup(sockets=sockets)
        print('ready', flush=True)

with ExitStack() as stack:
    if role == 'relay':
        from backend import p3_relay_app as module
        app = module.app
    elif mode == 'pre-v':
        from examples import api_loop as legacy
        app = FastAPI()
        @app.delete('/loop/sessions/{session_id}')
        @app.post('/loop/sessions/{session_id}/fork')
        async def old_route(session_id: str, request: Request):
            legacy.check_internal_auth(request)
            denied()
    elif mode == 'canary':
        from examples import api_loop_codex_canary as module
        app = module.app
    elif mode == 'base':
        from examples import api_loop as module
        app = module.app
    else:
        from examples import api_loop_provider_guard as module
        from backend import web_session_context
        app = module.app
        if mode == 'legacy':
            module.AUTHORITY._historical_provider = lambda _: None
            native = folder / 'unused-native.db'
            module._codex_store = lambda: native
            original = web_session_context.copy_branch
            def copy_branch(*args):
                with (folder / 'legacy-context-copy').open('a') as marker:
                    marker.write('copy' + chr(10))
                return original(*args)
            web_session_context.copy_branch = copy_branch
        elif mode != 'uninstalled':
            bindings = bindings_at(folder, True, fault=fault)
            if mode == 'command-denied':
                bindings.guard = lambda _: None
            store = store_at(folder, bindings, lambda _: mode != 'packet-denied')
            authority = WebSessionProviderAuthority(module.legacy)
            guard = lambda _: mode != 'metadata-denied'
            lock = module._SESSION_LOCK
            delete = open_adapter('delete', folder, bindings, lock, store=store, authority=authority, guard=guard)
            fork = PrivateApiFork(authority, relay_db=folder / 'relay.db', bindings=bindings, session_lock=lock,
                                  guard=guard, packet_store=store, enabled=True)
            module.install_gm02_structural_candidate(delete=delete, fork=fork, **IDENTITY)
            for name in ('backend.web_session_fork_routes.fork_conversation',
                         'backend.web_session_context.copy_branch',
                         'backend.web_session_fork_routes.versions.prepare',
                         'backend.web_session_fork_routes.versions.finish',
                         'backend.web_session_delete.delete_conversation',
                         'examples.api_loop_provider_guard._historical_provider',
                         'examples.api_loop_provider_guard._upload_dir',
                         'examples.api_loop_provider_guard._codex_store'):
                stack.enter_context(patch(name, side_effect=denied))
            original = module._gm02_structural.PrivateApiSessionDelete.execute
            def plain_only(self, *args, **kwargs):
                assert all(key in kwargs and kwargs[key] is None
                           for key in ('upload_dir', 'codex_store', 'usage_ledger'))
                return original(self, *args, **kwargs)
            stack.enter_context(patch.object(type(delete), 'execute', new=plain_only))
            if mode == 'recover':
                for name in ('backend.session_lifecycle_api_delete.plan_cleanup',
                             'backend.session_lifecycle_api_delete.cleanup_sql',
                             'backend.session_lifecycle_api_delete.CanonicalDeleteEffect.apply',
                             'backend.session_lifecycle_api_fork._prefix',
                             'backend.session_lifecycle_api_fork.CanonicalBranchEffect.apply'):
                    stack.enter_context(patch(name, side_effect=denied))
                stack.enter_context(patch.object(fork, '_read_source_metadata', side_effect=denied))
                stack.enter_context(patch.object(fork, 'prepare', side_effect=denied))
                stack.enter_context(patch.object(delete, 'prepare', side_effect=denied))
            if mode == 'no-packet-io':
                stack.enter_context(patch.object(store, 'load', side_effect=denied))
                stack.enter_context(patch.object(store, '_retry_prepare', side_effect=denied))
                stack.enter_context(patch.object(store, 'prepare', side_effect=denied))
        @app.middleware('http')
        async def report(request, call_next):
            if request.headers.get(wire.INTERNAL_TOKEN_HEADER) == TOKEN:
                report = {'headers': sorted(request.headers.keys()), 'query': bool(request.url.query),
                          'user_credential': any(RELAY_BEARER in s for s in request.headers.values())}
                (folder / 'wire.json').write_text(json.dumps(report))
            return await call_next(request)

    if role == 'loop':
        for name in NETWORK_CALLS:
            stack.enter_context(patch(name, side_effect=denied))
    Server(uvicorn.Config(app, lifespan='off', access_log=False, log_level='error')).run(sockets=[sock])
"""


def headers(phase, rid='delete', *, sha=None, next_active=None, created_at=STAMP, bearer=True, protocol=http.PROTOCOL):
    fields = [(wire.PROTOCOL_HEADER, protocol), (wire.PHASE_HEADER, phase), (wire.REQUEST_ID_HEADER, rid)]
    if bearer:
        fields.append(('Authorization', f'Bearer {RELAY_BEARER}'))
    if phase == 'prepare':
        fields.append((wire.CREATED_AT_HEADER, created_at))
    if sha is not None:
        fields.append((wire.PACKET_SHA_HEADER, sha))
    if next_active is not None:
        fields.append((http.NEXT_ACTIVE, next_active))
    return fields


@unittest.skipUnless(os.name == 'posix' and fcntl is not None, 'private POSIX HTTP fixtures')
class StructuralHttpTests(unittest.TestCase):
    stop = staticmethod(u.HttpSessionTests.stop)
    request = u.HttpSessionTests.request
    port = u.HttpSessionTests.port
    freeze = u.HttpSessionTests.freeze
    raw = u.HttpSessionTests.raw
    error = u.HttpSessionTests.error

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.path, self.db = self.folder / 'loop.json', self.folder / 'relay.db'
        self.packets = self.folder / 'packets'
        self.packets.mkdir(mode=0o700)
        self.path.touch(mode=0o600)
        self.path.write_text(json.dumps(INITIAL))
        self.db.touch(mode=0o600)
        self.sql(RELAY_TABLE_DDL['messages'])
        self.message('remove private', ID)
        self.message('source first', SOURCE)
        self.message('source second', SOURCE, reply=True)
        self.message('remove retained', ID)
        context.save(self.db, SOURCE, {'revision': 0, 'config': {**context.defaults(), 'tone': 'source context'}})
        context.save(self.db, ID, {'revision': 0, 'config': context.defaults()})
        self.bindings = bindings_at(self.folder, True)
        self.writer = self.bindings.writer
        self.writer.install_fixture()
        self.listeners = {}
        for role in ('relay', 'loop'):
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.addCleanup(listener.close)
            listener.bind(('127.0.0.1', 0))
            listener.listen(16)
            self.listeners[role] = listener

    def sql(self, query, args=()):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute('PRAGMA foreign_keys=ON')
            return conn.execute(query, args).fetchall()

    def message(self, text, sid, *, reply=False):
        self.sql('INSERT INTO messages(ts,direction,kind,text,meta) VALUES (?,?,?,?,?)',
                 (STAMP, 'out' if reply else 'in', 'reply' if reply else 'user', text, json.dumps({'api_session': sid})))

    def messages(self, sid):
        return self.sql("SELECT id,text,meta FROM messages WHERE json_extract(meta, '$.api_session')=? ORDER BY id", (sid,))

    def advance(self, transform):
        head = self.writer.observe()
        return self.writer.write(WriteRequest(f'fixture-{head.generation}', 'fixture.change', SOURCE, head,
                                              '1' * 64, 0, 0), transform)

    def start(self, role, mode='fixture'):
        listener = self.listeners[role]
        env = dict(PATH=os.defpath, LOOP_CONFIG=str(self.path), RELAY_DB=str(self.db), RELAY_SECRET=RELAY_BEARER,
                   API_LOOP_INTERNAL_TOKEN=LOOP_TOKEN, RENDER_TELEGRAM_MVP='false', CODEX_CONTROL_ENABLED='false',
                   RELAY_BRAIN_FILE=str(self.folder / 'brain'), RELAY_UPLOAD_DIR=str(self.folder / 'uploads'),
                   RELAY_LOOP_INGEST_URL=f'http://127.0.0.1:{self.port("loop")}/loop/ingest',
                   LEGACY_CHAT_BRIDGE_TOKEN='synthetic-bridge-token-for-structural-fixture-000',
                   LEGACY_CHAT_BRIDGE_SESSION='fixture-session',
                   RENDER_PERSISTENT_ROOT=str(self.folder))
        proc = subprocess.Popen([sys.executable, '-u', '-c', WORKER, role, mode, str(listener.fileno())],
                                pass_fds=(listener.fileno(),), env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)
        self.addCleanup(self.stop, proc)
        if not select.select([proc.stdout], [], [], 45)[0] or proc.stdout.readline() != 'ready\n':
            _, error = self.stop(proc)
            self.fail(f'{role} failed to start: {error}')
        return proc

    def pair(self, mode='fixture'):
        loop = self.start('loop', mode)
        self.start('relay')
        return loop

    def delete(self, phase, *, target=ID, rid='delete', sha=None, next_active=None, created_at=STAMP, body=b''):
        return self.request('DELETE', f'{PATH}/{target}',
                            headers(phase, rid, sha=sha, next_active=next_active, created_at=created_at), body)

    def fork(self, phase, *, source=SOURCE, rid=RID, sha=None, body=b'', created_at=STAMP):
        return self.request('POST', f'{PATH}/{source}/fork', headers(phase, rid, sha=sha, created_at=created_at), body)

    def sanitized(self, raw):
        for value in (u.ROUTE_KEY, u.ROUTE_URL, str(self.folder), TOKEN, T_TOKEN, U_TOKEN, LOOP_TOKEN, RELAY_BEARER,
                      'cleanup', 'command_digest', 'title', 'message_id', 'created_at', 'snapshot'):
            self.assertNotIn(value.encode(), raw)

    def ref(self, result, rid, target, *, source=None):
        status, value, raw = result
        self.assertEqual(status, 200, raw)
        expected = {'ok': True, 'phase': 'prepared', 'schema': wire.REFERENCE_SCHEMA, 'request_id': rid,
                    'target': target, 'packet_sha': value['packet_sha']}
        if source is not None:
            expected['source'] = source
        self.assertEqual(value, expected)
        self.assertRegex(value['packet_sha'], r'^[0-9a-f]{64}$')
        self.sanitized(raw)
        return value['packet_sha']

    def state(self, result, phase, state, rid, target, *, source=None):
        status, value, raw = result
        expected = {'ok': True, 'phase': phase, 'request_id': rid, 'target': target, 'state': state}
        if source is not None:
            expected['source'] = source
        self.assertEqual((status, value), (200, expected), raw)
        self.sanitized(raw)

    def branch_ref(self):
        return self.ref(self.fork('prepare', body=BODY), RID, FORKED, source=SOURCE)

    def delete_ref(self):
        return self.ref(self.delete('prepare', next_active=SOURCE), 'delete', ID)

    def crash(self, loop, result, rid):
        self.error(result, 502, 'uncertain_upstream')
        self.assertEqual(loop.wait(timeout=10), 79)
        self.assertEqual(self.sql('SELECT state FROM gm02c_intent WHERE request_id=?', (rid,)), [('reserved',)])
        self.assertEqual(self.raw(), INITIAL)

    def test_legacy_fork_and_delete_keep_routes_auth_and_context_copy(self):
        self.pair('legacy')
        status, result, raw = self.request('POST', f'{PATH}/{SOURCE}/fork?token={RELAY_BEARER}',
                                           body={'request_id': RID, 'mode': 'branch', **BODY})
        self.assertEqual(status, 200, raw)
        self.assertEqual(result['created']['id'], FORKED)
        self.assertEqual((self.folder / 'legacy-context-copy').read_text(), 'copy\n')
        status, result, raw = self.request('DELETE', f'{PATH}/{OTHER}?token={RELAY_BEARER}')
        self.assertEqual(status, 200, raw)
        self.assertEqual(result['deleted']['id'], OTHER)
        self.error(self.delete('prepare', next_active=SOURCE), 503, 'unavailable')
        self.error(self.fork('prepare', body=BODY), 503, 'unavailable')

    def test_delete_fallback_matches_raw_active_and_immutable_request(self):
        self.pair()
        for bad in (None, ID, 'missing', 'api-retired'):
            self.error(self.delete('prepare', next_active=bad), 409, 'conflict')
        self.error(self.delete('prepare', target=OTHER, next_active=SOURCE), 409, 'conflict')
        self.assertEqual(list(self.packets.iterdir()), [])
        nonactive = self.ref(self.delete('prepare', target=OTHER, rid='other'), 'other', OTHER)
        self.state(self.delete('recover', target=OTHER, rid='other', sha=nonactive), 'recover', 'absent', 'other', OTHER)
        sha = self.delete_ref()
        self.state(self.delete('recover', sha=sha), 'recover', 'absent', 'delete', ID)
        self.assertEqual(self.raw(), INITIAL)
        self.error(self.delete('prepare', next_active=OTHER), 409, 'conflict')
        self.error(self.delete('prepare', next_active=SOURCE, created_at='2026-12-01T05:12:00Z'), 409, 'conflict')
        self.error(self.delete('prepare', target=SOURCE), 409, 'conflict')
        self.advance(lambda cfg: cfg | {'active_session': OTHER})
        self.assertEqual(self.delete_ref(), sha)
        self.error(self.delete('execute', sha=sha), 409, 'conflict')
        self.assertTrue(self.messages(ID))

    def test_delete_and_fork_reject_non_api_tombstones_versions_and_last_api(self):
        self.advance(lambda cfg: cfg | {'sessions': [
            dict(cfg['sessions'][0]), cfg['sessions'][1] | {'provider': 'codex'}, dict(cfg['sessions'][2]),
        ]})
        self.pair()
        self.error(self.delete('prepare', target=SOURCE), 409, 'conflict')
        self.error(self.delete('prepare', next_active=SOURCE), 409, 'conflict')
        self.error(self.fork('prepare', body=BODY), 409, 'conflict')
        for value in ('__legacy__', '__deleted__'):
            self.error(self.delete('prepare', target=value), 400, 'invalid_request')
        self.error(self.delete('prepare', target='api-retired'), 409, 'conflict')
        self.advance(lambda cfg: cfg | {'sessions': cfg['sessions'][:2]})
        self.error(self.delete('prepare', next_active=OTHER), 409, 'conflict')
        self.advance(lambda cfg: cfg | {'sessions': INITIAL['sessions']})
        with closing(versions.connect(self.db)) as conn, conn:
            conn.execute("INSERT INTO web_message_versions VALUES (?, ?, ?, 'edit', 2, 2, 2)", (ID, SOURCE, SOURCE))
        self.error(self.delete('prepare', next_active=SOURCE), 409, 'conflict')
        self.error(self.fork('prepare', body=BODY), 409, 'conflict')
        self.assertEqual(list(self.packets.iterdir()), [])

    def test_delete_canonical_restart_no_replan_redaction_and_historical_preservation(self):
        self.sql('CREATE TABLE retained_refs (id INTEGER PRIMARY KEY, mid INTEGER REFERENCES messages(id))')
        self.sql('INSERT INTO retained_refs VALUES (1,4)')
        loop = self.pair('commit-exit')
        sha = self.delete_ref()
        self.crash(loop, self.delete('execute', sha=sha), 'delete')
        self.assertEqual(self.messages(ID), [])
        self.assertEqual(self.sql('SELECT kind,text FROM messages WHERE id=4'), [('deleted', '')])
        self.assertEqual(self.sql('SELECT * FROM retained_refs'), [(1, 4)])
        self.assertEqual(self.sql('SELECT session_id FROM api_web_closed_sessions'), [(ID,)])
        self.start('loop', 'recover')
        self.assertEqual(self.delete_ref(), sha)
        self.state(self.delete('recover', sha=sha), 'recover', 'committed', 'delete', ID)
        self.assertEqual(self.raw()['deleted_sessions'][-1], {'id': ID, 'provider': 'api', 'deleted_at': STAMP})
        self.assertEqual(self.raw()['active_session'], SOURCE)
        self.assertEqual(self.sql('SELECT kind,text FROM messages WHERE id=4'), [('deleted', '')])
        self.message('later direct delete input', ID)
        before = self.freeze()
        self.state(self.delete('execute', sha=sha), 'execute', 'already_committed', 'delete', ID)
        self.assertEqual(self.freeze(), before)
        self.assertEqual([row[1] for row in self.messages(ID)], ['later direct delete input'])

    def test_delete_pending_bypass_ingress_conflicts_and_preserves_data(self):
        loop = self.pair('commit-exit')
        sha = self.delete_ref()
        self.crash(loop, self.delete('execute', sha=sha), 'delete')
        self.message('unexpected input', ID)
        inserted = self.messages(ID)
        self.start('loop', 'recover')
        self.error(self.delete('recover', sha=sha), 409, 'conflict')
        self.assertEqual(self.messages(ID), inserted)
        self.assertEqual(self.raw(), INITIAL)

    def test_fork_retry_keeps_original_title_and_prefix_after_source_changes(self):
        self.pair()
        sha = self.branch_ref()
        self.state(self.fork('recover', sha=sha), 'recover', 'absent', RID, FORKED, source=SOURCE)
        self.assertEqual(self.messages(FORKED), [])
        packet = next(self.packets.iterdir())
        before = packet.read_bytes()
        allocation = json.loads(before)['arguments']['allocation']
        self.assertEqual((allocation['target']['session_id'], allocation['target']['title'],
                          allocation['target']['created_at'], allocation['message_id'], allocation['mode']),
                         (FORKED, BRANCH_TITLE, STAMP, 3, 'branch'))
        self.message('source later', SOURCE)
        self.advance(lambda cfg: cfg | {'sessions': [row | {'title': 'Changed'} if row['id'] == SOURCE else row
                                                     for row in cfg['sessions']]})
        self.assertEqual(self.branch_ref(), sha)
        self.error(self.fork('prepare', body={'message_id': 2}), 409, 'conflict')
        self.error(self.fork('prepare', body=BODY, source=OTHER), 409, 'conflict')
        self.assertEqual(packet.read_bytes(), before)
        self.error(self.fork('execute', sha=sha), 409, 'conflict')

    def test_fork_canonical_restart_and_replay_preserve_single_copy_and_later_target_data(self):
        loop = self.pair('commit-exit')
        sha = self.branch_ref()
        self.crash(loop, self.fork('execute', sha=sha), RID)
        copied = self.messages(FORKED)
        self.assertEqual([row[1] for row in copied], ['source first', 'source second'])
        self.assertEqual(self.sql('SELECT target FROM gm02h_forks'), [(FORKED,)])
        saved_context = self.sql('SELECT * FROM web_session_context WHERE root_id=?', (FORKED,))
        self.assertEqual(len(saved_context), 1)
        self.message('later uncopied source input', SOURCE)
        self.start('loop', 'recover')
        self.assertEqual(self.branch_ref(), sha)
        self.state(self.fork('recover', sha=sha), 'recover', 'committed', RID, FORKED, source=SOURCE)
        row = self.raw()['sessions'][-1]
        self.assertEqual((row['id'], row['title'], row['created_at'], row['provider']),
                         (FORKED, BRANCH_TITLE, STAMP, 'api'))
        self.assertEqual([row['id'] for row in self.raw()['sessions']].count(FORKED), 1)
        self.assertEqual(self.messages(FORKED), copied)
        self.assertEqual(self.sql('SELECT * FROM web_session_context WHERE root_id=?', (FORKED,)), saved_context)
        self.message('new target data', FORKED)
        context.save(self.db, FORKED, {'revision': saved_context[0][1],
                                      'config': {**context.defaults(), 'tone': 'later target context'}})
        before = self.freeze()
        self.state(self.fork('execute', sha=sha), 'execute', 'already_committed', RID, FORKED, source=SOURCE)
        self.assertEqual(self.freeze(), before)

    def test_fork_pending_target_ingress_preserves_new_rows_and_context(self):
        loop = self.pair('commit-exit')
        sha = self.branch_ref()
        self.crash(loop, self.fork('execute', sha=sha), RID)
        self.message('unexpected target input', FORKED)
        inserted = self.messages(FORKED)
        saved_context = self.sql('SELECT * FROM web_session_context WHERE root_id=?', (FORKED,))
        self.start('loop', 'recover')
        self.error(self.fork('recover', sha=sha), 409, 'conflict')
        self.assertEqual(self.messages(FORKED), inserted)
        self.assertEqual(self.sql('SELECT * FROM web_session_context WHERE root_id=?', (FORKED,)), saved_context)
        self.assertEqual(self.raw(), INITIAL)

    def test_candidate_body_phase_and_auth_shape(self):
        self.pair()
        pth = f'{PATH}/{ID}'
        good = headers('prepare', next_active=SOURCE)
        for request_path, values in (
            (pth + f'?%74oken={RELAY_BEARER}', good),
            (pth + f'?token={RELAY_BEARER}', headers('prepare', bearer=False, next_active=SOURCE)),
            (pth, good + [('Authorization', f'Bearer {RELAY_BEARER}')]),
        ):
            self.error(self.request('DELETE', request_path, values), 401, 'unauthorized')
        for duplicate in (wire.REQUEST_ID_HEADER, wire.PHASE_HEADER, wire.PROTOCOL_HEADER, http.NEXT_ACTIVE):
            self.error(self.request('DELETE', pth, good + [(duplicate, 'duplicate')]), 400, 'invalid_request')
        for invalid in (good + [('X-GM02-Target', ID)], good + [(wire.PACKET_SHA_HEADER, '0' * 64)],
                        headers('recover'), headers('execute', sha='garbage'),
                        headers('execute', sha='0' * 64) + [(wire.CREATED_AT_HEADER, STAMP)],
                        headers('execute', sha='0' * 64, next_active=SOURCE),
                        headers('execute', sha='0' * 64) + [(wire.PACKET_SHA_HEADER, '1' * 64)],
                        headers('basis'), headers('auto')):
            self.error(self.request('DELETE', pth, invalid), 400, 'invalid_request')
        self.error(self.delete('prepare', next_active=SOURCE, body={}), 400, 'invalid_request')
        self.error(self.delete('recover', sha='0' * 64, body={}), 400, 'invalid_request')
        for rid in (RID.upper(), RID.replace('-', ''), 'not-uuid'):
            self.error(self.fork('prepare', rid=rid, body=BODY), 400, 'invalid_request')
        for body in (BODY | {'mode': 'branch'}, BODY | {'mode': 'edit'}, BODY | {'mode': 'regenerate'},
                     BODY | {'request_id': RID}, BODY | {'title': 'extra'}, {'message_id': True},
                     {'message_id': 0}, b'{"message_id":2,"message_id":3}', b' ' * 1025):
            self.error(self.fork('prepare', body=body), 400, 'invalid_request')
        self.error(self.fork('execute', sha='0' * 64, body=BODY), 400, 'invalid_request')
        self.assertEqual(list(self.packets.iterdir()), [])

    def test_protocol_token_isolation_and_pre_auth_zero_packet_io(self):
        loop = self.pair('no-packet-io')
        for protocol in (wire.PROTOCOL, session_wire.PROTOCOL):
            self.error(self.request('DELETE', f'{PATH}/{ID}', headers('prepare', protocol=protocol)),
                       400, 'invalid_request')
            self.error(self.request('POST', f'{PATH}/{SOURCE}/fork', headers('prepare', RID, protocol=protocol), BODY),
                       400, 'invalid_request')
        for name, method, target, body in (('T', 'POST', '/app/loop_config', {'history_n': 2}),
                                           ('U', 'POST', PATH, {'title': 'x', 'activate': False})):
            with self.subTest(route=name):
                self.error(self.request(method, target, headers('prepare'), body), 400, 'invalid_request')
        for value in (T_TOKEN, U_TOKEN, LOOP_TOKEN, 'wrong', None):
            for method, path, rid, body in (
                ('DELETE', f'/loop/sessions/{ID}', 'delete', b''),
                ('POST', f'/loop/sessions/{SOURCE}/fork', RID, BODY),
            ):
                supplied = [(wire.INTERNAL_TOKEN_HEADER, value)] if value is not None else []
                self.error(self.request(method, path, headers('prepare', rid, bearer=False) + supplied,
                                        body, role='loop'), 401, 'unauthorized')
        self.stop(loop)
        self.start('loop', 'base')
        for protocol, path, body in ((wire.PROTOCOL, '/loop/config', {'history_n': 2}),
                                     (session_wire.PROTOCOL, '/loop/sessions', {'title': 'x', 'activate': False})):
            supplied = headers('prepare', bearer=False, protocol=protocol) + [(wire.INTERNAL_TOKEN_HEADER, TOKEN)]
            self.error(self.request('POST', path, supplied, body, role='loop'), 401, 'unauthorized')

    def test_allowlist_and_pre_v_rejection(self):
        loop = self.pair('pre-v')
        self.error(self.delete('prepare', next_active=SOURCE), 502, 'uncertain_upstream')
        self.error(self.fork('prepare', body=BODY), 502, 'uncertain_upstream')
        self.stop(loop)
        self.start('loop')
        good = headers('prepare', next_active=SOURCE) + [('Cookie', 'browser-cookie'),
                (wire.INTERNAL_TOKEN_HEADER, 'supplied'), ('X-Unrelated', 'ignored')]
        delete = self.request('DELETE', f'{PATH}/{ID}?hello=client', good)
        self.ref(delete, 'delete', ID)
        report = json.loads((self.folder / 'wire.json').read_text())
        base = {'host', 'content-length', 'accept-encoding', wire.INTERNAL_TOKEN_HEADER, wire.PROTOCOL_HEADER,
                wire.PHASE_HEADER, wire.REQUEST_ID_HEADER, wire.CREATED_AT_HEADER}
        self.assertEqual(set(report['headers']), base | {http.NEXT_ACTIVE})
        self.assertFalse(report['query'])
        self.assertFalse(report['user_credential'])
        self.branch_ref()
        self.assertEqual(set(json.loads((self.folder / 'wire.json').read_text())['headers']), base)

    def test_canary_declines_structural_fixture_and_keeps_route_ownership(self):
        self.pair('canary')
        self.error(self.delete('prepare', next_active=SOURCE), 503, 'unavailable')
        self.error(self.fork('prepare', body=BODY), 503, 'unavailable')
        self.assertEqual(list(self.packets.iterdir()), [])

    def test_packet_contracts_and_ingress_scope_cannot_be_interchanged(self):
        store = store_at(self.folder, self.bindings)
        create = q.open_adapter('create', self.folder, self.bindings, RLock(), store=store)
        body = q.create_input(request_id='q-create', session_id='api-q-create')
        ref = create.prepare(**body, access=q.packet_access('create', self.bindings, body))
        self.pair()
        self.error(self.delete('execute', target=body['session_id'], rid=ref.request_id, sha=ref.packet_sha),
                   409, 'conflict')
        deletion = self.ref(self.delete('prepare', rid='79c3b677-0f3e-4883-9a51-ea727351c617', next_active=SOURCE),
                            '79c3b677-0f3e-4883-9a51-ea727351c617', ID)
        branch = self.branch_ref()
        self.error(self.fork('execute', rid='79c3b677-0f3e-4883-9a51-ea727351c617', sha=deletion), 409, 'conflict')
        self.error(self.delete('execute', rid=RID, target=FORKED, sha=branch), 409, 'conflict')
        self.error(self.fork('recover', source=OTHER, sha=branch), 409, 'conflict')
        self.assertEqual(self.raw(), INITIAL)

    def test_actual_p_selection_packet_cannot_be_used_for_fork(self):
        draft_path = self.folder / 'legacy-version-fixture.json'
        draft_path.write_bytes(self.path.read_bytes())
        authority = fixture_authority(draft_path, self.db)
        legacy = {'request_id': 'eb28a1a9-b95b-426e-a1cf-519b97cb2a4c', 'mode': 'edit', 'message_id': 2}
        edge = versions.prepare(authority, SOURCE, legacy, relay_db=self.db)
        fork_conversation(authority, SOURCE, legacy, relay_db=self.db)
        versions.finish(authority, edge['version_id'], relay_db=self.db)
        # Bring only the synthetic authority bytes through the coordinated writer.
        changed = json.loads(draft_path.read_bytes())
        self.advance(lambda _: changed)
        adapter = p.adapter_at(PrivateVersionSelection, self.folder, self.bindings, RLock(),
                               store=store_at(self.folder, self.bindings))
        body = p.selection_input(edge['version_id'], request_id=RID, root=SOURCE)
        ref = p.prepare_selection(adapter, self.bindings, body)
        self.pair()
        self.error(self.fork('execute', sha=ref.packet_sha), 409, 'conflict')
        self.error(self.fork('prepare', body=BODY), 409, 'conflict')

    def test_current_authorization_is_checked_on_exact_prepare_retry(self):
        self.start('relay')
        loop = self.start('loop')
        deletion = self.delete_ref()
        branch = self.branch_ref()
        self.stop(loop)
        for mode in ('command-denied', 'packet-denied', 'metadata-denied'):
            loop = self.start('loop', mode)
            self.error(self.delete('prepare', next_active=SOURCE), 401, 'unauthorized')
            self.error(self.fork('prepare', body=BODY), 401, 'unauthorized')
            self.error(self.delete('recover', sha=deletion), 401, 'unauthorized')
            self.error(self.fork('recover', sha=branch), 401, 'unauthorized')
            self.stop(loop)


class StructuralWireTests(unittest.IsolatedAsyncioTestCase):
    async def test_transfer_encoding_and_length_ambiguity(self):
        async def receive():
            return {'type': 'http.request', 'body': b'{}', 'more_body': False}

        envelope = http.StructuralRequest('prepare', RID, FORKED, SOURCE, STAMP, None, None)
        for fields in ([(b'transfer-encoding', b'chunked')], [(b'content-length', b'3')],
                       [(b'transfer-encoding', b'chunked'), (b'content-length', b'2')]):
            request = Request({'type': 'http', 'headers': fields}, receive)
            with self.assertRaises(wire.CandidateError):
                await http.read_body(request, 'fork', envelope)

    def test_transport_timeout_has_no_second_send(self):
        variants = (
            ('delete', 'DELETE', f'/loop/sessions/{ID}', http.StructuralRequest('execute', 'd', ID, None, None, '0' * 64, None)),
            ('fork', 'POST', f'/loop/sessions/{SOURCE}/fork',
             http.StructuralRequest('execute', RID, FORKED, SOURCE, None, '0' * 64, None)),
        )
        for operation, method, path, envelope in variants:
            connection = Mock()
            connection.getresponse.side_effect = TimeoutError('fixture internal detail')
            with patch.object(tcp, 'HTTPConnection', return_value=connection):
                with self.assertRaisesRegex(wire.CandidateError, '^uncertain_upstream$'):
                    http.relay_structural('http://127.0.0.1:3211', TOKEN, operation, envelope, b'')
            connection.request.assert_called_once()
            self.assertEqual(connection.request.call_args.args, (method, path))
