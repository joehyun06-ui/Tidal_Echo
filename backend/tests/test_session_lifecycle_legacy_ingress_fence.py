"""Real relay/loop tests for opt-in API legacy ingress cutover and version reads."""

from contextlib import ExitStack, closing
from dataclasses import FrozenInstanceError
import json
import os
from pathlib import Path
import select
import socket
import sqlite3
import subprocess
import sys
from threading import RLock
import time
import unittest
from unittest.mock import AsyncMock, PropertyMock, patch

from backend import session_lifecycle_legacy_ingress_fence as ingress
from backend import web_message_versions as versions
from backend import web_session_context
from backend.session_lifecycle_coordination import fcntl
from backend.tests import test_session_lifecycle_http_global_config as t
from backend.tests import test_session_lifecycle_http_sessions as u
from backend.tests import test_session_lifecycle_http_structural_sessions as v
from backend.tests import test_session_lifecycle_http_versions as w
from backend.tests.test_session_lifecycle_private_create_delete import NETWORK_CALLS, open_adapter
from backend.tests.test_session_lifecycle_private_publish_metadata import adapter_at, bindings_at, store_at

ROOT, OUTSIDE, OTHER = w.ROOT, w.OUTSIDE, w.OTHER
NATIVE = 'codex-fixture'
AUTH = [('Authorization', f'Bearer {t.RELAY_BEARER}')]
INTERNAL = [('X-API-Loop-Internal-Token', t.LOOP_TOKEN)]
LIST_PATH = '/conversation-versions'
REQUIRED = 'gm02_candidate_required'
UNAVAILABLE = 'gm02_authority_unavailable'
MUTATIONS = [
    ('POST', '/sessions', {'title': 'Legacy'}),
    ('PATCH', f'/sessions/{ROOT}', {'title': 'Legacy'}),
    ('DELETE', f'/sessions/{OTHER}', b''),
    ('POST', f'/sessions/{ROOT}/fork', {'request_id': w.RID, 'message_id': 3, 'mode': 'branch'}),
    ('POST', f'/sessions/{ROOT}/versions', w.EDIT | {'request_id': w.RID}),
    ('POST', f'/sessions/{ROOT}/version-selection', {'version_id': ROOT}),
    ('DELETE', f'/conversations/{ROOT}', b''),
]


def marker(folder, name):
    with (folder / name).open('a') as file:
        file.write('call\n')


def trace(stack, owner, method, folder):
    original = getattr(owner, method)

    def tracked(*args, **kwargs):
        marker(folder, method)
        return original(*args, **kwargs)

    stack.enter_context(patch.object(owner, method, tracked))


def adapters(module, kind, folder):
    from backend.session_lifecycle_private_fork_selection import PrivateApiFork, PrivateVersionSelection
    from backend.session_lifecycle_private_global_config import PrivateHistoryConfigUpdate
    from backend.session_lifecycle_private_group_delete import PrivateApiGroupDelete
    from backend.session_lifecycle_private_version_create import PrivateApiVersionCreate
    from backend.web_session_provider_authority import WebSessionProviderAuthority

    legacy = module if kind == 'base' else module.legacy
    bindings = bindings_at(folder, True)
    authority = WebSessionProviderAuthority(legacy)
    lock = RLock() if kind == 'base' else module._SESSION_LOCK
    store = store_at(folder, bindings)
    options = dict(bindings=bindings, session_lock=lock, packet_store=store, enabled=True)
    history = PrivateHistoryConfigUpdate(**options)
    legacy.install_gm02_history_http_candidate(adapter=history, **w.IDENTITY)
    if kind == 'base':
        create = open_adapter('create', folder, bindings, lock, store=store, authority=authority)
        metadata = adapter_at('metadata', folder, bindings, lock, store=store, authority=authority)
        legacy.install_gm02_session_http_candidate(create=create, metadata=metadata, **w.IDENTITY)
    else:
        options.update(relay_db=folder / 'relay.db', guard=lambda _: True)
        module.install_gm02_structural_candidate(
            delete=open_adapter('delete', folder, bindings, lock, store=store, authority=authority),
            fork=PrivateApiFork(authority, **options), **w.IDENTITY,
        )
        module.install_gm02_version_candidate(create=PrivateApiVersionCreate(authority, **options),
            selection=PrivateVersionSelection(authority, **options), delete=PrivateApiGroupDelete(authority, **options),
            **w.IDENTITY)


