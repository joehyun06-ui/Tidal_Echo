"""Authenticated real HTTP and subprocess recovery for GM-02Y."""

from contextlib import ExitStack
from http import client as tcp
import json
import os
from pathlib import Path
import select
import socket
import stat
import subprocess
import sys
from threading import RLock
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from backend import session_lifecycle_http_global_config as wire
from backend import session_lifecycle_http_provider_config as http
from backend import session_lifecycle_http_sessions as u
from backend import session_lifecycle_http_structural_sessions as v
from backend import session_lifecycle_http_versions as w
from backend import session_lifecycle_legacy_ingress_fence as ingress
from backend import session_lifecycle_private_provider_config as provider
from backend.session_lifecycle_coordination import fcntl
from backend.tests import test_session_lifecycle_private_provider_config as y
from backend.tests.test_session_lifecycle_http_global_config import LOOP_TOKEN, RELAY_BEARER
from backend.tests import test_session_lifecycle_http_structural_sessions as support
from backend.tests.test_session_lifecycle_private_publish_metadata import bindings_at, store_at

PUBLIC, INNER = '/app/provider/api/config', '/loop/provider/api/config'
TOKEN = http.candidate_internal_token(LOOP_TOKEN)
BEARER = [('Authorization', 'Bearer ' + RELAY_BEARER)]


def serve(role, kind, fence, mode, fd):
    from fastapi import FastAPI, Request
    import uvicorn

    folder = Path(os.environ['LOOP_CONFIG']).parent
    listener = socket.socket(fileno=int(fd))
    marks = folder / 'packet-io'

    def deny(*args, **kwargs):
        raise AssertionError('unexpected provider network or transform')

    class Server(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets=sockets)
            print('ready', flush=True)

    def fault(step):
        if step == mode:
            os._exit(77)

    with ExitStack() as stack:
        if role == 'relay':
            from backend import p3_relay_app as module
            # HTTP ingress can only contact the designated loop in this process.
            peer = ('127.0.0.1', urlsplit(os.environ['RELAY_LOOP_INGEST_URL']).port)
            connect, lookup = socket.socket.connect, socket.getaddrinfo

            def local_connect(sock, addr):
                if addr != peer:
                    deny()
                return connect(sock, addr)

            def local_lookup(host, port, *args, **kwargs):
                if (host, port) != peer:
                    deny()
                return lookup(host, port, *args, **kwargs)

            stack.enter_context(patch('socket.socket.connect', local_connect))
            stack.enter_context(patch('socket.getaddrinfo', local_lookup))
            for name in y.ALL_NETWORK[4:]:
                stack.enter_context(patch(name, side_effect=deny))
            app = module.app
        else:
            from examples import api_loop as legacy
            if kind == 'guard':
                from examples import api_loop_provider_guard as module
            elif kind == 'canary':
                from examples import api_loop_codex_canary as module
            else:
                module = legacy
            app = module.app
            if kind == 'old-loop':
                from backend.provider_settings import read_body, save_api_config
                app = FastAPI()

                @app.post(INNER)
                async def old_write(request: Request):
                    legacy.check_internal_auth(request)
                    return save_api_config(legacy, await read_body(request))
            elif mode != 'missing':
                bindings = bindings_at(folder, True, fault=fault)
                packet_store = store_at(folder, bindings, lambda _: mode != 'denied-packet')
                if mode == 'denied-command':
                    bindings.guard = lambda _: None
                adapter = provider.PrivateProviderApiConfig(
                    legacy, bindings=bindings, session_lock=RLock(), packet_store=packet_store, enabled=True,
                )
                http.install(app, http.ProviderApiConfigHttpFixture(adapter, **y.IDS))

                def track(method):
                    def call(*args, **kwargs):
                        with marks.open('a') as output:
                            output.write(method.__name__ + '\n')
                        return method(*args, **kwargs)
                    return call

                for name in ('load', 'prepare', '_retry_prepare'):
                    stack.enter_context(patch.object(packet_store, name, track(getattr(packet_store, name))))
                if mode == 'recover-only':
                    stack.enter_context(patch.object(provider, 'provider_material_binding', side_effect=deny))
            y.block_network(stack)

            @app.middleware('http')
            async def inspect_local_ingress(request, call_next):
                if request.url.path == INNER and request.headers.get(wire.INTERNAL_TOKEN_HEADER) == TOKEN:
                    assert 'authorization' not in request.headers
                    assert not request.url.query
                    (folder / 'loop-candidate-authenticated').touch()
                return await call_next(request)

        if fence == 'on':
            ingress.install(app, ingress.LegacyApiIngressFence(enabled=True))
        Server(uvicorn.Config(app, lifespan='off', access_log=False, log_level='warning')).run(sockets=[listener])


