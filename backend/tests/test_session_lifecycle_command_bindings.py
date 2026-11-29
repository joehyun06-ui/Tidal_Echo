"""Named command bindings on private, synthetic files and real entry functions."""

from contextlib import closing
from dataclasses import asdict, replace
import importlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

from backend.codex_canary_loop_integration import CodexCanaryLoopIntegration, CodexCanaryLoopIntegrationError
from backend.codex_generation_store import initialize as initialize_native
from backend.session_lifecycle_codec import StorageError
from backend.session_lifecycle_command_bindings import ConfigAuthorizationError, ConfigCommandBindings
from backend.session_lifecycle_commands import AuthorizationDecision, ConfigMutationCommand
from backend.session_lifecycle_config_writer import ConfigWriter
from backend.session_lifecycle_coordination import CommonConfigGate, _GATE, fcntl
from backend.session_lifecycle_runtime_store_observation import RuntimeStoreReader
from backend.web_session_provider_authority import WebSessionProviderAuthority, WebSessionProviderAuthorityError
from fastapi import HTTPException

KEY = b'GM02D synthetic context key for tests'
ROUTES = [{'url': 'https://fixture.invalid/v1', 'model': 'fixture-model',
           'key': 'fixture-credential-must-not-be-in-journal'}]
CONFIG = {'active_session': 'root', 'sessions': [{'id': 'root', 'provider': 'api', 'title': 'Original'},
                                               {'id': 'other', 'provider': 'codex', 'title': 'Other'}]}


def decision(command):
    return AuthorizationDecision(command.principal, command.action, command.target, command.provider,
                                 command.command_digest, command.auth_context)


def api_context():
    return {'history_default': 24, 'routes': ROUTES}


WORKER = """
import importlib, json, os, sys
from pathlib import Path
from backend.tests.test_session_lifecycle_command_bindings import KEY, ROUTES, decision
from backend.session_lifecycle_command_bindings import ConfigCommandBindings
from backend.session_lifecycle_commands import ConfigMutationCommand
from backend.session_lifecycle_config_writer import Authority, ConfigWriter
from backend.session_lifecycle_coordination import CommonConfigGate
from backend.session_lifecycle_codec import StorageError
base, payload, body, point = sys.argv[1:]
payload, body = json.loads(payload), json.loads(body)
payload['expected'] = Authority(payload['expected']['generation'], tuple(payload['expected']['identity']))
command = ConfigMutationCommand.create(body=body, **payload)
path = Path(base) / 'loop.json'
os.environ.update(LOOP_CONFIG=str(path), RENDER_TELEGRAM_MVP='false',
                  API_LOOP_INTERNAL_TOKEN='gm02d-test-internal-token-00000000')
loop = importlib.import_module('examples.api_loop')
loop.HISTORY_N = 24
loop.env_routes = lambda: ROUTES
bindings = ConfigCommandBindings(ConfigWriter(CommonConfigGate(base, enabled=True), path),
                                  decision, identity_key=KEY, enabled=True,
                                  fault=lambda name: os._exit(73) if point == name else None)
if point == 'race':
    print('ready', flush=True)
    input()
try:
    loop.update_config(body, command=command, bindings=bindings)
except StorageError as exc:
    if str(exc) != 'stale config generation or identity':
        raise
    print('stale', flush=True)
else:
    print('committed', flush=True)
"""


