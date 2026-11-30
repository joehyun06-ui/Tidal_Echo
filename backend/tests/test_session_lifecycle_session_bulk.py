"""Bulk CAS integration and process-restart tests on private synthetic stores."""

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
from unittest.mock import Mock, patch

from backend.codex_canary_loop_integration import CodexCanaryLoopIntegration
from backend.codex_generation_store import initialize, pin_session
from backend.provider_model_migration import migrate_primary_provider_model
from backend.session_lifecycle_codec import StorageError
from backend.session_lifecycle_command_bindings import ConfigAuthorizationError, ConfigCommandBindings
from backend.session_lifecycle_commands import ConfigMutationCommand
from backend.session_lifecycle_config_writer import ConfigWriter
from backend.session_lifecycle_coordination import CommonConfigGate, _GATE, fcntl, repository_transaction
from backend.session_lifecycle_model_migration import MIGRATE, POLICY as MODEL_POLICY, TARGET, route_identity
from backend.session_lifecycle_runtime_store_observation import RuntimeStoreReader, connect_read_only
from backend.session_lifecycle_session_bulk import POLICY, SAVE, metadata_save_parameters
from backend.session_lifecycle_session_snapshot import MAX_SESSIONS, snapshot_seal
from backend.tests.test_session_lifecycle_model_migration import NEW, OLD, RAW, authorize
from backend.web_session_provider_authority import WebSessionProviderAuthority, WebSessionProviderAuthorityError

KEY = b'gm02f independent synthetic fixture identity key'
WORKER = """
import json, os, sys
from pathlib import Path
from backend.session_lifecycle_codec import StorageError
from backend.session_lifecycle_command_bindings import ConfigCommandBindings
from backend.session_lifecycle_commands import ConfigMutationCommand
from backend.session_lifecycle_config_writer import ConfigWriter
from backend.session_lifecycle_coordination import CommonConfigGate
from backend.session_lifecycle_session_bulk import metadata_save_parameters, save_session_metadata
from backend.session_lifecycle_session_snapshot import read_session_metadata_snapshot
from backend.tests.test_session_lifecycle_session_bulk import KEY, authorize
path, point, rows, active, fields = sys.argv[1:]
path, rows, active, fields = Path(path), json.loads(rows), json.loads(active), json.loads(fields)
writer = ConfigWriter(CommonConfigGate(path.parent, enabled=True), path)
bindings = ConfigCommandBindings(writer, authorize, identity_key=KEY, enabled=True,
                                 fault=lambda step: os._exit(73) if step == point else None)
deps = dict(bindings=bindings, metadata_guard=lambda _: True)
snap = read_session_metadata_snapshot(path, principal='alice', auth_context='epoch-1', **deps)
command = ConfigMutationCommand.create(body=metadata_save_parameters(snap, rows, active),
                                       expected=snap.authority, **fields)
if point == 'race':
    print('ready', flush=True)
    input()
try:
    receipt = save_session_metadata(path, rows, active, scope=snap.scope, snapshot=snap, command=command, **deps)
except StorageError as exc:
    if str(exc) != 'stale config generation or identity':
        raise
    print('stale', flush=True)
else:
    print(receipt.state, flush=True)
"""


