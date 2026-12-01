"""Offline S packets, real restart, and cross-command CAS."""
from contextlib import ExitStack, closing
from dataclasses import asdict, replace
import importlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from threading import RLock
import unittest
from unittest.mock import patch

from backend import provider_model_migration as legacy
from backend.channel_store import RELAY_TABLE_DDL
from backend.session_lifecycle_codec import StorageError
from backend.session_lifecycle_command_bindings import ConfigAuthorizationError, ConfigCommandBindings
from backend.session_lifecycle_config_writer import ConfigWriter, WriteRequest
from backend.session_lifecycle_coordination import CommonConfigGate, _GATE, _SQLITE, fcntl, repository_transaction
from backend.session_lifecycle_model_migration import (
    MIGRATE, ROLLBACK, ModelReceipt, _receipt_signature, rollback_primary_provider_model, route_identity,
)
from backend.session_lifecycle_private_create_delete import create_packet_access, delete_packet_access
from backend.session_lifecycle_private_fork_selection import branch_packet_access, selection_packet_access
from backend.session_lifecycle_private_global_config import (
    PrivateHistoryConfigUpdate, PrivateProviderModelMigration, PrivateProviderModelRollback,
    history_packet_access, migration_packet_access, rollback_packet_access,
)
from backend.session_lifecycle_private_group_delete import group_delete_packet_access
from backend.session_lifecycle_private_packets import (
    PacketAuthorizationError, PacketConflict, PacketNamespace, PacketReference, PrivateRequestPacketStore,
)
from backend.session_lifecycle_private_publish_metadata import (
    PrivateSessionMetadataSave, metadata_packet_access, row_packet_access,
)
from backend.session_lifecycle_private_version_create import version_create_packet_access
from backend.tests.test_session_lifecycle_api_fork import allow, fixture_authority
from backend.tests.test_session_lifecycle_model_migration import KEY, MODEL_TOKEN, NEW, OLD, RAW, SECRET, URL, authorize
from backend.tests.test_session_lifecycle_private_packets import NETWORK_CALLS

STAMP = '2026-11-30T19:00:00Z'
WHO = dict(principal='alice', auth_context='epoch-1')
ENV_KEY, ENV_URL = 'fixture-env-key-must-stay-private', 'https://fixture-env.invalid/v1'
KINDS = {
    'history': (PrivateHistoryConfigUpdate, history_packet_access),
    'migration': (PrivateProviderModelMigration, migration_packet_access),
    'rollback': (PrivateProviderModelRollback, rollback_packet_access),
    'metadata': (PrivateSessionMetadataSave, metadata_packet_access),
}


def routes():
    return [dict(url=ENV_URL, key=ENV_KEY, model='fixture-env-model')]


def bind(path, db=None, *, fault=lambda _: None):
    writer = ConfigWriter(CommonConfigGate(path.parent, enabled=True), path, canonical_path=db)
    return ConfigCommandBindings(writer, authorize, identity_key=KEY, enabled=True, fault=fault)


def store_at(writer, root, guard=allow):
    return PrivateRequestPacketStore(root, namespace=PacketNamespace.for_coordinator(writer, allow_sidecar=True),
                                     authorize=guard, validate_arguments=allow, enabled=True)


def adapter_at(kind, bindings, lock, *, store=None, guard=allow):
    writer = bindings.writer
    options = dict(bindings=bindings, session_lock=lock, enabled=True,
                   packet_store=store or store_at(writer, writer.path.parent / 'packets', guard))
    if kind == 'metadata':
        options.update(authority=fixture_authority(writer.path, writer.path.parent / 'relay.db'),
                       relay_db=writer.canonical, guard=allow)
    return KINDS[kind][0](**options)


def access(kind, bindings, rid):
    return KINDS[kind][1](bindings, request_id=rid, **WHO)


def execute(kind, adapter, bindings, ref, recover=False):
    return adapter.execute(ref, access=access(kind, bindings, ref.request_id), recover=recover, **WHO)


