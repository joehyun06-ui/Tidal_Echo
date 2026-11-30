"""Fixture-only API publication, namespace validation and crash recovery."""

import asyncio
from contextlib import closing
from dataclasses import replace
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
from unittest.mock import AsyncMock, Mock, patch

from backend.api_web_generation import Store
from backend.channel_store import RELAY_TABLE_DDL
from backend.codex_canary_loop_integration import CodexCanaryLoopIntegration, CodexCanaryLoopIntegrationError
from backend.codex_generation_store import initialize, pin_session
from backend.provider_model_migration import migrate_primary_provider_model
from backend.session_lifecycle_api_creation import (
    ApiSessionCreation, ApiSessionCreationAllocation, prepare_api_session_creation,
)
from backend.session_lifecycle_codec import StorageError
from backend.session_lifecycle_command_bindings import ConfigAuthorizationError, ConfigCommandBindings
from backend.session_lifecycle_commands import ConfigMutationCommand
from backend.session_lifecycle_config_writer import ConfigWriter
from backend.session_lifecycle_coordination import CommonConfigGate, _GATE, fcntl, repository_transaction
from backend.session_lifecycle_model_migration import MIGRATE, POLICY, TARGET, route_identity
from backend.session_lifecycle_fence import OPERATIONS
from backend.session_lifecycle_runtime_store_observation import connect_read_only
from backend.session_lifecycle_storage import AuthoritySnapshot, Binding, _binding_bytes
from backend.session_lifecycle_session_bulk import POLICY as BULK_POLICY, SAVE, metadata_save_parameters
from backend.session_lifecycle_session_snapshot import read_session_metadata_snapshot, snapshot_seal
from backend.tests.test_session_lifecycle_model_migration import NEW, OLD, RAW, authorize
from backend.web_session_provider_authority import WebSessionProviderAuthority, WebSessionProviderAuthorityError


KEY = b'gm02g synthetic fixture contexts and receipts'
SID = 'api-fresh-fixture'
STAMP = '2026-11-30T01:02:03.450000Z'
TITLE = 'Fresh session'


def allow(_):
    return True


def allocation(snapshot, **changes):
    defaults = dict(request_id='creation-1', principal=snapshot.principal, auth_context=snapshot.auth_context,
                    session_id=SID, title=TITLE, created_at=STAMP, activate=True, expected=snapshot.authority,
                    metadata_digest=snapshot.digest, snapshot_identity=snapshot.seal)
    return ApiSessionCreationAllocation(**(defaults | changes))


WORKER = """
import os, sys
from pathlib import Path
from backend.session_lifecycle_api_creation import ApiSessionCreation, prepare_api_session_creation, publish_api_session
from backend.session_lifecycle_codec import StorageError
from backend.session_lifecycle_command_bindings import ConfigCommandBindings
from backend.session_lifecycle_config_writer import ConfigWriter
from backend.session_lifecycle_coordination import CommonConfigGate
from backend.session_lifecycle_session_snapshot import read_session_metadata_snapshot
from backend.tests.test_session_lifecycle_api_creation import KEY, allocation, allow, authorize

config, db, phase, request_id, sid = sys.argv[1:]
path = Path(config)
writer = ConfigWriter(CommonConfigGate(path.parent, enabled=True), path)
bindings = ConfigCommandBindings(writer, authorize, identity_key=KEY, enabled=True,
                                 fault=lambda step: os._exit(73) if step == phase else None)
snapshot = read_session_metadata_snapshot(path, bindings=bindings, metadata_guard=allow,
                                          principal='alice', auth_context='epoch-1')
planned = allocation(snapshot, request_id=request_id, session_id=sid)
command = prepare_api_session_creation(planned, snapshot, bindings, allow, db)
if phase == 'race':
    print('ready', flush=True)
    input()
try:
    result = publish_api_session(path, snapshot.scope, ApiSessionCreation(planned, snapshot, command, bindings,
                                                                          allow, db))
except StorageError as exc:
    if str(exc) != 'stale config generation or identity':
        raise
    print('stale', flush=True)
else:
    print(result.state, flush=True)
"""


