"""Authenticated Z context routes, enforced fencing and actual HTTP restart."""

from contextlib import ExitStack
from http import client as tcp
import os
from pathlib import Path
import select
import socket
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

from backend import session_lifecycle_http_context as http
from backend import session_lifecycle_http_global_config as wire
from backend import session_lifecycle_http_provider_config as y_wire
from backend import session_lifecycle_http_sessions as u
from backend import session_lifecycle_http_structural_sessions as v
from backend import session_lifecycle_http_versions as w
from backend import session_lifecycle_legacy_ingress_fence as ingress
from backend import session_lifecycle_private_context as z, web_session_context as context
from backend.session_lifecycle_coordination import fcntl
from backend.tests import test_session_lifecycle_http_structural_sessions as support
from backend.tests import test_session_lifecycle_private_context as fixtures
from backend.tests import test_session_lifecycle_private_provider_config as y
from backend.tests.test_session_lifecycle_http_global_config import LOOP_TOKEN, RELAY_BEARER
from backend.tests.test_session_lifecycle_private_publish_metadata import bindings_at, store_at

PUBLIC = '/app/sessions/api-root/context'
INNER = '/loop/sessions/api-root/context'
TOKEN = http.candidate_internal_token(LOOP_TOKEN)
BEARER = [('Authorization', 'Bearer ' + RELAY_BEARER)]


def serve(role, fence, mode, fd):
    import uvicorn

    class Server(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets=sockets)
            print('ready', flush=True)

    folder = Path(os.environ['LOOP_CONFIG']).parent
    sock = socket.socket(fileno=int(fd))
    with ExitStack() as stack:
        if role == 'relay':
            from backend import p3_codex_relay_app as module
        else:
            from examples import api_loop_codex_canary as module
            y.block_network(stack)
            if mode != 'missing':
                bindings = bindings_at(folder, True)
                packet_store = store_at(folder, bindings, lambda _: mode != 'denied')

                def fault(point):
                    if point == mode:
                        os._exit(77)

                adapter = z.PrivateApiSessionContextSave(
                    module.INTEGRATION.session_authority, folder / 'relay.db', bindings=bindings,
                    session_lock=module.INTEGRATION._session_lock, packet_store=packet_store, enabled=True, fault=fault)
                http.install(module.app, http.SessionContextHttpFixture(adapter, **fixtures.IDS))
        if fence == 'on':
            ingress.install(module.app, ingress.LegacyApiIngressFence(enabled=True))
        Server(uvicorn.Config(module.app, lifespan='off', access_log=False, log_level='warning')).run(sockets=[sock])


def headers(phase, rid=None, source=None, packet=None, *, bearer=True, token=None):
    result = [(wire.PROTOCOL_HEADER, http.PROTOCOL), (wire.PHASE_HEADER, phase)]
    if bearer:
        result.extend(BEARER)
    if token is not None:
        result.append((wire.INTERNAL_TOKEN_HEADER, token))
    if rid is not None:
        result.append((wire.REQUEST_ID_HEADER, rid))
    if source is not None:
        result.extend(((wire.CREATED_AT_HEADER, fixtures.STAMP), (http.CONTEXT_SHA, source)))
    if packet is not None:
        result.append((wire.PACKET_SHA_HEADER, packet))
    return result


