"""Real TCP relay/loop and subprocess evidence for the two GM-02U candidates."""
from concurrent.futures import ThreadPoolExecutor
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
import time
import unittest
from unittest.mock import Mock, patch

from fastapi import Request

from backend import session_lifecycle_http_global_config as wire
from backend import session_lifecycle_http_sessions as http
from backend.channel_store import RELAY_TABLE_DDL
from backend.session_lifecycle_config_writer import WriteRequest
from backend.session_lifecycle_coordination import fcntl
from backend.tests.test_session_lifecycle_api_fork import fixture_authority
from backend.tests.test_session_lifecycle_http_global_config import RELAY_BEARER, LOOP_TOKEN
from backend.tests.test_session_lifecycle_private_publish_metadata import bindings_at


STAMP = '2026-12-01T05:00:00.123Z'
PATH = '/app/sessions'
INTERNAL = http.candidate_internal_token(LOOP_TOKEN)
T_INTERNAL = wire.candidate_internal_token(LOOP_TOKEN)
IDENTITY = {'principal': 'alice', 'auth_context': 'epoch-1'}
ROUTE_URL = 'https://fixture-u.invalid/api'
ROUTE_KEY = 'synthetic-private-provider-route-u-value'
FRESH = 'api-gm02u-created'
CREATE = {'title': 'New · 归汀', 'activate': True}
INITIAL = {
    'sessions': [
        {'id': 'root', 'title': 'Original', 'pinned': False, 'provider': 'api', 'since_id': 19,
         'created_at': 'earlier', 'extension': {'private-extension': 42}},
        {'id': 'other', 'title': 'Other', 'pinned': True, 'provider': 'api'},
    ],
    'active_session': 'root',
    'main_chain': [{'url': ROUTE_URL, 'key': ROUTE_KEY, 'model': 'fixture-model'}],
}


WORKER = """
from contextlib import ExitStack
import json, os, socket, sys, time
from pathlib import Path
from threading import RLock
from unittest.mock import patch

from fastapi import FastAPI, Request
import uvicorn

from backend import session_lifecycle_http_global_config as wire
from backend.tests.test_session_lifecycle_http_sessions import IDENTITY, INTERNAL, RELAY_BEARER
from backend.tests.test_session_lifecycle_private_create_delete import NETWORK_CALLS, open_adapter
from backend.tests.test_session_lifecycle_private_publish_metadata import adapter_at, bindings_at, store_at
from backend.web_session_provider_authority import WebSessionProviderAuthority

role, mode, fd = sys.argv[1:]
path = Path(os.environ['LOOP_CONFIG'])
folder = path.parent
sock = socket.socket(fileno=int(fd))

def denied(*_args, **_kwargs):
    raise AssertionError('unexpected outgoing network, native mutation, or reprepare')

def fault(step):
    if mode == 'stage-exit' and step == 'after_intent':
        os._exit(78)

class Server(uvicorn.Server):
    async def startup(self, sockets=None):
        await super().startup(sockets=sockets)
        print('ready', flush=True)

with ExitStack() as stack:
    if role == 'relay':
        from backend import app as module
        app = module.app
        actual_db = module.db
        def track_db():
            (folder / 'relay-db-called').touch()
            return actual_db()
        module.db = track_db
    else:
        from examples import api_loop as module
        app = module.app
        if mode == 'old-loop':
            app = FastAPI()
            @app.post('/loop/sessions')
            async def old_create(request: Request):
                module.check_internal_auth(request)
                return module.create_session(**await module.read_internal_json(request))
        elif mode != 'uninstalled':
            bindings = bindings_at(folder, True, fault=fault)
            guard = lambda ticket: mode != 'metadata-denied'
            store = store_at(folder, bindings, lambda _: mode != 'packet-denied')
            if mode == 'command-denied':
                bindings.guard = lambda _: None
            lock = RLock()
            create = open_adapter('create', folder, bindings, lock, store=store)
            native = folder / 'native.db'
            options = {}
            if native.exists():
                options.update(native_path=native,
                    authority=WebSessionProviderAuthority(module, historical_provider=denied))
            metadata = adapter_at('metadata', folder, bindings, lock, guard=guard, store=store, **options)
            module.install_gm02_session_http_candidate(create=create, metadata=metadata, **IDENTITY)
            if mode == 'race':
                original = metadata.read_basis

                def hold_basis(**arguments):
                    snapshot = original(**arguments)
                    if (folder / 'arm-race').exists():
                        (folder / 'first-basis-read').touch()
                        deadline = time.monotonic() + 7
                        while not (folder / 'release-race').exists():
                            if time.monotonic() > deadline:
                                raise TimeoutError('race not released')
                            time.sleep(0.01)
                    return snapshot

                metadata.read_basis = hold_basis
            if mode == 'recover':
                for name in ('backend.session_lifecycle_api_creation._append',
                             'backend.session_lifecycle_session_bulk._merge',
                             'backend.session_lifecycle_config_writer.ConfigWriter.read_clean'):
                    stack.enter_context(patch(name, side_effect=denied))
                stack.enter_context(patch.object(create, 'prepare', side_effect=denied))
                stack.enter_context(patch.object(metadata, 'prepare', side_effect=denied))
                stack.enter_context(patch.object(metadata, 'read_basis', side_effect=denied))

        if mode != 'old-loop':
            @app.middleware('http')
            async def record(request, call_next):
                if request.headers.get(wire.INTERNAL_TOKEN_HEADER) == INTERNAL:
                    report = {'headers': sorted(request.headers.keys()), 'query': bool(request.url.query),
                              'user_credential': any(RELAY_BEARER in s for s in request.headers.values())}
                    (folder / 'wire.json').write_text(json.dumps(report))
                return await call_next(request)

        for name in NETWORK_CALLS:
            stack.enter_context(patch(name, side_effect=denied))
    Server(uvicorn.Config(app, lifespan='off', access_log=False, log_level='error')).run(sockets=[sock])
"""