@unittest.skipUnless(fcntl is not None and os.name == 'posix', 'POSIX common-gate fixtures')
class FreshApiCreationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path, self.db = self.root / 'loop.json', self.root / 'relay.db'
        self.db.touch(mode=0o600)
        self.sql(RELAY_TABLE_DDL['messages'])
        self.config = json.loads(RAW)
        self.config['sessions'][0]['extension'] = {'fixture-private-field': [1, 2]}
        self.config['deleted_sessions'] = [{'id': 'old', 'provider': 'api', 'deleted_at': STAMP}]
        self.reset()
        for name in ('socket.socket.connect', 'socket.socket.connect_ex', 'socket.getaddrinfo'):
            self.enterContext(patch(name, side_effect=AssertionError('network blocked')))
        with patch.dict(os.environ, LOOP_CONFIG=str(self.path), RENDER_TELEGRAM_MVP='false',
                        API_LOOP_INTERNAL_TOKEN='gm02g-synthetic-internal-00000000'):
            self.api = importlib.import_module('examples.api_loop')
        self.enterContext(patch.multiple(self.api, LOOP_CONFIG=self.path, RELAY_DB=str(self.db),
                                         RENDER_TELEGRAM_MVP=False))

    def reset(self):
        if hasattr(self, 'writer'):
            self.writer.metadata.unlink()
        self.write(self.config)
        self.writer = ConfigWriter(CommonConfigGate(self.root, enabled=True), self.path)
        self.writer.install_fixture()
        self.bindings = self.binding()

    def binding(self, writer=None, *, fault=lambda _: None, guard=authorize):
        return ConfigCommandBindings(writer or self.writer, guard, enabled=True, identity_key=KEY, fault=fault)

    def write(self, cfg):
        self.path.touch(mode=0o600)
        self.path.write_text(json.dumps(cfg))

    def current(self):
        return json.loads(self.path.read_text())

    def sql(self, sql, args=(), *, path=None):
        with closing(sqlite3.connect(path or self.db)) as conn, conn:
            return conn.execute(sql, args).fetchall()

    def dump(self, path=None):
        with closing(connect_read_only(path or self.db, timeout_seconds=1)) as conn:
            return tuple(conn.iterdump())

    def message(self, metadata):
        self.sql("INSERT INTO messages(ts,direction,kind,text,meta) VALUES ('fixture','in','user','test',?)",
                 (metadata,))

    def legacy(self):
        return SimpleNamespace(LOOP_CONFIG=self.path, RELAY_DB=self.db, RENDER_TELEGRAM_MVP=False,
                               load_config=self.current, save_config=self.write, now_iso=lambda: STAMP,
                               create_session=Mock(), patch_session=Mock(), save_sessions=Mock(),
                               session_rows=Mock(), active_session_id=Mock(), sessions_public=Mock())

    def canary(self, native=None):
        legacy = self.legacy()
        forbidden = AssertionError('native runtime accessed')
        controller = SimpleNamespace(store_path=native, historical_provider=Mock(side_effect=forbidden) if native else None,
                                     pin_session=AsyncMock(side_effect=forbidden), retire_session=Mock(side_effect=forbidden))
        integration = CodexCanaryLoopIntegration(legacy, SimpleNamespace(controller=controller, control=object()))
        integration.install_legacy_globals()
        return legacy, integration, controller

    def native(self, sid):
        native = self.root / 'native.db'
        initialize(native)
        pin_session(native, api_session=sid, model='fixture-model', model_provider='fixture',
                    reasoning_effort=None, persona_hash='a' * 64)
        return native

    def snapshot(self, read=None, **kwargs):
        return (read or self.api.read_session_metadata_snapshot)(
            bindings=self.bindings, metadata_guard=allow, principal='alice', auth_context='epoch-1', **kwargs)

    def candidate(self, snapshot=None, *, guard=allow, canonical=None, native=None, **changes):
        snap = snapshot or self.snapshot()
        item = allocation(snap, **changes)
        canonical = canonical or self.db
        cmd = prepare_api_session_creation(item, snap, self.bindings, guard, canonical, native_path=native)
        return ApiSessionCreation(item, snap, cmd, self.bindings, guard, canonical, native)

    def publish(self, candidate, entry=None):
        item = candidate.allocation
        return (entry or self.api.create_session)(title=item.title, activate=item.activate, creation=candidate)

    def launch(self, pending, phase):
        return subprocess.Popen([sys.executable, '-u', '-c', WORKER, str(self.path), str(self.db),
                                 phase, pending.allocation.request_id, pending.allocation.session_id],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def versions(self):
        return [row['id'] for row in self.current()['sessions']]

    def test_appends_fixed_empty_row_preserving_raw_history_model_route_and_extensions(self):
        candidate = self.candidate()
        canonical_before = self.db.read_bytes(), self.dump()
        with patch.object(self.api, 'now_iso', side_effect=AssertionError('timestamp reallocated')), \
             patch('examples.api_loop.uuid.uuid4', side_effect=AssertionError('ID reallocated')), \
             patch('backend.web_session_provider_authority.WebSessionProviderAuthority.new_row',
                   side_effect=AssertionError('legacy allocation')):
            first = self.publish(candidate)
            replay = self.publish(candidate)
        expected = {**self.config, 'sessions': [*self.config['sessions'], candidate.allocation.row],
                    'active_session': SID}
        self.assertEqual(self.current(), expected)
        self.assertEqual((first.state, first.generation, replay.state, replay.generation),
                         ('committed', 1, 'already_committed', 1))
        self.assertEqual((self.db.read_bytes(), self.dump()), canonical_before)
        for secret in ('fixture-private-field', TITLE, STAMP, 'fixture-key'):
            self.assertNotIn(secret, repr(self.dump(self.writer.metadata)))

    def test_activate_false_preserves_absence_null_value_and_display_fallback(self):
        for n, (present, value) in enumerate(((False, None), (True, None), (True, 'missing'), (True, ' root '))):
            with self.subTest(present=present, value=value):
                if present:
                    self.config['active_session'] = value
                else:
                    self.config.pop('active_session', None)
                self.reset()
                candidate = self.candidate(activate=False, request_id=f'inactive-{n}')
                self.publish(candidate)
                actual = self.current()
                self.assertEqual(('active_session' in actual, actual.get('active_session')), (present, value))

    def test_allocation_rejects_missing_ids_invalid_dates_and_non_empty_or_non_api_shape(self):
        base = self.candidate().allocation
        violations = dict(session_id=None, request_id=None, created_at=None, provider='codex',
                          since_id=1, pinned=True, activate=1, title='   ', version=2, policy='alternate')
        for field, value in violations.items():
            with self.subTest(field=field), self.assertRaises(StorageError):
                replace(base, **{field: value})
        for stamp in ('2026-02-30T01:02:03Z', '2026-11-30T01:02:03+08:00', '2026-11-30'):
            with self.assertRaisesRegex(StorageError, 'UTC'):
                replace(base, created_at=stamp)
        with self.assertRaises(StorageError):
            replace(base, since_id=False)

    def test_same_request_cannot_change_target_timestamp_title_or_activation(self):
        snap = self.snapshot()
        pending = [self.candidate(snap, **{key: value}) for key, value in [
            ('session_id', 'api-different'), ('created_at', '2026-11-30T02:02:02+00:00'),
            ('title', 'Different'), ('activate', False),
        ]]
        first = self.candidate(snap)
        self.publish(first)
        for changed in pending:
            with self.assertRaisesRegex(StorageError, 'request id'):
                self.publish(changed)
        self.assertEqual(self.versions(), ['root', SID])

    def test_same_target_and_different_request_never_adopts_existing_row(self):
        before = self.snapshot()
        first = self.candidate(before)
        different = self.candidate(before, request_id='creation-2')
        self.publish(first)
        with self.assertRaisesRegex(StorageError, 'stale config generation'):
            self.publish(different)
        with self.assertRaisesRegex(StorageError, 'config session ID conflict'):
            self.candidate(request_id='creation-3')
        self.assertEqual(self.versions(), ['root', SID])

    def test_row_appeared_tombstone_or_stored_active_conflict(self):
        for field in ('sessions', 'deleted_sessions', 'active_session'):
            with self.subTest(field=field):
                self.reset()
                proposal = self.candidate()
                external = self.current()
                if field == 'sessions':
                    external[field].append(proposal.allocation.row)
                elif field == 'deleted_sessions':
                    external[field].append({'id': SID, 'provider': 'api', 'deleted_at': STAMP})
                else:
                    external[field] = SID
                self.write(external)
                with self.assertRaises(StorageError):
                    self.publish(proposal)
                self.assertEqual(self.current(), external)
                self.config = external
                self.reset()
                with self.assertRaisesRegex(StorageError, 'config session ID conflict'):
                    self.candidate(request_id='retry-never-adopt')
                self.config = json.loads(RAW)
                self.config['deleted_sessions'] = []

    def test_wrong_principal_or_signed_stale_metadata_digest_reject(self):
        snap = self.snapshot()
        with self.assertRaisesRegex(StorageError, 'snapshot scope'):
            self.candidate(snap, principal='bob')
        forged = replace(snap, digest='0' * 64)
        with self.assertRaisesRegex(StorageError, 'snapshot seal'):
            self.candidate(forged)
        forged = replace(forged, seal=snapshot_seal(self.bindings, forged))
        with self.assertRaisesRegex(StorageError, 'stale creation metadata digest'):
            self.candidate(forged)

    def edit(self, snap, kind, *, title=None, rid='edit'):
        context = dict(provider='api', principal='alice', auth_context='epoch-1', expected=snap.authority,
                       request_id=rid, fallback_digest=self.bindings.context_digest(None))
        if kind == 'patch':
            data = {'title': title}
            cmd = ConfigMutationCommand.create(body=data, action='web-session-patch', target='root',
                                               validation_policy='web-session-v1:local', **context)
            return WebSessionProviderAuthority(self.legacy()).patch_session('root', data, command=cmd,
                                                                            bindings=self.bindings)
        if kind == 'migration':
            data = {'expected_model': OLD, 'model': NEW, 'route_digest': route_identity(self.bindings, self.current())}
            cmd = ConfigMutationCommand.create(body=data, action=MIGRATE, target=TARGET, validation_policy=POLICY,
                                               **context)
            return migrate_primary_provider_model(self.path, data, command=cmd, bindings=self.bindings)
        rows = [{'id': row.id, 'pinned': True, 'title': 'Later'} if row.id == SID else {'id': row.id}
                for row in snap.rows]
        active = 'root'
        cmd = ConfigMutationCommand.create(body=metadata_save_parameters(snap, rows, active), action=SAVE,
                                           target=snap.scope, validation_policy=BULK_POLICY, **context)
        return self.api.save_sessions(rows, active, snapshot=snap, command=cmd, bindings=self.bindings,
                                      metadata_guard=allow)

    def test_existing_title_patch_model_migration_and_bulk_save_invalidate_creation(self):
        for kind in ('patch', 'migration', 'bulk'):
            with self.subTest(kind=kind):
                self.reset()
                pending = self.candidate(request_id=kind)
                self.edit(pending.snapshot, kind, title='Other title')
                after = self.current()
                with self.assertRaisesRegex(StorageError, 'stale config generation'):
                    self.publish(pending)
                self.assertEqual(self.current(), after)

    def test_coordinated_json_aba_still_advances_generation(self):
        self.config['sessions'][0].pop('extension')  # Patch's legacy projection otherwise changes metadata.
        self.reset()
        pending = self.candidate()
        authority = WebSessionProviderAuthority(self.legacy())
        for title, rid in (('Changed', 'first'), ('Root', 'second')):
            self.edit(self.snapshot(authority.read_session_metadata_snapshot), 'patch', title=title, rid=rid)
        self.assertEqual(self.current()['sessions'][0]['title'], 'Root')
        self.assertEqual(self.writer.observe().generation, 2)
        with self.assertRaisesRegex(StorageError, 'stale config generation'):
            self.publish(pending)

    def test_historical_receipt_never_overwrites_later_valid_title_pinned_and_active_changes(self):
        pending = self.candidate()
        self.publish(pending)
        self.edit(self.snapshot(), 'bulk')
        changed = self.path.read_bytes()
        historical = self.publish(pending)
        self.assertEqual((historical.state, historical.generation), ('already_committed', 1))
        self.assertEqual(self.path.read_bytes(), changed)
        self.assertEqual((self.current()['sessions'][-1]['title'], self.current()['sessions'][-1]['pinned'],
                          self.current()['active_session']), ('Later', True, 'root'))

    def test_message_and_version_metadata_references_reject_on_prepare(self):
        for meta in ({'api_session': SID}, {'session_id': SID}, {'root_id': SID},
                     {'version_id': SID}, {'branch_origin': {'session_id': SID, 'message_id': 1}}):
            with self.subTest(meta=meta):
                self.message(json.dumps(meta))
                with self.assertRaisesRegex(StorageError, 'canonical session ID conflict'):
                    self.candidate()
                self.sql('DELETE FROM messages')

    def test_malformed_duplicate_or_ambiguous_message_metadata_fails_closed(self):
        for meta in ('{', '{"api_session":"ok","api_session":"other"}', '[]',
                     '{"api_session":42}', '{"branch_origin":[]}', '{"branch_origin":{}}',
                     '{"api_session":"one","session_id":"two"}', '{"x":NaN}'):
            with self.subTest(meta=meta):
                self.message(meta)
                with self.assertRaises((StorageError, WebSessionProviderAuthorityError)):
                    self.candidate()
                self.sql('DELETE FROM messages')

    def test_all_known_canonical_table_references_are_checked(self):
        columns = {
            'channel_conversations': ('api_session',),
            'web_message_versions': ('version_id', 'root_id', 'parent_id'),
            'web_version_selections': ('root_id', 'version_id'),
            'web_session_context': ('root_id',),
            'web_context_observations': ('session_id',),
            'companion_context_snapshots': ('api_session',),
            'web_session_forks': ('target',),
            'web_codex_forks': ('target',),
            'api_web_generations': ('session_id',),
            'generation_jobs': ('api_session',),
            'kelivo_clients': ('api_session',),
            'kelivo_requests': ('api_session',),
            'api_web_closed_sessions': ('session_id',),
            'gm02b_lifecycle_state': ('conversation',),
            'gm02b_lifecycle_receipts': ('conversation',),
        }
        for name, refs in columns.items():
            for pos in range(len(refs)):
                with self.subTest(name=name, column=refs[pos]):
                    definition = ', '.join(col + ' TEXT NOT NULL' for col in refs)
                    values = tuple(SID if i == pos else 'different' for i in range(len(refs)))
                    if name == 'gm02b_lifecycle_state':
                        definition += ', binding BLOB'
                        values += (b'not examined after exact column conflict',)
                    self.sql(f'CREATE TABLE {name} ({definition})')
                    self.sql(f'INSERT INTO {name} VALUES (' + ','.join('?' for value in values) + ')', values)
                    with self.assertRaisesRegex(StorageError, 'canonical session ID conflict'):
                        self.candidate()
                    self.sql(f'DROP TABLE {name}')

    def test_lifecycle_binding_and_invalid_fence_payloads_cannot_hide_session_references(self):
        self.sql('CREATE TABLE gm02b_lifecycle_state (conversation TEXT, binding BLOB)')
        authority = AuthoritySnapshot('another-root', SID, 'api', (1, 2, 3, 4, 5), '0' * 64)
        binding = _binding_bytes(Binding(authority, 0, (), '0' * 64))
        self.sql('INSERT INTO gm02b_lifecycle_state VALUES (?,?)', ('logical-id', binding))
        with self.assertRaisesRegex(StorageError, 'canonical session ID conflict'):
            self.candidate()
        self.sql('DELETE FROM gm02b_lifecycle_state')
        self.sql(f'CREATE TABLE {OPERATIONS} (snapshot BLOB)')
        self.sql(f'INSERT INTO {OPERATIONS} VALUES (?)', (b'{}',))
        with self.assertRaises(StorageError):
            self.candidate()

    def test_optional_namespaces_absent_no_creation_or_writable_connection(self):
        before = self.db.read_bytes(), self.dump()
        seen = []

        def inspect(path, **kwargs):
            conn = connect_read_only(path, **kwargs)
            self.assertEqual(conn.execute('PRAGMA query_only').fetchone()[0], 1)
            conn.execute('PRAGMA query_only=OFF')
            with self.assertRaisesRegex(sqlite3.OperationalError, 'readonly'):
                conn.execute('CREATE TABLE impossible (id TEXT)')
            conn.execute('PRAGMA query_only=ON')
            if path == self.db:
                seen.append(path)
            return conn

        with patch('backend.session_lifecycle_runtime_store_observation.connect_read_only', side_effect=inspect):
            self.publish(self.candidate())
        self.assertGreaterEqual(len(seen), 3)
        self.assertEqual((self.db.read_bytes(), self.dump()), before)

    def test_missing_db_missing_messages_and_malformed_schema_reject_without_repair(self):
        missing = self.root / 'missing.db'
        with self.assertRaisesRegex(StorageError, 'canonical session namespace unavailable'):
            self.candidate(canonical=missing)
        self.assertFalse(missing.exists())
        self.sql('DROP TABLE messages')
        with self.assertRaisesRegex(StorageError, 'messages table unavailable'):
            self.candidate()
        self.sql(RELAY_TABLE_DDL['messages'])
        self.sql('CREATE TABLE web_session_context (root_id INTEGER)')
        with self.assertRaisesRegex(StorageError, 'schema|columns'):
            self.candidate()

    def test_namespace_appeared_after_prepare_and_schema_changed(self):
        pending = self.candidate()
        self.sql('CREATE TABLE web_session_context (root_id TEXT PRIMARY KEY)')
        with self.assertRaisesRegex(StorageError, 'namespace evidence changed'):
            self.publish(pending)
        pending = self.candidate()
        self.sql('INSERT INTO web_session_context VALUES (?)', (SID,))
        with self.assertRaisesRegex(StorageError, 'canonical session ID conflict'):
            self.publish(pending)
        self.assertEqual(self.current(), self.config)

    def test_reservation_rechecks_freshness_after_initial_locked_check(self):
        def collide(step):
            if step == 'before_intent':
                self.message(json.dumps({'api_session': SID}))

        pending = self.candidate()
        with self.assertRaisesRegex(StorageError, 'canonical session ID conflict'):
            self.publish(replace(pending, bindings=self.binding(fault=collide)))
        self.assertFalse(self.sql('SELECT 1 FROM gm02c_intent', path=self.writer.metadata))
        self.assertEqual(self.current(), self.config)

    def test_freshness_rechecked_before_publish_unintegrated_canonical_writer(self):
        pending = self.candidate()

        def bypass(step):
            if step == 'before_publish':
                subprocess.run([sys.executable, '-c',
                                'import sqlite3,sys,json; c=sqlite3.connect(sys.argv[1]); '
                                'c.execute("INSERT INTO messages(ts,direction,kind,text,meta) VALUES (?,?,?,?,?)", '
                                '("fixture","in","user","fixture",json.dumps({"api_session":sys.argv[2]}))); c.commit()',
                                str(self.db), SID], check=True, timeout=10)

        result = self.publish(replace(pending, bindings=self.binding(fault=bypass)))
        self.assertEqual(result.state, 'reconcile_required')
        self.assertEqual(self.current(), self.config)
        self.assertEqual(len(self.sql('SELECT id FROM messages')), 1)

    def test_unintegrated_json_writer_can_replace_authority_before_publish(self):
        pending = self.candidate()
        changed = {**self.config, 'external': {'preserve': True}}

        def bypass(step):
            if step == 'before_publish':
                subprocess.run([sys.executable, '-c', 'import sys; from pathlib import Path; '
                                'path=Path(sys.argv[1]); file=path.with_suffix(".outside"); '
                                'file.touch(mode=0o600); file.write_text(sys.argv[2]); file.replace(path)',
                                str(self.path), json.dumps(changed)], check=True, timeout=10)

        result = self.publish(replace(pending, bindings=self.binding(fault=bypass)))
        self.assertEqual(result.state, 'reconcile_required')
        self.assertEqual(self.current(), changed)
        self.assertEqual(self.versions(), ['root'])

    def test_publish_before_finalize_legacy_ingress_can_leave_real_fixture_rows(self):
        ingress = Store(self.db)
        ingress.initialize()
        pending = self.candidate()

        def accept(step):
            if step == 'after_publish':
                self.assertEqual(self.current()['sessions'][-1]['id'], SID)
                ingress.accept(SID, 'fixture only', {'api_session': SID})

        result = self.publish(replace(pending, bindings=self.binding(fault=accept)))
        self.assertEqual(result.state, 'reconcile_required')
        self.assertEqual(self.sql('SELECT session_id FROM api_web_generations'), [(SID,)])
        self.assertEqual(len(self.sql('SELECT id FROM messages')), 1)
        self.assertEqual(self.versions(), ['root', SID])
        self.assertEqual(self.publish(replace(pending, recover=True)).state, 'reconcile_required')

    def test_reject_unauthorized_collection_target_metadata_or_active_before_io(self):
        pending = self.candidate()
        for permission in ('create', 'list', 'read', 'write', 'active'):
            with self.subTest(permission=permission):
                guard = lambda access: access.permission != permission
                with patch.object(self.writer.gate, 'hold', side_effect=AssertionError('gate accessed')):
                    with self.assertRaises(ConfigAuthorizationError):
                        self.publish(replace(pending, creation_guard=guard))
                    with self.assertRaises(ConfigAuthorizationError):
                        self.candidate(pending.snapshot, guard=guard)

    def test_authorization_rechecked_before_publish_and_recovery_cannot_use_revoked_grant(self):
        pending = self.candidate()
        allowed = True

        def revoke(step):
            nonlocal allowed
            if step == 'before_publish':
                allowed = False

        revoked = replace(pending, bindings=self.binding(fault=revoke), creation_guard=lambda _: allowed)
        with self.assertRaises(ConfigAuthorizationError):
            self.publish(revoked)
        self.assertEqual(self.current(), self.config)
        with self.assertRaises(ConfigAuthorizationError):
            self.publish(replace(revoked, recover=True))
        self.assertEqual(self.publish(replace(pending, recover=True)).state, 'committed')

    def test_process_crash_after_stage_intent_publish_and_finalize_does_not_reallocate_or_repeat(self):
        for phase in ('after_stage', 'after_intent', 'after_publish', 'after_finalize'):
            with self.subTest(phase=phase):
                self.reset()
                pending = self.candidate(request_id=phase)
                with self.launch(pending, phase) as worker:
                    self.assertEqual(worker.communicate(timeout=15), ('', ''))
                    self.assertEqual(worker.returncode, 73)
                restarted = ConfigWriter(CommonConfigGate(self.root, enabled=True), self.path)
                with patch('backend.session_lifecycle_api_creation._append', side_effect=AssertionError('append replay')):
                    recovered = self.publish(replace(pending, bindings=self.binding(restarted), recover=True))
                self.assertEqual(recovered.state, 'already_committed' if phase == 'after_finalize' else 'committed')
                self.assertEqual((restarted.observe().generation, self.versions()), (1, ['root', SID]))
                self.assertEqual(self.current()['sessions'][-1]['created_at'], STAMP)

    def test_reserved_but_no_stage_crash_is_rejected_without_append(self):
        pending = self.candidate()
        with self.launch(pending, 'before_stage') as worker:
            self.assertEqual(worker.communicate(timeout=15), ('', ''))
            self.assertEqual(worker.returncode, 73)
        self.assertEqual(self.publish(replace(pending, recover=True)).state, 'rejected')
        self.assertEqual(self.current(), self.config)

    def race(self, executions):
        children = []
        try:
            for pending in executions:
                children.append(self.launch(pending, 'race'))
            for child in children:
                self.assertEqual(child.stdout.readline().strip(), 'ready')
            for child in children:
                child.stdin.write('\n')
                child.stdin.flush()
            reports = [child.communicate(timeout=15) for child in children]
            self.assertEqual([child.returncode for child in children], [0, 0], reports)
            self.assertEqual((self.writer.observe().generation, self.versions()), (1, ['root', SID]))
            return sorted(out.strip() for out, _ in reports)
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                    child.communicate(timeout=10)

    def test_two_processes_same_exact_command_only_one_publication(self):
        pending = self.candidate()
        self.assertEqual(self.race((pending, pending)), ['already_committed', 'committed'])

    def test_two_processes_same_target_with_different_requests_never_adopt(self):
        first = self.candidate()
        second = self.candidate(first.snapshot, request_id='competitor')
        self.assertEqual(self.race((first, second)), ['committed', 'stale'])

    def test_wrong_relay_database_and_incomplete_candidate_do_not_fall_back(self):
        pending = self.candidate()
        for candidate in (object(), replace(pending, canonical_path=None), replace(pending, command=None),
                          replace(pending, canonical_path=self.root / 'other.db')):
            with self.subTest(candidate=type(candidate)), self.assertRaises(StorageError):
                self.api.create_session(creation=candidate)
        self.assertEqual(self.current(), self.config)

    def test_authority_create_and_publish_share_contract_and_validate_exact_row(self):
        authority = WebSessionProviderAuthority(self.legacy())
        pending = self.candidate(self.snapshot(authority.read_session_metadata_snapshot))
        row = pending.allocation.row
        for changes in ({'provider': 'codex'}, {'pinned': True}, {'since_id': 1}, {'since_id': False},
                        {'created_at': 'different'}, {'extension': None}):
            with self.subTest(changes=changes), self.assertRaises(StorageError):
                authority.publish_row(row | changes, activate=True, creation=pending)
        self.assertEqual(authority.publish_row(row, activate=True, creation=pending).state, 'committed')
        self.assertEqual(self.publish(pending, authority.create_api_session).state, 'already_committed')

    def test_canary_sync_async_api_lock_order_and_no_native_runtime(self):
        native = self.native('historical')
        legacy, integration, controller = self.canary(native)
        pending = self.candidate(self.snapshot(integration.read_session_metadata_snapshot), native=native)

        def observed(access):
            if _GATE.get() is not None:
                self.assertTrue(integration._session_lock._is_owned())
                self.assertIs(_GATE.get(), self.writer.gate)
            return True

        pending = replace(pending, creation_guard=observed)
        with self.writer.gate.hold(), self.assertRaisesRegex(StorageError, 'reverse'):
            self.publish(pending, legacy.create_session)
        with repository_transaction(), self.assertRaisesRegex(StorageError, 'reverse'):
            asyncio.run(integration.create_web_session(provider='api', title=TITLE, creation=pending))
        before = self.dump(native)
        result = asyncio.run(integration.create_web_session(provider='api', title=TITLE, creation=pending))
        self.assertEqual(result.state, 'committed')
        self.assertEqual(self.publish(pending, legacy.create_session).state, 'already_committed')
        self.assertEqual(self.dump(native), before)
        for op in (controller.pin_session, controller.retire_session, controller.historical_provider):
            op.assert_not_called()

    def test_codex_candidate_and_known_native_pin_reject(self):
        native = self.native(SID)
        legacy, integration, controller = self.canary(native)
        snap = self.snapshot(integration.read_session_metadata_snapshot)
        with self.assertRaisesRegex(StorageError, 'native session ID conflict'):
            self.candidate(snap, native=native)
        pending = self.candidate(snap, native=native, session_id='api-other-fresh')
        with self.assertRaisesRegex(CodexCanaryLoopIntegrationError, 'unsupported_provider'):
            asyncio.run(integration.create_web_session(provider='codex', creation=pending))
        with self.assertRaisesRegex(CodexCanaryLoopIntegrationError, 'unsupported_provider'):
            legacy.create_session(provider='codex', creation=pending)
        controller.pin_session.assert_not_called()

    def test_legacy_default_entrypoints_retain_generation_and_publication_semantics(self):
        authority = WebSessionProviderAuthority(self.legacy())
        legacy, integration, _ = self.canary()
        with patch.object(self.writer.gate, 'hold', side_effect=AssertionError('legacy touched gate')):
            with patch.object(self.api, 'now_iso', return_value=STAMP):
                outer = self.api.create_session('Default API', since_id=7, activate=False)
            self.assertEqual((outer['title'], outer['created_at'], outer['since_id']), ('Default API', STAMP, 7))
            self.assertRegex(outer['id'], r'^api-[0-9]{8}-[0-9]{6}-[0-9a-f]{4}$')
            web = authority.create_api_session(session_id='legacy-web', since_id=7, activate=True)
            self.assertEqual((web['id'], web['provider'], web['since_id']), ('legacy-web', 'api', 7))
            self.assertEqual(self.current()['active_session'], 'legacy-web')
            custom = authority.new_row(session_id='legacy-publish', provider='codex')
            self.assertEqual(authority.publish_row(custom, activate=False), custom)
            sync = legacy.create_session('Legacy Sync', since_id=8, activate=False)
            self.assertEqual((sync['title'], sync['since_id']), ('Legacy Sync', 8))
            async_result = asyncio.run(integration.create_web_session(provider='api', session_id='legacy-async'))
            self.assertEqual((async_result['id'], async_result['provider']), ('legacy-async', 'api'))
            self.assertEqual(self.current()['active_session'], 'legacy-async')
