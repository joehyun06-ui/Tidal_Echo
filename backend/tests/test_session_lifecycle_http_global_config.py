"""Exercise the real GM-02T relay and loop routes over loopback TCP."""
from contextlib import ExitStack, closing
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
import unittest
from unittest.mock import Mock, patch

from fastapi import Request

from backend import session_lifecycle_http_global_config as http
from backend.session_lifecycle_config_writer import WriteRequest
from backend.session_lifecycle_coordination import fcntl
from backend.session_lifecycle_private_global_config import history_packet_access
from backend.tests.test_session_lifecycle_model_migration import MODEL_TOKEN, NEW, OLD, RAW, SECRET, URL
from backend.tests.test_session_lifecycle_private_global_config import ENV_KEY, ENV_URL, STAMP, WHO, bind


RELAY_BEARER = 'synthetic-relay-bearer-gm02t-fixture'
LOOP_TOKEN = 'synthetic-loop-internal-gm02t-fixture'
INTERNAL = http.candidate_internal_token(LOOP_TOKEN)
HISTORY = '/app/loop_config'
MODEL = '/app/provider/model'
WIRE = '/loop/config'
EXACT_HEADERS = {'host', 'content-length', 'accept-encoding', http.INTERNAL_TOKEN_HEADER, http.PROTOCOL_HEADER,
                 http.PHASE_HEADER, http.REQUEST_ID_HEADER}


WORKER = """
from contextlib import ExitStack
import os, socket, sys
from pathlib import Path
from threading import RLock
from unittest.mock import patch
from fastapi import FastAPI, Request
import uvicorn

from backend.tests.test_session_lifecycle_http_global_config import INTERNAL, RELAY_BEARER, WIRE
from backend.session_lifecycle_http_global_config import INTERNAL_TOKEN_HEADER, PROTOCOL_HEADER
from backend.tests.test_session_lifecycle_private_global_config import NETWORK_CALLS, WHO, adapter_at, bind, routes

role, mode, fd = sys.argv[1:]
path = Path(os.environ['LOOP_CONFIG'])
sock = socket.socket(fileno=int(fd))

def denied(*args, **kwargs):
    raise AssertionError('unexpected provider, network, or original request reconstruction')

def fault(step):
    if mode == 'crash' and step == 'after_intent':
        os._exit(79)

class Server(uvicorn.Server):
    async def startup(self, sockets=None):
        await super().startup(sockets=sockets)
        print('ready', flush=True)

with ExitStack() as stack:
    bindings = bind(path, fault=fault)
    if mode == 'command-denied':
        bindings.guard = lambda _: None
    guard = (lambda _: False) if mode == 'packet-denied' else (lambda _: True)
    who = {**WHO, 'auth_context': 'epoch-2'} if mode == 'new-epoch' else WHO
    if role == 'loop':
        from examples import api_loop as module
        module.env_routes = routes
        if mode == 'legacy-peer':
            app = FastAPI()
            @app.post(WIRE)
            async def old_config(request: Request):
                module.check_internal_auth(request)
                return module.update_config(await module.read_internal_json(request))
        else:
            app = module.app
            if mode != 'no-adapter':
                module.install_gm02_history_http_candidate(
                    adapter=adapter_at('history', bindings, RLock(), guard=guard), **who)
            @app.middleware('http')
            async def record_wire(request, call_next):
                if PROTOCOL_HEADER in request.headers and request.headers.get(INTERNAL_TOKEN_HEADER) == INTERNAL:
                    # Record only names and comparisons against fixture credentials.
                    import json
                    report = {'headers': sorted(request.headers.keys()), 'query': bool(request.url.query),
                              'user_credential': any(RELAY_BEARER in value for value in request.headers.values())}
                    (path.parent / 'wire.json').write_text(json.dumps(report))
                return await call_next(request)
    else:
        from backend import p3_relay_app as module
        app = module.app
        if mode != 'no-adapter':
            module.install_gm02_model_http_candidate(
                adapter=adapter_at('migration', bindings, RLock(), guard=guard), **who)

    # The relay may only use TCP for the dedicated and legacy history proxy tests.
    # Model-only and loop subprocesses cannot make outgoing calls.
    stack.enter_context(patch('backend.provider_model_migration._load_environment_primary_route', side_effect=denied))
    if role == 'loop' or mode in ('crash', 'recover', 'no-network'):
        for name in NETWORK_CALLS:
            stack.enter_context(patch(name, side_effect=denied))
    if mode == 'recover':
        for name in ('examples.api_loop._apply_history_update',) if role == 'loop' else (
                    'backend.session_lifecycle_model_migration._model_bytes',):
            stack.enter_context(patch(name, side_effect=denied))
        for name in ('observe', 'read_clean'):
            stack.enter_context(patch('backend.session_lifecycle_config_writer.ConfigWriter.' + name,
                                      side_effect=denied))

    Server(uvicorn.Config(app, lifespan='off', access_log=False, log_level='error')).run(sockets=[sock])
"""