def candidate_headers(phase, *, rid=None, target=None, sha=None, basis=None, bearer=True):
    values = [(wire.PROTOCOL_HEADER, http.PROTOCOL), (wire.PHASE_HEADER, phase)]
    if bearer:
        values.append(('Authorization', f'Bearer {RELAY_BEARER}'))
    if rid is not None:
        values.append((wire.REQUEST_ID_HEADER, rid))
    if target is not None:
        values.append((http.TARGET, target))
    if phase == 'prepare':
        values.append((wire.CREATED_AT_HEADER, STAMP))
    if sha is not None:
        values.append((wire.PACKET_SHA_HEADER, sha))
    if basis is not None:
        values += [(http.GENERATION, str(basis['generation'])), (http.SNAPSHOT_SHA, basis['snapshot_sha'])]
        if 'metadata_digest' in basis:
            values.append((http.METADATA_DIGEST, basis['metadata_digest']))
    return values


@unittest.skipUnless(os.name == 'posix' and fcntl is not None, 'private POSIX HTTP fixtures')
class HttpSessionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.path, self.db = self.folder / 'loop.json', self.folder / 'relay.db'
        self.packets = self.folder / 'packets'
        self.packets.mkdir(mode=0o700)
        self.path.touch(mode=0o600)
        self.path.write_text(json.dumps(INITIAL))
        self.db.touch(mode=0o600)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(RELAY_TABLE_DDL['messages'])
            conn.execute("INSERT INTO messages(id,ts,direction,kind,text,meta) "
                         "VALUES (81,'t','in','user','fixture history','{}')")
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

    def start(self, role, mode='fixture'):
        listener = self.listeners[role]
        env = dict(PATH=os.defpath, LOOP_CONFIG=str(self.path), RELAY_DB=str(self.db), RELAY_SECRET=RELAY_BEARER,
                   API_LOOP_INTERNAL_TOKEN=LOOP_TOKEN, RENDER_TELEGRAM_MVP='false', CODEX_CONTROL_ENABLED='false',
                   RELAY_BRAIN_FILE=str(self.folder / 'brain'), RELAY_UPLOAD_DIR=str(self.folder / 'uploads'),
                   RELAY_LOOP_INGEST_URL=f'http://127.0.0.1:{self.port("loop")}/loop/ingest')
        proc = subprocess.Popen([sys.executable, '-u', '-c', WORKER, role, mode, str(listener.fileno())],
                                pass_fds=(listener.fileno(),), env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)
        self.addCleanup(self.stop, proc)
        if not select.select([proc.stdout], [], [], 18)[0] or proc.stdout.readline() != 'ready\n':
            _, error = self.stop(proc)
            self.fail(f'{role} failed to start: {error}')
        return proc

    @staticmethod
    def stop(proc):
        if proc.poll() is None:
            proc.terminate()
        try:
            return proc.communicate(timeout=4)
        except subprocess.TimeoutExpired:
            proc.kill()
            return proc.communicate(timeout=5)

    def pair(self, mode='fixture'):
        loop = self.start('loop', mode)
        self.start('relay')
        return loop

    def port(self, role):
        return self.listeners[role].getsockname()[1]

    def request(self, method, path, headers=(), body=b'', *, role='relay'):
        if type(body) is dict:
            body = json.dumps(body).encode()
        with closing(tcp.HTTPConnection('127.0.0.1', self.port(role), timeout=12)) as connection:
            connection.putrequest(method, path)
            connection.putheader('Content-Length', str(len(body)))
            for key, value in headers:
                connection.putheader(key, value)
            connection.endheaders(body)
            response = connection.getresponse()
            raw = response.read()
        try:
            value = json.loads(raw)
        except ValueError:
            value = None
        return response.status, value, raw

    def error(self, response, status, reason):
        self.assertEqual(response[:2], (status, {'ok': False, 'error': reason}), response[2])

    def sanitize(self, raw):
        for value in (ROUTE_URL, ROUTE_KEY, str(self.folder), RELAY_BEARER, LOOP_TOKEN, INTERNAL, T_INTERNAL,
                      'private-extension', 'principal_digest', 'native_evidence', 'canonical_path',
                      'command_digest', 'since_id', 'created_at'):
            self.assertNotIn(value.encode(), raw)

    def basis(self):
        status, data, raw = self.request('GET', PATH, candidate_headers('basis'))
        self.assertEqual(status, 200, raw)
        self.sanitize(raw)
        self.assertEqual(set(data), {'ok', 'schema', 'phase', 'generation', 'snapshot_sha', 'metadata_digest',
                                     'stored_active_present', 'active_session', 'rows'})
        self.assertEqual((data['schema'], data['phase']), (http.BASIS_SCHEMA, 'basis'))
        return data

    def prepare(self, rid, body, *, target=FRESH, basis=None):
        method = 'PATCH' if basis is not None else 'POST'
        path = f'{PATH}/{target}' if basis is not None else PATH
        headers = candidate_headers('prepare', rid=rid, target=target if basis is None else None, basis=basis)
        return self.request(method, path, headers, body)

    def ref(self, rid, body, *, target=FRESH, basis=None):
        status, value, raw = self.prepare(rid, body, target=target, basis=basis)
        self.assertEqual(status, 200, raw)
        self.assertEqual(value, {'ok': True, 'schema': wire.REFERENCE_SCHEMA, 'phase': 'prepared',
                                 'request_id': rid, 'target': target, 'packet_sha': value['packet_sha']})
        self.assertRegex(value['packet_sha'], r'^[0-9a-f]{64}$')
        self.sanitize(raw)
        return value

    def execute(self, ref, phase='execute', *, patching=False, body=b''):
        target = ref['target']
        method = 'PATCH' if patching else 'POST'
        path = f'{PATH}/{target}' if patching else PATH
        headers = candidate_headers(phase, rid=ref['request_id'], target=None if patching else target,
                                    sha=ref['packet_sha'])
        return self.request(method, path, headers, body)

    def state(self, ref, expected, phase='execute', *, patching=False):
        status, value, raw = self.execute(ref, phase, patching=patching)
        self.assertEqual((status, value), (200, {'ok': True, 'phase': phase, 'request_id': ref['request_id'],
                                                 'target': ref['target'], 'state': expected}), raw)
        self.sanitize(raw)

    def raw(self):
        return json.loads(self.path.read_bytes())

    def freeze(self):
        return self.path.read_bytes(), self.db.read_bytes(), {p.name: p.read_bytes() for p in self.packets.iterdir()}

    def advance(self, transform):
        head = self.writer.observe()
        self.writer.write(WriteRequest(f'fixture-edit-{head.generation}', 'fixture.change', 'root', head,
                                       '1' * 64, 0, 0), transform)

    def journal(self, rid):
        with closing(sqlite3.connect(self.db)) as conn:
            return conn.execute('SELECT state FROM gm02c_intent WHERE request_id=?', (rid,)).fetchone()

    def test_legacy_get_create_patch_and_cursor(self):
        self.pair('uninstalled')
        url = f'{PATH}?token={RELAY_BEARER}'
        self.assertEqual(self.request('GET', url)[1]['active_session'], 'root')
        status, result, raw = self.request('POST', url, body={'title': 'Legacy', 'activate': False})
        self.assertEqual(status, 200, raw)
        row = result['created']
        self.assertEqual(row['since_id'], 81)
        self.assertTrue(row['id'].startswith('api-'))
        self.assertNotEqual(row['created_at'], STAMP)
        self.assertTrue((self.folder / 'relay-db-called').exists())
        path = f"{PATH}/{row['id']}?token={RELAY_BEARER}"
        self.assertEqual(self.request('PATCH', path, body={'title': 'Legacy edited'})[0], 200)
        self.assertEqual(self.raw()['sessions'][-1]['title'], 'Legacy edited')
        self.error(self.request('GET', PATH, candidate_headers('basis')), 503, 'unavailable')
        self.error(self.prepare('create', CREATE), 503, 'unavailable')
        fence = {'generation': 0, 'snapshot_sha': '0' * 64}
        self.error(self.prepare('patch', {'pinned': True}, target='root', basis=fence), 503, 'unavailable')

    def test_fresh_create_fixed_row_retry_absent_and_conflicts(self):
        self.pair()
        ref = self.ref('create', CREATE)
        self.assertEqual(self.ref('create', CREATE), ref)
        self.error(self.prepare('create', CREATE | {'title': ' New · 归汀 '}), 409, 'conflict')
        self.error(self.prepare('create', CREATE, target='api-elsewhere'), 409, 'conflict')
        self.state(ref, 'absent', 'recover')
        self.assertEqual(self.raw(), INITIAL)
        self.state(ref, 'committed')
        self.assertEqual(self.raw()['sessions'][-1], {'id': FRESH, 'title': CREATE['title'], 'since_id': 0,
                                                    'created_at': STAMP, 'provider': 'api', 'pinned': False})
        self.assertEqual(self.raw()['active_session'], FRESH)
        self.assertFalse((self.folder / 'relay-db-called').exists())
        self.assertEqual(self.ref('create', CREATE), ref)
        self.error(self.prepare('occupied', CREATE), 409, 'conflict')
        self.assertEqual(len(list(self.packets.iterdir())), 1)
        second = self.ref('second', CREATE | {'activate': False}, target='second')
        self.state(second, 'committed')
        self.assertEqual(self.raw()['active_session'], FRESH)

    def test_create_pending_reopens_same_row_and_replay_keeps_newer_patch(self):
        loop = self.pair('stage-exit')
        ref = self.ref('create', CREATE)
        self.error(self.execute(ref), 502, 'uncertain_upstream')
        self.assertEqual(loop.wait(timeout=9), 78)
        self.assertEqual(self.journal('create'), ('staged',))
        self.assertEqual(self.raw(), INITIAL)
        reopened = self.start('loop', 'recover')
        self.assertEqual(self.ref('create', CREATE), ref)
        self.state(ref, 'committed', 'recover')
        self.assertEqual(self.writer.observe().generation, 1)
        self.assertEqual([row['id'] for row in self.raw()['sessions']].count(FRESH), 1)
        self.assertEqual(self.raw()['sessions'][-1], {'id': FRESH, 'title': CREATE['title'], 'created_at': STAMP,
                                                    'pinned': False, 'provider': 'api', 'since_id': 0})
        self.stop(reopened)
        self.start('loop')
        changed = self.ref('edit', {'title': 'Later', 'pinned': True}, target=FRESH, basis=self.basis())
        self.state(changed, 'committed', patching=True)
        selected = self.ref('select', {'active': True}, target='other', basis=self.basis())
        self.state(selected, 'committed', patching=True)
        before = self.freeze()
        self.state(ref, 'already_committed')
        self.state(ref, 'already_committed', 'recover')
        self.assertEqual(self.freeze(), before)
        self.assertEqual((self.raw()['sessions'][-1]['title'], self.raw()['sessions'][-1]['pinned'],
                          self.raw()['active_session']), ('Later', True, 'other'))

    def test_basis_exact_read_only_and_ordered(self):
        self.pair()
        before = self.freeze()
        result = self.basis()
        snapshot = fixture_authority(self.path, self.db).read_session_metadata_snapshot(
            bindings=self.bindings, metadata_guard=lambda _: True, **IDENTITY)
        self.assertEqual((result['generation'], result['snapshot_sha'], result['metadata_digest'],
                          result['stored_active_present'], result['active_session']),
                         (snapshot.authority.generation, snapshot.seal, snapshot.digest, True, 'root'))
        self.assertEqual(result['rows'], [
            {key: row[key] for key in ('id', 'title', 'pinned', 'provider')} for row in INITIAL['sessions']
        ])
        self.assertEqual(self.freeze(), before)

    def test_metadata_original_fence_patch_types_and_active_mapping(self):
        self.pair()
        fence = self.basis()
        patch = {'title': '  Edited  ', 'pinned': True, 'active': False}
        ref = self.ref('patch', patch, target='other', basis=fence)
        self.state(ref, 'absent', 'recover', patching=True)
        self.assertEqual(self.raw(), INITIAL)
        self.error(self.execute(ref, patching=True, body={}), 400, 'invalid_request')
        self.state(ref, 'committed', patching=True)
        self.assertEqual(self.raw()['sessions'][1]['title'], 'Edited')
        self.assertEqual(self.raw()['active_session'], 'root')
        self.assertEqual(self.raw()['sessions'][0], INITIAL['sessions'][0])
        self.assertEqual(self.ref('patch', patch, target='other', basis=fence), ref)
        for changed in ({'title': 'Edited', 'pinned': True, 'active': False},
                        {'title': '  Edited  ', 'pinned': True}):
            self.error(self.prepare('patch', changed, target='other', basis=fence), 409, 'conflict')
        self.error(self.prepare('patch', patch, target='root', basis=fence), 409, 'conflict')
        self.error(self.prepare('patch', patch, target='other', basis=fence | {'generation': 1}), 409, 'conflict')
        self.error(self.execute(ref | {'target': 'root'}, patching=True), 409, 'conflict')
        self.error(self.execute(ref), 409, 'conflict')
        later = self.ref('later', {'pinned': False, 'active': True}, target='other', basis=self.basis())
        self.state(later, 'committed', patching=True)
        self.assertEqual((self.raw()['sessions'][1]['pinned'], self.raw()['active_session']), (False, 'other'))
        absent = self.ref('absent-active', {'title': 'Root title'}, target='root', basis=self.basis())
        self.state(absent, 'committed', patching=True)
        self.assertEqual(self.raw()['active_session'], 'other')

    def test_patch_active_false_keeps_missing_raw_active_key(self):
        self.advance(lambda config: {key: value for key, value in config.items() if key != 'active_session'})
        self.pair()
        basis = self.basis()
        self.assertFalse(basis['stored_active_present'])
        self.assertEqual(basis['active_session'], 'other')
        ref = self.ref('raw-active', {'active': False, 'title': 'Updated'}, target='root', basis=basis)
        self.state(ref, 'committed', patching=True)
        self.assertNotIn('active_session', self.raw())

    def test_stale_generation_seal_digest_and_prepared_fresh_execute(self):
        self.pair()
        fence = self.basis()
        for changed in ({'generation': 1}, {'snapshot_sha': '0' * 64}, {'metadata_digest': '0' * 64}):
            self.error(self.prepare('stale', {'pinned': True}, target='root', basis=fence | changed), 409, 'conflict')
        self.assertEqual(list(self.packets.iterdir()), [])
        ref = self.ref('patch', {'pinned': True}, target='root', basis=fence)
        self.advance(lambda config: config | {'active_session': 'other'})
        self.error(self.prepare('new-stale', {'pinned': True}, target='root', basis=fence), 409, 'conflict')
        self.error(self.execute(ref, patching=True), 409, 'conflict')
        self.assertIsNone(self.journal('patch'))
        self.assertEqual(self.ref('patch', {'pinned': True}, target='root', basis=fence), ref)
        self.assertEqual(len(list(self.packets.iterdir())), 1)

    def test_r_second_snapshot_rejects_external_writer_between_reads(self):
        self.pair('race')
        fence = self.basis()
        (self.folder / 'arm-race').touch()
        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(self.prepare, 'raced', {'title': 'Old edit'}, target='root', basis=fence)
            try:
                deadline = time.monotonic() + 7
                while not (self.folder / 'first-basis-read').exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue((self.folder / 'first-basis-read').exists())
                self.advance(lambda config: config | {'active_session': 'other'})
            finally:
                (self.folder / 'release-race').touch()
            self.error(result.result(timeout=10), 409, 'conflict')
        self.assertEqual(list(self.packets.iterdir()), [])
        self.assertEqual(self.writer.observe().generation, 1)

    def test_patch_pending_reopen_and_historical_replay(self):
        loop = self.pair('stage-exit')
        fence = self.basis()
        body = {'title': 'P1', 'active': False}
        ref = self.ref('first-patch', body, target='other', basis=fence)
        self.error(self.execute(ref, patching=True), 502, 'uncertain_upstream')
        self.assertEqual(loop.wait(timeout=9), 78)
        self.assertEqual(self.journal('first-patch'), ('staged',))
        reopened = self.start('loop', 'recover')
        self.assertEqual(self.ref('first-patch', body, target='other', basis=fence), ref)
        self.state(ref, 'committed', 'recover', patching=True)
        self.assertEqual((self.raw()['sessions'][1]['title'], self.raw()['active_session']), ('P1', 'root'))
        self.stop(reopened)
        self.start('loop')
        later = self.ref('later', {'title': 'P2', 'pinned': False, 'active': True}, target='other', basis=self.basis())
        self.state(later, 'committed', patching=True)
        before = self.freeze()
        self.state(ref, 'already_committed', patching=True)
        self.state(ref, 'already_committed', 'recover', patching=True)
        self.assertEqual(self.freeze(), before)
        self.assertEqual(self.writer.observe().generation, 2)

    def test_mixed_metadata_native_evidence_is_read_only_and_codex_target_rejected(self):
        def mixed(config):
            return config | {'sessions': [config['sessions'][0], dict(id='other', title='Native title', pinned=True)]}

        self.advance(mixed)
        native = self.folder / 'native.db'
        native.touch(mode=0o600)
        with closing(sqlite3.connect(native)) as conn, conn:
            conn.execute('CREATE TABLE codex_sessions (api_session TEXT, provider TEXT)')
            conn.execute("INSERT INTO codex_sessions VALUES ('other','codex')")
        before = native.read_bytes()
        self.pair()
        fence = self.basis()
        self.assertEqual(fence['rows'][1]['provider'], 'codex')
        self.error(self.prepare('native', {'pinned': False}, target='other', basis=fence), 409, 'conflict')
        self.assertEqual(list(self.packets.iterdir()), [])
        api = self.ref('api', {'pinned': True}, target='root', basis=fence)
        self.state(api, 'committed', patching=True)
        self.assertEqual(native.read_bytes(), before)
        self.assertEqual(self.raw()['sessions'][1], {'id': 'other', 'title': 'Native title', 'pinned': True})
        self.assertNotIn(str(native).encode(), next(self.packets.iterdir()).read_bytes())

    def test_outer_auth_header_shape_and_cross_protocol(self):
        self.pair()
        good = candidate_headers('prepare', rid='prepare', target=FRESH)
        for path, headers in (
            (PATH + f'?%74oken={RELAY_BEARER}', good),
            (PATH + f'?token={RELAY_BEARER}', candidate_headers('prepare', rid='prepare', target=FRESH, bearer=False)),
            (PATH, good + [('Authorization', f'Bearer {RELAY_BEARER}')]),
        ):
            self.error(self.request('POST', path, headers, CREATE), 401, 'unauthorized')
        self.error(self.request('GET', PATH, candidate_headers('basis', bearer=False)), 401, 'unauthorized')
        duplicate = [wire.PROTOCOL_HEADER, wire.PHASE_HEADER, wire.REQUEST_ID_HEADER, http.TARGET]
        for name in duplicate:
            self.error(self.request('POST', PATH, good + [(name, 'duplicate')], CREATE), 400, 'invalid_request')
        execute = candidate_headers('execute', rid='prepare', target=FRESH, sha='0' * 64)
        for invalid in (
            good + [(wire.PACKET_SHA_HEADER, '0' * 64)],
            execute + [(wire.PACKET_SHA_HEADER, '0' * 64)],
            execute + [(wire.CREATED_AT_HEADER, STAMP)],
            candidate_headers('execute', rid='prepare', target=FRESH, sha='invalid'),
            candidate_headers('execute', rid='prepare', target=FRESH),
            candidate_headers('recover', rid='prepare', target=FRESH),
            candidate_headers('prepare', rid='prepare', target='invalid/target'),
            candidate_headers('prepare', rid='prepare', target='x' * 129),
            candidate_headers('prepare', rid='prepare', target=RELAY_BEARER),
            candidate_headers('basis'),
            [(n, wire.PROTOCOL if n == wire.PROTOCOL_HEADER else v) for n, v in good],
        ):
            self.error(self.request('POST', PATH, invalid), 400, 'invalid_request')
        for field in (http.TARGET, wire.REQUEST_ID_HEADER, wire.CREATED_AT_HEADER, wire.PACKET_SHA_HEADER):
            self.error(self.request('GET', PATH, candidate_headers('basis') + [(field, 'bad')]), 400, 'invalid_request')
        self.error(self.request('POST', '/app/loop_config', good, {'history_n': 2}), 400, 'invalid_request')
        self.assertEqual(list(self.packets.iterdir()), [])
        self.assertEqual(self.raw(), INITIAL)

    def test_wire_allowlist_and_version_scoped_internal_credentials(self):
        self.pair()
        base = [(wire.INTERNAL_TOKEN_HEADER, T_INTERNAL)]
        headers = candidate_headers('prepare', rid='prepare', target=FRESH, bearer=False)
        for auth in (base, [], [(wire.INTERNAL_TOKEN_HEADER, LOOP_TOKEN)], [(wire.INTERNAL_TOKEN_HEADER, 'wrong')]):
            self.error(self.request('POST', '/loop/sessions', headers + auth, CREATE, role='loop'), 401, 'unauthorized')
        bad = [(wire.INTERNAL_TOKEN_HEADER, INTERNAL), (wire.PROTOCOL_HEADER, wire.PROTOCOL),
               (wire.PHASE_HEADER, 'prepare'), (wire.REQUEST_ID_HEADER, 'prepare'), (wire.CREATED_AT_HEADER, STAMP)]
        self.error(self.request('POST', '/loop/config', bad, {'history_n': 2}, role='loop'), 401, 'unauthorized')
        self.assertEqual(list(self.packets.iterdir()), [])
        outer = candidate_headers('prepare', rid='prepare', target=FRESH) + [
            ('Cookie', 'private-user-cookie'), ('X-GM02-Principal', 'attacker-choice'),
            (wire.INTERNAL_TOKEN_HEADER, 'browser-fake-token'),
        ]
        result = self.request('POST', f'{PATH}?ignored=browser', outer, CREATE)
        self.assertEqual(result[0], 200, result)
        report = json.loads((self.folder / 'wire.json').read_text())
        allowed = {'host', 'content-length', 'accept-encoding', wire.INTERNAL_TOKEN_HEADER,
                   wire.PROTOCOL_HEADER, wire.PHASE_HEADER, wire.REQUEST_ID_HEADER, http.TARGET, wire.CREATED_AT_HEADER}
        self.assertEqual(set(report['headers']), allowed)
        self.assertFalse(report['user_credential'])
        self.assertFalse(report['query'])
        packet = next(self.packets.iterdir()).read_bytes()
        for secret in (b'attacker-choice', b'private-user-cookie', INTERNAL.encode(), RELAY_BEARER.encode()):
            self.assertNotIn(secret, packet)

    def test_pre_u_loop_rejects_candidate_at_auth_boundary(self):
        self.pair('old-loop')
        self.error(self.prepare('old-prepeer', CREATE), 502, 'uncertain_upstream')
        self.assertEqual(self.raw(), INITIAL)

    def test_prepare_rejects_unknown_fields_encoding_and_strict_types(self):
        self.pair()
        fence = self.basis()
        for name in ('since_id', 'pinned', 'provider', 'created_at', 'id', 'session_id'):
            self.error(self.prepare('bad', CREATE | {name: 'injected'}), 400, 'invalid_request')
        self.error(self.prepare('bad', {'title': 'Name', 'activate': 'true'}), 400, 'invalid_request')
        for body in ({'provider': 'api'}, {'route': 'x'}, {'pinned': 1}, {'active': 'false'}, {'title': 5},
                     b'{"title":"a","title":"b"}', b'{"title":NaN}', b' ' * 4097):
            self.error(self.prepare('bad', body, target='root', basis=fence), 400, 'invalid_request')
        target = candidate_headers('prepare', rid='bad', target='root', basis=fence)
        self.error(self.request('PATCH', PATH + '/root', target, {'title': 'Changed'}), 400, 'invalid_request')
        self.assertEqual(list(self.packets.iterdir()), [])

    def test_packet_metadata_and_command_authorization_remain_independent(self):
        self.start('relay')
        loop = self.start('loop', 'metadata-denied')
        self.error(self.request('GET', PATH, candidate_headers('basis')), 401, 'unauthorized')
        self.stop(loop)
        loop = self.start('loop')
        ref = self.ref('created-ref', CREATE)
        metadata = self.ref('patch-ref', {'pinned': True}, target='root', basis=self.basis())
        self.stop(loop)
        for mode in ('command-denied', 'packet-denied'):
            loop = self.start('loop', mode)
            self.error(self.execute(ref), 401, 'unauthorized')
            self.error(self.execute(metadata, patching=True), 401, 'unauthorized')
            self.error(self.prepare('created-ref', CREATE), 401, 'unauthorized')
            self.stop(loop)
        self.assertEqual(self.writer.observe().generation, 0)


