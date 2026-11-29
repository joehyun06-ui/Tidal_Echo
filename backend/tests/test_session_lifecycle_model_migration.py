"""Fixture-only model CAS, receipt durability and explicit compensation."""

from contextlib import closing
from dataclasses import asdict, replace
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from backend import provider_model_migration as legacy
from backend.session_lifecycle_codec import StorageError
from backend.session_lifecycle_command_bindings import ConfigAuthorizationError, ConfigCommandBindings
from backend.session_lifecycle_commands import AuthorizationDecision, ConfigMutationCommand
from backend.session_lifecycle_config_writer import ConfigWriter
from backend.session_lifecycle_coordination import CommonConfigGate, _GATE, fcntl
from backend.session_lifecycle_model_migration import (
    MIGRATE, POLICY, ROLLBACK, TARGET, ModelReceipt, rollback_primary_provider_model, route_identity,
)

KEY = b'gm02e local fixture proof key, not a credential'
URL = 'https://fixture-provider.invalid/v1'
SECRET = 'fixture-key-never-in-a-receipt'
OLD = '[Legacy]vendor/model'
NEW = 'vendor/model'
HISTORY_CONTEXT = {'history_default': 24, 'routes': []}
RAW = (
    ' { "history_n" : 17, "sessions": [{"id":"root","title":"Root","pinned":true,"provider":"api"}],\n'
    ' "active_session":"root","extension":{"model":"[Legacy]vendor/model","text":"雪","float":1.0},'
    '  "main_cha\\u0069n" : [ { "url":"https:\\/\\/fixture-provider.invalid\\/v1",'
    ' "model" : "[Legacy]vendor/model" , "key" : "fixture-key-never-in-a-receipt" } ] } \r\n'
).encode('utf-8')
MODEL_TOKEN = b'"model" : "[Legacy]vendor/model"'


def authorize(command):
    return AuthorizationDecision(command.principal, command.action, command.target, command.provider,
                                 command.command_digest, command.auth_context)


WORKER = """
from dataclasses import asdict
import importlib, json, os, sys
from pathlib import Path
from types import SimpleNamespace
from backend.provider_model_migration import migrate_primary_provider_model
from backend.session_lifecycle_codec import StorageError
from backend.session_lifecycle_command_bindings import ConfigCommandBindings
from backend.session_lifecycle_commands import ConfigMutationCommand
from backend.session_lifecycle_config_writer import Authority, ConfigWriter
from backend.session_lifecycle_coordination import CommonConfigGate
from backend.session_lifecycle_model_migration import MIGRATE, ROLLBACK, ModelReceipt, rollback_primary_provider_model
from backend.tests.test_session_lifecycle_model_migration import KEY, authorize
from backend.web_session_provider_authority import WebSessionProviderAuthority
path_str, cmd_json, payload_json, point, receipt_json = sys.argv[1:]
path = Path(path_str)
payload, fields = json.loads(payload_json), json.loads(cmd_json)
fields['expected'] = Authority(fields['expected']['generation'], tuple(fields['expected']['identity']))
command = ConfigMutationCommand.create(body=payload, **fields)
writer = ConfigWriter(CommonConfigGate(path.parent, enabled=True), path)
bindings = ConfigCommandBindings(writer, authorize, identity_key=KEY, enabled=True,
                                  fault=lambda name: os._exit(73) if name == point else None)
if point == 'race':
    print('ready', flush=True)
    input()
try:
    if command.action == MIGRATE:
        migrate_primary_provider_model(path, payload, command=command, bindings=bindings)
    elif command.action == ROLLBACK:
        rollback_primary_provider_model(path, payload, command=command, bindings=bindings,
                                        source_receipt=ModelReceipt(**json.loads(receipt_json)))
    elif command.action == 'api-history-update':
        os.environ.update(LOOP_CONFIG=str(path), RENDER_TELEGRAM_MVP='false',
                          API_LOOP_INTERNAL_TOKEN='gm02e-test-internal-token-00000000')
        loop = importlib.import_module('examples.api_loop')
        loop.HISTORY_N = 24
        loop.env_routes = lambda: []
        loop.update_config(payload, command=command, bindings=bindings)
    elif command.action == 'web-session-patch':
        authority = WebSessionProviderAuthority(SimpleNamespace(LOOP_CONFIG=path, RENDER_TELEGRAM_MVP=False))
        authority.patch_session(command.target, payload, command=command, bindings=bindings)
    else:
        raise AssertionError('unknown worker command')
except StorageError as exc:
    if str(exc) != 'stale config generation or identity':
        raise
    print('stale', flush=True)
else:
    print('committed', flush=True)
"""


