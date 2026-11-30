"""Local branch commit, publication recovery and legacy boundary coverage."""

from contextlib import closing
from dataclasses import replace
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from backend import web_session_context as context
from backend.api_web_generation import Store
from backend.channel_store import RELAY_TABLE_DDL
from backend.session_lifecycle import digest
from backend.session_lifecycle_api_creation import ApiSessionCreationAllocation
from backend.session_lifecycle_api_fork import ApiBranch, ApiBranchAllocation, _copy_authorizer, prepare_api_branch
from backend.session_lifecycle_codec import StorageError
from backend.session_lifecycle_command_bindings import ConfigAuthorizationError, ConfigCommandBindings
from backend.session_lifecycle_commands import ConfigMutationCommand
from backend.session_lifecycle_config_writer import ConfigWriter
from backend.session_lifecycle_coordination import CommonConfigGate, _SQLITE, fcntl, repository_transaction
from backend.session_lifecycle_session_bulk import POLICY as METADATA_POLICY, SAVE, metadata_save_parameters
from backend.tests.test_session_lifecycle_model_migration import authorize
from backend.web_session_fork import ForkError, fork_conversation
from backend.web_session_provider_authority import WebSessionProviderAuthority

KEY = b'gm02h synthetic fixtures for branch publication'
SID = 'api-root'
TARGET = 'api-fixed-branch'
STAMP = '2026-11-30T08:00:00Z'
RID = '3b4e9b39-1421-41dd-8d04-3a12bf2b56e2'
TITLE = 'Original · 分支'


def allow(_):
    return True


def fixture_authority(path, db):
    def save(config):
        path.write_text(json.dumps(config))

    legacy = SimpleNamespace(LOOP_CONFIG=path, RELAY_DB=db, RENDER_TELEGRAM_MVP=False,
                             load_config=lambda: json.loads(path.read_text()), save_config=save,
                             now_iso=lambda: STAMP)
    return WebSessionProviderAuthority(legacy)


def fixture_branch(path, db, *, bindings, guard=allow, request_id=RID, target=TARGET, boundary=2):
    authority = fixture_authority(path, db)
    meta = authority.read_session_metadata_snapshot(bindings=bindings, metadata_guard=allow,
                                                    principal='alice', auth_context='epoch-1')
    allocated = ApiSessionCreationAllocation(request_id, 'alice', 'epoch-1', target, TITLE, STAMP, False,
                                              meta.authority, meta.digest, meta.seal)
    alloc = ApiBranchAllocation(allocated, SID, boundary)
    snap, command = prepare_api_branch(alloc, meta, bindings, guard, db)
    return ApiBranch(alloc, snap, command, bindings, guard, db)


def call(authority, candidate, **changes):
    allocation = candidate.allocation
    body = {'request_id': allocation.target.request_id, 'message_id': allocation.message_id, 'mode': 'branch'}
    options = {'relay_db': candidate.canonical_path, 'branch': candidate}
    options.update(changes)
    return fork_conversation(authority, allocation.source, options.pop('body', body), **options)


WORKER = """
import os, sys
from pathlib import Path
from backend.session_lifecycle_codec import StorageError
from backend.session_lifecycle_command_bindings import ConfigCommandBindings
from backend.session_lifecycle_commands import ConfigMutationCommand
from backend.session_lifecycle_config_writer import ConfigWriter
from backend.session_lifecycle_coordination import CommonConfigGate
from backend.tests.test_session_lifecycle_api_fork import KEY, authorize, fixture_authority, fixture_branch, call
path, db = map(Path, sys.argv[1:3])
phase, request_id, target = sys.argv[3:]
writer = ConfigWriter(CommonConfigGate(path.parent, enabled=True), path, canonical_path=db)
bindings = ConfigCommandBindings(writer, authorize, identity_key=KEY, enabled=True,
                                 fault=lambda step: os._exit(73) if step == phase else None)
branch = fixture_branch(path, db, bindings=bindings, request_id=request_id, target=target)
if phase == 'race':
    print('ready', flush=True)
    input()
try:
    result = call(fixture_authority(path, db), branch)
except StorageError as exc:
    if str(exc) != 'stale config generation or identity':
        raise
    print('stale', flush=True)
else:
    print(result.state, flush=True)
"""