@unittest.skipUnless(fcntl is not None and os.name == 'posix', 'POSIX common-gate fixtures')
class SessionMetadataBulkTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.path = self.directory / 'loop.json'
        self.config = json.loads(RAW)
        self.config['sessions'][0].update(since_id=13, created_at='earlier', extra={'private-extension': [1]})
        self.config['sessions'].append({'id': 'other', 'title': 'Other', 'provider': 'codex', 'pinned': False})
        self.config['deleted_sessions'] = [{'id': 'retired', 'provider': 'api', 'deleted_at': 'earlier'}]
        self.ids = [{'id': 'root'}, {'id': 'other'}]
        self.reset()
        for name in ('socket.socket.connect', 'socket.socket.connect_ex', 'socket.getaddrinfo'):
            self.enterContext(patch(name, side_effect=AssertionError('network blocked')))
        with patch.dict(os.environ, LOOP_CONFIG=str(self.path), RENDER_TELEGRAM_MVP='false',
                        API_LOOP_INTERNAL_TOKEN='gm02f-synthetic-internal-00000000'):
            self.api = importlib.import_module('examples.api_loop')
        self.enterContext(patch.multiple(self.api, LOOP_CONFIG=self.path, RENDER_TELEGRAM_MVP=False,
                                         HISTORY_N=24, env_routes=lambda: []))

    def reset(self):
        if hasattr(self, 'writer'):
            self.writer.metadata.unlink()
        self.write(self.config)
        self.writer = ConfigWriter(CommonConfigGate(self.directory, enabled=True), self.path)
        self.writer.install_fixture()
        self.bindings = self.binding()

    def binding(self, writer=None, *, fault=lambda _: None):
        return ConfigCommandBindings(writer or self.writer, authorize, enabled=True, identity_key=KEY, fault=fault)

    def write(self, cfg):
        self.path.write_text(json.dumps(cfg))
        self.path.chmod(0o600)

    def current(self):
        return json.loads(self.path.read_text())

    def database(self, path=None):
        with closing(sqlite3.connect((path or self.writer.metadata).as_uri() + '?mode=ro', uri=True)) as conn:
            return tuple(conn.iterdump()), conn.execute('PRAGMA schema_version').fetchone()

    def snapshot(self, read=None, *, guard=lambda _: True, **kwargs):
        return (read or self.api.read_session_metadata_snapshot)(
            bindings=self.bindings, metadata_guard=guard, principal='alice', auth_context='epoch-1', **kwargs)

    def command(self, snap, body, **overrides):
        scope = dict(action=SAVE, target=snap.scope, provider='api', request_id='bulk', principal='alice',
                     auth_context='epoch-1', expected=snap.authority, validation_policy=POLICY,
                     fallback_digest=self.bindings.context_digest(None))
        return ConfigMutationCommand.create(body=body, **(scope | overrides))

    def args(self, snap, rows=None, active=None, **overrides):
        rows = self.ids if rows is None else rows
        return rows, active, self.command(snap, metadata_save_parameters(snap, rows, active), **overrides)

    def save(self, snap, args=None, *, entry=None, bindings=None, guard=lambda _: True, **kwargs):
        rows, active, command = args or self.args(snap)
        return (entry or self.api.save_sessions)(rows, active, snapshot=snap, command=command,
                                                  bindings=bindings or self.bindings, metadata_guard=guard, **kwargs)

    def legacy(self):
        return SimpleNamespace(LOOP_CONFIG=self.path, RENDER_TELEGRAM_MVP=False, load_config=self.current,
                               save_config=self.write, create_session=Mock(), patch_session=Mock(),
                               save_sessions=Mock(), session_rows=Mock(), active_session_id=Mock(),
                               sessions_public=Mock())

    def native(self, *, sid='other'):
        path = self.directory / 'native.db'
        initialize(path)
        pin_session(path, api_session=sid, model='fixture-model', model_provider='fixture-provider',
                    reasoning_effort=None, persona_hash='a' * 64)
        return path

    def canary(self, native=None):
        legacy = self.legacy()
        history = Mock(side_effect=AssertionError('legacy native query')) if native else None
        controller = SimpleNamespace(store_path=native, historical_provider=history)
        integration = CodexCanaryLoopIntegration(legacy, SimpleNamespace(controller=controller, control=object()))
        integration.install_legacy_globals()
        return legacy, integration

    def entry(self, scope):
        if scope == 'api':
            return self.api.read_session_metadata_snapshot, self.api.save_sessions
        if scope == 'web':
            authority = WebSessionProviderAuthority(self.legacy())
            return authority.read_session_metadata_snapshot, authority.save_sessions
        legacy, canary = self.canary()
        return canary.read_session_metadata_snapshot, legacy.save_sessions

    def launch(self, args, point):
        rows, active, command = args
        fields = asdict(command)
        for field in ('parameters', 'input_digest', 'expected'):
            del fields[field]
        return subprocess.Popen([sys.executable, '-u', '-c', WORKER, str(self.path), point, json.dumps(rows),
                                 json.dumps(active), json.dumps(fields)], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def test_snapshot_leaves_json_and_journal_bytes_logical_contents_and_generation_unchanged(self):
        before = self.path.read_bytes(), self.writer.metadata.read_bytes(), self.database()
        with patch.object(self.writer, '_connect', side_effect=AssertionError('RW journal opened')):
            snap = self.snapshot()
        self.assertEqual((snap.authority.generation, snap.ordered_ids, snap.stored_active), (0, ('root', 'other'), 'root'))
        self.assertEqual(set(asdict(snap)['rows'][0]), {'id', 'title', 'pinned', 'provider'})
        for hidden in ('fixture-key', 'private-extension', 'since_id', 'created_at', 'https:'):
            self.assertNotIn(hidden, repr(snap))
        self.assertEqual((self.path.read_bytes(), self.writer.metadata.read_bytes(), self.database()), before)

    def test_readonly_sqlite_flags_and_no_missing_journal_creation(self):
        native = self.native()
        opened = []

        def record(path, **kwargs):
            conn = connect_read_only(path, **kwargs)
            opened.append(path)
            self.assertEqual(conn.execute('PRAGMA query_only').fetchone()[0], 1)
            conn.execute('PRAGMA query_only=OFF')
            with self.assertRaisesRegex(sqlite3.OperationalError, 'readonly'):
                conn.execute('CREATE TABLE impossible (id TEXT)')
            conn.execute('PRAGMA query_only=ON')
            return conn

        with patch('backend.session_lifecycle_runtime_store_observation.connect_read_only', side_effect=record):
            self.snapshot(native_path=native)
        self.assertCountEqual(opened, [self.writer.metadata, native])
        self.writer.metadata.unlink()
        with self.assertRaisesRegex(StorageError, 'journal unavailable'):
            self.snapshot()
        self.assertFalse(self.writer.metadata.exists())

    def test_raw_active_presence_and_value_are_independent_of_derived_active(self):
        for present, value in ((False, None), (True, None), (True, 'stale'), (True, ' root ')):
            with self.subTest(present=present, value=value):
                if present:
                    self.config['active_session'] = value
                else:
                    self.config.pop('active_session', None)
                self.reset()
                snap = self.snapshot()
                self.assertEqual((snap.stored_active_present, snap.stored_active), (present, value))
                self.assertEqual(snap.derived_active, 'root' if value == ' root ' else 'other')
                self.save(snap)
                self.assertEqual(('active_session' in self.current(), self.current().get('active_session')),
                                 (present, value))

    def test_title_pinned_active_independent_and_combined_raw_merges(self):
        for change, active in (({'title': 'New'}, None), ({'pinned': False}, None), ({}, 'other'),
                               ({'title': '雪', 'pinned': False}, 'other')):
            with self.subTest(change=change, active=active):
                self.reset()
                snap = self.snapshot()
                receipt = self.save(snap, self.args(snap, [{'id': 'root', **change}, {'id': 'other'}], active))
                expected = json.loads(json.dumps(self.config))
                expected['sessions'][0].update(change)
                if active:
                    expected['active_session'] = active
                self.assertEqual(self.current(), expected)
                self.assertEqual((receipt.state, receipt.generation), ('committed', 1))
                for hidden in ('fixture-key', 'private-extension', '雪'):
                    self.assertNotIn(hidden, repr((receipt, self.database())))

    def test_snapshot_requires_list_before_io_and_all_row_permissions_twice(self):
        with patch.object(self.writer.gate, 'hold', side_effect=AssertionError('gate accessed')):
            with self.assertRaises(ConfigAuthorizationError):
                self.snapshot(guard=lambda _: False)
        with self.assertRaises(ConfigAuthorizationError):
            self.snapshot(guard=lambda access: access.session_id != 'other')
        authorized = iter((True, False))

        def changed(access):
            return next(authorized) if access.permission == 'read' and access.session_id == 'other' else True

        with self.assertRaises(ConfigAuthorizationError):
            self.snapshot(guard=changed)

    def test_bulk_rechecks_list_read_title_pinned_and_active_independently(self):
        snap = self.snapshot()
        args = self.args(snap, [{'id': 'root', 'title': 'New', 'pinned': False}, {'id': 'other'}], 'other')
        before = self.database()
        for denied in ('list', 'read', 'title', 'pinned', 'active'):
            with self.subTest(denied=denied):
                with self.assertRaises(ConfigAuthorizationError):
                    self.save(snap, args, guard=lambda access: access.permission != denied)
        self.assertEqual(self.database(), before)
        self.assertEqual(self.current(), self.config)

    def test_scope_principal_context_policy_and_snapshot_seal_cannot_be_changed(self):
        snap = self.snapshot()
        for field, value in [('principal', 'bob'), ('auth_context', 'epoch-2'), ('target', 'web-sessions'),
                             ('validation_policy', 'different-policy')]:
            with self.subTest(field=field), self.assertRaises(StorageError):
                self.save(snap, self.args(snap, **{field: value}))
        forged = replace(snap, rows=(replace(snap.rows[0], title='forged'), snap.rows[1]))
        with self.assertRaisesRegex(StorageError, 'invalid session metadata seal'):
            self.save(forged)

    def test_generation_aba_even_with_exact_original_metadata_digest(self):
        original = self.snapshot()
        for title in ('changed', 'Root'):
            current = self.snapshot()
            self.save(current, self.args(current, [{'id': 'root', 'title': title}, {'id': 'other'}], request_id=title))
        final = self.snapshot()
        self.assertEqual(final.digest, original.digest)
        self.assertEqual(final.authority.generation, original.authority.generation + 2)
        with self.assertRaisesRegex(StorageError, 'stale config generation'):
            self.save(original)

    def test_digest_and_generation_are_independently_required(self):
        snap = self.snapshot()
        wrong = replace(snap, digest='0' * 64)
        wrong = replace(wrong, seal=snapshot_seal(self.bindings, wrong))
        with self.assertRaisesRegex(StorageError, 'metadata digest'):
            self.save(wrong)
        self.assertEqual(self.writer.observe(), snap.authority)

    def test_existing_history_session_patch_and_model_writers_invalidate_snapshot(self):
        for action, target, policy in [('api-history-update', 'api-config', 'api-history-v1:local'),
                                       ('web-session-patch', 'root', 'web-session-v1:local'),
                                       (MIGRATE, TARGET, MODEL_POLICY)]:
            with self.subTest(action=action):
                self.reset()
                snap = self.snapshot()
                context = None
                if action == 'api-history-update':
                    body = {'history_n': 8}
                    context = {'history_default': 24, 'routes': []}
                elif action == 'web-session-patch':
                    body = {'title': 'New title', 'pinned': False}
                else:
                    body = {'expected_model': OLD, 'model': NEW, 'route_digest':
                            route_identity(self.bindings, self.current())}
                cmd = self.command(snap, body, action=action, target=target, validation_policy=policy,
                                   request_id='other-command', fallback_digest=self.bindings.context_digest(context))
                if action == 'api-history-update':
                    self.api.update_config(body, command=cmd, bindings=self.bindings)
                elif action == 'web-session-patch':
                    WebSessionProviderAuthority(self.legacy()).patch_session('root', body, command=cmd,
                                                                             bindings=self.bindings)
                else:
                    migrate_primary_provider_model(self.path, body, command=cmd, bindings=self.bindings)
                after = self.current()
                with self.assertRaisesRegex(StorageError, 'stale config generation'):
                    self.save(snap)
                self.assertEqual(self.current(), after)

    def test_requested_immutable_values_invalid_active_order_duplicates_and_bounds_reject(self):
        snap = self.snapshot()
        for rows in (self.ids[:1], list(reversed(self.ids)), self.ids + [{'id': 'new'}],
                     [self.ids[0], self.ids[0]], self.ids * MAX_SESSIONS):
            with self.subTest(n=len(rows)), self.assertRaises(StorageError):
                self.args(snap, rows)
        for field, value in [('provider', 'codex'), ('since_id', 0), ('created_at', 'new'),
                             ('tombstone', True), ('pinned', 1), ('title', 'a' * 121)]:
            with self.subTest(field=field), self.assertRaises(StorageError):
                self.args(snap, [{'id': 'root', field: value}, {'id': 'other'}])
        with self.assertRaisesRegex(StorageError, 'invalid metadata active'):
            self.args(snap, active='not-there')

    def test_uncoordinated_raw_topology_and_immutable_drift_is_never_overwritten(self):
        for field, value in [('provider', 'codex'), ('since_id', 55), ('created_at', 'new'), ('extra', {'keep': 3})]:
            with self.subTest(field=field):
                self.reset()
                snap = self.snapshot()
                external = self.current()
                external['sessions'][0][field] = value
                self.write(external)
                with self.assertRaisesRegex(StorageError, 'authority changed outside the gate'):
                    self.save(snap)
                self.assertEqual(self.current(), external)
        for mode in ('add', 'remove', 'reorder', 'tombstone'):
            with self.subTest(mode=mode):
                self.reset()
                snap = self.snapshot()
                external = self.current()
                if mode == 'add':
                    external['sessions'].append({'id': 'third', 'provider': 'api'})
                elif mode == 'remove':
                    external['sessions'].pop()
                elif mode == 'reorder':
                    external['sessions'].reverse()
                else:
                    external['deleted_sessions'].append({'id': 'root', 'provider': 'api', 'deleted_at': 'earlier'})
                self.write(external)
                with self.assertRaisesRegex(StorageError, 'authority changed outside the gate'):
                    self.save(snap)
                self.assertEqual(self.current(), external)

    def test_snapshot_rejects_duplicate_tombstoned_or_unbounded_authority(self):
        original = self.config['sessions']
        for sessions in (original + [original[0]], original + [{'id': 'retired', 'provider': 'api'}],
                         [{'id': f's-{i}', 'provider': 'api'} for i in range(MAX_SESSIONS + 1)]):
            self.config['sessions'] = sessions
            self.reset()
            with self.assertRaises((StorageError, WebSessionProviderAuthorityError)):
                self.snapshot()

    def test_native_history_uses_readonly_lookup_and_never_guesses_provider(self):
        self.config['sessions'][1].pop('provider')
        self.reset()
        native = self.native()
        resolver = Mock(side_effect=AssertionError('legacy resolver was invoked'))
        authority = WebSessionProviderAuthority(self.legacy(), historical_provider=resolver)
        with self.assertRaisesRegex(StorageError, 'provider evidence unavailable'):
            self.snapshot()
        with self.assertRaises(WebSessionProviderAuthorityError):
            self.snapshot(authority.read_session_metadata_snapshot)
        missing = self.directory / 'missing.db'
        with self.assertRaisesRegex(StorageError, 'native provider evidence unavailable'):
            self.snapshot(native_path=missing)
        self.assertFalse(missing.exists())
        before = native.read_bytes(), self.database(native)
        snap = self.snapshot(authority.read_session_metadata_snapshot, native_path=native)
        self.assertEqual(snap.rows[1].provider, 'codex')
        self.assertEqual((native.read_bytes(), self.database(native)), before)
        with closing(sqlite3.connect(native)) as conn, conn:
            conn.execute('DELETE FROM codex_sessions')
        with self.assertRaisesRegex(StorageError, 'provider evidence unavailable'):
            self.save(snap, entry=authority.save_sessions, native_path=native)
        resolver.assert_not_called()

    def test_canary_candidate_scope_order_and_reverse_acquisition(self):
        native = self.native()
        legacy, canary = self.canary(native)
        with self.writer.gate.hold(), self.assertRaisesRegex(StorageError, 'reverse'):
            legacy.save_sessions(self.ids, command=object())
        with repository_transaction(), self.assertRaisesRegex(StorageError, 'reverse'):
            self.snapshot(canary.read_session_metadata_snapshot)
        snap = self.snapshot(canary.read_session_metadata_snapshot)
        with self.assertRaisesRegex(StorageError, 'scope mismatch'):
            self.save(snap)

        def guard(_):
            self.assertTrue(canary._session_lock._is_owned())
            self.assertIs(_GATE.get(), self.writer.gate)
            return True

        before = native.read_bytes(), self.database(native)
        self.assertEqual(self.save(snap, self.args(snap, active='other'), entry=legacy.save_sessions,
                                   guard=guard).state, 'committed')
        self.assertEqual((native.read_bytes(), self.database(native)), before)

    def test_partial_candidate_arguments_do_not_fall_through(self):
        for scope in ('api', 'web', 'canary'):
            with self.subTest(scope=scope):
                _, save = self.entry(scope)
                for dependency in ('command', 'snapshot', 'bindings', 'metadata_guard', 'recover'):
                    with self.assertRaises(StorageError):
                        save(self.ids[:1], **{dependency: True})
                self.assertEqual(self.current(), self.config)

    def test_legacy_create_delete_reorder_fallback_and_errors_are_preserved(self):
        for scope in ('api', 'web', 'canary'):
            with self.subTest(scope=scope):
                self.reset()
                _, save = self.entry(scope)
                rows = [{'id': 'other', 'title': 'Replacement'}, {'id': 'third', 'provider': 'api'}]
                with patch.object(self.writer.gate, 'hold', side_effect=AssertionError('legacy took gate')):
                    self.assertEqual(save(rows)['active_session'], 'third')
                    current = self.current()
                    self.assertEqual(current['active_session'], 'root')
                    self.assertEqual([row['id'] for row in current['sessions']], ['other', 'third'])
                    if scope == 'api':
                        self.assertEqual(current['sessions'], rows)
                        self.assertEqual(save(rows, 'missing')['active_session'], 'third')
                    else:
                        self.assertEqual(current['sessions'][0]['provider'], 'api')
                        with self.assertRaisesRegex(RuntimeError, 'web_session_active_invalid'):
                            save(rows, 'missing')
                        self.assertEqual(self.current(), current)

    def test_candidate_and_default_visible_metadata_match_on_all_three_entries(self):
        for scope in ('api', 'web', 'canary'):
            with self.subTest(scope=scope):
                self.reset()
                read, save = self.entry(scope)
                snap = self.snapshot(read)
                request = [{'id': 'root', 'title': 'Renamed', 'pinned': False}, {'id': 'other'}]
                self.save(snap, self.args(snap, request, 'other'), entry=save)
                merged = self.current()
                self.reset()
                legacy_rows = [{**raw, **change} for raw, change in zip(self.config['sessions'], request, strict=True)]
                output = save(legacy_rows, 'other')
                self.assertEqual(output['active_session'], merged['active_session'])
                self.assertEqual([(r['id'], r['title'], r['pinned']) for r in output['sessions']],
                                 [(r['id'], r['title'], r['pinned']) for r in merged['sessions']])
                self.assertEqual(merged['sessions'][0]['extra'], self.config['sessions'][0]['extra'])

    def test_native_evidence_is_rechecked_at_publish_and_finalize(self):
        for phase in ('before_publish', 'before_finalize'):
            with self.subTest(phase=phase):
                self.reset()
                native = self.native()
                authority = WebSessionProviderAuthority(self.legacy())
                snap = self.snapshot(authority.read_session_metadata_snapshot, native_path=native)

                def unpin(point):
                    if point == phase:
                        with closing(sqlite3.connect(native)) as conn, conn:
                            conn.execute('DELETE FROM codex_sessions')

                receipt = self.save(snap, self.args(snap, active='other', request_id=phase),
                                    entry=authority.save_sessions, native_path=native, bindings=self.binding(fault=unpin))
                self.assertEqual(receipt.state, 'reconcile_required')
                self.assertEqual(self.current()['active_session'], 'other' if phase == 'before_finalize' else 'root')
                with self.assertRaisesRegex(StorageError, 'unresolved config intent'):
                    self.snapshot(authority.read_session_metadata_snapshot, native_path=native)

    def test_authorization_revoked_before_publish_preserves_pending(self):
        snap = self.snapshot()
        allowed = True

        def revoke(point):
            nonlocal allowed
            if point == 'before_publish':
                allowed = False

        args = self.args(snap, active='other')
        with self.assertRaises(ConfigAuthorizationError):
            self.save(snap, args, bindings=self.binding(fault=revoke), guard=lambda _: allowed)
        self.assertEqual(self.current(), self.config)
        with self.assertRaisesRegex(StorageError, 'unresolved config intent'):
            self.snapshot()
        with self.assertRaises(ConfigAuthorizationError):
            self.save(snap, args, recover=True, guard=lambda _: False)

    def test_duplicate_command_returns_one_history_and_different_command_rejects(self):
        snap = self.snapshot()
        args = self.args(snap, active='other')
        self.save(snap, args)
        confirmed = self.path.read_bytes()
        self.assertEqual(self.save(snap, args).state, 'already_committed')
        with self.assertRaisesRegex(StorageError, 'request id'):
            self.save(snap, self.args(snap, active='root'))
        self.assertEqual(self.path.read_bytes(), confirmed)
        self.assertEqual(self.writer.observe().generation, 1)

    def test_crash_after_stage_intent_publish_and_response_loss_does_not_replay_merge(self):
        for point in ('after_stage', 'after_intent', 'after_publish', 'after_finalize'):
            with self.subTest(point=point):
                self.reset()
                snap = self.snapshot()
                args = self.args(snap, [{'id': 'root', 'title': 'Recovered'}, {'id': 'other'}],
                                 'other', request_id=point)
                with self.launch(args, point) as worker:
                    self.assertEqual(worker.communicate(timeout=15), ('', ''))
                    self.assertEqual(worker.returncode, 73)
                if point != 'after_finalize':
                    with self.assertRaisesRegex(StorageError, 'unresolved config intent'):
                        self.snapshot()
                restarted = ConfigWriter(CommonConfigGate(self.directory, enabled=True), self.path)
                with patch('backend.session_lifecycle_session_bulk._merge', side_effect=AssertionError('merge replay')):
                    with self.assertRaises(ConfigAuthorizationError):
                        self.save(snap, args, bindings=self.binding(restarted), recover=True, guard=lambda _: False)
                    result = self.save(snap, args, bindings=self.binding(restarted), recover=True)
                    self.assertEqual(result.state, 'already_committed' if point == 'after_finalize' else 'committed')
                self.assertEqual(restarted.observe().generation, 1)
                self.assertEqual(self.current()['sessions'][0]['title'], 'Recovered')

    def test_two_authorized_processes_from_same_snapshot_one_cas_winner(self):
        snap = self.snapshot()
        args = [self.args(snap, active=active, request_id=f'race-{i}') for i, active in enumerate(('root', 'other'))]
        workers = []
        try:
            for item in args:
                workers.append(self.launch(item, 'race'))
            for worker in workers:
                self.assertEqual(worker.stdout.readline().strip(), 'ready')
            for worker in workers:
                worker.stdin.write('\n')
                worker.stdin.flush()
            results = [worker.communicate(timeout=15) for worker in workers]
            self.assertEqual([worker.returncode for worker in workers], [0, 0], results)
            self.assertEqual(sorted(out.strip() for out, _ in results), ['committed', 'stale'])
            self.assertEqual(self.writer.observe().generation, 1)
        finally:
            for worker in workers:
                if worker.poll() is None:
                    worker.kill()
                    worker.communicate(timeout=10)

    def test_legacy_writer_can_bypass_gate_and_change_unknown_raw_field(self):
        snap = self.snapshot()
        with self.writer.gate.hold():
            external = self.current()
            external['sessions'][1]['concurrent-extension'] = 'preserve'
            subprocess.run([sys.executable, '-c', 'from pathlib import Path; import sys; '
                            'path=Path(sys.argv[1]); tmp=path.with_suffix(".tmp"); tmp.touch(mode=0o600); '
                            'tmp.write_text(sys.argv[2]); tmp.replace(path)', str(self.path), json.dumps(external)],
                           check=True, timeout=5)
        with self.assertRaisesRegex(StorageError, 'authority changed outside the gate'):
            self.save(snap)
        self.assertEqual(self.current(), external)

    def test_metadata_commit_supplies_no_runtime_consumption_evidence(self):
        self.assertEqual(self.save(self.snapshot()).state, 'committed')
        for obs in (RuntimeStoreReader(enabled=True).observe_api('root', 1),
                    RuntimeStoreReader(enabled=True).observe_codex('other', 1)):
            self.assertEqual(obs.switch_decision, 'denied_consumption_unavailable')