@unittest.skipUnless(fcntl is not None and os.name == 'posix', 'POSIX model migration fixtures')
class ModelMigrationCASTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'loop.json'
        self.path.write_bytes(RAW)
        self.path.chmod(0o600)
        self.writer = ConfigWriter(CommonConfigGate(self.path.parent, enabled=True), self.path)
        self.writer.install_fixture()
        self.bindings = self.binding()
        self.initial = self.writer.observe()
        self.route_digest = route_identity(self.bindings, json.loads(RAW))
        self.enterContext(patch.object(legacy, '_restore_original', side_effect=AssertionError('legacy restore invoked')))
        self.enterContext(patch.object(legacy, '_load_environment_primary_route',
                                       side_effect=AssertionError('environment fallback invoked')))
        for name in ('socket.socket.connect', 'socket.socket.connect_ex', 'socket.getaddrinfo'):
            self.enterContext(patch(name, side_effect=AssertionError('network blocked')))

    def binding(self, *, writer=None, guard=authorize, fault=lambda _: None):
        return ConfigCommandBindings(writer or self.writer, guard, enabled=True, identity_key=KEY, fault=fault)

    def command(self, *, request_id='migrate-1', before=OLD, after=NEW, expected=None, source=None,
                principal='alice', route_digest=None):
        action = ROLLBACK if source else MIGRATE
        body = {'expected_model': before, 'model': after, 'route_digest': route_digest or self.route_digest}
        if source:
            body.update(source_request_id=source.request_id, source_signature=source.signature)
        command = ConfigMutationCommand.create(body=body, request_id=request_id, action=action,
                                                target=TARGET, provider='api', principal=principal,
                                                auth_context='epoch-1', expected=expected or self.writer.observe(),
                                                validation_policy=POLICY,
                                                fallback_digest=self.bindings.context_digest(None))
        return body, command

    def migrate(self, args=None, **kwargs):
        body, command = args or self.command()
        return legacy.migrate_primary_provider_model(self.path, body, command=command,
                                                      bindings=kwargs.pop('bindings', self.bindings), **kwargs)

    def compensation(self, source, args=None, **kwargs):
        body, command = args or self.command(request_id='rollback-1', before=NEW, after=OLD, source=source)
        return rollback_primary_provider_model(self.path, body, source_receipt=source, command=command,
                                               bindings=kwargs.pop('bindings', self.bindings), **kwargs)

    def journal(self):
        with closing(sqlite3.connect(self.writer.metadata.as_uri() + '?mode=ro', uri=True)) as conn:
            return conn.execute('SELECT request_id,request,state,stage_identity,committed_generation '
                                'FROM gm02c_intent ORDER BY rowid').fetchall()

    def worker(self, args, point, source=None):
        body, command = args
        fields = asdict(command)
        del fields['parameters']
        del fields['input_digest']
        return subprocess.Popen([sys.executable, '-u', '-c', WORKER, str(self.path),
                                 json.dumps(fields), json.dumps(body), point,
                                 json.dumps(asdict(source)) if source else 'null'],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def crash(self, args, point, source=None):
        with self.worker(args, point, source) as process:
            out, err = process.communicate(timeout=15)
            self.assertEqual(process.returncode, 73, (out, err))

    def race(self, first, second):
        children = []
        try:
            for item in (first, second):
                children.append(self.worker(item, 'race'))
            for process in children:
                self.assertEqual(process.stdout.readline().strip(), 'ready')
            for process in children:
                process.stdin.write('\n')
                process.stdin.flush()
            reports = [p.communicate(timeout=15) for p in children]
            self.assertEqual([p.returncode for p in children], [0, 0], reports)
            self.assertEqual(sorted(out.strip() for out, _ in reports), ['committed', 'stale'], reports)
        finally:
            for p in children:
                if p.poll() is None:
                    p.kill()
                    p.communicate(timeout=10)
        self.assertEqual(self.writer.observe().generation, 1)
        self.assertEqual(len(self.journal()), 1)

    def other_command(self, body, action, target, policy, context):
        return body, ConfigMutationCommand.create(
            body=body, request_id='other', action=action, target=target, provider='api', principal='alice',
            auth_context='epoch-1', expected=self.writer.observe(), validation_policy=policy,
            fallback_digest=self.bindings.context_digest(context))

    def test_materialized_migration_changes_only_model_token_and_seals_receipt(self):
        args = self.command()
        result = self.migrate(args)
        expected = RAW.replace(MODEL_TOKEN, b'"model" : "vendor/model"')
        self.assertEqual(self.path.read_bytes(), expected)
        self.assertIsInstance(result, ModelReceipt)
        self.assertEqual((result.previous_model, result.migrated_model, result.base_generation,
                          result.committed_generation, result.completion), (OLD, NEW, 0, 1, 'committed'))
        self.assertEqual(result.command_digest, args[1].command_digest)
        self.assertEqual(result.input_config_digest, sha256(RAW).hexdigest())
        self.assertEqual(result.output_config_digest, sha256(expected).hexdigest())
        self.assertEqual(self.writer.observe().generation, 1)
        self.assertEqual(json.loads(self.journal()[0][3])['identity'][-1], result.output_config_digest)

    def test_missing_file_does_not_materialize_environment_fallback(self):
        args = self.command()
        self.path.unlink()
        with self.assertRaisesRegex(StorageError, 'config unavailable'):
            self.migrate(args, environ={'LLM_API_BASE': URL, 'LLM_API_KEY': SECRET, 'LLM_MODEL': OLD})
        self.assertFalse(self.path.exists())
        self.assertEqual(self.journal(), [])

    def test_unmaterialized_multi_route_and_unsupported_routes_rejected(self):
        expected = json.loads(RAW)
        route = expected['main_chain'][0]
        for i, chain in enumerate((None, [], [route, route], [{**route, 'other': 1}], [{**route, 'key': ''}],
                                   [{**route, 'url': 'http://outside.invalid/v1'}])):
            with self.subTest(i=i):
                directory = self.path.parent / str(i)
                directory.mkdir(mode=0o700)
                path = directory / 'loop.json'
                cfg = dict(expected, main_chain=chain)
                if chain is None:
                    del cfg['main_chain']
                path.write_text(json.dumps(cfg))
                path.chmod(0o600)
                writer = ConfigWriter(CommonConfigGate(directory, enabled=True), path)
                writer.install_fixture()
                body, cmd = self.command(expected=writer.observe())
                with self.assertRaisesRegex(StorageError, 'materialized primary route'):
                    legacy.migrate_primary_provider_model(path, body, command=cmd, bindings=self.binding(writer=writer))
                self.assertEqual(writer.observe().generation, 0)

    def test_private_config_is_required(self):
        args = self.command()
        self.path.chmod(0o644)
        with self.assertRaisesRegex(StorageError, 'private regular file'):
            self.migrate(args)
        self.assertEqual(self.journal(), [])

    def test_preconditions_reject_expected_model_and_route_mismatch(self):
        with self.assertRaisesRegex(StorageError, 'model CAS'):
            self.migrate(self.command(before='wrong'))
        with self.assertRaisesRegex(StorageError, 'route identity'):
            self.migrate(self.command(route_digest='c' * 64))
        self.assertEqual(self.journal(), [])
        self.assertEqual(self.path.read_bytes(), RAW)

    def test_candidate_noop_is_not_a_commit(self):
        with self.assertRaisesRegex(StorageError, 'distinct model'):
            self.migrate(self.command(after=OLD))
        self.assertEqual(self.writer.observe().generation, 0)

    def test_stale_generation_is_rejected_and_aba_advances(self):
        stale = self.command(request_id='stale')
        first = self.migrate()
        second = self.migrate(self.command(request_id='migrate-2', before=NEW, after=OLD))
        self.assertEqual((first.committed_generation, second.committed_generation), (1, 2))
        self.assertEqual(self.path.read_bytes(), RAW)
        with self.assertRaisesRegex(StorageError, 'stale config generation'):
            self.migrate(stale)

    def test_two_migrations_in_different_processes_have_one_cas_winner(self):
        self.race(self.command(request_id='first'), self.command(request_id='second', after='different-model'))
        self.assertIn(json.loads(self.path.read_bytes())['main_chain'][0]['model'], (NEW, 'different-model'))

    def test_history_writer_and_migration_compete_on_same_generation(self):
        history = self.other_command({'history_n': 313}, 'api-history-update', 'api-config',
                                     'api-history-v1:local', HISTORY_CONTEXT)
        self.race(self.command(), history)
        config = json.loads(self.path.read_bytes())
        self.assertIn((config['history_n'], config['main_chain'][0]['model']), ((200, OLD), (17, NEW)))

    def test_session_patch_and_migration_compete_on_same_generation(self):
        patch_session = self.other_command({'title': 'Other'}, 'web-session-patch', 'root',
                                           'web-session-v1:local', None)
        self.race(self.command(), patch_session)
        config = json.loads(self.path.read_bytes())
        self.assertIn((config['sessions'][0]['title'], config['main_chain'][0]['model']),
                      (('Other', OLD), ('Root', NEW)))

    def test_same_id_different_body_principal_action_or_target_cannot_replay(self):
        body, command = self.command()
        self.migrate((body, command))
        with self.assertRaisesRegex(StorageError, 'request identity or digest conflict'):
            self.migrate(self.command(after='another', expected=command.expected))
        with self.assertRaisesRegex(StorageError, 'request identity or digest conflict'):
            self.migrate((body, replace(command, principal='bob')), recover=True)
        for change in ({'action': ROLLBACK}, {'target': 'other-route'}):
            with self.subTest(change=change), self.assertRaisesRegex(StorageError, 'scope mismatch'):
                self.migrate((body, replace(command, **change)), recover=True)
        self.assertEqual(self.writer.observe().generation, 1)

    def test_authorization_checks_before_io_under_gate_and_before_publish(self):
        args = self.command()
        for deny_at in ('entry', 'gate', 'publish'):
            phases = []
            revoked = False

            def guard(command):
                gate_held = _GATE.get() is self.writer.gate
                phases.append(gate_held)
                return None if revoked or deny_at == 'entry' or (deny_at == 'gate' and gate_held) else authorize(command)

            def fault(point):
                nonlocal revoked
                if point == 'before_publish':
                    revoked = True

            with self.subTest(deny_at=deny_at), self.assertRaises(ConfigAuthorizationError):
                self.migrate(args, bindings=self.binding(guard=guard, fault=fault))
            self.assertFalse(phases[0])
            self.assertEqual(self.path.read_bytes(), RAW)
            if deny_at != 'publish':
                self.assertEqual(self.journal(), [])
            else:
                self.assertEqual(self.journal()[0][2], 'staged')
                self.assertTrue(all(phases[1:]))

    def test_response_loss_recovers_same_historical_receipt_without_mutating(self):
        first = self.command()
        self.crash(first, 'after_finalize')
        inode = self.path.stat().st_ino
        again = self.migrate(first, bindings=self.binding(), recover=True)
        self.assertEqual((again.committed_generation, self.path.stat().st_ino), (1, inode))
        self.assertEqual(self.migrate(first), again)
        self.assertEqual(self.writer.observe().generation, 1)

    def test_first_receipt_remains_historical_after_a_later_model_commit(self):
        first_cmd = self.command()
        first = self.migrate(first_cmd)
        self.migrate(self.command(request_id='another', before=NEW, after='third'))
        self.assertEqual(self.migrate(first_cmd, recover=True), first)
        self.assertNotEqual(json.loads(self.path.read_bytes())['main_chain'][0]['model'], first.migrated_model)

    def test_stage_intent_and_publish_crashes_recover_without_transform_or_duplicate_rename(self):
        for index, point in enumerate(('after_stage', 'after_intent', 'after_publish')):
            before = OLD if index % 2 == 0 else NEW
            after = NEW if before == OLD else OLD
            args = self.command(request_id=f'crash-{index}', before=before, after=after)
            with self.subTest(point=point):
                self.crash(args, point)
                previous_inode = self.path.stat().st_ino
                with patch('backend.session_lifecycle_model_migration._model_bytes',
                           side_effect=AssertionError('stage encoding rerun')):
                    receipt = self.migrate(args, bindings=self.binding())
                self.assertEqual(receipt.committed_generation, index + 1)
                if point == 'after_publish':
                    self.assertEqual(self.path.stat().st_ino, previous_inode)
                self.assertEqual(self.migrate(args, recover=True), receipt)

    def test_revoked_recovery_cannot_resume_stage(self):
        args = self.command()
        self.crash(args, 'after_stage')
        snapshot = self.journal()
        with self.assertRaises(ConfigAuthorizationError):
            self.migrate(args, bindings=self.binding(guard=lambda _: None), recover=True)
        self.assertEqual(self.journal(), snapshot)
        self.assertEqual(self.path.read_bytes(), RAW)

    def test_rollback_requires_a_new_separately_authorized_command_and_source_receipt(self):
        source = self.migrate()
        args = self.command(request_id='rb', before=NEW, after=OLD, source=source)
        body, cmd = args
        with self.assertRaisesRegex(StorageError, 'source migration receipt required'):
            rollback_primary_provider_model(self.path, body, command=cmd, bindings=self.bindings)
        only_migration = self.binding(guard=lambda c: authorize(c) if c.action == MIGRATE else None)
        with self.assertRaises(ConfigAuthorizationError):
            self.compensation(source, args, bindings=only_migration)
        with self.assertRaisesRegex(StorageError, 'separate signed migration'):
            self.compensation(source, (body, replace(cmd, request_id=source.request_id)))
        self.assertEqual(self.writer.observe().generation, 1)

    def test_rollback_is_model_only_and_restores_bytes_in_this_fixture(self):
        source = self.migrate()
        receipt = self.compensation(source)
        self.assertEqual((receipt.action, receipt.base_generation, receipt.committed_generation),
                         (ROLLBACK, 1, 2))
        self.assertEqual(self.path.read_bytes(), RAW)
        self.assertEqual(self.writer.observe().generation, 2)

    def test_rollback_rejects_forged_missing_wrong_target_and_wrong_model_proofs(self):
        source = self.migrate()
        for forged, error in ((replace(source, signature='0' * 64), 'receipt mismatch'),
                               (replace(source, target='other'), 'receipt mismatch'),
                               (replace(source, request_id='absent'), 'not committed'),
                               (replace(source, previous_model='wrong'), 'receipt mismatch')):
            with self.subTest(error=error), self.assertRaisesRegex(StorageError, error):
                self.compensation(forged)
        with self.assertRaisesRegex(StorageError, 'models do not match'):
            self.compensation(source, self.command(request_id='rb-wrong', before=NEW, after='third', source=source))
        with self.assertRaisesRegex(StorageError, 'scope mismatch'):
            self.compensation(source, self.command(request_id='rb-bob', before=NEW, after=OLD,
                                                    source=source, principal='bob'))
        self.assertEqual(self.writer.observe().generation, 1)

    def test_journal_tamper_cannot_mint_a_replacement_receipt(self):
        initial = self.command()
        self.migrate(initial)
        with sqlite3.connect(self.writer.metadata) as conn:
            stored = json.loads(self.journal()[0][3])
            stored['seal'] = '0' * 64
            conn.execute("UPDATE gm02c_intent SET stage_identity=?", (json.dumps(stored),))
        with self.assertRaisesRegex(StorageError, 'invalid committed model seal'):
            self.migrate(initial, recover=True)

    def test_later_history_write_blocks_old_rollback_even_if_model_unchanged(self):
        source = self.migrate()
        history = self.other_command({'history_n': 42}, 'api-history-update', 'api-config',
                                     'api-history-v1:local', HISTORY_CONTEXT)
        with self.worker(history, '') as p:
            out, err = p.communicate(timeout=15)
            self.assertEqual((p.returncode, out.strip()), (0, 'committed'), err)
        self.assertEqual(json.loads(self.path.read_bytes())['main_chain'][0]['model'], NEW)
        with self.assertRaisesRegex(StorageError, 'original committed generation'):
            self.compensation(source)
        self.assertEqual(json.loads(self.path.read_bytes())['history_n'], 42)

    def test_later_session_patch_blocks_old_rollback_and_preserves_metadata(self):
        source = self.migrate()
        changed = self.other_command({'title': 'Later', 'pinned': False}, 'web-session-patch',
                                     'root', 'web-session-v1:local', None)
        with self.worker(changed, '') as p:
            out, err = p.communicate(timeout=15)
            self.assertEqual((p.returncode, out.strip()), (0, 'committed'), err)
        state = self.path.read_bytes()
        with self.assertRaisesRegex(StorageError, 'original committed generation'):
            self.compensation(source)
        self.assertEqual(self.path.read_bytes(), state)
        self.assertEqual(json.loads(state)['sessions'][0]['title'], 'Later')

    def test_uncoordinated_model_or_other_field_drift_blocks_rollback(self):
        source = self.migrate()
        command = self.command(request_id='rb', before=NEW, after=OLD, source=source)
        prior = self.path.read_bytes()
        for changed in (prior.replace(b'"model" : "vendor/model"', b'"model" : "uncoordinated"'),
                        prior.replace(b'"history_n" : 17', b'"history_n" : 44')):
            self.path.write_bytes(changed)
            with self.assertRaisesRegex(StorageError, 'outside the gate'):
                self.compensation(source, command)
            self.assertEqual(self.path.read_bytes(), changed)
            self.assertEqual(len(self.journal()), 1)

    def test_publication_verification_failure_leaves_later_writer_bytes_intact(self):
        changed = None

        def fault(point):
            nonlocal changed
            if point == 'after_publish':
                changed = self.path.read_bytes().replace(b'"history_n" : 17', b'"history_n" : 44')
                later = self.path.with_name('later-legacy.json')
                later.write_bytes(changed)
                later.chmod(0o600)
                os.replace(later, self.path)

        result = self.migrate(bindings=self.binding(fault=fault))
        self.assertEqual(result.state, 'reconcile_required')
        self.assertEqual(self.path.read_bytes(), changed)
        self.assertEqual(json.loads(changed)['history_n'], 44)
        self.assertEqual(self.journal()[0][2], 'reconcile_required')
        self.assertIsNone(self.journal()[0][4])

    def test_rollback_pending_requires_current_authority_and_restarts_without_business_transform(self):
        source = self.migrate()
        command = self.command(request_id='rb', before=NEW, after=OLD, source=source)
        self.crash(command, 'after_stage', source)
        with self.assertRaises(ConfigAuthorizationError):
            self.compensation(source, command, bindings=self.binding(guard=lambda _: None), recover=True)
        with patch('backend.session_lifecycle_model_migration._model_bytes', side_effect=AssertionError('transform replay')):
            result = self.compensation(source, command, recover=True)
        self.assertEqual(result.committed_generation, 2)
        self.assertEqual(self.path.read_bytes(), RAW)

    def test_rollback_checks_source_again_at_publish_and_finalize(self):
        for when in ('before_publish', 'before_finalize'):
            with self.subTest(when=when), tempfile.TemporaryDirectory() as td:
                path = Path(td) / 'loop.json'
                path.write_bytes(RAW)
                path.chmod(0o600)
                writer = ConfigWriter(CommonConfigGate(path.parent, enabled=True), path)
                writer.install_fixture()
                binding = self.binding(writer=writer)
                body, cmd = self.command(expected=writer.observe())
                source = legacy.migrate_primary_provider_model(path, body, command=cmd, bindings=binding)
                rb_body, rb_cmd = self.command(request_id='rb', before=NEW, after=OLD, source=source,
                                               expected=writer.observe())

                def fault(point):
                    if point == when:
                        with sqlite3.connect(writer.metadata) as conn:
                            conn.execute('UPDATE gm02c_intent SET committed_generation=10 WHERE request_id=?',
                                         (source.request_id,))

                result = rollback_primary_provider_model(path, rb_body, source_receipt=source, command=rb_cmd,
                                                         bindings=self.binding(writer=writer, fault=fault))
                self.assertEqual(result.state, 'reconcile_required')
                with closing(sqlite3.connect(writer.metadata.as_uri() + '?mode=ro', uri=True)) as conn:
                    self.assertEqual(conn.execute('SELECT generation FROM gm02c_head').fetchone(), (1,))
                self.assertEqual(json.loads(path.read_bytes())['main_chain'][0]['model'],
                                 NEW if when == 'before_publish' else OLD)

    def test_journal_and_receipt_never_contain_raw_route_or_principal(self):
        receipt = self.migrate()
        self.compensation(receipt)
        visible = repr((self.journal(), receipt))
        for value in (URL, SECRET, 'alice', 'cookie', 'main_chain'):
            self.assertNotIn(value, visible)
        self.assertEqual(len(receipt.signature), 64)
        self.assertEqual(receipt.target, TARGET)

    def test_candidate_cannot_store_route_credential_as_a_model(self):
        with self.assertRaisesRegex(StorageError, 'private route data'):
            self.migrate(self.command(after=SECRET))
        self.assertEqual(self.journal(), [])

    def test_partial_candidate_arguments_never_fall_through_to_legacy(self):
        args = self.command()
        cases = ({'command': args[1]}, {'bindings': self.bindings}, {'recover': True}, {'recover': None})
        for kwargs in cases:
            with self.subTest(kwargs=tuple(kwargs)), self.assertRaisesRegex(StorageError, 'explicit model command'):
                legacy.migrate_primary_provider_model(self.path, {'model': NEW}, **kwargs)
        self.assertEqual(self.path.read_bytes(), RAW)
        self.assertEqual(self.journal(), [])