class SessionWireTests(unittest.IsolatedAsyncioTestCase):
    async def test_body_rejects_transfer_encoding_mismatch_and_nonempty_execute(self):
        async def receive():
            return {'type': 'http.request', 'body': b'{}', 'more_body': False}

        for headers, phase in (([(b'transfer-encoding', b'chunked')], 'prepare'),
                               ([(b'transfer-encoding', b'chunked'), (b'content-length', b'2')], 'prepare'),
                               ([(b'content-length', b'12')], 'prepare'),
                               ([(b'content-length', b'2')], 'execute')):
            request = Request({'type': 'http', 'headers': headers}, receive)
            with self.assertRaises(wire.CandidateError):
                await http._read_body(request, 'patch', http.SessionRequest(phase), ())

    def test_timeout_only_sends_requested_mutation(self):
        envelope = http.SessionRequest('execute', 'id', 'request', packet_sha='0' * 64)
        for action, method, path in (('create', 'POST', '/loop/sessions'),
                                     ('patch', 'PATCH', '/loop/sessions/id')):
            connection = Mock()
            connection.getresponse.side_effect = TimeoutError('internal details')
            with patch.object(tcp, 'HTTPConnection', return_value=connection):
                with self.assertRaisesRegex(wire.CandidateError, '^uncertain_upstream$'):
                    http.relay_sessions('http://127.0.0.1:3211', INTERNAL, action, envelope, b'')
            connection.request.assert_called_once()
            self.assertEqual(connection.request.call_args.args, (method, path))