@unittest.skipUnless(fcntl is not None and os.name == 'posix', 'POSIX command fixtures')
class CommandBindingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for name in ('socket.socket.connect', 'socket.socket.connect_ex', 'socket.getaddrinfo'):
            self.enterContext(patch(name, side_effect=AssertionError('network blocked')))
        self.directory, self.path, self.writer = self.fixture('command')
        self.bindings = self.binding()
        with patch.dict(os.environ, {'LOOP_CONFIG': str(self.path),
                                    'API_LOOP_INTERNAL_TOKEN': 'gm02d-test-internal-token-00000000',
                                    'RENDER_TELEGRAM_MVP': 'false'}):
            self.api = importlib.import_module('examples.api_loop')
        self.enterContext(patch.multiple(self.api, LOOP_CONFIG=self.path, RENDER_TELEGRAM_MVP=False,
                                         HISTORY_N=24, env_routes=lambda: ROUTES))

    def fixture(self, name, config=None):
        directory = self.root / name
        directory.mkdir(mode=0o700)
        path = directory / 'loop.json'
        path.write_text(json.dumps(CONFIG if config is None else config))
        path.chmod(0o600)
        return directory, path, ConfigWriter(CommonConfigGate(directory, enabled=True), path)

    def binding(self, writer=None, *, guard=decision, fault=lambda _: None):
        return ConfigCommandBindings(writer or self.writer, guard, identity_key=KEY, enabled=True, fault=fault)

    def command(self, body, *, bindings=None, action='api-history-update', target='api-config',
                provider='api', render=False, request_id='op', principal='alice', expected=None):
        bindings = bindings or self.bindings
        prefix = 'api-history-v1' if action == 'api-history-update' else 'web-session-v1'
        return ConfigMutationCommand.create(body=body, action=action, principal=principal,
                                            auth_context='epoch-1', target=target, provider=provider,
                                            validation_policy=prefix + (':render' if render else ':local'),
                                            request_id=request_id, expected=expected or bindings.writer.observe(),
                                            fallback_digest=bindings.context_digest(api_context()
                                                                                  if prefix == 'api-history-v1'
                                                                                  else None))

    def legacy(self, path, render=False):
        def load():
            return json.loads(path.read_text())

        def save(cfg):
            from backend.deployment_config import validate_loop_config_payload
            validate_loop_config_payload(cfg, render_mvp=render)
            path.write_text(json.dumps(cfg))
            path.chmod(0o600)

        return SimpleNamespace(LOOP_CONFIG=path, RENDER_TELEGRAM_MVP=render, load_config=load, save_config=save,
                               create_session=Mock(), patch_session=Mock(), save_sessions=Mock(), session_rows=Mock(),
                               active_session_id=Mock(), sessions_public=Mock())

    def canary(self, path, native=None):
        legacy = self.legacy(path)
        controller = SimpleNamespace(store_path=native or self.root / 'missing-native.db',
                                     historical_provider=lambda sid: 'codex' if sid == 'other' else None)
        integration = CodexCanaryLoopIntegration(legacy, SimpleNamespace(controller=controller, control=object()))
        integration.install_legacy_globals()
        return legacy.patch_session, integration

    def journal(self, writer=None):
        writer = writer or self.writer
        with closing(sqlite3.connect(writer.metadata.as_uri() + '?mode=ro', uri=True)) as conn:
            return conn.execute('SELECT request_id,request,state,committed_generation FROM gm02c_intent').fetchall()

    def call(self, body, command, *, bindings=None, recover=False):
        return self.api.update_config(body, command=command, bindings=bindings or self.bindings, recover=recover)

    def test_unbound_api_installs_no_gate_and_keeps_route_update(self):
        with patch.object(self.writer.gate, 'hold', side_effect=AssertionError('gate touched')):
            self.assertEqual(self.api.update_config({'history_n': 10})['history_n'], 10)
            self.api.update_config({'main_chain': [{'model': 'new-model'}]})
        saved = json.loads(self.path.read_text())
        self.assertEqual(saved['main_chain'][0], {**ROUTES[0], 'model': 'new-model'})
        self.assertFalse(self.writer.metadata.exists())

    def test_api_differential_results_json_errors_and_save(self):
        cases = [({}, False, False), ({'history_n': -5}, False, False),
                 ({'history_n': 201}, False, True), ({'history_n': '12'}, False, False),
                 ({'history_n': None}, False, True), ({'history_n': False}, False, False),
                 ({'history_n': 'bad'}, False, False), ({'history_n': True}, True, False),
                 ({'history_n': 56}, True, True)]
        for index, (body, render, materialized) in enumerate(cases):
            with self.subTest(body=body, render=render, materialized=materialized):
                initial = {**CONFIG, 'main_chain': ROUTES} if materialized else CONFIG
                _, old_path, _ = self.fixture(f'api-left-{index}', initial)
                _, new_path, writer = self.fixture(f'api-right-{index}', initial)
                writer.install_fixture()
                bindings = self.binding(writer)
                command = self.command(body, bindings=bindings, render=render)
                def run(path, **kwargs):
                    with patch.multiple(self.api, LOOP_CONFIG=path, RENDER_TELEGRAM_MVP=render):
                        try:
                            return self.api.update_config(body, **kwargs), None
                        except (HTTPException, ValueError) as exc:
                            return None, (type(exc), getattr(exc, 'status_code', None),
                                          getattr(exc, 'detail', str(exc)))
                self.assertEqual(run(old_path), run(new_path, command=command, bindings=bindings))
                self.assertEqual(json.loads(old_path.read_text()), json.loads(new_path.read_text()))
                changed = body not in ({'history_n': 'bad'}, {'history_n': True})
                self.assertEqual(len(self.journal(writer)), int(changed))
                self.assertEqual(writer.observe().generation, int(changed))

    def test_api_history_only_and_no_partial_opt_in(self):
        self.writer.install_fixture()
        with self.assertRaisesRegex(StorageError, 'explicit config bindings'):
            self.api.update_config({'history_n': 3}, command=self.command({'history_n': 3}))
        with self.assertRaisesRegex(StorageError, 'history-only'):
            self.call({'main_chain': []}, self.command({'main_chain': []}))
        self.assertEqual(self.journal(), [])

    def test_authority_and_canary_differential_with_errors(self):
        native = self.root / 'pin.db'
        initialize_native(native)
        with sqlite3.connect(native) as conn:
            conn.execute("""INSERT INTO codex_sessions
                         (api_session,provider,status,model,model_provider,persona_hash,created_at,updated_at)
                         VALUES ('other','codex','active','fixture','fixture',?,'now','now')""", ('a' * 64,))
        before_native = native.read_bytes()
        scenarios = [({}, 'root', False), ({'title': ' trimmed ', 'pinned': 1}, 'root', False),
                     ({'active': True, 'title': ''}, 'other', False), ({'title': None}, 'other', True),
                     ({'title': 'x' * 121}, 'root', False), ({'provider': 'codex'}, 'root', False),
                     ({'unknown': 1}, 'root', False), ({'pinned': True}, 'missing', False)]
        for canary in (False, True):
            for index, (body, sid, pre_p3) in enumerate(scenarios):
                with self.subTest(canary=canary, body=body, sid=sid):
                    cfg = json.loads(json.dumps(CONFIG))
                    if pre_p3:
                        del cfg['sessions'][1]['provider']
                    _, old_path, _ = self.fixture(f'session-old-{canary}-{index}', cfg)
                    _, new_path, writer = self.fixture(f'session-new-{canary}-{index}', cfg)
                    writer.install_fixture()
                    bindings = self.binding(writer)
                    action = 'canary-session-patch' if canary else 'web-session-patch'
                    command = self.command(body, action=action, target=sid, bindings=bindings,
                                           provider='codex' if sid == 'other' and (canary or not pre_p3) else 'api')
                    def get(path):
                        if canary:
                            return self.canary(path, native)[0]
                        return WebSessionProviderAuthority(self.legacy(path)).patch_session
                    def run(method, **kwargs):
                        try:
                            return method(sid, body, **kwargs), None
                        except (WebSessionProviderAuthorityError, CodexCanaryLoopIntegrationError) as exc:
                            return None, (type(exc), exc.category, getattr(exc, 'status_code', None))
                    legacy, error = run(get(old_path))
                    self.assertEqual((legacy, error), run(get(new_path), command=command, bindings=bindings))
                    self.assertEqual(json.loads(old_path.read_text()), json.loads(new_path.read_text()))
                    self.assertEqual(writer.observe().generation, 0 if error else 1)
        self.assertEqual(native.read_bytes(), before_native)

    def test_unauthorized_before_gate_or_io(self):
        self.writer.install_fixture()
        body = {'history_n': 3}
        command = self.command(body)
        bindings = self.binding(guard=lambda _: None)
        with patch.object(self.writer.gate, 'hold', side_effect=AssertionError('gate accessed')),              patch.object(self.writer, '_live', side_effect=AssertionError('config accessed')):
            with self.assertRaises(ConfigAuthorizationError):
                self.call(body, command, bindings=bindings)
        self.assertEqual(self.writer.observe().generation, 0)

    def test_authorization_revoked_at_gate_recheck_before_any_config_or_journal_io(self):
        self.writer.install_fixture()
        body = {'history_n': 3}
        command = self.command(body)
        phases = []
        def guard(cmd):
            phases.append(_GATE.get() is self.writer.gate)
            return None if phases[-1] else decision(cmd)
        with patch.object(self.writer, '_connect', side_effect=AssertionError('journal opened')):
            with self.assertRaises(ConfigAuthorizationError):
                self.call(body, command, bindings=self.binding(guard=guard))
        self.assertEqual(phases, [False, True])
        self.assertEqual(self.journal(), [])

    def test_exact_principal_action_target_parameters_and_policy(self):
        self.writer.install_fixture()
        body = {'history_n': 2}
        command = self.command(body)
        variants = ((replace(command, action='web-session-patch'), body),
                    (replace(command, target='other'), body),
                    (replace(command, validation_policy='api-history-v2:local'), body),
                    (command, {'history_n': 1}))
        for different, payload in variants:
            with self.subTest(command=different.action, target=different.target, body=payload):
                with self.assertRaises(StorageError):
                    self.call(payload, different)
        with self.assertRaises(ConfigAuthorizationError):
            self.call(body, command, bindings=self.binding(guard=lambda cmd: replace(decision(cmd), principal='bob')))
        with self.assertRaises(ConfigAuthorizationError):
            self.call(body, command, bindings=self.binding(guard=lambda cmd: replace(decision(cmd), auth_context='2')))
        with self.assertRaisesRegex(StorageError, 'input digest'):
            replace(command, input_digest='c' * 64)
        self.assertEqual(self.journal(), [])

    def test_fallback_identity_includes_credential_rotation(self):
        self.writer.install_fixture()
        body = {'history_n': 2}
        command = self.command(body)
        with patch.object(self.api, 'env_routes', return_value=[{**ROUTES[0], 'key': 'rotated'}]):
            with self.assertRaisesRegex(ConfigAuthorizationError, 'fallback identity changed'):
                self.call(body, command)
        self.assertEqual(self.journal(), [])

    def test_replay_same_command_historical_and_different_command_rejected(self):
        self.writer.install_fixture()
        body = {'history_n': 2}
        command = self.command(body)
        self.assertEqual(self.call(body, command)['history_n'], 2)
        self.assertEqual(self.call(body, command).state, 'already_committed')
        self.assertEqual(self.call(body, command, recover=True).generation, 1)
        different = self.command({'history_n': 4}, expected=command.expected)
        with self.assertRaisesRegex(StorageError, 'request identity or digest conflict'):
            self.call({'history_n': 4}, different)
        self.assertEqual(self.writer.observe().generation, 1)

    def worker(self, command, body, point):
        fields = asdict(command)
        del fields['parameters']
        del fields['input_digest']
        return subprocess.Popen([sys.executable, '-u', '-c', WORKER, str(self.directory),
                                 json.dumps(fields), json.dumps(body), point],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def crash(self, command, body, point):
        with self.worker(command, body, point) as process:
            out, err = process.communicate(timeout=10)
            self.assertEqual(process.returncode, 73, (out, err))

    def test_crash_after_staged_intent_recovers_with_a_fresh_authorized_process(self):
        self.writer.install_fixture()
        body = {'history_n': 7}
        command = self.command(body)
        self.crash(command, body, 'after_intent')
        writer = ConfigWriter(CommonConfigGate(self.directory, enabled=True), self.path)
        result = self.call(body, command, bindings=self.binding(writer), recover=True)
        self.assertEqual((result.state, result.recovery, result.generation), ('committed', 'resumed', 1))

    def test_crash_after_fsync_before_stage_finalization_recovers_exact_bytes(self):
        self.writer.install_fixture()
        body = {'history_n': 9}
        command = self.command(body)
        self.crash(command, body, 'after_stage')
        self.assertEqual(self.journal()[0][2], 'reserved')
        result = self.call(body, command, recover=True)
        self.assertEqual(result.recovery, 'resumed')
        self.assertEqual(json.loads(self.path.read_text())['history_n'], 9)

    def test_revoked_subject_and_raw_primitive_cannot_restore_staged_command(self):
        self.writer.install_fixture()
        body = {'history_n': 8}
        command = self.command(body)
        self.crash(command, body, 'after_stage')
        before = self.path.read_bytes(), self.journal()
        with self.assertRaises(ConfigAuthorizationError):
            self.call(body, command, bindings=self.binding(guard=lambda _: None), recover=True)
        with self.assertRaisesRegex(StorageError, 'authorization required'):
            self.writer.recover(command.write_request())
        with self.assertRaisesRegex(StorageError, 'request identity or digest conflict'):
            self.writer.recover(replace(command.write_request(), command_digest=None))
        self.assertEqual((self.path.read_bytes(), self.journal()), before)

    def test_authorized_bob_cannot_recover_alice_or_change_action_target(self):
        self.writer.install_fixture()
        body = {'history_n': 6}
        command = self.command(body)
        self.crash(command, body, 'after_intent')
        before = self.path.read_bytes(), self.journal()
        with self.assertRaisesRegex(StorageError, 'request identity or digest conflict'):
            self.call(body, replace(command, principal='bob'), recover=True)
        authority = WebSessionProviderAuthority(self.legacy(self.path))
        other = self.command({'title': 'changed'}, action='web-session-patch',
                             target='root', expected=command.expected)
        with self.assertRaisesRegex(StorageError, 'request identity or digest conflict'):
            authority.patch_session('root', {'title': 'changed'}, command=other, bindings=self.bindings, recover=True)
        with self.assertRaisesRegex(StorageError, 'scope mismatch'):
            authority.patch_session('other', {'title': 'changed'}, command=other, bindings=self.bindings, recover=True)
        self.assertEqual((self.path.read_bytes(), self.journal()), before)

    def test_revocation_after_rename_prevents_finalize_until_same_command_is_authorized_again(self):
        self.writer.install_fixture()
        body = {'history_n': 5}
        command = self.command(body)
        self.crash(command, body, 'after_publish')
        published = self.path.stat().st_ino
        with self.assertRaises(ConfigAuthorizationError):
            self.call(body, command, bindings=self.binding(guard=lambda _: None), recover=True)
        self.assertEqual(self.journal()[0][2], 'staged')
        result = self.call(body, command, recover=True)
        self.assertEqual((result.recovery, result.generation, self.path.stat().st_ino),
                         ('finalized_published', 1, published))

    def test_revocation_immediately_after_staging_blocks_publish_and_retry(self):
        self.writer.install_fixture()
        original = self.path.read_bytes()
        allowed = True
        def guard(command):
            return decision(command) if allowed else None
        def fault(point):
            nonlocal allowed
            if point == 'after_intent':
                allowed = False
        bindings = self.binding(guard=guard, fault=fault)
        body = {'history_n': 11}
        command = self.command(body)
        with self.assertRaises(ConfigAuthorizationError):
            self.call(body, command, bindings=bindings)
        before = self.journal()
        self.assertEqual((before[0][2], self.path.read_bytes()), ('staged', original))
        with self.assertRaises(ConfigAuthorizationError):
            self.call(body, command, bindings=bindings)
        different = self.command({'history_n': 12}, expected=command.expected)
        with self.assertRaisesRegex(StorageError, 'digest conflict'):
            self.call({'history_n': 12}, different, recover=True)
        self.assertEqual((self.journal(), self.path.read_bytes()), (before, original))

    def test_tombstone_detected_after_gate_authorization(self):
        cfg = {'sessions': [], 'deleted_sessions': [{'id': 'root', 'provider': 'api', 'deleted_at': 'now'}]}
        _, path, writer = self.fixture('deleted', cfg)
        writer.install_fixture()
        bindings = self.binding(writer)
        command = self.command({'title': 'changed'}, action='web-session-patch', target='root', bindings=bindings)
        with self.assertRaisesRegex(WebSessionProviderAuthorityError, 'web_session_deleted'):
            WebSessionProviderAuthority(self.legacy(path)).patch_session(
                'root', {'title': 'changed'}, command=command, bindings=bindings)
        self.assertEqual(self.journal(writer), [])

    def test_unintegrated_delete_between_first_auth_and_gate_fails_closed(self):
        self.writer.install_fixture()
        body = {'pinned': True}
        command = self.command(body, action='web-session-patch', target='root')
        def guard(command):
            if _GATE.get() is None:
                self.path.write_text(json.dumps({'sessions': [], 'deleted_sessions': [
                    {'id': 'root', 'provider': 'api', 'deleted_at': 'fixture'}]}))
            return decision(command)
        with self.assertRaisesRegex(StorageError, 'outside the gate'):
            WebSessionProviderAuthority(self.legacy(self.path)).patch_session(
                'root', body, command=command, bindings=self.binding(guard=guard))
        self.assertEqual(self.journal(), [])

    def test_two_authorized_processes_race_with_expected_generation(self):
        self.writer.install_fixture()
        children = []
        try:
            for number in (1, 2):
                body = {'history_n': number}
                children.append(self.worker(self.command(body, request_id=f'proc-{number}'), body, 'race'))
            for child in children:
                self.assertEqual(child.stdout.readline().strip(), 'ready')
            for child in children:
                child.stdin.write('\n')
                child.stdin.flush()
            results = [child.communicate(timeout=10) for child in children]
            self.assertEqual([child.returncode for child in children], [0, 0], results)
            self.assertEqual(sorted(out.strip() for out, _ in results), ['committed', 'stale'])
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                    child.communicate(timeout=10)
        self.assertEqual(self.writer.observe().generation, 1)

    def test_canary_local_lock_held_before_gate_and_reverse_refused_before_lock(self):
        self.writer.install_fixture()
        method, integration = self.canary(self.path)
        scope = []
        def guard(command):
            scope.append((integration._session_lock._is_owned(), _GATE.get() is self.writer.gate))
            return decision(command)
        bindings = self.binding(guard=guard)
        body = {'pinned': True}
        command = self.command(body, action='canary-session-patch', target='root')
        trap = MagicMock()
        with self.writer.gate.hold(), patch.object(integration, '_session_lock', trap):
            with self.assertRaisesRegex(StorageError, 'reverse'):
                method('root', body, command=command, bindings=bindings)
            trap.__enter__.assert_not_called()
        answer = method('root', body, command=command, bindings=bindings)
        self.assertTrue(answer['sessions'][0]['pinned'])
        self.assertEqual(scope[:2], [(True, False), (True, True)])
        self.assertTrue(all(locked for locked, _ in scope))

    def test_journal_has_digests_only_and_unintegrated_writer_can_bypass(self):
        self.writer.install_fixture()
        body = {'history_n': 3}
        command = self.command(body)
        self.call(body, command)
        metadata = repr(self.journal())
        self.assertIn(command.command_digest, metadata)
        self.assertNotIn(ROUTES[0]['key'], metadata)
        self.assertNotIn('alice', metadata)
        self.assertNotIn('history_n', metadata)
        with self.writer.gate.hold():
            self.api.update_config({'history_n': 4})  # Deliberately unintegrated legacy invocation.
        with self.assertRaisesRegex(StorageError, 'outside the gate'):
            self.writer.observe()
        self.assertFalse(self.bindings.all_writers_integrated)

    def test_consumption_unavailable_keeps_switch_denied(self):
        reader = RuntimeStoreReader(enabled=True)
        for observation in (reader.observe_api('api', 1), reader.observe_codex('codex', 1)):
            self.assertIsNone(observation.consumed_message_cursor)
            self.assertIsNone(observation.consumed_source_cursor)
            self.assertEqual(observation.switch_decision, 'denied_consumption_unavailable')