def native_fixture(module, stack, folder):
    from backend import api_mcp_model, codex_generation_store
    from backend.codex_generation_protocol import ModelSelection

    runtime = module.RUNTIME
    stack.enter_context(patch.object(type(runtime), 'generation_enabled', new_callable=PropertyMock, return_value=True))
    database = runtime.config.store_path
    codex_generation_store.initialize(database)

    async def pin(session_id):
        return codex_generation_store.pin_session(
            database, api_session=session_id, model='fixture-native', model_provider='openai',
            reasoning_effort='low', persona_hash='a' * 64,
        )

    async def qualify(model, effort):
        return ModelSelection(model, effort or 'low')

    async def model(legacy, sid, mid, messages, sink, route, *, on_plain_route=None):
        (on_plain_route or route)({'model': 'synthetic-api'})
        return {'outcome': 'success', 'model': 'synthetic-api', 'text': 'fixture reply'}

    stack.enter_context(patch.object(runtime.controller, 'pin_session', side_effect=pin))
    stack.enter_context(patch.object(runtime.foundation.generation, 'qualify', side_effect=qualify))
    stack.enter_context(patch.object(api_mcp_model, 'generate', side_effect=model))
    stack.enter_context(patch.object(module.legacy, 'relay_out', new=AsyncMock(return_value=(True, {}, False))))
    module.API_GENERATIONS.start()
    message = module.API_GENERATIONS.store.accept(ROOT, 'fixture input',
        {'api_session': ROOT, 'source': 'relay', 'channel': 'web'})
    (folder / 'accepted-api-message').write_text(str(message['id']))


def serve(role, kind, enabled, fixture, fd):
    from backend import web_session_delete, web_session_fork_routes
    import uvicorn

    folder = Path(os.environ['LOOP_CONFIG']).parent
    sock = socket.socket(fileno=int(fd))

    def denied(*args, **kwargs):
        raise AssertionError('unexpected outbound network in loop fixture')

    class Server(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets=sockets)
            print('ready', flush=True)

    with ExitStack() as stack:
        if role == 'relay':
            if kind == 'canary':
                from backend import p3_codex_relay_app  # installs the actual mixed relay routes
            from backend import p3_relay_app as module
            trace(stack, module.relay_app, 'db', folder)
            trace(stack, module.provider_model_migration, 'migrate_primary_provider_model', folder)
            if fixture == 'candidate':
                from backend.session_lifecycle_private_global_config import PrivateProviderModelMigration
                bindings = bindings_at(folder, True)
                adapter = PrivateProviderModelMigration(bindings=bindings, session_lock=RLock(),
                            packet_store=store_at(folder, bindings), enabled=True)
                module.install_gm02_model_http_candidate(adapter=adapter, **w.IDENTITY)
        else:
            if kind == 'base':
                from examples import api_loop as module
            elif kind == 'canary':
                from examples import api_loop_codex_canary as module
                if fixture == 'native':
                    native_fixture(module, stack, folder)
            else:
                from examples import api_loop_provider_guard as module
            for name in NETWORK_CALLS:
                stack.enter_context(patch(name, side_effect=denied))
            if fixture == 'candidate':
                adapters(module, kind, folder)
            elif fixture == 'bad-authority':
                stack.enter_context(patch.object(module.AUTHORITY, 'session_rows', side_effect=OSError('private')))
            for name in ('connect', 'finish', 'prepare', 'select_version', 'delete_versions'):
                trace(stack, versions, name, folder)
            trace(stack, web_session_fork_routes, 'fork_conversation', folder)
            trace(stack, web_session_delete, 'delete_conversation', folder)
            trace(stack, web_session_context, 'copy_branch', folder)
            actual_connect = sqlite3.connect

            def tracked_connect(database, *args, **kwargs):
                if str(database).endswith('/relay.db?mode=ro') and kwargs.get('uri') is True:
                    marker(folder, 'read-only-open')
                return actual_connect(database, *args, **kwargs)

            stack.enter_context(patch.object(sqlite3, 'connect', tracked_connect))
        if enabled == 'on':
            ingress.install(module.app, ingress.LegacyApiIngressFence(enabled=True))

        @module.app.middleware('http')
        async def track_mutation(request, call_next):
            if role == 'loop' and request.method not in ('GET', 'HEAD'):
                marker(folder, 'loop-mutation')
            return await call_next(request)

        Server(uvicorn.Config(module.app, lifespan='off', access_log=False, log_level='error')).run(sockets=[sock])