WORKER = """
from dataclasses import asdict, is_dataclass
import json, os, sys
from pathlib import Path
from threading import RLock
from backend.tests.test_session_lifecycle_private_global_config import (
    ExitStack, importlib, patch, NETWORK_CALLS, WHO, STAMP, StorageError, ModelReceipt, PacketReference,
    adapter_at, access, bind, execute, routes,
)
path, kind, phase = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
data = json.loads(sys.argv[4])
os.environ.update(LOOP_CONFIG=str(path), RENDER_TELEGRAM_MVP='false',
                  API_LOOP_INTERNAL_TOKEN='gm02s-fixture-internal-token-00000000')
bindings = bind(path, fault=lambda step: os._exit(79) if step == phase else None)
with ExitStack() as stack:
    for name in (*NETWORK_CALLS, 'backend.provider_model_migration._load_environment_primary_route',
                 'backend.provider_model_migration._restore_original'):
        stack.enter_context(patch(name, side_effect=AssertionError('unexpected network or legacy access')))
    loop = importlib.import_module('examples.api_loop')
    loop.LOOP_CONFIG, loop.HISTORY_N, loop.env_routes = path, 24, routes
    adapter = adapter_at(kind, bindings, RLock())
    if phase in ('recover', 'race'):
        ref = PacketReference(**data)
        if phase == 'recover':
            for name in ('examples.api_loop._apply_history_update',
                         'backend.session_lifecycle_model_migration._model_bytes',
                         'backend.session_lifecycle_config_writer.ConfigWriter.read_clean',
                         'backend.session_lifecycle_config_writer.ConfigWriter.observe'):
                stack.enter_context(patch(name, side_effect=AssertionError('original prepare or transform repeated')))
        else:
            print('ready', flush=True)
            input()
        try:
            result = execute(kind, adapter, bindings, ref, phase == 'recover')
        except StorageError as exc:
            if phase != 'race' or str(exc) != 'stale config generation or identity':
                raise
            print('stale', flush=True)
        else:
            print('committed' if phase == 'race' else json.dumps(asdict(result) if is_dataclass(result) else result),
                  flush=True)
    else:
        rid = data.pop('request_id')
        if 'source_receipt' in data:
            data['source_receipt'] = ModelReceipt(**data['source_receipt'])
        ref = adapter.prepare(**data, request_id=rid, created_at=STAMP, access=access(kind, bindings, rid), **WHO)
        print(json.dumps(asdict(ref)), flush=True)
        if phase != 'prepare-only':
            execute(kind, adapter, bindings, ref)
"""