@unittest.skipUnless(os.name == 'posix' and fcntl is not None, 'private POSIX HTTP fixtures')
class ContextHttpTests(y.ProviderFixture, unittest.TestCase):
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

    def start(self, role, *, fence=True, mode='ready'):
        listener = self.listeners[role]
        env = dict(PATH=os.defpath, LOOP_CONFIG=str(self.path), RELAY_DB=str(self.db), RELAY_SECRET=RELAY_BEARER,
                   API_LOOP_INTERNAL_TOKEN=LOOP_TOKEN, RENDER_TELEGRAM_MVP='false', CODEX_CONTROL_ENABLED='false',
                   RELAY_BRAIN_FILE=str(self.folder / 'brain'), RELAY_UPLOAD_DIR=str(self.folder / 'uploads'),
                   RELAY_LOOP_INGEST_URL=f'http://127.0.0.1:{self.port("loop")}/loop/ingest',
                   LEGACY_CHAT_BRIDGE_TOKEN='synthetic-legacy-bridge-z-fixture-value',
                   LEGACY_CHAT_BRIDGE_SESSION='fixture-session', RENDER_PERSISTENT_ROOT=str(self.folder))
        command = [sys.executable, '-u', '-m', 'backend.tests.test_session_lifecycle_http_context',
                   role, 'on' if fence else 'off', mode, str(listener.fileno())]
        child = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                 pass_fds=(listener.fileno(),), env=env)
        self.addCleanup(self.stop, child)
        if not select.select([child.stdout], [], [], 45)[0] or child.stdout.readline() != 'ready\n':
            _, error = self.stop(child)
            self.fail(f'{role} failed to start: {error}')
        return child

    def pair(self, mode='ready', *, fence=True, relay_fence=None):
        child = self.start('loop', mode=mode, fence=fence)
        self.start('relay', fence=fence if relay_fence is None else relay_fence)
        return child

    def result(self, response, status):
        self.assertEqual(response[0], status, response[2])
        for item in (str(self.folder), RELAY_BEARER, LOOP_TOKEN, TOKEN, 'receipt_seal'):
            self.assertNotIn(item.encode(), response[2])
        return response[1]

    def basis(self):
        result = self.result(self.request('GET', PUBLIC, headers('basis')), 200)
        self.assertEqual(result['schema'], z.BASIS_SCHEMA)
        self.assertEqual(result['session_id'], fixtures.ROOT)
        self.assertEqual(len(result['state_sha']), 64)
        return result

    def prepared(self, rid, basis, body=fixtures.BODY):
        result = self.result(self.request('PATCH', PUBLIC, headers('prepare', rid, basis['state_sha']), body), 200)
        self.assertEqual(result['phase'], 'prepared')
        return result['packet_sha']

    def test_legacy_get_and_patch_with_fence_off(self):
        self.pair(fence=False)
        initial = self.unchanged_snapshot()
        result = self.result(self.request('GET', PUBLIC, BEARER), 200)
        self.assertEqual(result, context.get(self.db, fixtures.ROOT))
        self.assertEqual(self.unchanged_snapshot(), initial)
        saved = self.result(self.request('PATCH', PUBLIC, BEARER, fixtures.BODY), 200)
        self.assertEqual(saved['revision'], 1)

    def test_cutover_fences_api_at_both_layers_but_retains_codex_patch(self):
        self.advance(lambda cfg: cfg | {'sessions': [*cfg['sessions'], {'id': 'codex-one', 'provider': 'codex'}]})
        self.pair(mode='missing')
        ordinary = [(wire.INTERNAL_TOKEN_HEADER, LOOP_TOKEN)]
        for path, auth, role in ((PUBLIC, BEARER, 'relay'), (INNER, ordinary, 'loop')):
            result = self.result(self.request('PATCH', path, auth, fixtures.BODY, role=role), 409)
            self.assertEqual(result['error'], 'gm02_candidate_required')
        self.result(self.request('GET', PUBLIC, headers('basis')), 503)
        self.result(self.request('GET', PUBLIC, BEARER), 200)
        self.result(self.request('PATCH', '/app/sessions/codex-one/context', BEARER, fixtures.BODY), 200)

    def test_direct_loop_fence_also_projects_through_an_unfenced_relay(self):
        self.pair(relay_fence=False)
        result = self.result(self.request('PATCH', PUBLIC, BEARER, fixtures.BODY), 409)
        self.assertEqual(result['error'], 'gm02_candidate_required')

    def test_basis_auth_shape_provider_and_readonly_behavior(self):
        self.advance(lambda cfg: cfg | {'sessions': [*cfg['sessions'], {'id': 'codex-one', 'provider': 'codex'}]})
        self.pair()
        before = self.unchanged_snapshot()
        bare = headers('basis', bearer=False)
        self.result(self.request('GET', PUBLIC, bare), 401)
        self.result(self.request('GET', PUBLIC + '?token=' + RELAY_BEARER, bare + BEARER), 401)
        self.result(self.request('GET', PUBLIC, bare + BEARER * 2), 401)
        self.result(self.request('GET', PUBLIC, headers('basis', 'bad')), 400)
        self.result(self.request('GET', PUBLIC, headers('basis'), b'{}'), 400)
        self.result(self.request('GET', '/app/sessions/codex-one/context', headers('basis')), 503)
        self.assertEqual(self.basis()['config'], context.defaults())
        self.assertEqual(self.unchanged_snapshot(), before)
        self.assertFalse(self.packet_files())

    def test_token_isolation_and_packet_authorization(self):
        self.pair(mode='denied')
        source = self.basis()['state_sha']
        before = self.unchanged_snapshot()
        for module in (wire, u, v, w, y_wire):
            peer = module.candidate_internal_token(LOOP_TOKEN)
            result = self.request('PATCH', INNER, headers('prepare', 'r', source, bearer=False, token=peer),
                                  fixtures.BODY, role='loop')
            self.result(result, 401)
        for module, method, path in (
                (wire, 'POST', '/loop/config'), (u, 'POST', '/loop/sessions'),
                (v, 'POST', '/loop/sessions/api-root/fork'), (w, 'POST', '/loop/sessions/api-root/versions'),
                (y_wire, 'POST', '/loop/provider/api/config')):
            peer_headers = [(wire.PROTOCOL_HEADER, module.PROTOCOL), (wire.INTERNAL_TOKEN_HEADER, TOKEN)]
            self.result(self.request(method, path, peer_headers, role='loop'), 401)
        self.assertFalse(self.packet_files())
        self.result(self.request('PATCH', PUBLIC, headers('prepare', 'r', source), fixtures.BODY), 401)
        self.assertEqual(self.unchanged_snapshot(), before)

    def test_retry_old_basis_and_history_preserve_later_config(self):
        self.pair()
        initial = self.basis()
        sha = self.prepared('first', initial)
        before = self.unchanged_snapshot()
        for phase in ('execute', 'recover'):
            self.result(self.request('PATCH', PUBLIC, headers(phase, 'first', packet=sha), b'{}'), 400)
        result = self.result(self.request('PATCH', PUBLIC, headers('recover', 'first', packet=sha)), 200)
        self.assertEqual(result['state'], 'absent')
        self.assertEqual(self.unchanged_snapshot(), before)
        self.result(self.request('PATCH', PUBLIC, headers('execute', 'first', packet=sha)), 200)
        self.assertEqual(self.prepared('first', initial), sha)
        stale = headers('prepare', 'late', initial['state_sha'])
        self.result(self.request('PATCH', PUBLIC, stale, fixtures.BODY), 409)
        self.assertEqual(len(self.packet_files()), 1)
        current = self.basis()
        second = {'revision': 1, 'config': current['config'] | {'tone': 'second'}}
        another = self.prepared('second', current, second)
        self.result(self.request('PATCH', PUBLIC, headers('execute', 'second', packet=another)), 200)
        historic = self.result(self.request('PATCH', PUBLIC, headers('recover', 'first', packet=sha)), 200)
        self.assertEqual((historic['state'], historic['revision']), ('already_committed', 1))
        self.assertEqual(self.basis()['config']['tone'], 'second')

    def test_http_restart_after_commit_response_loss(self):
        loop = self.pair(mode='after_commit')
        sha = self.prepared('crash', self.basis())
        failure = self.result(self.request('PATCH', PUBLIC, headers('execute', 'crash', packet=sha)), 502)
        self.assertEqual(failure['error'], 'uncertain_upstream')
        self.assertEqual(loop.wait(timeout=10), 77)
        self.stop(loop)
        before = self.unchanged_snapshot()
        self.start('loop')
        result = self.result(self.request('PATCH', PUBLIC, headers('recover', 'crash', packet=sha)), 200)
        self.assertEqual((result['state'], result['revision']), ('already_committed', 1))
        self.assertEqual(self.unchanged_snapshot(), before)


class ContextHttpTransportTests(unittest.TestCase):
    def test_timeout_makes_only_one_attempt(self):
        conn = Mock(spec=tcp.HTTPConnection)
        conn.getresponse.side_effect = TimeoutError('fixture')
        envelope = wire.CandidateRequest('execute', 'r', packet_sha='0' * 64)
        with patch('http.client.HTTPConnection', return_value=conn):
            with self.assertRaisesRegex(wire.CandidateError, 'uncertain_upstream'):
                http._relay('http://127.0.0.1:3100', TOKEN, fixtures.ROOT, envelope, None, b'')
        conn.request.assert_called_once()


if __name__ == '__main__':
    serve(*sys.argv[1:])
