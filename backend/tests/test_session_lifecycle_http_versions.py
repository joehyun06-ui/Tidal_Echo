"""Actual TCP relay and guard routes for O, J and N, including commit-loss recovery."""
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
from uuid import UUID

from fastapi import Request

from backend import session_lifecycle_http_global_config as wire
from backend import session_lifecycle_http_sessions as session_wire
from backend import session_lifecycle_http_structural_sessions as structural
from backend import session_lifecycle_http_versions as http
from backend.channel_store import RELAY_TABLE_DDL
from backend.session_lifecycle_config_writer import WriteRequest
from backend.session_lifecycle_coordination import fcntl
from backend.tests import test_session_lifecycle_http_structural_sessions as v
from backend.tests.test_session_lifecycle_api_fork import fixture_authority
from backend.tests.test_session_lifecycle_api_versions import allocation, plan, publish
from backend.tests.test_session_lifecycle_http_global_config import LOOP_TOKEN, RELAY_BEARER
from backend.tests.test_session_lifecycle_http_sessions import ROUTE_KEY, ROUTE_URL
from backend.tests.test_session_lifecycle_private_publish_metadata import bindings_at, store_at


ROOT = 'api-root'
OUTSIDE = 'api-outside'
OTHER = 'api-other'
FIRST = 'api-alt-one'
SECOND = 'api-alt-two'
RID = '3b4e9b39-1421-41dd-8d04-3a12bf2b56e2'
RID2 = '79c3b677-0f3e-4883-9a51-ea727351c617'
RID3 = 'b9e2d9f7-3fa0-4c51-a0eb-28583ee2edaf'
STAMP = '2026-12-01T05:11:15.120Z'
TOKEN = http.candidate_internal_token(LOOP_TOKEN)
T_TOKEN = wire.candidate_internal_token(LOOP_TOKEN)
U_TOKEN = session_wire.candidate_internal_token(LOOP_TOKEN)
V_TOKEN = structural.candidate_internal_token(LOOP_TOKEN)
IDENTITY = {'principal': 'alice', 'auth_context': 'epoch-1'}
TITLE = '源' * 119
EDIT = {'message_id': 3, 'mode': 'edit'}
REGENERATE = {'message_id': 4, 'mode': 'regenerate'}
INITIAL = {
    'sessions': [{'id': ROOT, 'title': TITLE, 'provider': 'api'},
                 {'id': OUTSIDE, 'title': 'Survivor', 'provider': 'api'},
                 {'id': OTHER, 'title': 'Other', 'provider': 'api'}],
    'active_session': ROOT,
    'main_chain': [{'url': ROUTE_URL, 'key': ROUTE_KEY, 'model': 'fixture'}],
    'deleted_sessions': [{'id': 'api-retired', 'provider': 'api', 'deleted_at': STAMP}],
}