@unittest.skipUnless(os.name == 'posix' and fcntl is not None, 'private POSIX fixtures')
class GlobalPacketTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.path = self.folder / 'loop.json'
        self.path.write_bytes(RAW)
        self.path.chmod(0o600)
        self.root = self.folder / 'packets'
        self.root.mkdir(mode=0o700)
        self.bindings = bind(self.path)
        self.bindings.writer.install_fixture()
        self.lock = RLock()
        for name in (*NETWORK_CALLS, 'backend.provider_model_migration._load_environment_primary_route',
                     'backend.provider_model_migration._restore_original'):
            self.enterContext(patch(name, side_effect=AssertionError('unexpected network or legacy access')))
        with patch.dict(os.environ, LOOP_CONFIG=str(self.path), RENDER_TELEGRAM_MVP='false',
                        API_LOOP_INTERNAL_TOKEN='gm02s-fixture-internal-token-00000000'):
            self.loop = importlib.import_module('examples.api_loop')
        self.enterContext(patch.multiple(self.loop, LOOP_CONFIG=self.path, RENDER_TELEGRAM_MVP=False,
                                         HISTORY_N=24, env_routes=routes))

    @property
    def writer(self):
        return self.bindings.writer

    def adapter(self, kind, **kwargs):
        return adapter_at(kind, self.bindings, self.lock, **kwargs)

    def prepare(self, kind, rid='request', **body):
        defaults = ({'body': {'history_n': ' 301 '}} if kind == 'history' else
                    {'expected_model': OLD, 'model': NEW} if kind == 'migration' else {})
        return self.adapter(kind).prepare(**(defaults | body), request_id=rid, created_at=STAMP,
                                          access=access(kind, self.bindings, rid), **WHO)

    def run_packet(self, kind, ref, recover=False, adapter=None):
        return execute(kind, adapter or self.adapter(kind), self.bindings, ref, recover)

    def source(self):
        return self.run_packet('migration', self.prepare('migration', 'source'))

    def wire(self, ref):
        store = self.adapter('history')._store
        return (self.root / store._slot(ref.request_id)).read_bytes()

    def freeze(self):
        return self.path.read_bytes(), self.writer.metadata.read_bytes()

    def raw(self):
        return json.loads(self.path.read_bytes())

    def model(self):
        return self.raw()['main_chain'][0]['model']

    def gen(self):
        return self.writer.observe().generation

    def change(self, transform):
        head = self.writer.observe()
        self.writer.write(WriteRequest(f'fixture-{head.generation}', 'fixture.change', 'root', head, '1' * 64, 0, 0),
                          transform)

    def metadata(self):
        basis = self.adapter('metadata')._snapshot('alice', 'epoch-1')
        return self.prepare('metadata', 'meta', requested_rows=[dict(id='root', title='New title')],
                            expected_generation=basis.authority.generation, expected_snapshot_sha=basis.seal)

    def worker(self, kind, phase, payload):
        return subprocess.Popen([sys.executable, '-u', '-c', WORKER, str(self.path), kind, phase, json.dumps(payload)],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def child(self, kind, phase, payload):
        if isinstance(payload, PacketReference):
            payload = asdict(payload)
        with self.worker(kind, phase, payload) as proc:
            stdout, stderr = proc.communicate(timeout=30)
            self.assertEqual((proc.returncode, stderr), (0 if phase in ('prepare-only', 'recover') else 79, ''), stderr)
            return json.loads(stdout) if phase == 'recover' else PacketReference(**json.loads(stdout))

    def race(self, first, second):
        with self.worker(first[0], 'race', asdict(first[1])) as left, \
             self.worker(second[0], 'race', asdict(second[1])) as right:
            for proc in (left, right):
                self.assertEqual(proc.stdout.readline(), 'ready\n')
            for proc in (left, right):
                proc.stdin.write('\n')
                proc.stdin.flush()
            outcomes = []
            for proc in (left, right):
                out, err = proc.communicate(timeout=30)
                self.assertEqual((proc.returncode, err), (0, ''), err)
                outcomes.append(out.strip())
        self.assertCountEqual(outcomes, ['committed', 'stale'])
        loser = first if outcomes[0] == 'stale' else second
        before = self.freeze()
        with self.assertRaisesRegex(StorageError, 'stale config generation'):
            self.run_packet(*loser)
        self.assertEqual(self.freeze(), before)
        self.assertTrue(self.wire(loser[1]))

    def test_history_exact_body_authority_fallback_and_seam(self):
        before = self.freeze()
        head = json.loads(json.dumps(asdict(self.writer.observe())))
        ref = self.prepare('history')
        wire = self.wire(ref)
        result = json.loads(wire)['arguments']
        self.assertEqual(self.freeze(), before)
        self.assertEqual(result['body'], {'history_n': ' 301 '})
        self.assertEqual(result['expected'], head)
        self.assertEqual(result['command']['fallback_digest'], self.bindings.context_digest(self.loop._history_command_context()))
        for value in (SECRET, URL, ENV_KEY, ENV_URL, 'main_chain', 'routes', 'extension'):
            self.assertNotIn(value.encode(), wire)
        with patch.object(self.loop, 'update_config', wraps=self.loop.update_config) as seam:
            self.run_packet('history', ref)
        self.assertEqual(seam.call_args.args, ({'history_n': ' 301 '},))
        self.assertEqual((self.raw()['history_n'], self.gen()), (200, 1))

    def test_history_exact_shape_and_render_policy(self):
        for payload in ({}, {'main_chain': []}, {'history_n': {}}, {'history_n': ENV_KEY}):
            with self.subTest(payload=payload), self.assertRaises(StorageError):
                self.prepare('history', body=payload)
        self.assertEqual(list(self.root.iterdir()), [])
        with patch.object(self.loop, 'RENDER_TELEGRAM_MVP', True):
            ref = self.prepare('history', body={'history_n': 300})
        self.assertEqual(json.loads(self.wire(ref))['arguments']['command']['validation_policy'], 'api-history-v1:render')
        with self.assertRaisesRegex(StorageError, 'command scope'):
            self.run_packet('history', ref)
        with patch.object(self.loop, 'RENDER_TELEGRAM_MVP', True):
            self.run_packet('history', ref)
        self.assertEqual(self.raw()['history_n'], 200)

    def test_history_fallback_rotation_and_stale_generation(self):
        ref = self.prepare('history')
        before = self.freeze()
        with patch.object(self.loop, 'env_routes', lambda: [routes()[0] | {'key': 'rotated'}]):
            with self.assertRaisesRegex(ConfigAuthorizationError, 'fallback identity changed'):
                self.run_packet('history', ref)
        self.assertEqual(self.freeze(), before)
        self.run_packet('metadata', self.metadata())
        before = self.freeze()
        with patch.object(self.writer, 'observe', side_effect=AssertionError('authority refreshed')):
            with self.assertRaisesRegex(StorageError, 'stale config generation'):
                self.run_packet('history', ref)
        self.assertEqual(self.freeze(), before)

    def test_history_restart_original_then_historical_preserves_newer_history(self):
        ref = self.child('history', 'after_intent', dict(request_id='old', body={'history_n': ' 101 '}))
        self.assertEqual(self.raw()['history_n'], 17)
        self.assertEqual(self.child('history', 'recover', ref)['state'], 'committed')
        self.assertEqual((self.raw()['history_n'], self.gen()), (101, 1))
        self.run_packet('history', self.prepare('history', 'new', body={'history_n': 40}))
        before = self.freeze()
        self.assertEqual(self.child('history', 'recover', ref)['state'], 'already_committed')
        self.assertEqual((self.raw()['history_n'], self.gen()), (40, 2))
        self.assertEqual(self.freeze(), before)

    def test_pending_history_blocks_changed_default_then_recovers(self):
        ref = self.child('history', 'after_intent', dict(request_id='pending', body={'history_n': 29}))
        before = self.freeze()
        with patch.object(self.loop, 'HISTORY_N', 25), self.assertRaises(ConfigAuthorizationError):
            self.run_packet('history', ref, True)
        self.assertEqual(self.freeze(), before)
        self.assertEqual(self.child('history', 'recover', ref)['generation'], 1)

    def test_migration_materialized_digest_only_and_public_candidate(self):
        before = self.freeze()
        for fields in (dict(expected_model='wrong'), dict(model=OLD), dict(model=SECRET), dict(model=URL)):
            with self.subTest(fields=fields), self.assertRaises(StorageError):
                self.prepare('migration', **fields)
        ref = self.prepare('migration')
        self.assertEqual(self.freeze(), before)
        wire = self.wire(ref)
        self.assertEqual(json.loads(wire)['arguments']['body'], dict(expected_model=OLD, model=NEW,
                         route_digest=route_identity(self.bindings, self.raw())))
        for value in (URL, SECRET, ENV_KEY, 'main_chain'):
            self.assertNotIn(value.encode(), wire)
        with self.assertRaises(PacketConflict):
            self.prepare('migration', model='another-model')
        with patch.object(legacy, 'migrate_primary_provider_model', wraps=legacy.migrate_primary_provider_model) as seam:
            self.assertIsInstance(self.run_packet('migration', ref), ModelReceipt)
        seam.assert_called_once()
        self.assertEqual(self.path.read_bytes(), RAW.replace(MODEL_TOKEN, b'"model" : "vendor/model"'))

    def test_missing_and_multiple_routes_do_not_leave_packets(self):
        self.change(lambda cfg: {k: v for k, v in cfg.items() if k != 'main_chain'})
        with self.assertRaisesRegex(StorageError, 'materialized'):
            self.prepare('migration')
        self.change(lambda cfg: cfg | {'main_chain': json.loads(RAW)['main_chain'] * 2})
        with self.assertRaisesRegex(StorageError, 'materialized'):
            self.prepare('migration')
        self.assertEqual(list(self.root.iterdir()), [])

    def test_migration_never_rebinds_changed_route_model_or_config_generation(self):
        original = json.loads(RAW)['main_chain'][0]
        for index, fields in enumerate(({'url': 'https://different.invalid/v1'}, {'key': 'other-key'},
                                        {'model': 'other-model'}, {})):
            ref = self.prepare('migration', f'old-{index}')
            self.change(lambda cfg: cfg | {'main_chain': [original | fields]})
            before = self.freeze()
            with self.subTest(fields=fields), self.assertRaisesRegex(StorageError, 'stale config generation'):
                self.run_packet('migration', ref)
            self.assertEqual(self.freeze(), before)
            self.change(lambda cfg: cfg | {'main_chain': [original]})

    def test_migration_restart_changes_only_model_and_preserves_later_commands(self):
        ref = self.child('migration', 'after_intent', dict(request_id='pending', expected_model=OLD, model=NEW))
        self.assertEqual(self.path.read_bytes(), RAW)
        recovered = self.child('migration', 'recover', ref)
        self.assertEqual((recovered['action'], recovered['committed_generation']), (MIGRATE, 1))
        self.assertEqual(self.path.read_bytes(), RAW.replace(MODEL_TOKEN, b'"model" : "vendor/model"'))
        self.run_packet('history', self.prepare('history', 'later', body={'history_n': 61}))
        self.run_packet('metadata', self.metadata())
        before = self.freeze()
        self.assertEqual(self.child('migration', 'recover', ref), recovered)
        self.assertEqual((self.raw()['history_n'], self.raw()['sessions'][0]['title'], self.gen()), (61, 'New title', 3))
        self.assertEqual(self.freeze(), before)

    def test_rollback_source_scope_signature_identity_and_exact_compensation(self):
        source = self.source()
        before = self.freeze()
        for fields in (dict(signature='0' * 64), dict(principal_digest='0' * 64), dict(action=ROLLBACK),
                       dict(target='different'), dict(completion='pending')):
            with self.subTest(fields=fields), self.assertRaises(StorageError):
                self.prepare('rollback', 'rollback', source_receipt=replace(source, **fields))
        with self.assertRaisesRegex(StorageError, 'new request ID'):
            self.prepare('rollback', source.request_id, source_receipt=source)
        ref = self.prepare('rollback', 'rollback', source_receipt=source)
        raw = self.wire(ref)
        saved = json.loads(raw)['arguments']
        self.assertEqual(saved['source'], asdict(source))
        self.assertEqual(saved['body'], dict(expected_model=NEW, model=OLD, route_digest=source.route_digest,
                                            source_request_id=source.request_id, source_signature=source.signature))
        for value in (URL, SECRET, 'main_chain'):
            self.assertNotIn(value.encode(), raw)
        self.assertEqual(self.freeze(), before)
        with patch('backend.session_lifecycle_private_global_config.rollback_primary_provider_model',
                   wraps=rollback_primary_provider_model) as seam:
            result = self.run_packet('rollback', ref)
        seam.assert_called_once()
        self.assertEqual((result.action, result.committed_generation, self.path.read_bytes()), (ROLLBACK, 2, RAW))

    def test_signed_source_must_still_exist_in_actual_journal(self):
        fields = asdict(self.source())
        del fields['signature']
        fields['request_id'] = 'missing-in-journal'
        fake = ModelReceipt(**fields, signature=_receipt_signature(self.bindings, fields))
        ref = self.prepare('rollback', 'absent-source', source_receipt=fake)
        before = self.freeze()
        with self.assertRaisesRegex(StorageError, 'is not committed'):
            self.run_packet('rollback', ref)
        self.assertEqual(self.freeze(), before)

    def check_stale_source(self, source, name):
        ref = self.prepare('rollback', name, source_receipt=source)
        before = self.freeze()
        with self.assertRaisesRegex(StorageError, 'original committed generation'):
            self.run_packet('rollback', ref)
        self.assertEqual(self.freeze(), before)

    def test_rollback_source_stale_after_history(self):
        source = self.source()
        self.run_packet('history', self.prepare('history', 'other-history'))
        self.check_stale_source(source, 'history-stale')

    def test_rollback_source_stale_after_metadata(self):
        source = self.source()
        self.run_packet('metadata', self.metadata())
        self.check_stale_source(source, 'metadata-stale')

    def test_rollback_source_stale_after_model_aba(self):
        source = self.source()
        self.run_packet('migration', self.prepare('migration', 'aba-back', expected_model=NEW, model=OLD))
        self.run_packet('migration', self.prepare('migration', 'aba-forward'))
        self.assertEqual(self.model(), NEW)
        self.check_stale_source(source, 'aba-stale')

    def test_rollback_restart_and_replay_preserves_latest_model(self):
        source = self.source()
        ref = self.child('rollback', 'after_intent', dict(request_id='roll', source_receipt=asdict(source)))
        self.assertEqual(self.model(), NEW)
        recovered = self.child('rollback', 'recover', ref)
        self.assertEqual((recovered['action'], recovered['committed_generation'], self.model()), (ROLLBACK, 2, OLD))
        self.run_packet('migration', self.prepare('migration', 'latest', model='latest-model'))
        before = self.freeze()
        self.assertEqual(self.child('rollback', 'recover', ref), recovered)
        self.assertEqual(self.model(), 'latest-model')
        self.assertEqual(self.freeze(), before)

    def test_all_three_prepared_only_recover_absent(self):
        source = self.source()
        inputs = (
            ('history', dict(body={'history_n': 22})),
            ('migration', dict(expected_model=NEW, model='other')),
            ('rollback', dict(source_receipt=asdict(source))),
        )
        before = self.freeze()
        for kind, fields in inputs:
            ref = self.child(kind, 'prepare-only', dict(request_id=f'prepared-{kind}', **fields))
            self.assertEqual(self.child(kind, 'recover', ref)['state'], 'absent')
        self.assertEqual(self.freeze(), before)

    def test_history_vs_migration(self):
        self.race(('history', self.prepare('history', 'history-race')),
                  ('migration', self.prepare('migration', 'model-race')))
        self.assertEqual(self.gen(), 1)

    def test_metadata_vs_migration(self):
        self.race(('metadata', self.metadata()), ('migration', self.prepare('migration', 'model-race')))
        self.assertEqual(self.gen(), 1)

    def test_two_migrations(self):
        self.race(('migration', self.prepare('migration', 'first')),
                  ('migration', self.prepare('migration', 'second', model='other')))
        self.assertEqual(self.gen(), 1)

    def test_migrate_vs_rollback(self):
        source = self.source()
        self.race(('migration', self.prepare('migration', 'next', expected_model=NEW, model='other')),
                  ('rollback', self.prepare('rollback', 'roll', source_receipt=source)))
        self.assertEqual(self.gen(), 2)

    def test_all_three_scopes_authorization_lock_and_cross_actions(self):
        source = self.source()
        refs = (
            ('history', self.prepare('history', 'h')),
            ('migration', self.prepare('migration', 'm', expected_model=NEW, model='other')),
            ('rollback', self.prepare('rollback', 'r', source_receipt=source)),
        )
        before = self.freeze()
        for kind, ref in refs:
            with self.assertRaises(PacketAuthorizationError):
                self.run_packet(kind, ref, adapter=self.adapter(kind, guard=lambda _: False))
            with patch.object(self.bindings, 'guard', return_value=None), self.assertRaises(ConfigAuthorizationError):
                self.run_packet(kind, ref)
            with self.writer.gate.hold(), self.assertRaisesRegex(StorageError, 'reverse'):
                self.run_packet(kind, ref)
            with repository_transaction(), self.assertRaisesRegex(StorageError, 'reverse'):
                self.run_packet(kind, ref)
            for owner, other in refs:
                if kind != owner:
                    with self.assertRaisesRegex(StorageError, 'packet scope'):
                        self.run_packet(kind, other)
        self.assertEqual(self.freeze(), before)
        adapter = self.adapter('history')
        original_load = adapter._store.load

        def inspect(*args, **kwargs):
            self.assertTrue(self.lock._is_owned())
            self.assertFalse(_GATE.get())
            self.assertFalse(_SQLITE.get())
            return original_load(*args, **kwargs)

        with patch.object(adapter._store, 'load', side_effect=inspect):
            self.assertEqual(self.run_packet('history', refs[0][1], True, adapter).state, 'absent')

    def test_old_packet_scopes_rejected(self):
        store = store_at(self.writer, self.root)
        cases = (
            ('n', 'api-version-group-delete.v1', group_delete_packet_access, {'root': 'root'}),
            ('o', 'api-version-create.v1', version_create_packet_access, {'target': 'root'}),
            ('p-branch', 'api-branch.v1', branch_packet_access, {'target': 'root'}),
            ('p-selection', 'api-version-selection.v1', selection_packet_access, {'root': 'root'}),
            ('q-create', 'api-session-create.v1', create_packet_access, {'target': 'root'}),
            ('q-delete', 'api-session-delete.v1', delete_packet_access, {'target': 'root'}),
            ('r-row', 'api-row-publish.v1', row_packet_access, {'target': 'root'}),
            ('r-save', 'session-metadata-save.v1', metadata_packet_access, {}),
        )
        before = self.freeze()
        for rid, contract, helper, details in cases:
            ref = store.prepare(helper(self.bindings, request_id=rid, **details, **WHO),
                                contract=contract, contract_version=1, created_at=STAMP, arguments={'fixture': rid})
            for kind in ('history', 'migration', 'rollback'):
                with self.subTest(kind=kind, rid=rid), self.assertRaisesRegex(StorageError, 'packet scope'):
                    self.run_packet(kind, ref)
        self.assertEqual(self.freeze(), before)

    def test_bad_packet_schema_command_and_reference_rejected(self):
        ref = self.prepare('migration')
        original = json.loads(self.wire(ref))
        before = self.freeze()
        for change, error in (
            (lambda args: args.update(recover=True, method='execute'), 'packet fields'),
            (lambda args: args['command'].update(command_digest='0' * 64), 'command digest mismatch'),
            (lambda args: args['expected'].update(generation=99), 'command digest mismatch'),
        ):
            with tempfile.TemporaryDirectory(dir=self.folder) as root:
                store = store_at(self.writer, Path(root))
                args = json.loads(json.dumps(original['arguments']))
                change(args)
                bad = store.prepare(access('migration', self.bindings, ref.request_id), contract=original['contract'],
                                    contract_version=1, created_at=STAMP, arguments=args)
                with self.assertRaisesRegex(StorageError, error):
                    self.run_packet('migration', bad, adapter=self.adapter('migration', store=store))
        with self.assertRaisesRegex(StorageError, 'SHA mismatch'):
            self.run_packet('migration', replace(ref, packet_sha='0' * 64))
        self.assertEqual(self.freeze(), before)

    def test_canonical_mode_all_three_seams(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            path, db = folder / 'loop.json', folder / 'relay.db'
            path.write_bytes(RAW)
            path.chmod(0o600)
            db.touch(mode=0o600)
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute(RELAY_TABLE_DDL['messages'])
            (folder / 'packets').mkdir(mode=0o700)
            self.bindings = bind(path, db)
            self.path, self.root = path, folder / 'packets'
            self.writer.install_fixture()
            with patch.object(self.loop, 'LOOP_CONFIG', path):
                self.run_packet('history', self.prepare('history', 'history'))
                source = self.source()
                result = self.run_packet('rollback', self.prepare('rollback', 'rollback', source_receipt=source))
            self.assertEqual((result.action, self.gen(), self.raw()['history_n']), (ROLLBACK, 3, 200))
            self.assertFalse((folder / '.gm02c-journal.sqlite').exists())


class DefaultOffTests(unittest.TestCase):
    def test_all_three_disabled_before_io(self):
        with patch.object(os, 'stat', side_effect=AssertionError('filesystem accessed')):
            for kind in ('history', 'migration', 'rollback'):
                with self.subTest(kind=kind), self.assertRaisesRegex(StorageError, 'disabled'):
                    KINDS[kind][0]().execute(None, access=None, **WHO)