def headers(phase, rid, sha=None, *, bearer=True, token=None):
    result = [(wire.PROTOCOL_HEADER, http.PROTOCOL), (wire.PHASE_HEADER, phase), (wire.REQUEST_ID_HEADER, rid)]
    if bearer:
        result.extend(BEARER)
    if token is not None:
        result.append((wire.INTERNAL_TOKEN_HEADER, token))
    if phase == 'prepare':
        result.append((wire.CREATED_AT_HEADER, y.STAMP))
    elif sha is not None:
        result.append((wire.PACKET_SHA_HEADER, sha))
    return result


@unittest.skipUnless(os.name == 'posix' and fcntl is not None, 'private POSIX HTTP fixtures')
class ProviderConfigHttpTests(y.ProviderFixture, unittest.TestCase):
    port = support.StructuralHttpTests.port
    request = support.StructuralHttpTests.request
    stop = staticmethod(support.StructuralHttpTests.stop)

    def setUp(self):
        super().setUp()
        self.listeners = {}
        for role in ('loop', 'relay'):
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.addCleanup(listener.close)
            listener.bind(('127.0.0.1', 0))
            listener.listen(16)
            self.listeners[role] = listener

    def start(self, role, *, kind='base', fence=True, mode='ready'):
        listener = self.listeners[role]
        env = dict(PATH=os.defpath, LOOP_CONFIG=str(self.path), RELAY_DB=str(self.db), RELAY_SECRET=RELAY_BEARER,
                   API_LOOP_INTERNAL_TOKEN=LOOP_TOKEN, RENDER_TELEGRAM_MVP='false', CODEX_CONTROL_ENABLED='false',
                   RELAY_BRAIN_FILE=str(self.folder / 'brain'), RELAY_UPLOAD_DIR=str(self.folder / 'uploads'),
                   RELAY_LOOP_INGEST_URL=f'http://127.0.0.1:{self.port("loop")}/loop/ingest',
                   LEGACY_CHAT_BRIDGE_TOKEN='synthetic-legacy-bridge-y-fixture-value',
                   LEGACY_CHAT_BRIDGE_SESSION='fixture-session', RENDER_PERSISTENT_ROOT=str(self.folder))
        command = [sys.executable, '-u', '-m', 'backend.tests.test_session_lifecycle_http_provider_config',
                   role, kind, 'on' if fence else 'off', mode, str(listener.fileno())]
        child = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                 pass_fds=(listener.fileno(),), env=env)
        self.addCleanup(self.stop_checked, child)
        if not select.select([child.stdout], [], [], 45)[0] or child.stdout.readline() != 'ready\n':
            _, error = self.stop(child)
            self.fail(f'{role} failed to start: {error}')
        return child

    def stop_checked(self, child):
        stdout, stderr = self.stop(child)
        for material in (y.K1, y.K2, y.K3, RELAY_BEARER, LOOP_TOKEN, TOKEN):
            self.assertNotIn(material, stdout + stderr)

    def pair(self, *, kind='base', fence=True, relay_fence=None, mode='ready'):
        loop = self.start('loop', kind=kind, fence=fence, mode=mode)
        self.start('relay', fence=fence if relay_fence is None else relay_fence)
        return loop

    def call(self, phase, rid, body=b'', sha=None):
        return self.request('POST', PUBLIC, headers(phase, rid, sha), body)

    def assert_response_safe(self, raw):
        self.assert_request_media_safe(raw)
        for value in (RELAY_BEARER, LOOP_TOKEN, TOKEN, str(self.folder), 'material_binding',
                      'source_route_digest', 'target_route_digest', 'command_digest'):
            self.assertNotIn(value.encode(), raw)

    def assert_error(self, reply, status, category):
        self.assertEqual(reply[:2], (status, {'ok': False, 'error': category}), reply[2])
        self.assert_response_safe(reply[2])

    def reference(self, rid, body):
        result = self.call('prepare', rid, body)
        self.assertEqual(result[0], 200, result[2])
        self.assert_response_safe(result[2])
        value = result[1]
        self.assertEqual(value, {'ok': True, 'phase': 'prepared', 'schema': wire.REFERENCE_SCHEMA,
                                 'packet_sha': value['packet_sha'], 'request_id': rid})
        return value['packet_sha']

    def state(self, phase, rid, sha, expected, body=b''):
        result = self.call(phase, rid, body, sha)
        self.assertEqual(result[:2], (200, {'ok': True, 'phase': phase, 'request_id': rid, 'state': expected}),
                         result[2])
        self.assert_response_safe(result[2])

    def test_legacy_post_and_get_are_unchanged_when_fence_disabled(self):
        self.pair(fence=False, mode='missing')
        old = {'url': y.URL, 'model': y.MODEL, 'has_key': True, 'scope': 'all_api_sessions'}
        get = self.request('GET', PUBLIC, BEARER)
        self.assertEqual(get[:2], (200, old))
        self.assert_response_safe(get[2])
        self.assertEqual(self.request('POST', PUBLIC, BEARER, {'url': y.URL, 'model': 'reuse'})[0], 200)
        self.assertEqual(json.loads(self.path.read_text())['main_chain'], [y.replacement(y.K1, model='reuse')])
        denied = self.request('POST', PUBLIC, BEARER, {'url': y.NEW_URL, 'model': 'other'})
        self.assertEqual(denied[:2], (400, {'detail': 'provider_key_required'}))
        self.assertEqual(self.request('POST', PUBLIC, BEARER, y.replacement(url=y.NEW_URL))[0], 200)
        self.assertEqual(json.loads(self.path.read_text())['main_chain'], [y.replacement(url=y.NEW_URL)])
        self.assertFalse(self.packet_files())

    def test_fence_on_missing_candidate_and_get_read_only_at_both_layers(self):
        self.pair(mode='missing')
        self.assert_error(self.request('POST', PUBLIC, BEARER, y.replacement()), 409, 'gm02_candidate_required')
        internal = [(wire.INTERNAL_TOKEN_HEADER, LOOP_TOKEN)]
        self.assert_error(self.request('POST', INNER, internal, y.replacement(), role='loop'), 409,
                          'gm02_candidate_required')
        self.assert_error(self.call('prepare', 'missing', y.replacement()), 503, 'unavailable')
        before = self.unchanged_snapshot()
        data = self.request('GET', PUBLIC, BEARER)
        self.assertEqual(data[:2], (200, {'url': y.URL, 'model': y.MODEL, 'has_key': True,
                                         'scope': 'all_api_sessions'}))
        self.assert_response_safe(data[2])
        self.assertEqual(self.unchanged_snapshot(), before)
        self.assertEqual(self.journal(), [])

    def test_mount_owners_fence_the_inner_post_even_with_relay_fence_off(self):
        self.start('relay', fence=False)
        for kind in ('guard', 'canary'):
            with self.subTest(kind=kind):
                loop = self.start('loop', kind=kind, mode='missing')
                self.assert_error(self.request('POST', PUBLIC, BEARER, y.replacement()), 409,
                                  'gm02_candidate_required')
                self.assert_error(self.request('POST', INNER, [(wire.INTERNAL_TOKEN_HEADER, LOOP_TOKEN)],
                                               y.replacement(), role='loop'), 409, 'gm02_candidate_required')
                self.assert_error(self.call('prepare', 'missing', y.replacement()), 503, 'unavailable')
                self.stop_checked(loop)

    def test_candidate_strict_bearer_and_wrong_internal_token_before_packet_io(self):
        self.pair(kind='guard')
        outer = headers('prepare', 'auth', bearer=False)
        for path, auth in ((PUBLIC, []), (PUBLIC + '?token=' + RELAY_BEARER, []),
                           (PUBLIC + '?token=' + RELAY_BEARER, BEARER), (PUBLIC, BEARER * 2)):
            self.assert_error(self.request('POST', path, outer + auth, y.replacement()), 401, 'unauthorized')
        peer_tokens = [module.candidate_internal_token(LOOP_TOKEN) for module in (wire, u, v, w)]
        for token in (LOOP_TOKEN, *peer_tokens):
            internal = headers('prepare', 'auth', bearer=False, token=token)
            self.assert_error(self.request('POST', INNER, internal, y.replacement(), role='loop'), 401,
                              'unauthorized')
        for module, path in ((wire, '/loop/config'), (u, '/loop/sessions'),
                             (v, '/loop/sessions/api-root/fork'), (w, '/loop/sessions/api-root/versions')):
            internal = [(wire.PROTOCOL_HEADER, module.PROTOCOL), (wire.INTERNAL_TOKEN_HEADER, TOKEN)]
            self.assert_error(self.request('POST', path, internal, y.replacement(), role='loop'), 401, 'unauthorized')
        self.assertFalse((self.folder / 'packet-io').exists())
        self.assertFalse(self.packet_files())
        self.reference('auth', y.replacement())
        self.assertTrue((self.folder / 'loop-candidate-authenticated').exists())

    def test_old_loop_rejects_y_credential_and_remains_unchanged(self):
        self.pair(kind='old-loop', fence=False)
        before = self.unchanged_snapshot()
        result = self.request('POST', INNER, headers('prepare', 'old', bearer=False, token=TOKEN),
                              y.replacement(), role='loop')
        self.assertEqual(result[:2], (401, {'detail': 'unauthorized'}))
        self.assert_error(self.call('prepare', 'old', y.replacement()), 502, 'uncertain_upstream')
        self.assertEqual(self.unchanged_snapshot(), before)

    def test_prepared_replace_resupply_wrong_key_and_recover_absent(self):
        self.pair(kind='guard')
        before = self.unchanged_snapshot()
        sha = self.reference('rotate', y.replacement())
        self.assertEqual(self.unchanged_snapshot(), before)
        self.state('recover', 'rotate', sha, 'absent')
        self.assert_error(self.call('recover', 'rotate', {'key': y.K2}, sha), 400, 'invalid_request')
        self.assert_error(self.call('execute', 'rotate', b'', sha), 400, 'invalid_request')
        self.assert_error(self.call('execute', 'rotate', {'key': y.K1}, sha), 409, 'conflict')
        self.assertEqual(self.journal(), [])
        self.assertEqual(self.unchanged_snapshot(), before)
        self.state('execute', 'rotate', sha, 'committed', {'key': y.K2})
        self.assertEqual(json.loads(self.path.read_text())['main_chain'], [y.replacement()])
        self.assert_request_media_safe(self.packet_files()[0].read_bytes())
        self.assert_request_media_safe(self.journal()[0][1].encode())

    def test_prepare_reuse_new_url_requirement_and_exact_prepare_identity(self):
        self.pair()
        self.assert_error(self.call('prepare', 'url', {'url': y.NEW_URL, 'model': y.MODEL}), 400,
                          'provider_key_required')
        self.assertFalse(self.packet_files())
        sha = self.reference('url', y.replacement(url=y.NEW_URL))
        self.assertEqual(self.reference('url', y.replacement(url=y.NEW_URL)), sha)
        self.assert_error(self.call('prepare', 'url', y.replacement(y.K1, url=y.NEW_URL)), 409, 'conflict')
        self.state('execute', 'url', sha, 'committed', {'key': y.K2})
        reuse = self.reference('reuse', {'url': y.NEW_URL, 'model': 'changed'})
        self.assert_error(self.call('execute', 'reuse', {'key': y.K2}, reuse), 400, 'invalid_request')
        self.state('execute', 'reuse', reuse, 'committed')
        self.assertEqual(json.loads(self.path.read_text())['main_chain'], [y.replacement(url=y.NEW_URL, model='changed')])

    def test_execute_cannot_change_url_model_or_request_and_prepare_is_strict(self):
        self.pair()
        sha = self.reference('fixed', y.replacement())
        bad = ({'key': y.K2, 'url': y.NEW_URL}, {'key': y.K2, 'model': 'changed'}, {'key': y.K2, 'request_id': 'other'},
               {'key': None}, {'key': ''}, {'key': ['invalid']}, {'key': 'x' * 8193},
               b'{"key":"x","key":"y"}', b' ' * 16385)
        for body in bad:
            self.assert_error(self.call('execute', 'fixed', body, sha), 400, 'invalid_request')
        for body in ({'url': None, 'model': y.MODEL}, {'url': y.URL, 'model': 1},
                     y.replacement() | {'other': True}, y.replacement(model=y.K2),
                     y.replacement(url=y.URL + '/' + y.K2)):
            self.assert_error(self.call('prepare', 'bad', body), 400, 'invalid_request')
        self.assert_error(self.call('prepare', y.K2, y.replacement()), 400, 'invalid_request')
        self.assertEqual(len(self.packet_files()), 1)
        self.assertEqual(self.journal(), [])

    def test_http_packet_and_command_authorization_are_independent(self):
        for mode in ('denied-packet', 'denied-command'):
            with self.subTest(mode=mode):
                if mode == 'denied-packet':
                    loop = self.pair(mode=mode)
                else:
                    loop = self.start('loop', mode=mode)
                self.assert_error(self.call('prepare', 'denied', y.replacement()), 401, 'unauthorized')
                self.assertFalse(self.packet_files())
                self.assertEqual(self.journal(), [])
                self.stop_checked(loop)

    def test_exact_retry_after_config_drift_and_historical_rotation(self):
        self.pair()
        first = self.reference('first', y.replacement())
        stale = self.reference('stale', y.replacement(y.K3, url=y.NEW_URL))
        self.state('execute', 'first', first, 'committed', {'key': y.K2})
        self.assertEqual(self.reference('stale', y.replacement(y.K3, url=y.NEW_URL)), stale)
        self.assert_error(self.call('execute', 'stale', {'key': y.K3}, stale), 409, 'conflict')
        later = self.reference('later', y.replacement(y.K3, url=y.NEW_URL))
        self.state('execute', 'later', later, 'committed', {'key': y.K3})
        self.state('execute', 'first', first, 'already_committed')
        self.state('recover', 'first', first, 'already_committed')
        self.assertEqual(json.loads(self.path.read_text())['main_chain'], [y.replacement(y.K3, url=y.NEW_URL)])
        for file in self.packet_files():
            self.assert_request_media_safe(file.read_bytes())
        for _, request, *_ in self.journal():
            self.assert_request_media_safe(request.encode())

    def test_http_process_crashes_stage_and_publish_recover_without_material(self):
        self.start('relay')
        for index, point in enumerate(('after_intent', 'after_publish')):
            with self.subTest(point=point):
                loop = self.start('loop', mode=point)
                rid = f'crash-{index}'
                body = y.replacement(model=f'model-{index}')
                sha = self.reference(rid, body)
                self.assert_error(self.call('execute', rid, {'key': y.K2}, sha), 502, 'uncertain_upstream')
                self.assertEqual(loop.wait(timeout=10), 77)
                self.stop_checked(loop)
                _, request, state, stage_name, generation = next(row for row in self.journal() if row[0] == rid)
                self.assertEqual((state, generation), ('staged', None))
                self.assert_request_media_safe(request.encode())
                stage = self.folder / stage_name
                if index == 0:
                    self.assertEqual(stat.S_IMODE(stage.stat().st_mode), 0o600)
                    self.assertEqual(json.loads(stage.read_bytes())['main_chain'], [body])
                    old_config = json.loads(self.path.read_text())
                    self.assertEqual(old_config, y.INITIAL)
                else:
                    self.assertFalse(stage.exists())
                    self.assertEqual(json.loads(self.path.read_text())['main_chain'], [body])
                packets_before = [file.read_bytes() for file in self.packet_files()]
                recovered = self.start('loop', mode='recover-only')
                self.state('recover', rid, sha, 'committed')
                self.state('execute', rid, sha, 'already_committed')
                self.assertEqual([file.read_bytes() for file in self.packet_files()], packets_before)
                self.assertEqual(json.loads(self.path.read_text())['main_chain'], [body])
                self.assertEqual(self.writer.observe().generation, index + 1)
                self.stop_checked(recovered)


class ProviderConfigWireTests(unittest.TestCase):
    def test_timeout_sends_secret_once_without_retry_or_recovery(self):
        client = Mock(spec=tcp.HTTPConnection)
        client.getresponse.side_effect = TimeoutError('synthetic upstream timeout')
        raw = json.dumps({'key': y.K2}).encode()
        envelope = wire.CandidateRequest('execute', 'fixture', packet_sha='0' * 64)
        with patch('http.client.HTTPConnection', return_value=client) as constructor:
            with self.assertRaisesRegex(wire.CandidateError, 'uncertain_upstream'):
                http._relay('http://127.0.0.1:3100', TOKEN, envelope, raw)
        constructor.assert_called_once()
        client.request.assert_called_once()
        self.assertEqual(client.request.call_args.args, ('POST', INNER))
        self.assertEqual(client.request.call_args.kwargs['body'], raw)
        client.close.assert_called_once()


if __name__ == '__main__':
    serve(*sys.argv[1:])