def headers(rid='request', phase='prepare', *, sha=None, created_at=STAMP, bearer=True):
    values = [(http.PROTOCOL_HEADER, http.PROTOCOL), (http.PHASE_HEADER, phase), (http.REQUEST_ID_HEADER, rid)]
    if bearer:
        values.append(('Authorization', f'Bearer {RELAY_BEARER}'))
    if phase == 'prepare':
        values.append((http.CREATED_AT_HEADER, created_at))
    elif sha is not None:
        values.append((http.PACKET_SHA_HEADER, sha))
    return values


@unittest.skipUnless(os.name == 'posix' and fcntl is not None, 'private POSIX HTTP fixtures')
class HttpGlobalConfigTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.config = self.root / 'loop.json'
        self.config.write_bytes(RAW)
        self.config.chmod(0o600)
        self.packet_dir = self.root / 'packets'
        self.packet_dir.mkdir(mode=0o700)
        self.writer = bind(self.config).writer
        self.writer.install_fixture()
        self.listeners = {}
        for role in ('loop', 'relay'):
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.addCleanup(listener.close)
            listener.bind(('127.0.0.1', 0))
            listener.listen(16)
            self.listeners[role] = listener

    def port(self, role):
        return self.listeners[role].getsockname()[1]

    def start(self, role, mode='normal'):
        listener = self.listeners[role]
        env = {
            'PATH': os.defpath, 'LOOP_CONFIG': str(self.config), 'RELAY_DB': str(self.root / 'relay.db'),
            'RELAY_UPLOAD_DIR': str(self.root / 'uploads'), 'RELAY_BRAIN_FILE': str(self.root / 'brain'),
            'RELAY_SECRET': RELAY_BEARER, 'API_LOOP_INTERNAL_TOKEN': LOOP_TOKEN,
            'RENDER_TELEGRAM_MVP': 'false', 'CODEX_CONTROL_ENABLED': 'false',
            'RELAY_LOOP_INGEST_URL': f'http://127.0.0.1:{self.port("loop")}/loop/ingest',
            'LEGACY_CHAT_BRIDGE_TOKEN': 'synthetic-legacy-bridge-fixture-value-0000',
            'LEGACY_CHAT_BRIDGE_SESSION': 'fixture-session',
            'LLM_API_BASE': ENV_URL, 'LLM_API_KEY': ENV_KEY, 'LLM_MODEL': 'env-model',
        }
        proc = subprocess.Popen([sys.executable, '-u', '-c', WORKER, role, mode, str(listener.fileno())],
                                pass_fds=(listener.fileno(),), env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)
        self.addCleanup(self.stop, proc)
        if not select.select([proc.stdout], [], [], 20)[0] or proc.stdout.readline() != 'ready\n':
            _, err = self.stop(proc)
            self.fail(f'{role} process failed to start: {err}')
        return proc

    @staticmethod
    def stop(proc):
        if proc.poll() is None:
            proc.terminate()
        try:
            return proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            return proc.communicate(timeout=5)

    def post(self, path, request_headers, body=b'', *, role='relay'):
        if type(body) is dict:
            body = json.dumps(body).encode()
        with closing(tcp.HTTPConnection('127.0.0.1', self.port(role), timeout=10)) as conn:
            conn.putrequest('POST', path)
            conn.putheader('Content-Length', str(len(body)))
            for name, value in request_headers:
                conn.putheader(name, value)
            conn.endheaders(body)
            response = conn.getresponse()
            raw = response.read()
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = None
        return response.status, payload, raw

    def prepare(self, path, rid, body, **kwargs):
        status, result, raw = self.post(path, headers(rid, **kwargs), body)
        self.assertEqual(status, 200, raw)
        self.assertEqual(result, {'ok': True, 'schema': http.REFERENCE_SCHEMA, 'phase': 'prepared',
                                  'request_id': rid, 'packet_sha': result['packet_sha']})
        self.assertRegex(result['packet_sha'], r'^[0-9a-f]{64}$')
        self.assert_sanitized(raw)
        return result

    def execute(self, path, ref, phase='execute', body=b''):
        return self.post(path, headers(ref['request_id'], phase, sha=ref['packet_sha']), body)

    def error(self, result, status, category):
        self.assertEqual(result[:2], (status, {'ok': False, 'error': category}), result[2])
        self.assert_sanitized(result[2])

    def command(self, path, ref, phase, state):
        status, result, raw = self.execute(path, ref, phase)
        self.assertEqual((status, result), (200, {'ok': True, 'phase': phase, 'request_id': ref['request_id'],
                                                   'state': state}), raw)
        self.assert_sanitized(raw)

    def assert_sanitized(self, raw):
        for private in (URL, SECRET, ENV_URL, ENV_KEY, RELAY_BEARER, LOOP_TOKEN, INTERNAL, 'route_digest',
                        'principal_digest', 'auth_context', 'output_config_digest', 'signature', str(self.root)):
            self.assertNotIn(private.encode(), raw)

    def state(self, rid):
        with closing(sqlite3.connect(self.writer.metadata)) as conn:
            return conn.execute('SELECT state FROM gm02c_intent WHERE request_id=?', (rid,)).fetchone()

    def advance(self, transform):
        head = self.writer.observe()
        self.writer.write(WriteRequest(f'fixture-{head.generation}', 'fixture.change', 'root', head, '1' * 64, 0, 0),
                          transform)

    def test_history_real_relay_legacy_query_token_and_internal_legacy(self):
        self.start('loop', 'no-adapter')
        self.start('relay', 'no-adapter')
        status, result, _ = self.post(f'{HISTORY}?token={RELAY_BEARER}', [], {'history_n': 22})
        self.assertEqual((status, result['history_n']), (200, 22))
        status, result, _ = self.post(WIRE, [(http.INTERNAL_TOKEN_HEADER, LOOP_TOKEN)], {'history_n': 23}, role='loop')
        self.assertEqual((status, result['history_n']), (200, 23))
        self.error(self.post(HISTORY, headers(), {'history_n': 9}), 503, 'unavailable')
        self.error(self.post(MODEL, headers(), {'model': NEW}), 503, 'unavailable')
        self.assertEqual(list(self.packet_dir.iterdir()), [])

    def test_legacy_model_route_accepts_legacy_bearer_and_query_token(self):
        self.start('relay', 'legacy-model')
        for path, auth, model in (
            (MODEL, [('Authorization', f'Bearer {RELAY_BEARER}')], NEW),
            (f'{MODEL}?token={RELAY_BEARER}', [], OLD),
        ):
            status, result, raw = self.post(path, auth, {'model': model})
            self.assertEqual((status, result['model'], result['changed']), (200, model, True), raw)
        self.assertEqual(list(self.packet_dir.iterdir()), [])

    def test_history_prepare_reference_stable_after_commit_and_newer_config(self):
        self.start('loop')
        self.start('relay')
        body = {'history_n': ' 300 '}
        ref = self.prepare(HISTORY, 'first', body)
        self.assertEqual(self.prepare(HISTORY, 'first', body), ref)
        self.error(self.post(HISTORY, headers('first'), {'history_n': 300}), 409, 'conflict')
        self.error(self.post(HISTORY, headers('first', created_at='2026-12-01T00:00:00Z'), body), 409, 'conflict')
        self.assertEqual(self.writer.observe().generation, 0)
        self.command(HISTORY, ref, 'recover', 'absent')
        self.error(self.execute(HISTORY, ref, body={}), 400, 'invalid_request')
        self.command(HISTORY, ref, 'execute', 'committed')
        self.assertEqual(json.loads(self.config.read_bytes())['history_n'], 200)
        later = self.prepare(HISTORY, 'later', {'history_n': 70})
        self.command(HISTORY, later, 'execute', 'committed')
        self.assertEqual(self.prepare(HISTORY, 'first', body), ref)
        self.command(HISTORY, ref, 'execute', 'already_committed')
        self.assertEqual((self.writer.observe().generation, json.loads(self.config.read_bytes())['history_n']), (2, 70))

    def test_history_exact_allowlist_and_server_identity(self):
        self.start('loop')
        self.start('relay')
        extra = [('Cookie', 'browser-cookie-value'), ('X-Caller-Principal', 'evil-principal'),
                 ('X-GM02-Auth-Context', 'evil-epoch'), ('X-GM02-Action', 'web-session-patch'),
                 ('X-GM02-Target', 'elsewhere'), (http.INTERNAL_TOKEN_HEADER, 'untrusted-internal-header')]
        status, ref, raw = self.post(HISTORY + '?unused=browser-value', headers('headers') + extra, {'history_n': 10})
        self.assertEqual(status, 200, raw)
        report = json.loads((self.root / 'wire.json').read_text())
        self.assertEqual(set(report['headers']), EXACT_HEADERS | {http.CREATED_AT_HEADER})
        self.assertFalse(report['user_credential'])
        self.assertFalse(report['query'])
        packet = next(self.packet_dir.iterdir()).read_bytes()
        for private in (URL, SECRET, ENV_URL, ENV_KEY, RELAY_BEARER, LOOP_TOKEN, INTERNAL, 'evil-', 'browser-cookie'):
            self.assertNotIn(private.encode(), packet)
        scope = json.loads(packet)['scope']
        self.assertEqual(scope, vars(history_packet_access(bind(self.config), request_id='headers', **WHO)))
        self.command(HISTORY, ref, 'execute', 'committed')
        report = json.loads((self.root / 'wire.json').read_text())
        self.assertEqual(set(report['headers']), EXACT_HEADERS | {http.PACKET_SHA_HEADER})

    def test_candidate_authentication_and_header_ambiguity(self):
        self.start('loop')
        self.start('relay', 'no-network')
        for path in (HISTORY, MODEL):
            body = {'history_n': 28} if path == HISTORY else {'model': NEW}
            good = headers()
            for request_path, request_headers in (
                (path + '?token=' + RELAY_BEARER, headers(bearer=False)),
                (path + '?%74oken=' + RELAY_BEARER, good),
                (path, good + [('Authorization', f'Bearer {RELAY_BEARER}')]),
                (path, headers(bearer=False)),
            ):
                self.error(self.post(request_path, request_headers, body), 401, 'unauthorized')
            cases = (
                good + [(http.REQUEST_ID_HEADER, 'duplicate')],
                good + [(http.PROTOCOL_HEADER, http.PROTOCOL)],
                good + [(http.PHASE_HEADER, 'prepare')],
                good + [(http.PACKET_SHA_HEADER, '1' * 64)],
                headers(phase='auto'), headers(phase='resume'), headers(rid='wrong id'),
                headers(rid='x' * 129), headers(rid=RELAY_BEARER), headers(created_at='2026-12-01T00:00:00+00:00'),
                headers(phase='execute', sha='invalid'), headers(phase='recover'),
                headers(phase='execute', sha='0' * 64) + [(http.CREATED_AT_HEADER, STAMP)],
                [(name, 'wrong' if name == http.PROTOCOL_HEADER else value) for name, value in good],
            )
            for case in cases:
                with self.subTest(path=path, case=[name for name, _ in case]):
                    self.error(self.post(path, case, body), 400, 'invalid_request')
        self.assertEqual(list(self.packet_dir.iterdir()), [])

    def test_packet_and_command_guards_and_auth_epoch_are_independent(self):
        self.start('loop', 'packet-denied')
        relay = self.start('relay')
        self.error(self.post(HISTORY, headers(), {'history_n': 14}), 401, 'unauthorized')
        ref = self.prepare(MODEL, 'model', {'model': NEW})
        self.stop(relay)
        relay = self.start('relay', 'command-denied')
        self.error(self.execute(MODEL, ref), 401, 'unauthorized')
        self.error(self.post(MODEL, headers('model'), {'model': NEW}), 401, 'unauthorized')
        self.stop(relay)
        self.start('relay', 'new-epoch')
        self.error(self.execute(MODEL, ref, 'recover'), 409, 'conflict')
        self.error(self.post(MODEL, headers('model'), {'model': NEW}), 409, 'conflict')
        self.assertEqual(self.writer.observe().generation, 0)

    def test_body_prepare_bounds_and_exact_fields(self):
        self.start('relay')
        self.start('loop')
        for path, bodies in (
            (HISTORY, [b'{"history_n":1,"history_n":2}', b'{"history_n":1e999}', b'{"history_n":NaN}',
                       b'{"history_n":"\xff"}', {'history_n': 18, 'main_chain': []}, {'expected_generation': 0},
                       b' ' * (http.HISTORY_MAX_BYTES + 1)]),
            (MODEL, [b'{"model":"first","model":"second"}', {'model': NEW, 'route_digest': '0' * 64},
                     {'model': NEW, 'expected_model': OLD}, {'model': SECRET}, {'model': URL},
                     {'model': RELAY_BEARER}, {'model': LOOP_TOKEN}, b' ' * 1025]),
        ):
            for body in bodies:
                self.error(self.post(path, headers(), body), 400, 'invalid_request')
            self.error(self.post(path, headers() + [('Content-Encoding', 'gzip')], b''), 400, 'invalid_request')
        self.assertEqual(list(self.packet_dir.iterdir()), [])
        self.assertEqual(self.config.read_bytes(), RAW)

    def test_wrong_internal_auth_or_incomplete_candidate_never_touches_packet_store(self):
        self.start('loop')
        for token in ('wrong', LOOP_TOKEN, None):
            values = headers(bearer=False) + ([(http.INTERNAL_TOKEN_HEADER, token)] if token else [])
            self.error(self.post(WIRE, values, {'history_n': 7}, role='loop'), 401, 'unauthorized')
        duplicate = headers(bearer=False) + [(http.INTERNAL_TOKEN_HEADER, INTERNAL)] * 2
        self.error(self.post(WIRE, duplicate, {'history_n': 7}, role='loop'), 401, 'unauthorized')
        incomplete = [(http.INTERNAL_TOKEN_HEADER, INTERNAL), (http.PROTOCOL_HEADER, http.PROTOCOL)]
        self.error(self.post(WIRE, incomplete, {'history_n': 7}, role='loop'), 400, 'invalid_request')
        self.assertEqual(list(self.packet_dir.iterdir()), [])
        self.assertEqual(self.config.read_bytes(), RAW)

    def test_pret_loop_rejects_version_scoped_internal_token_without_a_write(self):
        self.start('loop', 'legacy-peer')
        self.start('relay')
        self.error(self.post(HISTORY, headers(), {'history_n': 7}), 502, 'uncertain_upstream')
        self.assertEqual(self.config.read_bytes(), RAW)
        self.assertEqual(list(self.packet_dir.iterdir()), [])

    def test_history_stale_and_exact_reference(self):
        self.start('loop')
        self.start('relay')
        ref = self.prepare(HISTORY, 'history', {'history_n': 31})
        self.error(self.execute(HISTORY, {**ref, 'packet_sha': '0' * 64}), 409, 'conflict')
        self.error(self.execute(HISTORY, {**ref, 'request_id': 'wrong'}), 409, 'conflict')
        self.advance(lambda cfg: cfg | {'history_n': 62})
        self.error(self.execute(HISTORY, ref), 409, 'conflict')
        self.assertIsNone(self.state('history'))
        self.assertEqual(self.prepare(HISTORY, 'history', {'history_n': 31}), ref)

    def test_reference_cannot_cross_the_two_http_actions(self):
        self.start('loop')
        self.start('relay')
        history = self.prepare(HISTORY, 'history', {'history_n': 29})
        model = self.prepare(MODEL, 'model', {'model': NEW})
        self.error(self.execute(HISTORY, model), 409, 'conflict')
        self.error(self.execute(MODEL, history), 409, 'conflict')
        self.assertIsNone(self.state('history'))
        self.assertIsNone(self.state('model'))
        self.assertEqual(self.config.read_bytes(), RAW)

    def test_model_materialized_basis_absent_recover_route_drift_and_legacy_fallback_blocked(self):
        self.start('relay', 'no-network')
        ref = self.prepare(MODEL, 'model', {'model': NEW})
        self.assertEqual(self.writer.observe().generation, 0)
        self.command(MODEL, ref, 'recover', 'absent')
        self.error(self.execute(MODEL, ref, body={'model': 'injection'}), 400, 'invalid_request')
        self.error(self.post(MODEL, headers('model'), {'model': 'different'}), 409, 'conflict')
        self.advance(lambda cfg: cfg | {'main_chain': [cfg['main_chain'][0] | {'key': 'new-fixture-key'}]})
        self.error(self.execute(MODEL, ref), 409, 'conflict')
        self.advance(lambda cfg: {key: value for key, value in cfg.items() if key != 'main_chain'})
        self.error(self.post(MODEL, headers('no-route'), {'model': NEW}), 503, 'unavailable')
        self.assertIsNone(self.state('model'))
        self.assertEqual(self.prepare(MODEL, 'model', {'model': NEW}), ref)
        self.assertEqual(len(list(self.packet_dir.iterdir())), 1)

    def test_history_pending_real_process_reopen_explicit_http_recover(self):
        loop = self.start('loop', 'crash')
        self.start('relay')
        ref = self.prepare(HISTORY, 'history', {'history_n': 171})
        self.error(self.execute(HISTORY, ref), 502, 'uncertain_upstream')
        self.assertEqual(loop.wait(timeout=10), 79)
        self.assertEqual(self.state('history'), ('staged',))
        self.assertEqual(self.config.read_bytes(), RAW)
        self.start('loop', 'recover')
        self.assertEqual(self.prepare(HISTORY, 'history', {'history_n': 171}), ref)
        self.command(HISTORY, ref, 'recover', 'committed')
        self.assertEqual((self.writer.observe().generation, json.loads(self.config.read_bytes())['history_n']), (1, 171))
        self.command(HISTORY, ref, 'execute', 'already_committed')
        self.assertEqual(self.writer.observe().generation, 1)

    def test_model_pending_real_process_reopen_and_historical_replay(self):
        relay = self.start('relay', 'crash')
        ref = self.prepare(MODEL, 'model', {'model': NEW})
        with self.assertRaises(tcp.RemoteDisconnected):
            self.execute(MODEL, ref)
        self.assertEqual(relay.wait(timeout=10), 79)
        self.assertEqual(self.state('model'), ('staged',))
        self.assertEqual(self.config.read_bytes(), RAW)
        original_packet = next(self.packet_dir.iterdir()).read_bytes()
        self.start('relay', 'recover')
        self.assertEqual(self.prepare(MODEL, 'model', {'model': NEW}), ref)
        self.command(MODEL, ref, 'recover', 'committed')
        self.assertEqual(self.config.read_bytes(), RAW.replace(MODEL_TOKEN, b'"model" : "vendor/model"'))
        self.assertEqual(self.prepare(MODEL, 'model', {'model': NEW}), ref)
        self.assertEqual(next(self.packet_dir.iterdir()).read_bytes(), original_packet)
        self.advance(lambda cfg: cfg | {'history_n': 98})
        before = self.config.read_bytes()
        self.command(MODEL, ref, 'execute', 'committed')
        self.assertEqual((self.writer.observe().generation, self.config.read_bytes()), (2, before))