@unittest.skipUnless(os.name == 'posix' and fcntl is not None, 'private POSIX HTTP fixtures')
class IngressFenceHttpTests(unittest.TestCase):
    setUp = w.VersionHttpTests.setUp
    stop = staticmethod(w.VersionHttpTests.stop)
    request = w.VersionHttpTests.request
    port = w.VersionHttpTests.port
    sql = w.VersionHttpTests.sql
    raw = w.VersionHttpTests.raw
    message = w.VersionHttpTests.message

    def start(self, role, *, enabled=True, kind='guard', fixture='none'):
        listener = self.listeners[role]
        env = dict(PATH=os.defpath, LOOP_CONFIG=str(self.path), RELAY_DB=str(self.db), RELAY_SECRET=t.RELAY_BEARER,
                   API_LOOP_INTERNAL_TOKEN=t.LOOP_TOKEN, RENDER_TELEGRAM_MVP='false', CODEX_CONTROL_ENABLED='false',
                   RELAY_BRAIN_FILE=str(self.folder / 'brain'), RELAY_UPLOAD_DIR=str(self.folder / 'uploads'),
                   RELAY_LOOP_INGEST_URL=f'http://127.0.0.1:{self.port("loop")}/loop/ingest',
                   LEGACY_CHAT_BRIDGE_TOKEN='synthetic-bridge-token-for-ingress-fixture-000',
                   LEGACY_CHAT_BRIDGE_SESSION='fixture-session', RENDER_PERSISTENT_ROOT=str(self.folder))
        # Discovery imports this file by its short name, which is not importable in the child.
        command = [sys.executable, '-u', '-m', 'backend.tests.test_session_lifecycle_legacy_ingress_fence',
                   role, kind, 'on' if enabled else 'off', fixture, str(listener.fileno())]
        process = subprocess.Popen(command, env=env, pass_fds=(listener.fileno(),),
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(self.stop, process)
        if not select.select([process.stdout], [], [], 45)[0] or process.stdout.readline() != 'ready\n':
            _, err = self.stop(process)
            self.fail(f'{role} failed to start: {err}')
        return process

    def pair(self, *, relay=True, loop=True, kind='guard', fixture='none'):
        inner = self.start('loop', enabled=loop, kind=kind, fixture=fixture)
        outer = self.start('relay', enabled=relay, kind=kind, fixture=fixture)
        return inner, outer

    def call(self, method, path, body=b'', *, direct=False, headers=()):
        role, base, auth = ('loop', '/loop', INTERNAL) if direct else ('relay', '/app', AUTH)
        return self.request(method, base + path, [*auth, *headers], body, role=role)

    def success(self, reply):
        status, value, raw = reply
        self.assertEqual(status, 200, raw)
        return value

    def denied(self, reply, category=REQUIRED, status=409):
        self.assertEqual(reply[:2], (status, {'ok': False, 'error': category}), reply[2])

    def mark_count(self, name):
        path = self.folder / name
        return len(path.read_text().splitlines()) if path.exists() else 0

    def disk(self):
        databases = [self.db, self.path, *self.folder.glob('*.db-*')]
        return ({str(path): path.read_bytes() for path in databases},
                sorted((packet.name, packet.read_bytes()) for packet in self.packets.iterdir()))

    def unchanged(self, old):
        self.assertEqual(self.disk(), old)

    def test_both_on_blocks_all_covered_api_writes_and_never_touches_cursor(self):
        self.pair()
        before = self.disk()
        for method, path, body in MUTATIONS:
            with self.subTest(path=path, method=method):
                self.denied(self.call(method, path, body))
                self.denied(self.call(method, path, body, direct=True))
        for body in ({'history_n': 5}, {'main_chain': w.INITIAL['main_chain']}):
            self.denied(self.call('POST', '/loop_config', body))
            self.denied(self.call('POST', '/config', body, direct=True))
        self.denied(self.call('POST', '/provider/model', {'model': 'new'}))
        self.denied(self.call('POST', '/sessions', {'provider': 'api'}))
        for name in ('db', 'prepare', 'fork_conversation', 'copy_branch', 'select_version', 'finish',
                     'delete_versions', 'delete_conversation', 'connect', 'migrate_primary_provider_model'):
            self.assertEqual(self.mark_count(name), 0, name)
        self.unchanged(before)

    def test_relay_on_loop_off_rejects_without_forwarding_and_readonly_get(self):
        self.pair(loop=False)
        before = self.disk()
        for method, path, body in MUTATIONS:
            self.denied(self.call(method, path, body))
        self.denied(self.call('POST', '/loop_config', {'history_n': 5}))
        self.denied(self.call('POST', '/provider/model', {'model': 'new'}))
        self.assertEqual(self.mark_count('loop-mutation'), 0)
        self.assertEqual(self.mark_count('db'), 0)
        self.assertEqual(self.success(self.call('GET', LIST_PATH)), {'ok': True, 'versions': [], 'removed_answer_choices': [], 'selections': []})
        self.assertEqual(self.mark_count('read-only-open'), 1)
        self.unchanged(before)
        self.success(self.call('PATCH', f'/sessions/{ROOT}', {'title': 'ordinary internal'}, direct=True))

    def test_relay_off_loop_on_proxied_errors_match_direct_errors(self):
        self.pair(relay=False)
        before = self.disk()
        for method, path, body in MUTATIONS:
            self.denied(self.call(method, path, body))
        self.denied(self.call('POST', '/loop_config', {'history_n': 5}))
        self.assertEqual(self.mark_count('loop-mutation'), len(MUTATIONS) + 1)
        self.assertEqual(self.success(self.call('GET', LIST_PATH)), {'ok': True, 'versions': [], 'removed_answer_choices': [], 'selections': []})
        self.assertEqual(self.mark_count('read-only-open'), 1)
        self.unchanged(before)

    def test_both_off_preserves_legacy_and_cannot_be_set_by_request(self):
        self.pair(relay=False, loop=False)
        client_headers = [('X-GM02-Fence', ingress.LegacyApiIngressFence.version), ('X-Allow-Legacy', 'false')]
        self.success(self.call('POST', '/loop_config', {'history_n': 5}, headers=client_headers))
        self.success(self.call('POST', '/provider/model', {'model': 'legacy-model'}))
        data = self.success(self.call('POST', '/sessions', {'title': 'legacy'}, headers=client_headers))
        self.assertGreaterEqual(data['created']['since_id'], 4)
        self.assertEqual(self.mark_count('db'), 1)
        for method, path, body in MUTATIONS[1:]:
            if path.endswith('/version-selection'):
                self.success(self.call(method, path, body))
            elif path.endswith('/versions'):
                self.success(self.call(method, path, body | {'request_id': w.RID2}))
            else:
                self.success(self.call(method, path, body))
        self.assertEqual(self.mark_count('prepare'), 1)
        self.assertEqual(self.mark_count('delete_versions'), 1)

    def test_unknown_deleted_and_duplicate_authorities_fail_closed(self):
        inner, _ = self.pair()
        for sid in ('nonexistent', 'api-retired', '__legacy__'):
            for direct in (False, True):
                self.denied(self.call('DELETE', f'/sessions/{sid}', direct=direct), UNAVAILABLE, 503)
        config = self.raw()
        self.path.write_text(json.dumps(config | {'sessions': config['sessions'] + [config['sessions'][0]]}))
        self.denied(self.call('PATCH', f'/sessions/{ROOT}', {'title': 'ignored'}), UNAVAILABLE, 503)
        self.denied(self.call('PATCH', f'/sessions/{ROOT}', {'title': 'ignored'}, direct=True), UNAVAILABLE, 503)
        self.path.write_text(json.dumps(config))
        self.stop(inner)
        self.start('loop', fixture='bad-authority')
        self.denied(self.call('PATCH', f'/sessions/{ROOT}', {'title': 'ignored'}), UNAVAILABLE, 503)
        self.denied(self.call('PATCH', f'/sessions/{ROOT}', {'title': 'ignored'}, direct=True), UNAVAILABLE, 503)
        self.assertEqual(self.mark_count('delete_conversation'), 0)

    def test_projection_credential_cannot_authenticate_mutations(self):
        self.pair()
        projection = [(INTERNAL[0][0], ingress.readonly_token(t.LOOP_TOKEN))]
        state = self.success(self.request('GET', '/loop/sessions', projection, role='loop'))
        self.assertEqual(state['sessions'][0], {'id': ROOT, 'provider': 'api'})
        for method, path, body in [*MUTATIONS, ('POST', '/config', {'history_n': 2})]:
            with self.subTest(path=path):
                result = self.request(method, '/loop' + path, projection, body, role='loop')
                self.assertEqual(result[0], 401, result[2])
        for path in ('/loop/sessions', '/loop/conversation-versions'):
            result = self.request('GET', path, projection * 2, role='loop')
            self.assertEqual(result[0], 401, result[2])

    def test_base_loop_cannot_turn_codex_intent_into_legacy_api_create(self):
        inner, _ = self.pair(loop=False, kind='base')
        before = self.disk()
        self.denied(self.call('POST', '/sessions', {'provider': 'codex'}), UNAVAILABLE, 503)
        self.denied(self.call('PATCH', f'/sessions/{ROOT}', {'title': 'ignored'}))
        self.assertEqual(self.mark_count('loop-mutation'), 0)
        self.stop(inner)
        self.start('loop', kind='base')
        self.denied(self.call('POST', '/sessions', {'provider': 'codex'}, direct=True))
        self.denied(self.call('POST', '/sessions', {'provider': 'api'}, direct=True))
        self.denied(self.call('PATCH', f'/sessions/{ROOT}', {'title': 'ignored'}, direct=True))
        self.unchanged(before)

    def test_missing_candidate_and_unrecognized_protocol_never_fall_back(self):
        self.pair()
        before = self.disk()
        def attempt(method, path, header, body=b''):
            return self.request(method, '/app' + path, header, body)

        for path in ('/loop_config', '/provider/model', '/sessions', f'/sessions/{ROOT}/fork',
                     f'/sessions/{ROOT}/versions', f'/sessions/{ROOT}/version-selection'):
            reply = attempt('POST', path, [*AUTH, (t.http.PROTOCOL_HEADER, 'not-a-protocol')])
            self.denied(reply, 'invalid_request', 400)
        history = t.headers('missing')
        self.denied(attempt('POST', '/loop_config', history, {'history_n': 5}), 'unavailable', 503)
        self.denied(attempt('POST', '/provider/model', history, {'model': 'new'}), 'unavailable', 503)
        self.denied(attempt('POST', '/sessions', u.candidate_headers('prepare', rid='missing', target=u.FRESH),
                            u.CREATE), 'unavailable', 503)
        self.denied(attempt('POST', f'/sessions/{ROOT}/fork', v.headers('prepare', w.RID), {'message_id': 3}),
                    'unavailable', 503)
        self.denied(attempt('POST', f'/sessions/{ROOT}/versions', w.headers('prepare', w.RID), w.EDIT),
                    'unavailable', 503)
        self.denied(self.call('PATCH', f'/sessions/{ROOT}', {'title': 'ignored'},
                              headers=[('X-Allow-Legacy', 'true')]))
        self.unchanged(before)

    def candidate(self, method, path, prepare, execute, body=b''):
        reference = self.success(self.request(method, '/app' + path, prepare, body))
        self.assertEqual(reference['phase'], 'prepared')
        return self.success(self.request(method, '/app' + path, execute(reference['packet_sha'])))

    def test_t_and_u_candidates_exercise_existing_packet_paths_with_both_fences_on(self):
        self.pair(kind='base', fixture='candidate')
        for path, rid, body in (('/loop_config', 'history', {'history_n': 7}),
                                ('/provider/model', 'model', {'model': 'fixture-updated'})):
            with self.subTest(path=path):
                self.candidate('POST', path, t.headers(rid), lambda sha: t.headers(rid, 'execute', sha=sha), body)
        self.candidate('POST', '/sessions', u.candidate_headers('prepare', rid='create', target=u.FRESH),
                       lambda sha: u.candidate_headers('execute', rid='create', target=u.FRESH, sha=sha), u.CREATE)
        basis = self.success(self.request('GET', '/app/sessions', u.candidate_headers('basis')))
        self.candidate('PATCH', f'/sessions/{u.FRESH}', u.candidate_headers('prepare', rid='patch', basis=basis),
                       lambda sha: u.candidate_headers('execute', rid='patch', sha=sha), {'title': 'Candidate'})
        self.assertEqual(self.raw()['history_n'], 7)
        self.assertEqual(self.raw()['main_chain'][0]['model'], 'fixture-updated')
        self.assertEqual(next(row['title'] for row in self.raw()['sessions'] if row['id'] == u.FRESH), 'Candidate')
        self.assertEqual(self.mark_count('db'), 0)

    def test_v_and_w_candidates_pass_and_completed_k_j_state_is_readonly(self):
        self.pair(fixture='candidate')
        self.candidate('POST', f'/sessions/{OUTSIDE}/fork', v.headers('prepare', w.RID),
                       lambda sha: v.headers('execute', w.RID, sha=sha),
                       {'message_id': self.message(OUTSIDE, 'in', 'ordinary branch')})
        self.candidate('DELETE', f'/sessions/{OTHER}', v.headers('prepare', 'plain-delete'),
                       lambda sha: v.headers('execute', 'plain-delete', sha=sha))
        self.candidate('POST', f'/sessions/{ROOT}/versions', w.headers('prepare', w.RID2),
                       lambda sha: w.headers('execute', w.RID2, sha=sha), w.EDIT)
        self.candidate('POST', f'/sessions/{ROOT}/version-selection', w.headers('prepare', 'select'),
                       lambda sha: w.headers('execute', 'select', sha=sha, version=ROOT), {'version_id': ROOT})
        before = self.disk()
        state = self.success(self.call('GET', LIST_PATH))
        self.assertEqual([edge['version_id'] for edge in state['versions']], [w.target(w.RID2)])
        self.assertEqual(state['selections'], [{'root_id': ROOT, 'version_id': ROOT}])
        self.assertEqual(self.mark_count('finish'), 0)
        self.unchanged(before)
        self.candidate('DELETE', f'/conversations/{ROOT}', w.headers('prepare', 'group-delete', fallback=OUTSIDE),
                       lambda sha: w.headers('execute', 'group-delete', sha=sha))

    def incomplete(self):
        self.path.write_text(json.dumps(self.raw() | {'sessions': self.raw()['sessions'] +
            [{'id': w.FIRST, 'title': 'Incomplete', 'provider': 'api'}]}))
        self.message(w.FIRST, 'in', 'unannotated copy', branch_origin={'session_id': ROOT, 'message_id': 1})
        with closing(versions.connect(self.db)) as conn, conn:
            conn.execute("INSERT INTO web_message_versions VALUES (?, ?, ?, 'edit', 1, 1, 1)", (w.FIRST, ROOT, ROOT))
            conn.execute("INSERT INTO web_version_selections VALUES (?, ?)", (ROOT, w.FIRST))

    def test_fenced_get_leaves_incomplete_version_schema_and_journal_untouched(self):
        self.incomplete()
        self.pair()
        before = self.disk()
        for direct in (True, False):
            data = self.success(self.call('GET', LIST_PATH, direct=direct))
            self.assertEqual(data['selections'], [{'root_id': ROOT, 'version_id': w.FIRST}])
            self.assertEqual([edge['version_id'] for edge in data['versions']], [w.FIRST])
        self.assertEqual(self.mark_count('finish'), 0)
        self.assertEqual(self.mark_count('connect'), 0)
        self.assertEqual(self.mark_count('read-only-open'), 2)
        self.unchanged(before)

    def test_fenced_get_missing_tables_and_legacy_get_repairs_when_disabled(self):
        inner, outer = self.pair()
        before = self.disk()
        self.assertEqual(self.success(self.call('GET', LIST_PATH)), {'ok': True, 'versions': [], 'removed_answer_choices': [], 'selections': []})
        self.unchanged(before)
        self.assertEqual(self.sql("SELECT name FROM sqlite_schema WHERE name LIKE 'web%version%'"), [])
        self.stop(inner)
        self.stop(outer)
        self.incomplete()
        self.pair(relay=False, loop=False)
        result = self.success(self.call('GET', LIST_PATH))
        self.assertEqual(len(result['versions']), 1)
        self.assertEqual(self.mark_count('finish'), 1)
        self.assertEqual(self.sql("SELECT json_extract(meta, '$.version_copy'), json_extract(meta, '$.version_key') "
                                  "FROM messages WHERE json_extract(meta, '$.api_session')=?", (w.FIRST,)), [(1, 1)])

    def test_canary_native_and_unintegrated_writers_still_use_existing_routes(self):
        self.pair(kind='canary', fixture='native')
        for method, path, body in MUTATIONS:
            self.denied(self.call(method, path, body, direct=True))
        self.denied(self.call('POST', '/config', {'history_n': 1}, direct=True))
        self.denied(self.request('POST', '/app/sessions', u.candidate_headers('prepare', rid='missing', target=u.FRESH),
                                 u.CREATE), 'unavailable', 503)
        self.denied(self.request('POST', f'/app/sessions/{ROOT}/fork', v.headers('prepare', w.RID),
                                 {'message_id': 3}), 'unavailable', 503)
        self.denied(self.request('POST', f'/app/sessions/{ROOT}/versions', w.headers('prepare', w.RID), w.EDIT),
                    'unavailable', 503)
        payload = {'url': u.ROUTE_URL, 'key': 'synthetic-new-provider-fixture-value', 'model': 'unfenced'}
        self.denied(self.call('POST', '/provider/api/config', payload))
        self.assertEqual(self.raw()['main_chain'], w.INITIAL['main_chain'])
        self.denied(self.call('PATCH', f'/sessions/{ROOT}/context',
                    {'revision': 0, 'config': web_session_context.defaults() | {'tone': 'fenced'}}))
        self.assertEqual(web_session_context.get(self.db, ROOT)['revision'], 0)
        native = self.success(self.call('POST', '/sessions', {'provider': 'codex', 'title': 'Native'}))['created']
        sid = native['id']
        self.assertEqual(native['provider'], 'codex')
        self.success(self.call('PATCH', f'/sessions/{sid}/context',
                     {'revision': 0, 'config': web_session_context.defaults() | {'tone': 'native'}}))
        self.assertEqual(web_session_context.get(self.db, sid)['config']['tone'], 'native')
        self.success(self.call('PATCH', f'/sessions/{sid}', {'title': 'Native updated'}))
        self.assertEqual(next(row['title'] for row in self.raw()['sessions'] if row['id'] == sid), 'Native updated')
        model = self.success(self.call('POST', f'/sessions/{sid}/model', {'model': 'native-updated'}))
        self.assertEqual(model['model'], 'native-updated')
        self.incomplete()
        with closing(versions.connect(self.db)) as conn, conn:
            conn.execute("INSERT INTO web_message_versions VALUES (?, ?, ?, 'edit', 1, 1, 1)", (OTHER, sid, sid))
        self.denied(self.call('DELETE', f'/conversations/{sid}'), UNAVAILABLE, 503)
        self.success(self.call('POST', f'/sessions/{sid}/version-selection', {'version_id': sid}))
        self.assertEqual(self.mark_count('finish'), 0)
        self.assertEqual(self.sql("SELECT json_extract(meta, '$.version_copy') FROM messages "
                                  "WHERE json_extract(meta, '$.api_session')=?", (w.FIRST,)), [(None,)])
        self.success(self.call('POST', f'/sessions/{sid}/retire'))
        self.success(self.call('DELETE', f'/sessions/{sid}'))
        self.assertTrue(any(row['id'] == sid for row in self.raw()['deleted_sessions']))
        mid = int((self.folder / 'accepted-api-message').read_text())
        accepted = self.success(self.call('POST', '/ingest', {'id': mid, 'session_id': ROOT, 'text': 'fixture input'},
                                          direct=True))
        self.assertTrue(accepted['queued'])
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            [(status, reply)] = self.sql('SELECT status,reply_id FROM api_web_generations WHERE message_id=?', (mid,))
            if status == 'completed':
                break
            time.sleep(.05)
        self.assertEqual(status, 'completed')
        self.assertEqual(self.sql('SELECT text FROM messages WHERE id=?', (reply,)), [('fixture reply',)])


class FenceUnitTests(unittest.TestCase):
    def test_policy_is_default_off_and_immutable_and_requires_fixed_operation(self):
        default = ingress.LegacyApiIngressFence()
        self.assertFalse(default.enabled)
        with self.assertRaises(FrozenInstanceError):
            default.enabled = True
        with self.assertRaises(TypeError):
            ingress.LegacyApiIngressFence(enabled=1)
        with self.assertRaises(TypeError):
            default.require_legacy_allowed('/app/sessions')

    def test_readonly_sqlite_connector_enforces_mode_ro_even_without_query_only(self):
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as folder:
            database = Path(folder) / 'test with ? separator.db'
            with closing(sqlite3.connect(database)) as conn, conn:
                conn.execute('CREATE TABLE existing (id INTEGER)')
            with closing(versions._open_readonly(database)) as conn:
                self.assertEqual(conn.execute('SELECT * FROM existing').fetchall(), [])
                with self.assertRaisesRegex(sqlite3.OperationalError, 'readonly'):
                    conn.execute('CREATE TABLE impossible (id INTEGER)')


if __name__ == '__main__':
    serve(*sys.argv[1:])