WORKER = """
from contextlib import ExitStack
import json, os, socket, sys
from pathlib import Path
from threading import RLock
from unittest.mock import patch

from fastapi import FastAPI, Request
import uvicorn

from backend import session_lifecycle_http_global_config as wire
from backend import session_lifecycle_private_group_delete as group_packets
from backend.session_lifecycle_private_fork_selection import PrivateApiFork, PrivateVersionSelection
from backend.session_lifecycle_private_group_delete import PrivateApiGroupDelete
from backend.session_lifecycle_private_version_create import PrivateApiVersionCreate
from backend.tests.test_session_lifecycle_http_global_config import RELAY_BEARER
from backend.tests.test_session_lifecycle_http_versions import IDENTITY, TOKEN
from backend.tests.test_session_lifecycle_private_create_delete import NETWORK_CALLS, open_adapter
from backend.tests.test_session_lifecycle_private_publish_metadata import adapter_at, bindings_at, store_at
from backend.web_session_provider_authority import WebSessionProviderAuthority

role, mode, fd = sys.argv[1:]
folder = Path(os.environ['LOOP_CONFIG']).parent
sock = socket.socket(fileno=int(fd))

def denied(*_args, **_kwargs):
    raise AssertionError('unexpected legacy call, new snapshot, canonical reapply, or outgoing network')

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
    elif mode == 'pre-w':
        from examples import api_loop as legacy
        app = FastAPI()
        @app.post('/loop/sessions/{session_id}/versions')
        @app.post('/loop/sessions/{session_id}/version-selection')
        @app.delete('/loop/conversations/{session_id}')
        async def old_route(session_id: str, request: Request):
            legacy.check_internal_auth(request)
            denied()
    elif mode == 'canary':
        from examples import api_loop_codex_canary as module
        app = module.app
    elif mode == 'base':
        from examples import api_loop as module
        from backend.session_lifecycle_private_global_config import PrivateHistoryConfigUpdate
        app = module.app
        bindings = bindings_at(folder, True)
        lock = RLock()
        store = store_at(folder, bindings)
        authority = WebSessionProviderAuthority(module)
        history = PrivateHistoryConfigUpdate(bindings=bindings, session_lock=lock, packet_store=store, enabled=True)
        module.install_gm02_history_http_candidate(adapter=history, **IDENTITY)
        create = open_adapter('create', folder, bindings, lock, store=store, authority=authority)
        metadata = adapter_at('metadata', folder, bindings, lock, store=store, authority=authority)
        module.install_gm02_session_http_candidate(create=create, metadata=metadata, **IDENTITY)
    else:
        from examples import api_loop_provider_guard as module
        from backend import web_session_context, web_session_fork_routes, web_message_versions
        app = module.app
        if mode == 'legacy':
            module.AUTHORITY._historical_provider = lambda _: None
            expected_calls = ((web_message_versions, 'prepare'), (web_session_fork_routes, 'fork_conversation'),
                              (web_session_context, 'copy_branch'), (web_message_versions, 'finish'),
                              (web_message_versions, 'select_version'), (web_message_versions, 'delete_versions'))
            def tracked(original, method):
                def call(*args, **kwargs):
                    with (folder / 'legacy-calls').open('a') as marker:
                        marker.write(method + chr(10))
                    return original(*args, **kwargs)
                return call
            for owner, name in expected_calls:
                stack.enter_context(patch.object(owner, name, new=tracked(getattr(owner, name), name)))
        elif mode != 'uninstalled':
            bindings = bindings_at(folder, True, fault=fault)
            if mode == 'command-denied':
                bindings.guard = lambda _: None
            authority = WebSessionProviderAuthority(module.legacy)
            lock = module._SESSION_LOCK
            store = store_at(folder, bindings, lambda _: mode != 'packet-denied')
            options = dict(relay_db=folder / 'relay.db', bindings=bindings, guard=lambda _: mode != 'domain-denied',
                           session_lock=lock, packet_store=store, enabled=True)
            create = PrivateApiVersionCreate(authority, **options)
            selection = PrivateVersionSelection(authority, **options)
            delete = PrivateApiGroupDelete(authority, **options)
            module.install_gm02_version_candidate(create=create, selection=selection, delete=delete, **IDENTITY)
            module.install_gm02_structural_candidate(
                delete=open_adapter('delete', folder, bindings, lock, store=store, authority=authority),
                fork=PrivateApiFork(authority, **options), **IDENTITY,
            )
            for name in ('backend.web_session_fork_routes.fork_conversation',
                         'backend.web_session_context.copy_branch',
                         'backend.web_message_versions.prepare', 'backend.web_message_versions.finish',
                         'backend.web_message_versions.public_state', 'backend.web_message_versions.select_version',
                         'backend.web_message_versions.delete_versions',
                         'backend.web_session_delete.delete_conversation'):
                stack.enter_context(patch(name, side_effect=denied))
            original = group_packets.publish_api_group_deletion
            def plain_only(*args, **kwargs):
                assert kwargs == dict(upload_dir=None, codex_store=None, usage_ledger=None)
                return original(*args, **kwargs)
            stack.enter_context(patch('backend.session_lifecycle_private_group_delete.publish_api_group_deletion',
                                      side_effect=plain_only))
            if mode == 'recover':
                for name in ('backend.session_lifecycle_http_versions._creation_basis',
                             'backend.session_lifecycle_api_versions._plan_copy',
                             'backend.session_lifecycle_api_versions.CanonicalVersionCreationEffect.apply',
                             'backend.session_lifecycle_version_selection.CanonicalSelectionEffect.apply',
                             'backend.session_lifecycle_api_group_delete.plan_group_cleanup',
                             'backend.session_lifecycle_api_group_delete.CanonicalGroupDeletionEffect.apply'):
                    stack.enter_context(patch(name, side_effect=denied))
                for adapter in (create, selection, delete):
                    stack.enter_context(patch.object(adapter, 'prepare', side_effect=denied))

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


def target(rid):
    return 'api-fork-' + UUID(rid).hex


def headers(phase, rid, *, sha=None, version=None, fallback=None, time=STAMP, bearer=True, protocol=http.PROTOCOL):
    fields = [(wire.PROTOCOL_HEADER, protocol), (wire.PHASE_HEADER, phase), (wire.REQUEST_ID_HEADER, rid)]
    if bearer:
        fields.append(('Authorization', f'Bearer {RELAY_BEARER}'))
    if phase == 'prepare':
        fields.append((wire.CREATED_AT_HEADER, time))
    for name, value in ((wire.PACKET_SHA_HEADER, sha), (http.VERSION_HEADER, version), (http.FALLBACK_HEADER, fallback)):
        if value is not None:
            fields.append((name, value))
    return fields


def route(operation, sid, prefix='/app'):
    if operation == 'create':
        return 'POST', f'{prefix}/sessions/{sid}/versions'
    if operation == 'selection':
        return 'POST', f'{prefix}/sessions/{sid}/version-selection'
    return 'DELETE', f'{prefix}/conversations/{sid}'


@unittest.skipUnless(os.name == 'posix' and fcntl is not None, 'private POSIX HTTP fixtures')
class VersionHttpTests(unittest.TestCase):
    stop = staticmethod(v.StructuralHttpTests.stop)
    request = v.StructuralHttpTests.request
    port = v.StructuralHttpTests.port
    freeze = v.StructuralHttpTests.freeze
    raw = v.StructuralHttpTests.raw
    error = v.StructuralHttpTests.error
    sql = v.StructuralHttpTests.sql
    advance = v.StructuralHttpTests.advance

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
        for direction, text in (('in', 'older question'), ('out', 'older reply'), ('in', 'edited'), ('out', 'answer')):
            self.message(ROOT, direction, text)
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
                   RELAY_LOOP_INGEST_URL=f'http://127.0.0.1:{self.port("loop")}/loop/ingest',
                   LEGACY_CHAT_BRIDGE_TOKEN='synthetic-bridge-token-for-versions-fixture-000',
                   LEGACY_CHAT_BRIDGE_SESSION='fixture-session', RENDER_PERSISTENT_ROOT=str(self.folder))
        proc = subprocess.Popen([sys.executable, '-u', '-c', WORKER, role, mode, str(listener.fileno())],
                                pass_fds=(listener.fileno(),), env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)
        self.addCleanup(self.stop, proc)
        if not select.select([proc.stdout], [], [], 45)[0] or proc.stdout.readline() != 'ready\n':
            _, error = self.stop(proc)
            self.fail(f'{role} process failed to start: {error}')
        return proc

    def pair(self, mode='fixture'):
        loop = self.start('loop', mode)
        self.start('relay')
        return loop

    def message(self, sid, direction, text, **meta):
        return self.sql('INSERT INTO messages(ts,direction,kind,text,meta) VALUES (?,?,?,?,?) RETURNING id',
                        (STAMP, direction, 'user' if direction == 'in' else 'reply', text,
                         json.dumps({'api_session': sid, **meta})))[0][0]

    def messages(self, sid):
        return self.sql("SELECT id,text,meta FROM messages WHERE json_extract(meta,'$.api_session')=? ORDER BY id", (sid,))

    def selection(self):
        return self.sql('SELECT root_id,version_id FROM web_version_selections')

    def seed(self, nested=True):
        authority = fixture_authority(self.path, self.db)
        lock = RLock()
        first = plan(self.path, self.db, allocation(target=FIRST, request_id='seed-one', select=False),
                     bindings=self.bindings, lock=lock)
        self.assertEqual(publish(self.path, self.db, first, authority=authority).state, 'committed')
        if nested:
            self.message(FIRST, 'in', 'first alternative question')
            point = self.message(FIRST, 'out', 'first alternative answer')
            second = plan(self.path, self.db, allocation(source=FIRST, target=SECOND, request_id='seed-two',
                          message_id=point, select=False), bindings=self.bindings, lock=lock)
            self.assertEqual(publish(self.path, self.db, second, authority=authority).state, 'committed')

    def call(self, operation, phase, rid, *, sid=ROOT, body=b'', **kwargs):
        method, path = route(operation, sid)
        return self.request(method, path, headers(phase, rid, **kwargs), body)

    def sanitized(self, raw):
        for value in ('message_id', 'title', 'created_at', 'cleanup', 'snapshot', 'command_digest', 'graph_digest',
                      'canonical_path', 'principal_digest', 'runtime_selection_confirmed', 'deleted_count',
                      TOKEN, T_TOKEN, U_TOKEN, V_TOKEN, LOOP_TOKEN, RELAY_BEARER, str(self.folder), ROUTE_KEY):
            self.assertNotIn(value.encode(), raw)

    def reference(self, result, **fields):
        status, value, raw = result
        self.assertEqual(status, 200, raw)
        self.assertEqual(value, {'ok': True, 'schema': wire.REFERENCE_SCHEMA, 'phase': 'prepared',
                                 'packet_sha': value['packet_sha'], **fields})
        self.assertRegex(value['packet_sha'], r'^[0-9a-f]{64}$')
        self.sanitized(raw)
        return value['packet_sha']

    def state(self, result, phase, state, **fields):
        status, value, raw = result
        self.assertEqual((status, value), (200, {'ok': True, 'phase': phase, 'state': state, **fields}), raw)
        self.sanitized(raw)

    def create_ref(self, rid=RID, source=ROOT, body=EDIT):
        return self.reference(self.call('create', 'prepare', rid, sid=source, body=body),
                              request_id=rid, source=source, target=target(rid))

    def selection_ref(self, rid, version):
        return self.reference(self.call('selection', 'prepare', rid, body={'version_id': version}),
                              request_id=rid, root=ROOT, version_id=version)

    def group_ref(self, rid='delete-group', fallback=OUTSIDE):
        return self.reference(self.call('group-delete', 'prepare', rid, fallback=fallback), request_id=rid, root=ROOT)

    def packet_args(self, rid):
        slot = store_at(self.folder, self.bindings)._slot(rid)
        return json.loads((self.packets / slot).read_bytes())['arguments']

    def crashed(self, loop, result, rid, state):
        self.error(result, 502, 'uncertain_upstream')
        self.assertEqual(loop.wait(timeout=15), 79)
        self.assertEqual(self.sql('SELECT state FROM gm02c_intent WHERE request_id=?', (rid,)), [(state,)])

    def test_legacy_create_selection_group_delete_and_uninstalled_candidate(self):
        self.pair('legacy')
        auth = [('Authorization', f'Bearer {RELAY_BEARER}')]
        status, value, raw = self.request('POST', f'/app/sessions/{ROOT}/versions?token={RELAY_BEARER}',
                                          body=EDIT | {'request_id': RID})
        self.assertEqual(status, 200, raw)
        self.assertEqual(value['created']['id'], target(RID))
        self.assertEqual(self.selection(), [(ROOT, target(RID))])
        method, path = route('selection', ROOT)
        self.assertEqual(self.request(method, path, auth, {'version_id': ROOT})[0], 200)
        self.assertEqual(self.selection(), [(ROOT, ROOT)])
        method, path = route('group-delete', ROOT)
        result = self.request(method, path, auth)
        self.assertEqual(result[0], 200, result[2])
        events = (self.folder / 'legacy-calls').read_text().splitlines()
        for name in ('prepare', 'fork_conversation', 'copy_branch', 'finish', 'select_version', 'delete_versions'):
            self.assertIn(name, events)
        self.error(self.call('create', 'prepare', RID2, body=EDIT), 503, 'unavailable')
        self.error(self.call('selection', 'prepare', 'pick', body={'version_id': ROOT}), 503, 'unavailable')
        self.error(self.call('group-delete', 'prepare', 'drop'), 503, 'unavailable')

    def test_edit_and_nested_regenerate_freeze_root_title_time_and_select(self):
        self.pair()
        first = self.create_ref()
        a = self.packet_args(RID)['allocation']
        self.assertEqual((a['root'], a['source'], a['target'], a['title'], a['created_at'], a['select']),
                         (ROOT, ROOT, target(RID), TITLE[:120-len(' · 编辑')] + ' · 编辑', STAMP, True))
        self.state(self.call('create', 'recover', RID, sha=first), 'recover', 'absent',
                   request_id=RID, source=ROOT, target=target(RID))
        self.assertEqual(self.raw(), INITIAL)
        self.state(self.call('create', 'execute', RID, sha=first), 'execute', 'committed',
                   request_id=RID, source=ROOT, target=target(RID))
        self.assertEqual(self.selection(), [(ROOT, target(RID))])
        nested_source = target(RID)
        self.message(nested_source, 'in', 'edited prompt')
        mid = self.message(nested_source, 'out', 'nested answer')
        nested = self.create_ref(RID2, nested_source, {'message_id': mid, 'mode': 'regenerate'})
        a = self.packet_args(RID2)['allocation']
        suffix = ' · 新回答'
        before = self.raw()['sessions'][-1]['title']
        self.assertEqual((a['root'], a['source'], a['mode'], a['title'], a['select']),
                         (ROOT, nested_source, 'regenerate', before[:120-len(suffix)]+suffix, True))
        self.state(self.call('create', 'execute', RID2, sid=nested_source, sha=nested), 'execute', 'committed',
                   request_id=RID2, source=nested_source, target=target(RID2))
        self.assertEqual(self.selection(), [(ROOT, target(RID2))])
        self.assertEqual(self.sql('SELECT root_id,parent_id FROM web_message_versions WHERE version_id=?',
                                  (target(RID2),)), [(ROOT, nested_source)])

    def test_exact_create_retry_after_title_and_graph_change_keeps_packet(self):
        self.pair()
        sha = self.create_ref()
        original = self.packet_args(RID)
        self.advance(lambda cfg: cfg | {'sessions': [cfg['sessions'][0] | {'title': 'Updated'}, *cfg['sessions'][1:]]})
        extra = self.create_ref(RID2, ROOT, REGENERATE)
        self.state(self.call('create', 'execute', RID2, sha=extra), 'execute', 'committed',
                   request_id=RID2, source=ROOT, target=target(RID2))
        self.assertEqual(self.create_ref(), sha)
        self.assertEqual(self.packet_args(RID), original)
        for body in (EDIT | {'message_id': 1}, EDIT | {'mode': 'regenerate'}):
            self.error(self.call('create', 'prepare', RID, body=body), 409, 'conflict')
        self.error(self.call('create', 'execute', RID, sha=sha), 409, 'conflict')

    def test_create_restart_uses_canonical_effect_and_replay_keeps_selection_and_target(self):
        loop = self.pair('commit-exit')
        sha = self.create_ref(RID, ROOT, REGENERATE)
        self.crashed(loop, self.call('create', 'execute', RID, sha=sha), RID, 'reserved')
        self.assertEqual(self.raw(), INITIAL)
        copied = self.messages(target(RID))
        self.assertEqual([row[1] for row in copied], ['older question', 'older reply'])
        self.assertEqual(self.selection(), [(ROOT, target(RID))])
        edge = self.sql('SELECT * FROM web_message_versions')
        self.message(ROOT, 'in', 'later uncopied source input')
        loop = self.start('loop', 'recover')
        self.assertEqual(self.create_ref(RID, ROOT, REGENERATE), sha)
        self.state(self.call('create', 'recover', RID, sha=sha), 'recover', 'committed',
                   request_id=RID, source=ROOT, target=target(RID))
        self.assertEqual(self.sql('SELECT * FROM web_message_versions'), edge)
        self.assertEqual(self.messages(target(RID)), copied)
        row = self.raw()['sessions'][-1]
        self.assertEqual((row['id'], row['title'], row['created_at']), (target(RID), TITLE[:114]+' · 新回答', STAMP))
        self.stop(loop)
        self.start('loop')
        selected = self.selection_ref('switch-root', ROOT)
        self.state(self.call('selection', 'execute', 'switch-root', sha=selected, version=ROOT), 'execute', 'committed',
                   request_id='switch-root', root=ROOT, version_id=ROOT)
        self.message(target(RID), 'in', 'later target input')
        before = self.freeze()
        self.state(self.call('create', 'execute', RID, sha=sha), 'execute', 'already_committed',
                   request_id=RID, source=ROOT, target=target(RID))
        self.assertEqual(self.freeze(), before)
        self.assertEqual(self.selection(), [(ROOT, ROOT)])

    def test_create_pending_target_ingress_reconciles_without_recopy(self):
        loop = self.pair('commit-exit')
        sha = self.create_ref()
        self.crashed(loop, self.call('create', 'execute', RID, sha=sha), RID, 'reserved')
        self.message(target(RID), 'in', 'unintegrated target data')
        copied = self.messages(target(RID))
        self.start('loop', 'recover')
        self.error(self.call('create', 'recover', RID, sha=sha), 409, 'conflict')
        self.assertEqual(self.messages(target(RID)), copied)
        self.assertEqual(self.raw(), INITIAL)

    def test_selection_sql_only_noop_and_historical_replay_preserve_later_choice(self):
        self.seed()
        self.pair()
        before = self.path.read_bytes()
        start = self.writer.observe().generation
        s1 = self.selection_ref('s1', FIRST)
        self.state(self.call('selection', 'recover', 's1', sha=s1, version=FIRST), 'recover', 'absent',
                   request_id='s1', root=ROOT, version_id=FIRST)
        self.assertFalse(self.selection())
        self.state(self.call('selection', 'execute', 's1', sha=s1, version=FIRST), 'execute', 'committed',
                   request_id='s1', root=ROOT, version_id=FIRST)
        s2 = self.selection_ref('s2', SECOND)
        self.state(self.call('selection', 'execute', 's2', sha=s2, version=SECOND), 'execute', 'committed',
                   request_id='s2', root=ROOT, version_id=SECOND)
        self.state(self.call('selection', 'recover', 's1', sha=s1, version=FIRST), 'recover', 'already_committed',
                   request_id='s1', root=ROOT, version_id=FIRST)
        noop = self.selection_ref('noop', SECOND)
        for phase, wanted in (('execute', 'committed'), ('recover', 'already_committed')):
            self.state(self.call('selection', phase, 'noop', sha=noop, version=SECOND), phase, wanted,
                       request_id='noop', root=ROOT, version_id=SECOND)
        self.assertEqual(self.selection(), [(ROOT, SECOND)])
        self.assertEqual(self.writer.observe().generation, start + 2)
        self.assertEqual(self.path.read_bytes(), before)

    def test_selection_retry_after_graph_change_and_wrong_version_or_root(self):
        self.seed(False)
        self.pair()
        sha = self.selection_ref('select-first', FIRST)
        new = self.create_ref()
        self.state(self.call('create', 'execute', RID, sha=new), 'execute', 'committed',
                   request_id=RID, source=ROOT, target=target(RID))
        self.assertEqual(self.selection_ref('select-first', FIRST), sha)
        self.error(self.call('selection', 'prepare', 'select-first', body={'version_id': ROOT}), 409, 'conflict')
        self.error(self.call('selection', 'execute', 'select-first', sha=sha, version=ROOT), 409, 'conflict')
        self.error(self.call('selection', 'recover', 'select-first', sid=OTHER, sha=sha, version=FIRST),
                   409, 'conflict')
        self.error(self.call('selection', 'execute', 'select-first', sha=sha, version=FIRST), 409, 'conflict')

    def test_selection_response_loss_recovers_committed_receipt_without_sql_or_generation_change(self):
        self.seed()
        loop = self.pair('commit-exit')
        sha = self.selection_ref('select', FIRST)
        before = self.path.read_bytes()
        self.crashed(loop, self.call('selection', 'execute', 'select', sha=sha, version=FIRST), 'select', 'committed')
        gen = self.writer.observe().generation
        self.start('loop', 'recover')
        self.assertEqual(self.selection_ref('select', FIRST), sha)
        self.state(self.call('selection', 'recover', 'select', sha=sha, version=FIRST), 'recover', 'already_committed',
                   request_id='select', root=ROOT, version_id=FIRST)
        self.assertEqual(self.selection(), [(ROOT, FIRST)])
        self.assertEqual((self.path.read_bytes(), self.writer.observe().generation), (before, gen))

    def test_group_fallback_retry_after_graph_and_config_change_and_stale_execution(self):
        self.seed(False)
        self.pair()
        for fallback in (None, FIRST, ROOT, 'unknown'):
            self.error(self.call('group-delete', 'prepare', 'bad', fallback=fallback), 409, 'conflict')
        sha = self.group_ref()
        group = self.packet_args('delete-group')['snapshot']['group']
        self.assertEqual(group, [ROOT, FIRST])
        self.state(self.call('group-delete', 'recover', 'delete-group', sha=sha), 'recover', 'absent',
                   request_id='delete-group', root=ROOT)
        self.error(self.call('group-delete', 'prepare', 'delete-group', fallback=OTHER), 409, 'conflict')
        self.error(self.call('group-delete', 'prepare', 'delete-group', sid=OTHER, fallback=OUTSIDE), 409, 'conflict')
        self.error(self.call('group-delete', 'prepare', 'delete-group', fallback=OUTSIDE,
                             time='2026-12-01T05:12:00Z'), 409, 'conflict')
        self.advance(lambda cfg: cfg | {'active_session': OTHER})
        self.error(self.call('group-delete', 'prepare', 'non-active', fallback=OUTSIDE), 409, 'conflict')
        extra = self.create_ref()
        self.state(self.call('create', 'execute', RID, sha=extra), 'execute', 'committed',
                   request_id=RID, source=ROOT, target=target(RID))
        self.assertEqual(self.group_ref(), sha)
        self.assertEqual(self.packet_args('delete-group')['snapshot']['group'], group)
        self.error(self.call('group-delete', 'execute', 'delete-group', sha=sha), 409, 'conflict')
        fresh = self.group_ref('non-active', None)
        self.state(self.call('group-delete', 'execute', 'non-active', sha=fresh), 'execute', 'committed',
                   request_id='non-active', root=ROOT)
        self.assertEqual(self.raw()['active_session'], OTHER)

    def test_group_canonical_restart_reuses_group_fallback_time_and_historical_preserves_later_input(self):
        self.seed()
        loop = self.pair('commit-exit')
        sha = self.group_ref()
        before = self.raw()
        self.crashed(loop, self.call('group-delete', 'execute', 'delete-group', sha=sha), 'delete-group', 'reserved')
        self.assertEqual(self.raw(), before)
        group = (ROOT, FIRST, SECOND)
        self.assertEqual(self.sql('SELECT session_id FROM api_web_closed_sessions ORDER BY session_id'),
                         [(sid,) for sid in sorted(group)])
        self.assertFalse(any(self.messages(sid) for sid in group))
        self.assertEqual(self.selection(), [])
        self.start('loop', 'recover')
        self.assertEqual(self.group_ref(), sha)
        self.state(self.call('group-delete', 'recover', 'delete-group', sha=sha), 'recover', 'committed',
                   request_id='delete-group', root=ROOT)
        self.assertEqual(self.raw()['active_session'], OUTSIDE)
        self.assertEqual({row['id'] for row in self.raw()['deleted_sessions'] if row['deleted_at'] == STAMP},
                         {'api-retired', *group})
        self.message(FIRST, 'in', 'later bypass')
        frozen = self.freeze()
        self.state(self.call('group-delete', 'execute', 'delete-group', sha=sha), 'execute', 'already_committed',
                   request_id='delete-group', root=ROOT)
        self.assertEqual(self.freeze(), frozen)

    def test_group_pending_unexpected_ingress_conflicts_and_keeps_data(self):
        self.seed()
        loop = self.pair('commit-exit')
        sha = self.group_ref()
        before = self.raw()
        self.crashed(loop, self.call('group-delete', 'execute', 'delete-group', sha=sha), 'delete-group', 'reserved')
        self.message(SECOND, 'in', 'unexpected target message')
        rows = self.messages(SECOND)
        self.start('loop', 'recover')
        self.error(self.call('group-delete', 'recover', 'delete-group', sha=sha), 409, 'conflict')
        self.assertEqual(self.messages(SECOND), rows)
        self.assertEqual(self.raw(), before)

    def test_codex_source_and_group_and_wrong_body_shapes(self):
        self.seed()
        self.advance(lambda cfg: cfg | {'sessions': [row | {'provider': 'codex'} if row['id'] == FIRST else row
                                                     for row in cfg['sessions']]})
        self.pair()
        self.error(self.call('create', 'prepare', RID, sid=FIRST, body=EDIT), 409, 'conflict')
        self.error(self.call('group-delete', 'prepare', 'native', fallback=OUTSIDE), 409, 'conflict')
        self.error(self.call('selection', 'prepare', 'native', body={'version_id': FIRST}), 409, 'conflict')
        for body in (EDIT | {'request_id': RID}, EDIT | {'select': False}, EDIT | {'target': 'injected'},
                     EDIT | {'root': ROOT}, EDIT | {'provider': 'api'}, EDIT | {'title': 'injected'},
                     EDIT | {'created_at': STAMP}, EDIT | {'mode': 'branch'}, EDIT | {'message_id': True}):
            self.error(self.call('create', 'prepare', RID, body=body), 400, 'invalid_request')
        for rid in ('not-a-uuid', RID.upper(), RID.replace('-', '')):
            self.error(self.call('create', 'prepare', rid, body=EDIT), 400, 'invalid_request')
        for body in ({'version_id': FIRST, 'root': ROOT}, {'version_id': FIRST, 'request_id': 'r'},
                     {'version_id': '__unsafe__'}, b'{"version_id":"one","version_id":"two"}'):
            self.error(self.call('selection', 'prepare', 'bad', body=body), 400, 'invalid_request')
        self.error(self.call('group-delete', 'prepare', 'bad', body={}), 400, 'invalid_request')
        self.assertFalse(list(self.packets.iterdir()))

    def test_wire_isolation_auth_allowlist_and_canary(self):
        loop = self.pair('pre-w')
        for op, body in (('create', EDIT), ('selection', {'version_id': FIRST}), ('group-delete', b'')):
            self.error(self.call(op, 'prepare', RID, body=body), 502, 'uncertain_upstream')
        self.stop(loop)
        loop = self.start('loop', 'canary')
        for op, body in (('create', EDIT), ('selection', {'version_id': FIRST}), ('group-delete', b'')):
            self.error(self.call(op, 'prepare', RID, body=body), 503, 'unavailable')
        self.stop(loop)
        loop = self.start('loop')
        method, path = route('create', ROOT)
        for protocol in (wire.PROTOCOL, session_wire.PROTOCOL, structural.PROTOCOL):
            self.error(self.request(method, path, headers('prepare', RID, protocol=protocol), EDIT),
                       400, 'invalid_request')
        for upstream_path, upstream_body in (('/app/loop_config', {'history_n': 4}),
                                              ('/app/sessions', {}),
                                              (f'/app/sessions/{ROOT}/fork', {'message_id': 3})):
            self.error(self.request('POST', upstream_path, headers('prepare', RID), upstream_body),
                       400, 'invalid_request')
        self.error(self.request(method, path + f'?token={RELAY_BEARER}', headers('prepare', RID), EDIT),
                   401, 'unauthorized')
        self.error(self.request(method, path, headers('prepare', RID) + [('Authorization', f'Bearer {RELAY_BEARER}')],
                                EDIT), 401, 'unauthorized')
        for value in (T_TOKEN, U_TOKEN, V_TOKEN, LOOP_TOKEN, 'wrong'):
            _, upstream = route('create', ROOT, '/loop')
            auth = headers('prepare', RID, bearer=False) + [(wire.INTERNAL_TOKEN_HEADER, value)]
            self.error(self.request(method, upstream, auth, EDIT, role='loop'), 401, 'unauthorized')
        _, upstream = route('create', ROOT, '/loop')
        self.assertEqual(self.request(method, upstream, headers('prepare', RID, bearer=False) +
                         [(wire.INTERNAL_TOKEN_HEADER, TOKEN)] * 2, EDIT, role='loop')[0], 401)
        outgoing = headers('prepare', RID) + [('Cookie', 'client-cookie'), ('X-Unrelated', 'ignored'),
                                              (wire.INTERNAL_TOKEN_HEADER, 'client-value')]
        self.reference(self.request(method, path + '?ignored=client', outgoing, EDIT),
                       request_id=RID, source=ROOT, target=target(RID))
        report = json.loads((self.folder / 'wire.json').read_text())
        self.assertEqual(set(report['headers']), {'host', 'content-length', 'accept-encoding', wire.PROTOCOL_HEADER,
                                                 wire.PHASE_HEADER, wire.REQUEST_ID_HEADER, wire.CREATED_AT_HEADER,
                                                 wire.INTERNAL_TOKEN_HEADER})
        self.assertFalse(report['query'])
        self.assertFalse(report['user_credential'])
        self.error(self.request('POST', f'/loop/sessions/{ROOT}/fork', headers(
            'prepare', RID, bearer=False, protocol=structural.PROTOCOL) + [(wire.INTERNAL_TOKEN_HEADER, TOKEN)],
            {'message_id': 2}, role='loop'), 401, 'unauthorized')
        self.stop(loop)
        self.start('loop', 'base')
        for protocol, upstream_path, body in ((wire.PROTOCOL, '/loop/config', {'history_n': 4}),
                                              (session_wire.PROTOCOL, '/loop/sessions', {})):
            self.error(self.request('POST', upstream_path, headers('prepare', RID, bearer=False, protocol=protocol) +
                       [(wire.INTERNAL_TOKEN_HEADER, TOKEN)], body, role='loop'), 401, 'unauthorized')

    def test_wrong_phase_header_shapes_and_zero_execute_bodies(self):
        self.pair()
        method, path = route('selection', ROOT)
        original = headers('prepare', 'select')
        for extra in ([(wire.PROTOCOL_HEADER, http.PROTOCOL)], [(wire.PHASE_HEADER, 'prepare')],
                      [(wire.REQUEST_ID_HEADER, 'duplicate')], [(http.VERSION_HEADER, FIRST)],
                      [(wire.PACKET_SHA_HEADER, '0' * 64)], [(http.FALLBACK_HEADER, OUTSIDE)]):
            self.error(self.request(method, path, original + extra, {'version_id': FIRST}), 400, 'invalid_request')
        for values in (headers('execute', 'select'), headers('execute', 'select', sha='bad', version=FIRST),
                       headers('execute', 'select', sha='0' * 64),
                       headers('recover', 'select', sha='0' * 64, version=FIRST) + [(http.VERSION_HEADER, SECOND)],
                       headers('execute', 'select', sha='0' * 64, version=FIRST) + [(wire.CREATED_AT_HEADER, STAMP)],
                       headers('basis', 'select')):
            self.error(self.request(method, path, values), 400, 'invalid_request')
        for op, options in (('create', {}), ('selection', {'version': FIRST}), ('group-delete', {})):
            self.error(self.call(op, 'execute', RID, sha='0'*64, body={}, **options), 400, 'invalid_request')
        self.error(self.call('group-delete', 'recover', RID, sha='0'*64, fallback=OTHER), 400, 'invalid_request')
        self.assertFalse(list(self.packets.iterdir()))

    def test_real_cross_operation_packets_rejected_on_http(self):
        self.seed(False)
        self.pair()
        point = self.message(OUTSIDE, 'in', 'ordinary branch input')
        vref = self.request('POST', f'/app/sessions/{OUTSIDE}/fork', v.headers('prepare', RID3),
                            {'message_id': point})
        self.assertEqual(vref[0], 200, vref[2])
        self.error(self.call('create', 'execute', RID3, sid=OUTSIDE, sha=vref[1]['packet_sha']), 409, 'conflict')
        qref = self.request('DELETE', f'/app/sessions/{OTHER}', v.headers('prepare', 'plain-delete'))
        self.assertEqual(qref[0], 200, qref[2])
        self.error(self.call('group-delete', 'execute', 'plain-delete', sid=OTHER, sha=qref[1]['packet_sha']),
                   409, 'conflict')
        create = self.create_ref()
        selection = self.selection_ref('pick-first', FIRST)
        delete = self.group_ref(RID2)
        self.error(self.call('selection', 'execute', RID, sha=create, version=FIRST), 409, 'conflict')
        self.error(self.call('group-delete', 'execute', 'pick-first', sha=selection), 409, 'conflict')
        self.error(self.call('create', 'execute', RID2, sha=delete), 409, 'conflict')
        self.error(self.call('create', 'recover', RID, sid=OUTSIDE, sha=create), 409, 'conflict')
        self.error(self.request('POST', f'/app/sessions/{ROOT}/fork', v.headers('execute', RID, sha=create)),
                   409, 'conflict')

    def test_w_packet_rejected_by_t_and_u_installed_fixtures(self):
        loop = self.pair()
        sha = self.create_ref()
        self.stop(loop)
        self.start('loop', 'base')
        t_headers = [(wire.PROTOCOL_HEADER, wire.PROTOCOL), (wire.PHASE_HEADER, 'execute'),
                     (wire.REQUEST_ID_HEADER, RID), (wire.PACKET_SHA_HEADER, sha),
                     ('Authorization', f'Bearer {RELAY_BEARER}')]
        self.error(self.request('POST', '/app/loop_config', t_headers), 409, 'conflict')
        u_headers = [(name, session_wire.PROTOCOL if name == wire.PROTOCOL_HEADER else value)
                     for name, value in t_headers] + [(session_wire.TARGET, target(RID))]
        self.error(self.request('POST', '/app/sessions', u_headers), 409, 'conflict')

    def test_prepare_retry_rechecks_packet_command_and_domain_authorization(self):
        self.seed(False)
        loop = self.pair()
        create = self.create_ref()
        select = self.selection_ref('select', FIRST)
        delete = self.group_ref()
        self.stop(loop)
        for mode in ('packet-denied', 'command-denied', 'domain-denied'):
            loop = self.start('loop', mode)
            for operation, rid, kwargs in (('create', RID, {'body': EDIT}),
                                           ('selection', 'select', {'body': {'version_id': FIRST}}),
                                           ('group-delete', 'delete-group', {'fallback': OUTSIDE})):
                self.error(self.call(operation, 'prepare', rid, **kwargs), 401, 'unauthorized')
            self.error(self.call('create', 'recover', RID, sha=create), 401, 'unauthorized')
            self.error(self.call('selection', 'recover', 'select', sha=select, version=FIRST), 401, 'unauthorized')
            self.error(self.call('group-delete', 'recover', 'delete-group', sha=delete), 401, 'unauthorized')
            self.stop(loop)


class VersionWireTests(unittest.IsolatedAsyncioTestCase):
    async def test_bad_body_encoding_and_framing(self):
        async def receive():
            return {'type': 'http.request', 'body': b'{}', 'more_body': False}

        envelope = http.VersionRequest('prepare', RID, ROOT, target(RID), STAMP, None, None)
        for fields in ([(b'transfer-encoding', b'chunked')], [(b'content-length', b'3')],
                       [(b'content-encoding', b'gzip')], [(b'content-length', b'2'), (b'content-length', b'2')]):
            request = Request({'type': 'http', 'headers': fields}, receive)
            with self.assertRaises(wire.CandidateError):
                await http.read_body(request, 'create', envelope, ())

    def test_each_timeout_returns_uncertain_after_one_attempt(self):
        for operation in ('create', 'selection', 'group-delete'):
            connection = Mock()
            connection.getresponse.side_effect = TimeoutError('fixture internal detail')
            envelope = http.VersionRequest('execute', RID, ROOT, target(RID), None, '0' * 64, None)
            with patch.object(tcp, 'HTTPConnection', return_value=connection):
                with self.assertRaisesRegex(wire.CandidateError, '^uncertain_upstream$'):
                    http.relay_versions('http://127.0.0.1:3211', TOKEN, operation, envelope, b'')
            connection.request.assert_called_once()
            self.assertEqual(connection.request.call_args.args, route(operation, ROOT, '/loop'))