@unittest.skipUnless(fcntl is not None and os.name == 'posix', 'POSIX private fixture gate')
class ApiBranchTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path, self.db = self.root / 'loop.json', self.root / 'relay.db'
        self.config = {'sessions': [{'id': SID, 'title': 'Original', 'since_id': 5, 'provider': 'api',
                                     'extension': {'keep': True}}],
                       'deleted_sessions': [{'id': 'retired', 'provider': 'api', 'deleted_at': STAMP}],
                       'active_session': SID, 'history_n': 7, 'extension': [1, 2]}
        self.authority = fixture_authority(self.path, self.db)
        self.reset()
        for name in ('socket.socket.connect', 'socket.socket.connect_ex', 'socket.getaddrinfo'):
            self.enterContext(patch(name, side_effect=AssertionError('network blocked')))

    def reset(self):
        for path in self.root.iterdir():
            path.unlink()
        self.path.touch(mode=0o600)
        self.path.write_text(json.dumps(self.config))
        self.db.touch(mode=0o600)
        self.sql(RELAY_TABLE_DDL['messages'])
        self.message('First', attachments=[{'name': 'fixture.txt', 'url': '/fixture'}])
        self.message('Second', kind='reply', direction='out')
        self.writer = ConfigWriter(CommonConfigGate(self.root, enabled=True), self.path, canonical_path=self.db)
        self.writer.install_fixture()
        self.bindings = self.binding()

    def sql(self, query, args=(), path=None):
        with closing(sqlite3.connect(path or self.db)) as conn, conn:
            return conn.execute(query, args).fetchall()

    def message(self, text, *, sid=SID, direction='in', kind='user', **metadata):
        self.sql('INSERT INTO messages(ts,direction,kind,text,meta) VALUES (?,?,?,?,?)',
                 (STAMP, direction, kind, text, json.dumps({'api_session': sid, **metadata})))

    def binding(self, *, fault=lambda _: None, writer=None):
        return ConfigCommandBindings(writer or self.writer, authorize, identity_key=KEY, enabled=True, fault=fault)

    def plan(self, **kwargs):
        return fixture_branch(self.path, self.db, bindings=self.bindings, **kwargs)

    def target_rows(self, target=TARGET):
        return self.sql("SELECT id,ts,direction,kind,text,meta FROM messages WHERE json_extract(meta,'$.api_session')=? ORDER BY id",
                        (target,))

    def dump(self):
        with closing(sqlite3.connect(self.db.as_uri() + '?mode=ro', uri=True)) as conn:
            return tuple(conn.iterdump())

    def state(self, sid=RID):
        return self.sql('SELECT state FROM gm02c_intent WHERE request_id=?', (sid,))

    def tables(self):
        return {name for name, in self.sql("SELECT name FROM sqlite_schema WHERE type='table'")}

    def current(self):
        return json.loads(self.path.read_text())

    def launch(self, phase, *, request=RID, target=TARGET):
        return subprocess.Popen([sys.executable, '-u', '-c', WORKER, str(self.path), str(self.db), phase,
                                 request, target], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)

    def crash(self, phase):
        with self.launch(phase) as child:
            self.assertEqual(child.communicate(timeout=15), ('', ''))
            self.assertEqual(child.returncode, 73)

    def restart(self, branch, **kwargs):
        writer = ConfigWriter(CommonConfigGate(self.root, enabled=True), self.path, canonical_path=self.db)
        return replace(branch, bindings=self.binding(writer=writer), recover=True, **kwargs)

    def test_exact_prefix_context_and_inactive_raw_publication(self):
        ctx = {**context.defaults(), 'tone': 'fixture tone'}
        context.save(self.db, SID, {'revision': 0, 'config': ctx})
        self.message('After boundary')
        before = self.dump(), self.path.read_bytes(), self.db.read_bytes()
        pending = self.plan()
        self.assertEqual((pending.snapshot.message_ids, self.dump(), self.path.read_bytes(), self.db.read_bytes()),
                         ((1, 2), *before))
        with patch.object(self.authority, 'new_row', side_effect=AssertionError('legacy allocation')),              patch('backend.web_session_fork.uuid.uuid4', side_effect=AssertionError('ID reallocated')):
            result = call(self.authority, pending)
        self.assertEqual((result.state, result.generation), ('committed', 1))
        rows = self.target_rows()
        self.assertEqual([r[1:5] for r in rows], [(STAMP, 'in', 'user', 'First'), (STAMP, 'out', 'reply', 'Second')])
        self.assertTrue(all(r[0] > 3 for r in rows))
        metas = [json.loads(row[-1]) for row in rows]
        self.assertEqual([m['branch_origin'] for m in metas],
                         [{'session_id': SID, 'message_id': 1}, {'session_id': SID, 'message_id': 2}])
        self.assertEqual(metas[0]['attachments'], [{'name': 'fixture.txt', 'url': '/fixture'}])
        self.assertEqual(context.get(self.db, TARGET)['config'], ctx)
        self.assertEqual(self.current(), {**self.config, 'sessions': [*self.config['sessions'],
                                                                     pending.allocation.target.row]})
        proof = json.loads(self.sql('SELECT evidence FROM gm02h_forks')[0][0])
        self.assertEqual((proof['source'], proof['target'], proof['status']), (SID, TARGET, 'canonical_committed'))
        self.assertNotIn('fixture tone', json.dumps(proof))
        self.assertEqual(self.state(), [('committed',)])

    def test_preserves_raw_absent_or_null_active_and_creates_only_effect_tables(self):
        for present in (False, True):
            with self.subTest(present=present):
                if present:
                    self.config['active_session'] = None
                else:
                    self.config.pop('active_session', None)
                self.reset()
                tables = self.tables()
                pending = self.plan()
                self.assertEqual(self.tables(), tables)
                self.assertEqual(call(self.authority, pending).state, 'committed')
                self.assertEqual(('active_session' in self.current(), self.current().get('active_session')),
                                 (present, None))
                self.assertEqual(self.tables() - tables, {'gm02h_forks', 'web_session_context'})

    def test_later_source_message_before_copy_can_be_ignored(self):
        pending = self.plan()
        self.message('New source message')
        self.assertEqual(call(self.authority, pending).state, 'committed')
        self.assertEqual([r[4] for r in self.target_rows()], ['First', 'Second'])
        self.assertEqual([r[4] for r in self.target_rows(SID)], ['First', 'Second', 'New source message'])

    def test_modified_deleted_or_changed_meta_prefix_fails_before_copy(self):
        for statement, args in [
            ('DELETE FROM messages WHERE id=1', ()),
            ('DELETE FROM messages WHERE id=2', ()),
            ("UPDATE messages SET text='Edited' WHERE id=1", ()),
            ('UPDATE messages SET meta=? WHERE id=1', (json.dumps({'api_session': SID, 'note': True}),)),
        ]:
            with self.subTest(statement=statement):
                self.reset()
                pending = self.plan()
                self.sql(statement, args)
                with self.assertRaisesRegex(StorageError, 'prefix|boundary'):
                    call(self.authority, pending)
                self.assertFalse(self.target_rows())
                self.assertFalse(self.state())

    def test_source_context_changes_rejected_and_boundary_required(self):
        context.save(self.db, SID, {'revision': 0, 'config': context.defaults()})
        pending = self.plan()
        context.save(self.db, SID, {'revision': 1, 'config': {**context.defaults(), 'tone': 'Changed'}})
        with self.assertRaisesRegex(StorageError, 'prefix or context'):
            call(self.authority, pending)
        with self.assertRaisesRegex(StorageError, 'boundary missing'):
            self.plan(boundary=99)

    def test_provider_and_tombstone_rejections(self):
        pending = self.plan()
        drift = self.current()
        drift['sessions'][0]['provider'] = 'codex'
        self.path.write_text(json.dumps(drift))
        with self.assertRaisesRegex(StorageError, 'authority changed'):
            call(self.authority, pending)
        self.config = drift
        self.reset()
        with self.assertRaisesRegex(StorageError, 'ordinary API'):
            self.plan()
        self.config['sessions'][0]['provider'] = 'api'
        self.config['deleted_sessions'].append({'id': TARGET, 'provider': 'api', 'deleted_at': STAMP})
        self.reset()
        with self.assertRaisesRegex(StorageError, 'config session ID conflict'):
            self.plan()

    def test_version_alternative_root_parent_selected_and_version_metadata_reject(self):
        for table, definition, values in [
            ('web_message_versions', 'version_id TEXT,root_id TEXT,parent_id TEXT', (SID, 'other', 'other')),
            ('web_message_versions', 'version_id TEXT,root_id TEXT,parent_id TEXT', ('other', SID, 'other')),
            ('web_message_versions', 'version_id TEXT,root_id TEXT,parent_id TEXT', ('other', 'other', SID)),
            ('web_version_selections', 'root_id TEXT,version_id TEXT', ('other', SID)),
            ('web_version_selections', 'root_id TEXT,version_id TEXT', (SID, 'other')),
        ]:
            with self.subTest(table=table, values=values):
                self.reset()
                self.sql(f'CREATE TABLE {table} ({definition})')
                self.sql(f'INSERT INTO {table} VALUES ('+','.join('?' for _ in values)+')', values)
                with self.assertRaisesRegex(StorageError, 'version or selection'):
                    self.plan()
        self.reset()
        self.sql('UPDATE messages SET meta=? WHERE id=1', (json.dumps({'api_session': SID, 'version_key': 1}),))
        with self.assertRaisesRegex(StorageError, 'internal version metadata'):
            self.plan()

    def test_edit_regenerate_and_active_candidate_reject_without_legacy_fallback(self):
        branch = self.plan()
        for mode in ('edit', 'regenerate'):
            with self.subTest(mode=mode), self.assertRaisesRegex(StorageError, 'ordinary API branch'):
                call(self.authority, branch, body={'request_id': RID, 'message_id': 2, 'mode': mode})
        with self.assertRaisesRegex(StorageError, 'inactive'):
            replace(branch.allocation, target=replace(branch.allocation.target, activate=True))
        with self.assertRaisesRegex(StorageError, 'explicit branch dependencies'):
            call(self.authority, branch, branch=object())
        self.assertFalse(self.state())

    def test_target_occupied_at_prepare_and_again_inside_transaction(self):
        pending = self.plan()
        self.message('Unrelated target use', sid=TARGET)
        with self.assertRaisesRegex(StorageError, 'canonical session ID conflict'):
            call(self.authority, pending)
        with self.assertRaisesRegex(StorageError, 'canonical session ID conflict'):
            self.plan()
        self.assertFalse(self.state())

    def test_midcopy_sql_constraint_rolls_back_effect_and_pending_intent(self):
        self.sql("UPDATE messages SET text='same' WHERE id IN (1,2)")
        self.sql("CREATE UNIQUE INDEX test_branch_copy ON messages(text) WHERE instr(meta,'web_fork')>0")
        pending = self.plan()
        before = self.dump(), self.current()
        with self.assertRaises(sqlite3.IntegrityError):
            call(self.authority, pending)
        self.assertEqual((self.dump(), self.current()), before)
        self.assertFalse(self.target_rows())
        self.assertFalse(self.state())

    def test_process_exit_in_canonical_transaction_rolls_back_and_original_can_start(self):
        pending = self.plan()
        before = self.dump(), self.path.read_bytes()
        self.crash('before_canonical_commit')
        self.assertEqual((self.dump(), self.path.read_bytes()), before)
        self.assertEqual(call(self.authority, self.restart(pending)).state, 'absent')
        self.assertEqual(call(self.authority, pending).state, 'committed')

    def test_process_exit_after_copy_recovery_publishes_without_reading_source_prefix(self):
        pending = self.plan()
        self.crash('after_canonical_commit')
        self.assertEqual(self.state(), [('reserved',)])
        self.assertEqual(len(self.target_rows()), 2)
        self.assertEqual(self.current(), self.config)
        self.message('Later source message')
        self.sql("UPDATE messages SET text='Later edit' WHERE id=1")
        context.save(self.db, SID, {'revision': 0, 'config': {**context.defaults(), 'tone': 'Later'}})
        with patch('backend.session_lifecycle_api_fork._prefix', side_effect=AssertionError('source reread')):
            self.assertEqual(call(self.authority, self.restart(pending)).state, 'committed')
        self.assertEqual([row[4] for row in self.target_rows()], ['First', 'Second'])
        self.assertEqual([row[4] for row in self.target_rows(SID)], ['Later edit', 'Second', 'Later source message'])
        self.assertEqual(context.get(self.db, TARGET)['config'], context.defaults())

    def test_process_exit_after_publish_or_response_loss_preserves_single_append(self):
        for phase in ('after_stage', 'after_publish', 'after_finalize'):
            with self.subTest(phase=phase):
                self.reset()
                pending = self.plan()
                self.crash(phase)
                before = self.target_rows()
                with patch('backend.session_lifecycle_api_fork._prefix', side_effect=AssertionError('copy retried')):
                    receipt = call(self.authority, self.restart(pending))
                self.assertEqual(receipt.state, 'already_committed' if phase == 'after_finalize' else 'committed')
                self.assertEqual(self.target_rows(), before)
                self.assertEqual([row['id'] for row in self.current()['sessions']], [SID, TARGET])

    def test_copy_changed_or_missing_and_receipt_tamper_require_reconciliation(self):
        for sql in ["UPDATE messages SET text='changed' WHERE id=(SELECT MAX(id) FROM messages)",
                    'DELETE FROM messages WHERE id=(SELECT MAX(id) FROM messages)',
                    f"UPDATE web_session_context SET updated_at='changed' WHERE root_id='{TARGET}'",
                    "UPDATE gm02h_forks SET seal='bad'"]:
            with self.subTest(sql=sql):
                self.reset()
                pending = self.plan()
                self.crash('after_canonical_commit')
                self.sql(sql)
                self.assertEqual(call(self.authority, self.restart(pending)).state, 'reconcile_required')
                self.assertEqual(self.current(), self.config)

    def test_replace_failure_leaves_copy_and_retry_has_no_delete_compensation(self):
        pending = self.plan()
        with patch('backend.session_lifecycle_config_writer.os.replace', side_effect=OSError('temporarily unavailable')):
            self.assertEqual(call(self.authority, pending).state, 'pending')
        before = self.target_rows(), self.sql('SELECT * FROM gm02h_forks'), self.state()
        self.assertEqual(len(before[0]), 2)
        self.assertEqual(before[2], [('staged',)])
        self.assertEqual(self.current(), self.config)
        self.assertEqual(call(self.authority, self.restart(pending)).state, 'committed')
        self.assertEqual((self.target_rows(), self.sql('SELECT * FROM gm02h_forks')), before[:2])

    def test_copy_commits_before_config_publication_and_ingress_can_observe_and_act(self):
        ingress = Store(self.db)
        ingress.initialize()
        pending = self.plan()
        for phase in ('after_canonical_commit', 'after_publish'):
            with self.subTest(phase=phase):
                if phase == 'after_publish':
                    self.reset()
                    ingress.initialize()
                    pending = self.plan()

                def inject(name):
                    if name == phase:
                        self.assertEqual(len(self.target_rows()), 2)
                        raw = self.current()['sessions']
                        self.assertEqual(any(row['id'] == TARGET for row in raw), phase == 'after_publish')
                        self.assertEqual(self.authority.row_for_session(TARGET) is not None, phase == 'after_publish')
                        ingress.accept(TARGET, 'Legacy acceptance fixture', {'api_session': TARGET})

                result = call(self.authority, replace(pending, bindings=self.binding(fault=inject)))
                self.assertEqual(result.state, 'reconcile_required')
                self.assertEqual(len(self.target_rows()), 3)
                self.assertEqual(self.sql('SELECT session_id FROM api_web_generations'), [(TARGET,)])
                self.assertTrue(self.sql('SELECT 1 FROM gm02h_forks'))

    def test_legacy_compensates_when_publication_fails_and_keeps_other_behavior(self):
        body = {'request_id': RID, 'message_id': 2, 'mode': 'branch'}
        target = 'api-fork-' + RID.replace('-', '')
        with patch.object(self.authority, 'publish_row', side_effect=OSError('legacy failure')):
            with self.assertRaisesRegex(OSError, 'legacy failure'):
                fork_conversation(self.authority, SID, body, relay_db=self.db)
        self.assertFalse(self.target_rows(target))
        self.assertFalse(self.sql('SELECT 1 FROM web_session_forks'))
        self.assertFalse(self.sql('SELECT 1 FROM web_session_context WHERE root_id=?', (target,)))
        first = fork_conversation(self.authority, SID, body, relay_db=self.db)
        second = fork_conversation(self.authority, SID, body, relay_db=self.db)
        self.assertEqual((first['created']['id'], first['duplicate'], second['duplicate']), (target, False, True))
        self.assertEqual(len(self.target_rows(target)), 2)
        with self.assertRaisesRegex(ForkError, 'invalid_fork_request'):
            fork_conversation(self.authority, SID, dict(body, mode='invalid'), relay_db=self.db)

    def test_historical_replay_does_not_require_target_untouched_or_write_metadata(self):
        pending = self.plan()
        self.assertEqual(call(self.authority, pending).state, 'committed')
        metadata = self.authority.read_session_metadata_snapshot(bindings=self.bindings, metadata_guard=allow,
                                                                principal='alice', auth_context='epoch-1')
        rows = [{'id': SID}, {'id': TARGET, 'title': 'Changed after publication', 'pinned': True}]
        command = ConfigMutationCommand.create(body=metadata_save_parameters(metadata, rows), action=SAVE,
                                               target='web-sessions', validation_policy=METADATA_POLICY,
                                               request_id='edit-target', principal='alice', auth_context='epoch-1',
                                               provider='api', expected=metadata.authority,
                                               fallback_digest=self.bindings.context_digest(None))
        self.authority.save_sessions(rows, snapshot=metadata, command=command,
                                     bindings=self.bindings, metadata_guard=allow)
        edited = self.current()
        self.message('Target later message', sid=TARGET)
        self.assertEqual(call(self.authority, self.restart(pending)).state, 'already_committed')
        self.assertEqual(self.current(), edited)
        self.assertEqual(len(self.target_rows()), 3)

    def test_revoked_permissions_before_prepare_and_at_publication_and_reauthorization(self):
        for grant in ('branch', 'history-read', 'context-read', 'context-copy', 'create', 'write', 'read'):
            with self.subTest(grant=grant), self.assertRaises(ConfigAuthorizationError):
                self.plan(guard=lambda access: access.permission != grant)
        original = self.plan()
        allowed = True

        def revoke(step):
            nonlocal allowed
            if step == 'before_publish':
                allowed = False

        guarded = replace(original, guard=lambda _: allowed, bindings=self.binding(fault=revoke))
        with self.assertRaises(ConfigAuthorizationError):
            call(self.authority, guarded)
        self.assertEqual(len(self.target_rows()), 2)
        self.assertEqual(self.state(), [('staged',)])
        self.assertEqual(self.current(), self.config)
        with self.assertRaises(ConfigAuthorizationError):
            call(self.authority, self.restart(guarded))
        self.assertEqual(call(self.authority, self.restart(original)).state, 'committed')

    def test_revoked_inside_canonical_transaction_rolls_back_before_copy(self):
        pending = self.plan()
        guard = lambda _: not _SQLITE.get()
        with self.assertRaises(ConfigAuthorizationError):
            call(self.authority, replace(pending, guard=guard))
        self.assertFalse(self.state())
        self.assertFalse(self.target_rows())

    def test_principal_scope_digest_path_and_sidecar_mismatch_reject(self):
        pending = self.plan()
        other_db = self.root / 'wrong.db'
        other_db.touch(mode=0o600)
        with self.assertRaisesRegex(StorageError, 'canonical path mismatch'):
            call(self.authority, pending, relay_db=other_db)
        with self.assertRaisesRegex(StorageError, 'canonical path mismatch'):
            call(self.authority, replace(pending, canonical_path=other_db))
        with self.assertRaisesRegex(StorageError, 'command identity'):
            call(self.authority, replace(pending, command=replace(pending.command, principal='bob')))
        with self.assertRaisesRegex(StorageError, 'snapshot seal'):
            call(self.authority, replace(pending, snapshot=replace(pending.snapshot, history_digest='a' * 64)))
        with self.assertRaisesRegex(StorageError, 'command digest'):
            call(self.authority, replace(pending, command=replace(pending.command, parameters=b'{}',
                                                                     input_digest=digest('{}'))))
        with self.assertRaisesRegex(StorageError, 'bound to a canonical'):
            ConfigWriter(CommonConfigGate(self.root, enabled=True), self.path).install_fixture()
        self.assertFalse(self.state())

    def test_pending_copy_blocks_other_config_writers_and_external_drift_is_retained(self):
        pending = self.plan()
        self.crash('after_canonical_commit')
        with self.assertRaisesRegex(StorageError, 'unresolved config intent'):
            self.plan(request_id='new', target='other-target')
        edited = {**self.config, 'extension': ['legacy change']}
        self.path.write_text(json.dumps(edited))
        self.assertEqual(call(self.authority, self.restart(pending)).state, 'reconcile_required')
        self.assertEqual(self.current(), edited)
        self.assertEqual(len(self.target_rows()), 2)

    def test_canonical_file_replacement_and_foreign_journal_trigger_reject(self):
        pending = self.plan()
        self.sql("CREATE TRIGGER foreign_trigger AFTER INSERT ON gm02c_intent BEGIN SELECT 1; END")
        with self.assertRaisesRegex(StorageError, 'journal schema'):
            call(self.authority, pending)
        self.sql('DROP TRIGGER foreign_trigger')
        original = self.root / 'original.db'
        self.db.rename(original)
        self.db.touch(mode=0o600)
        self.sql(RELAY_TABLE_DDL['messages'])
        with self.assertRaisesRegex(StorageError, 'canonical journal binding mismatch'):
            call(self.authority, pending)
        self.assertFalse(self.sql('SELECT 1 FROM gm02c_intent', path=original))

    def test_bound_sql_effect_rejects_transaction_control_and_arbitrary_writes(self):
        before = self.dump()
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.set_authorizer(_copy_authorizer)
            for sql in ("COMMIT", "ROLLBACK", "ATTACH DATABASE ':memory:' AS extra",
                        "DELETE FROM messages", 'CREATE TABLE extra(id TEXT)',
                        "SELECT writefile('elsewhere', 'blocked')"):
                with self.subTest(sql=sql), self.assertRaises(sqlite3.DatabaseError):
                    conn.execute(sql)
                self.assertTrue(conn.in_transaction)
            conn.set_authorizer(None)
            conn.rollback()
        self.assertEqual(self.dump(), before)

    def test_reverse_sqlite_gate_order_fails(self):
        pending = self.plan()
        with repository_transaction(), self.assertRaisesRegex(StorageError, 'reverse'):
            call(self.authority, pending)

    def test_two_processes_same_request_copy_once_and_distinct_request_conflicts(self):
        for competitor, outcomes in ((RID, ['already_committed', 'committed']), ('another', ['committed', 'stale'])):
            with self.subTest(competitor=competitor):
                self.reset()
                workers = []
                try:
                    for request in (RID, competitor):
                        workers.append(self.launch('race', request=request))
                    for p in workers:
                        self.assertEqual(p.stdout.readline().strip(), 'ready')
                    for p in workers:
                        p.stdin.write('\n')
                        p.stdin.flush()
                    reports = [p.communicate(timeout=15) for p in workers]
                    self.assertEqual([p.returncode for p in workers], [0, 0], reports)
                    self.assertEqual(sorted(out.strip() for out, _ in reports), outcomes)
                    self.assertEqual(len(self.target_rows()), 2)
                    self.assertEqual(len(self.sql('SELECT 1 FROM gm02h_forks')), 1)
                finally:
                    for p in workers:
                        if p.poll() is None:
                            p.kill()
                            p.communicate(timeout=5)