class HttpProtocolUnitTests(unittest.IsolatedAsyncioTestCase):
    def test_protocol_controls_and_strict_wire_shape(self):
        valid = [(name.encode(), value.encode()) for name, value in headers(bearer=False)]
        for rejected in (b'bad\x00id', b'bad\r\nid', b'x' * 129, b'bad\tid', b'\xc3\xa9'):
            scope = {'type': 'http', 'headers': [(key, rejected if key == b'idempotency-key' else value)
                                                for key, value in valid]}
            with self.assertRaises(http.CandidateError):
                http.candidate_request(Request(scope), credentials=())

    async def test_body_content_length_must_match_and_no_compression(self):
        async def receive():
            return {'type': 'http.request', 'body': b'{}', 'more_body': False}
        for values in ([(b'content-length', b'3')], [(b'content-length', b'2')] * 2,
                       [(b'content-length', b' 2')], [(b'content-encoding', b'identity,gzip')]):
            with self.assertRaises(http.CandidateError):
                await http.candidate_body(Request({'type': 'http', 'headers': values}, receive), 4096)

    def test_upstream_timeout_performs_only_the_requested_post(self):
        connection = Mock()
        connection.getresponse.side_effect = TimeoutError(SECRET)
        envelope = http.CandidateRequest('execute', 'original', packet_sha='1' * 64)
        with patch.object(tcp, 'HTTPConnection', return_value=connection):
            with self.assertRaisesRegex(http.CandidateError, '^uncertain_upstream$'):
                http.relay_history('http://127.0.0.1:1234', LOOP_TOKEN, envelope, b'')
        connection.request.assert_called_once()
        self.assertEqual(connection.request.call_args.kwargs['headers'][http.PHASE_HEADER], 'execute')
        connection.close.assert_called_once()
