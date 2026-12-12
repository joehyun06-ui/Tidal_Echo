"""Transactional API group deletion, exact replay and failure boundaries."""

from contextlib import ExitStack, closing
from dataclasses import replace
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
import uuid

from backend import web_message_versions as versions, web_session_context as context
from backend.api_web_generation import ApiGenerationError, Store
from backend.channel_store import CORE_V1_TABLE_DDL, RELAY_TABLE_DDL
from backend.session_lifecycle_api_creation import ApiSessionCreationAllocation
from backend.session_lifecycle_api_fork import ApiBranch, ApiBranchAllocation, prepare_api_branch
from backend.session_lifecycle_api_group_delete import (
    ApiVersionGroupDeletion, ApiVersionGroupDeletionRequest, prepare_api_group_deletion,
)
from backend.session_lifecycle_codec import StorageError
from backend.session_lifecycle_command_bindings import ConfigAuthorizationError
from backend.session_lifecycle_config_writer import ConfigWriter, WriteRequest
from backend.session_lifecycle_coordination import _SQLITE, fcntl, repository_transaction
from backend.session_lifecycle_fence import SCHEMA as FENCE_SCHEMA
from backend.tests.test_session_lifecycle_api_versions import allocation, plan as create_plan
from backend.tests.test_session_lifecycle_version_selection import allow, binding, fixture_authority
from backend.web_session_fork import fork_conversation

ROOT, FIRST, SECOND = 'api-root', 'alt-one', 'alt-two'
OUTSIDE, BRANCH = 'survivor', 'visible-branch'
WHEN = '2026-11-30T12:10:00Z'


def request(**changes):
    return ApiVersionGroupDeletionRequest(**(dict(request_id='group-cleanup', principal='alice',
                                                auth_context='epoch-1', root=ROOT, deleted_at=WHEN,
                                                fallback_session_id=OUTSIDE) | changes))


def plan(config, db, req=None, *, guard=allow, bindings=None, lock=None):
    req, bindings, lock = req or request(), bindings or binding(config, db), lock or RLock()
    snap, cmd = prepare_api_group_deletion(req, relay_db=db, bindings=bindings, guard=guard, session_lock=lock)
    return ApiVersionGroupDeletion(req, snap, cmd, bindings, guard, db, lock)


def run_delete(config, db, prepared, **kwargs):
    return versions.delete_versions(fixture_authority(config, db), ROOT, relay_db=db, deletion=prepared, **kwargs)


WORKER = """
import json, os, sys
from pathlib import Path
from backend.tests.test_session_lifecycle_api_group_delete import binding, plan, request, run_delete
config, db = map(Path, sys.argv[1:3])
phase, changes = sys.argv[3:]
bindings = binding(config, db, fault=lambda event: os._exit(73) if event == phase else None)
prepared = plan(config, db, request(**json.loads(changes)), bindings=bindings)
if phase == 'race':
    print('ready', flush=True)
    input()
print(run_delete(config, db, prepared).state, flush=True)
"""


@unittest.skipUnless(fcntl is not None and os.name == 'posix', 'POSIX private fixture gate')
class ApiVersionGroupDeletionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.cfg, self.db = self.folder / 'loop.json', self.folder / 'relay.db'
        self.cfg.touch(mode=0o600)
        self.db.touch(mode=0o600)
        self.lock = RLock()
        self.cfg.write_text(json.dumps({
            'sessions': [{'id': ROOT, 'title': 'Private root title', 'provider': 'api'},
                         {'id': OUTSIDE, 'title': 'Survivor', 'provider': 'api', '_ext': {'keep': True}}],
            'active_session': ROOT, 'routes': {'key': 'not a secret fixture'}, 'history': [1, 2],
            'deleted_sessions': [{'id': 'old', 'provider': 'api', 'deleted_at': WHEN}],
        }))
        self.sql(RELAY_TABLE_DDL['messages'])
        self.store = Store(self.db)
        self.store.initialize()
        for direction, text in (('in', 'private q1'), ('out', 'private a1'),
                                ('in', 'private q2'), ('out', 'private a2')):
            self.msg(ROOT, direction, text)
        self.bindings = binding(self.cfg, self.db)
        self.bindings.writer.install_fixture()
        for name in ('socket.socket.connect', 'socket.socket.connect_ex', 'socket.getaddrinfo'):
            self.enterContext(patch(name, side_effect=AssertionError('network blocked')))

    def sql(self, sql, params=()):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            return conn.execute(sql, params).fetchall()

    def msg(self, sid, direction='in', text='fixture message', **meta):
        return self.sql('INSERT INTO messages(ts,direction,kind,text,meta) VALUES (?,?,?,?,?) RETURNING id',
                        (WHEN, direction, 'user' if direction == 'in' else 'reply',
                         text, json.dumps({'api_session': sid, **meta})))[0][0]

    def rows(self, sid):
        return self.sql("SELECT id,ts,direction,kind,text,meta FROM messages "
                        "WHERE json_extract(meta,'$.api_session')=? ORDER BY id", (sid,))

    def config(self):
        return json.loads(self.cfg.read_text())

    def dump(self):
        with closing(sqlite3.connect(self.db)) as conn:
            return self.cfg.read_bytes(), tuple(conn.iterdump())

    def plan(self, req=None, *, guard=allow, bindings=None):
        return plan(self.cfg, self.db, req, guard=guard, bindings=bindings or self.bindings, lock=self.lock)

    def run_delete(self, prepared, **kwargs):
        return run_delete(self.cfg, self.db, prepared, **kwargs)

    def reopen(self, prepared):
        return replace(prepared, bindings=binding(self.cfg, self.db), session_lock=RLock(), recover=True)

    def worker(self, phase, **kwargs):
        return subprocess.Popen([sys.executable, '-u', '-c', WORKER, str(self.cfg), str(self.db),
                                 phase, json.dumps(kwargs)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)

    def crash(self, phase, **kwargs):
        with self.worker(phase, **kwargs) as process:
            self.assertEqual(process.communicate(timeout=30), ('', ''))
            self.assertEqual(process.returncode, 73)

    def create_group(self, nested=True):
        first = create_plan(self.cfg, self.db, allocation(target=FIRST), bindings=self.bindings, lock=self.lock)
        authority = fixture_authority(self.cfg, self.db)
        self.assertEqual(versions.create_api_version(authority, relay_db=self.db, creation=first).state, 'committed')
        if nested:
            self.msg(FIRST, 'in', 'nested prompt')
            point = self.msg(FIRST, 'out', 'nested answer')
            nested = create_plan(self.cfg, self.db, allocation(request_id='nested-create', source=FIRST,
                                 target=SECOND, message_id=point), bindings=self.bindings, lock=self.lock)
            self.assertEqual(versions.create_api_version(authority, relay_db=self.db, creation=nested).state,
                             'committed')
        return (ROOT, FIRST, SECOND) if nested else (ROOT, FIRST)

    def create_branch(self):
        authority = fixture_authority(self.cfg, self.db)
        snap = authority.read_session_metadata_snapshot(bindings=self.bindings, metadata_guard=allow,
                                                        principal='alice', auth_context='epoch-1')
        a = ApiSessionCreationAllocation('group-test-branch', 'alice', 'epoch-1', BRANCH, 'Independent', WHEN,
                                         False, snap.authority, snap.digest, snap.seal)
        branch = ApiBranchAllocation(a, ROOT, 4)
        snapshot, command = prepare_api_branch(branch, snap, self.bindings, allow, self.db)
        candidate = ApiBranch(branch, snapshot, command, self.bindings, allow, self.db)
        body = dict(request_id=a.request_id, mode='branch', message_id=4)
        self.assertEqual(fork_conversation(authority, ROOT, body, relay_db=self.db, branch=candidate).state,
                         'committed')

    def adjust_config(self, name, transform):
        writer = self.bindings.writer
        opt = WriteRequest(name, 'fixture.change', ROOT, writer.observe(), '1' * 64, 0, 0)
        return writer.write(opt, transform)

    def legacy_disabled(self):
        stack = ExitStack()
        for name in ('prepare', 'finish', 'connect', 'public_state'):
            stack.enter_context(patch.object(versions, name, side_effect=AssertionError(f'legacy {name} used')))
        stack.enter_context(patch('backend.web_session_delete.delete_conversation',
                                  side_effect=AssertionError('per-member deletion used')))
        stack.enter_context(patch('backend.codex_generation_store.retire_session',
                                  side_effect=AssertionError('native retirement used')))
        return stack

    def assert_canonical_cleanup(self, group):
        self.assertEqual(self.sql('SELECT session_id FROM api_web_closed_sessions ORDER BY session_id'),
                         [(sid,) for sid in sorted(group)])
        self.assertEqual(self.sql('SELECT * FROM web_message_versions'), [])
        self.assertEqual(self.sql('SELECT * FROM web_version_selections'), [])
        self.assertEqual(self.sql('SELECT COUNT(*) FROM gm02l_group_deletions'), [(1,)])
        self.assertEqual(self.sql("SELECT COUNT(*) FROM gm02c_intent WHERE request_id='group-cleanup'"), [(1,)])
        self.assertTrue(all(not self.rows(sid) for sid in group))

    def test_nested_group_one_atomic_publication_preserves_real_h_branch(self):
        self.create_branch()
        group = self.create_group()
        context.save(self.db, ROOT, {'revision': 0, 'config': context.defaults()})
        self.sql('CREATE TABLE web_context_observations (session_id TEXT PRIMARY KEY, state TEXT NOT NULL)')
        self.sql('INSERT INTO web_context_observations VALUES (?,?)', (FIRST, 'owned'))
        self.sql("""INSERT INTO api_web_generations (message_id,session_id,status,created_at,ended_at,reply_id)
                    VALUES (3,?,'completed',1,2,4)""", (ROOT,))
        prior_rows = self.rows(BRANCH)
        prior_context = context.get(self.db, BRANCH)
        prior_config = self.config()
        prior = self.dump()
        with self.legacy_disabled():
            prepared = self.plan()
            self.assertEqual(self.dump(), prior)
            self.assertNotIn('private q1', repr(prepared.snapshot))
            self.assertNotIn('Private root title', repr(prepared.snapshot))
            self.assertEqual(prepared.snapshot.group, group)
            with patch('backend.session_lifecycle_config_writer.os.replace', wraps=os.replace) as rename:
                receipt = self.run_delete(prepared)
            self.assertEqual(rename.call_count, 1)
        self.assertEqual((receipt.state, receipt.canonical_cleanup_committed, receipt.group_publication_committed,
                          receipt.deleted_count, receipt.redacted_count), ('committed', True, True, 10, 0))
        self.assert_canonical_cleanup(group)
        self.assertEqual(self.sql('SELECT target FROM web_session_forks'), [])
        self.assertEqual(self.sql('SELECT target FROM gm02k_versions'), [])
        self.assertEqual(self.sql('SELECT target FROM gm02h_forks'), [(BRANCH,)])
        self.assertEqual(self.sql('SELECT root_id FROM web_session_context'), [(BRANCH,)])
        self.assertEqual(self.sql('SELECT * FROM web_context_observations'), [])
        self.assertEqual(self.sql('SELECT * FROM api_web_generations'), [])
        self.assertEqual(self.config()['sessions'], [row for row in prior_config['sessions'] if row['id'] not in group])
        self.assertEqual(self.config()['active_session'], OUTSIDE)
        self.assertEqual(self.config()['routes'], prior_config['routes'])
        self.assertEqual(self.config()['history'], prior_config['history'])
        self.assertEqual(self.config()['deleted_sessions'], prior_config['deleted_sessions'] + [
            {'id': sid, 'provider': 'api', 'deleted_at': WHEN} for sid in group])
        self.assertEqual(self.rows(BRANCH), prior_rows)
        self.assertEqual(context.get(self.db, BRANCH), prior_context)
        self.assertIsInstance(self.store.accept(BRANCH, 'still live', {'api_session': BRANCH})['id'], int)

    def test_single_alternative_can_delete_with_absent_selection_and_external_active(self):
        group = self.create_group(False)
        self.sql('DELETE FROM web_version_selections')
        self.adjust_config('external-active', lambda cfg: cfg | {'active_session': ' survivor '})
        planned = self.plan(request(fallback_session_id=None))
        self.assertIsNone(planned.snapshot.selection)
        self.assertEqual(self.run_delete(planned).state, 'committed')
        self.assert_canonical_cleanup(group)
        self.assertEqual(self.config()['active_session'], ' survivor ')

    def test_missing_active_preserved_and_no_fallback_derived(self):
        self.create_group(False)

        def remove(cfg):
            cfg.pop('active_session')
            return cfg

        self.adjust_config('remove-active', remove)
        self.assertEqual(self.run_delete(self.plan(request(fallback_session_id=None))).state, 'committed')
        self.assertNotIn('active_session', self.config())

    def test_fallback_is_explicit_visible_survivor(self):
        self.create_group(False)
        for candidate in (None, ROOT, FIRST, 'missing', 'old'):
            with self.subTest(candidate=candidate), self.assertRaisesRegex(StorageError, 'fallback'):
                self.plan(request(fallback_session_id=candidate))

    def test_no_surviving_visible_api_rejects_without_auto_creation(self):
        self.create_group(False)
        self.adjust_config('remove-survivor', lambda cfg: cfg | {
            'sessions': [row for row in cfg['sessions'] if row['id'] != OUTSIDE],
        })
        before = self.dump()
        with self.assertRaisesRegex(StorageError, 'external visible API survivor'):
            self.plan()
        self.assertEqual(self.dump(), before)

    def test_closed_external_session_is_not_a_usable_survivor_or_fallback(self):
        self.create_group(False)
        self.sql('INSERT INTO api_web_closed_sessions VALUES (?)', (OUTSIDE,))
        with self.assertRaisesRegex(StorageError, 'external visible API survivor'):
            self.plan()
        self.sql('DELETE FROM api_web_closed_sessions WHERE session_id=?', (OUTSIDE,))
        prepared = self.plan()
        self.crash('after_canonical_commit')
        self.sql('INSERT INTO api_web_closed_sessions VALUES (?)', (OUTSIDE,))
        self.assertEqual(self.run_delete(self.reopen(prepared)).state, 'reconcile_required')
        self.assertEqual(self.config()['active_session'], ROOT)

    def test_internal_alternative_of_other_group_is_not_fallback(self):
        self.create_group(False)
        self.adjust_config('other-root', lambda cfg: cfg | {
            'sessions': [*cfg['sessions'], {'id': 'other-root', 'provider': 'api'}],
        })
        self.sql('INSERT INTO web_message_versions VALUES (?,?,?,?,?,?,?)',
                 (OUTSIDE, 'other-root', 'other-root', 'edit', 50, 50, 50))
        with self.assertRaisesRegex(StorageError, 'fallback'):
            self.plan()

    def test_canonical_abort_rolls_back_markers_content_graph_proof_and_intent(self):
        self.create_group()
        for fault_point in ('after_group_closed_markers', 'after_group_member_cleanup', 'before_canonical_commit'):
            with self.subTest(fault=fault_point):
                before = self.dump()

                def fail(point):
                    if point == fault_point:
                        raise sqlite3.IntegrityError('abort group')

                prepared = self.plan(bindings=binding(self.cfg, self.db, fault=fail))
                with self.assertRaisesRegex(sqlite3.IntegrityError, 'abort group'):
                    self.run_delete(prepared)
                self.assertEqual(self.dump(), before)

    def test_process_exit_inside_transaction_rolls_back_all_members(self):
        self.create_group()
        before = self.dump()
        self.crash('after_group_member_cleanup')
        self.assertEqual(self.dump(), before)

    def test_process_exit_after_commit_group_is_closed_then_resume_without_graph_discovery(self):
        group = self.create_group()
        prepared = self.plan()
        self.crash('after_canonical_commit')
        self.assert_canonical_cleanup(group)
        self.assertEqual({row['id'] for row in self.config()['sessions']}, {*group, OUTSIDE})
        self.assertEqual(self.sql("SELECT state FROM gm02c_intent WHERE request_id='group-cleanup'"), [('reserved',)])
        for sid in group:
            with self.subTest(sid=sid), self.assertRaisesRegex(ApiGenerationError, 'generation_not_found'):
                self.store.accept(sid, 'must not be accepted', {'api_session': sid})
        with patch('backend.session_lifecycle_api_group_delete._graph',
                   side_effect=AssertionError('rediscovery after atomic cleanup')), patch(
                       'backend.session_lifecycle_api_group_delete.apply_group_cleanup',
                       side_effect=AssertionError('re-delete after atomic cleanup')):
            receipt = self.run_delete(self.reopen(prepared))
        self.assertEqual((receipt.state, receipt.recovery), ('committed', 'resumed'))

    def test_filesystem_error_preserves_cleanup_and_original_request_can_recover(self):
        group = self.create_group(False)
        prepared = self.plan()
        with patch('backend.session_lifecycle_config_writer.os.replace', side_effect=OSError('disk error')):
            receipt = self.run_delete(prepared)
        self.assertEqual(receipt.state, 'pending')
        self.assertFalse(receipt.group_publication_committed)
        self.assert_canonical_cleanup(group)
        self.assertEqual(self.run_delete(self.reopen(prepared)).state, 'committed')

    def test_revoked_member_in_transaction_or_after_cleanup(self):
        group = self.create_group()
        revoked = False

        def guard(access):
            return not (revoked and access.session_id == SECOND)

        prepared = self.plan(guard=lambda access: guard(access) and not (
            _SQLITE.get() and access.session_id == SECOND and access.permission == 'delete'))
        before = self.dump()
        with self.assertRaises(ConfigAuthorizationError):
            self.run_delete(prepared)
        self.assertEqual(self.dump(), before)

        def revoke(point):
            nonlocal revoked
            if point == 'after_canonical_commit':
                revoked = True

        prepared = self.plan(guard=guard, bindings=binding(self.cfg, self.db, fault=revoke))
        with self.assertRaises(ConfigAuthorizationError):
            self.run_delete(prepared)
        self.assert_canonical_cleanup(group)
        self.assertEqual({row['id'] for row in self.config()['sessions']}, {*group, OUTSIDE})
        with self.assertRaises(ConfigAuthorizationError):
            self.run_delete(self.reopen(prepared))
        revoked = False
        self.assertEqual(self.run_delete(self.reopen(prepared)).state, 'committed')

    def test_legacy_graph_corruption_rejected(self):
        self.create_group()
        for parent in (SECOND, 'missing', OUTSIDE):
            with self.subTest(parent=parent):
                self.sql('UPDATE web_message_versions SET parent_id=? WHERE version_id=?', (parent, SECOND))
                with self.assertRaises(StorageError):
                    self.plan()
        self.sql('UPDATE web_message_versions SET parent_id=? WHERE version_id=?', (FIRST, SECOND))
        self.sql('UPDATE web_version_selections SET version_id=?', (OUTSIDE,))
        with self.assertRaisesRegex(StorageError, 'invalid stored version selection'):
            self.plan()

    def test_partial_and_foreign_graph_schemas_rejected(self):
        self.create_group(False)
        self.sql('DROP TABLE web_version_selections')
        for create in (False, True):
            if create:
                self.sql('CREATE TABLE web_version_selections (foreign_key TEXT)')
            with self.subTest(create=create), self.assertRaises(StorageError):
                self.plan()

    def test_unpublished_and_mixed_provider_group_rejected(self):
        self.create_group(False)
        original = self.config()['sessions']
        for corrupt in ([row for row in original if row['id'] != FIRST],
                        [row | {'provider': 'codex'} if row['id'] == FIRST else row for row in original]):
            self.adjust_config(str(len(corrupt)) + '-corrupt', lambda cfg: cfg | {'sessions': corrupt})
            with self.assertRaisesRegex(StorageError, 'published API'):
                self.plan()

    def test_settled_jobs_required_and_existing_closed_member_rejects(self):
        self.create_group(False)
        for status, unknown in (('queued', 0), ('running', 0), ('stopping', 0), ('completed', 1), ('unknown', 0)):
            with self.subTest(status=status):
                self.sql("""INSERT INTO api_web_generations
                    (message_id,session_id,status,created_at,ended_at,upstream_unknown)
                    VALUES (3,?,?,1,2,?)""", (ROOT, status, unknown))
                with self.assertRaisesRegex(StorageError, 'unsettled'):
                    self.plan()
                self.sql('DELETE FROM api_web_generations')
        self.sql('INSERT INTO api_web_closed_sessions VALUES (?)', (FIRST,))
        with self.assertRaisesRegex(StorageError, 'closed member'):
            self.plan()

    def test_external_cleanup_metadata_and_attachment_rejected(self):
        self.create_group(False)
        for meta in ({'attachments': [{'url': '/uploads/media'}]}, {'g3_ref': 'fixture'}, {'channel': 'telegram'}):
            with self.subTest(meta=meta):
                self.sql('UPDATE messages SET meta=? WHERE id=4', (json.dumps({'api_session': ROOT, **meta}),))
                with self.assertRaisesRegex(StorageError, 'external'):
                    self.plan()

    def test_known_auxiliary_namespace_records_block_group_cleanup(self):
        self.create_group(False)
        for table, key, expected in (
            ('web_mcp_actions', 'session_id', 'unsupported group'),
            ('gm02b_lifecycle_receipts', 'conversation', 'cleanup reference'),
            ('channel_conversations', 'api_session', 'cleanup reference'),
            ('codex_sessions', 'api_session', 'unsupported group'),
            ('usage_ledger', 'session_id', 'cleanup reference'),
        ):
            with self.subTest(table=table):
                self.sql(f'CREATE TABLE "{table}" ("{key}" TEXT)')
                self.sql(f'INSERT INTO "{table}" VALUES (?)', (FIRST,))
                with self.assertRaisesRegex(StorageError, expected):
                    self.plan()
                self.sql(f'DROP TABLE "{table}"')

    def test_steer_receipt_cannot_be_orphaned_by_group_cleanup(self):
        self.create_group(False)
        self.sql("INSERT INTO api_web_steer_receipts VALUES (1, 'request', 1, ?)", ('a' * 64,))
        before = self.dump()
        with self.assertRaisesRegex(StorageError, 'unsupported group message pointer in api_web_steer_receipts'):
            self.plan()
        self.assertEqual(before, self.dump())

    def test_steer_receipts_require_the_exact_schema_and_integral_pointers(self):
        self.create_group(False)
        self.sql("INSERT INTO api_web_steer_receipts VALUES ('bad', 'request', 1, ?)", ('a' * 64,))
        with self.assertRaisesRegex(StorageError, 'invalid steer receipt pointer'):
            self.plan()
        self.sql('ALTER TABLE api_web_steer_receipts ADD COLUMN other INTEGER')
        with self.assertRaisesRegex(StorageError, 'invalid steer receipt schema'):
            self.plan()

    def test_unknown_empty_schema_with_fk_or_soft_pointer_rejected(self):
        self.create_group(False)
        for definition in (
            'link INTEGER REFERENCES messages(id), private_payload TEXT',
            'session_id TEXT PRIMARY KEY',
            'a INTEGER,b INTEGER,FOREIGN KEY(a,b) REFERENCES messages(id,ts)',
            'id INTEGER PRIMARY KEY, link INTEGER REFERENCES messages(id) ON DELETE SET NULL',
        ):
            with self.subTest(definition=definition):
                self.sql(f'CREATE TABLE unknown_incoming ({definition})')
                with self.assertRaisesRegex(StorageError, 'unsupported'):
                    self.plan()
                self.sql('DROP TABLE unknown_incoming')

    def test_structural_fk_retention_implicit_and_mixed_case_keeps_redacted_parents(self):
        self.create_group(False)
        self.sql('ALTER TABLE messages RENAME TO changed_messages')
        self.sql('ALTER TABLE changed_messages RENAME TO Messages')
        self.sql('CREATE TABLE keep_one (id INTEGER PRIMARY KEY, link INTEGER REFERENCES Messages)')
        self.sql('CREATE TABLE keep_two (id INTEGER PRIMARY KEY, link INTEGER REFERENCES mEsSaGeS(id) ON DELETE CASCADE)')
        self.sql('INSERT INTO keep_one VALUES (10,1)')
        self.sql('INSERT INTO keep_two VALUES (20,5)')
        planned = self.plan()
        receipt = self.run_delete(planned)
        self.assertEqual((receipt.deleted_count, receipt.redacted_count), (4, 2))
        self.assertEqual(self.sql('SELECT id,ts,direction,kind,text,meta FROM Messages ORDER BY id'), [
            (1, WHEN, 'in', 'deleted', '', '{"api_session":"__deleted__","deleted":true}'),
            (5, WHEN, 'in', 'deleted', '', '{"api_session":"__deleted__","deleted":true}'),
        ])
        self.assertEqual(self.sql('SELECT * FROM keep_one'), [(10, 1)])
        self.assertEqual(self.sql('SELECT * FROM keep_two'), [(20, 5)])
        self.assertEqual(self.sql('PRAGMA foreign_key_check'), [])

    def test_unknown_soft_message_metadata_reference_rejected(self):
        self.create_group(False)
        self.msg(OUTSIDE, indirect={'message_ref': {'id': 3}})
        with self.assertRaisesRegex(StorageError, 'metadata pointer'):
            self.plan()

    def test_recovery_reconciles_bypass_content_graph_marker_aux_and_redacted_tampering(self):
        self.create_group(False)
        self.sql('CREATE TABLE keep (id INTEGER PRIMARY KEY, parent INTEGER REFERENCES messages)')
        self.sql('INSERT INTO keep VALUES (1,1)')
        context.save(self.db, ROOT, {'revision': 0, 'config': context.defaults()})
        planned = self.plan()
        self.crash('after_canonical_commit')
        with closing(sqlite3.connect(self.db)) as conn, closing(sqlite3.connect(':memory:')) as original:
            conn.backup(original)
            for sql, args in (
                ('INSERT INTO messages(ts,direction,kind,text,meta) VALUES (?,?,?,?,?)',
                 (WHEN, 'in', 'user', 'bypass', json.dumps({'api_session': FIRST}))),
                ('INSERT INTO web_message_versions VALUES (?,?,?,?,?,?,?)', (FIRST, ROOT, ROOT, 'edit', 1, 1, 1)),
                ('INSERT INTO web_version_selections VALUES (?,?)', (ROOT, FIRST)),
                ('DELETE FROM api_web_closed_sessions WHERE session_id=?', (FIRST,)),
                ("UPDATE messages SET text='bypass' WHERE id=1", ()),
                ('INSERT INTO web_session_context VALUES (?,?,?,?)', (FIRST, 1, '{}', WHEN)),
                ('UPDATE gm02l_group_deletions SET seal=?', ('0' * 64,)),
                ('CREATE TABLE unknown_new (session_id TEXT)', ()),
            ):
                with self.subTest(sql=sql):
                    original.backup(conn)
                    with conn:
                        conn.execute(sql, args)
                    before = self.cfg.read_bytes(), self.sql('SELECT * FROM messages')
                    receipt = self.run_delete(self.reopen(planned))
                    self.assertEqual(receipt.state, 'reconcile_required')
                    self.assertEqual((self.cfg.read_bytes(), self.sql('SELECT * FROM messages')), before)

    def test_crash_after_rename_finalizes_and_history_replays_without_redelete(self):
        self.create_group(False)
        prepared = self.plan()
        self.crash('after_publish')
        self.assertEqual([row['id'] for row in self.config()['sessions']], [OUTSIDE])
        with patch('backend.session_lifecycle_api_group_delete.apply_group_cleanup',
                   side_effect=AssertionError('re-delete after rename')):
            receipt = self.run_delete(self.reopen(prepared))
            self.assertEqual((receipt.state, receipt.recovery), ('committed', 'finalized_published'))
            self.msg(FIRST, text='later bypass data')
            before = self.dump()
            replay = self.run_delete(self.reopen(prepared))
        self.assertEqual((replay.state, replay.historical), ('already_committed', True))
        self.assertEqual(self.dump(), before)

    def test_response_lost_after_finalize_replays_historical_receipt(self):
        self.create_group(False)
        planned = self.plan()
        self.crash('after_finalize')
        before = self.dump()
        receipt = self.run_delete(self.reopen(planned))
        self.assertEqual((receipt.state, receipt.historical), ('already_committed', True))
        self.assertEqual(self.dump(), before)

    def test_concurrent_same_request_cleans_only_once(self):
        self.create_group()
        with self.worker('race') as first, self.worker('race') as second:
            for child in (first, second):
                self.assertEqual(child.stdout.readline(), 'ready\n')
            for child in (first, second):
                child.stdin.write('\n')
                child.stdin.flush()
            states = [child.communicate(timeout=30) for child in (first, second)]
        self.assertCountEqual(states, [('committed\n', ''), ('already_committed\n', '')])
        self.assert_canonical_cleanup((ROOT, FIRST, SECOND))

    def test_same_request_with_changed_fallback_time_principal_or_group_rejected(self):
        self.create_branch()
        self.create_group(False)
        planned = self.plan()
        rivals = [self.plan(request(**change)) for change in (
            dict(fallback_session_id=BRANCH), dict(deleted_at='2025-03-01T00:00:00Z'), dict(principal='other'),
        )]
        self.create_another_member()
        current = self.plan()
        self.assertNotEqual(current.snapshot.group, planned.snapshot.group)
        self.assertEqual(self.run_delete(current).state, 'committed')
        for rival in [planned, *rivals]:
            with self.assertRaisesRegex(StorageError, 'request identity or digest conflict'):
                self.run_delete(rival)

    def create_another_member(self):
        item = allocation(request_id='sibling-create', target=SECOND)
        candidate = create_plan(self.cfg, self.db, item, bindings=self.bindings, lock=self.lock)
        return versions.create_api_version(fixture_authority(self.cfg, self.db), relay_db=self.db, creation=candidate)

    def test_stale_generation_metadata_graph_and_selection_reject(self):
        self.create_group(False)
        planned = self.plan()
        self.sql('UPDATE web_version_selections SET version_id=?', (ROOT,))
        with self.assertRaisesRegex(StorageError, 'stale group deletion snapshot'):
            self.run_delete(planned)
        planned = self.plan()
        self.sql('UPDATE web_message_versions SET parent_id=?', (OUTSIDE,))
        with self.assertRaises(StorageError):
            self.run_delete(planned)
        self.sql('UPDATE web_message_versions SET parent_id=?', (ROOT,))
        planned = self.plan()
        self.adjust_config('same-coordinated-config', lambda cfg: cfg)
        with self.assertRaisesRegex(StorageError, 'stale config generation'):
            self.run_delete(planned)
        planned = self.plan()
        self.cfg.write_text(json.dumps(self.config() | {'history': ['sneaky write']}))
        with self.assertRaisesRegex(StorageError, 'outside the gate'):
            self.run_delete(planned)

    def test_snapshot_rejects_out_of_band_member_added_or_removed(self):
        self.create_group()
        prepared = self.plan()
        self.sql('INSERT INTO web_message_versions VALUES (?,?,?,?,?,?,?)',
                 ('unpublished-alt', ROOT, FIRST, 'edit', 1, 1, 1))
        with self.assertRaisesRegex(StorageError, 'published API'):
            self.run_delete(prepared)
        self.sql('DELETE FROM web_message_versions WHERE version_id IN (?,?)', ('unpublished-alt', SECOND))
        self.sql('UPDATE web_version_selections SET version_id=?', (ROOT,))
        with self.assertRaises(StorageError):
            self.run_delete(prepared)
        self.assertNotIn('gm02l_group_deletions', dict(self.sql(
            "SELECT name,sql FROM sqlite_schema WHERE type='table'")))
        self.assertEqual(self.sql('SELECT * FROM api_web_closed_sessions'), [])

    def test_preflight_uses_query_only_and_required_lock_order(self):
        self.create_group(False)
        from backend.session_lifecycle_api_group_delete import _observe
        observed = []

        def observe(conn, *args, **kwargs):
            self.assertTrue(self.lock._is_owned())
            observed.append((conn.execute('PRAGMA query_only').fetchone()[0], _SQLITE.get()))
            return _observe(conn, *args, **kwargs)

        with patch('backend.session_lifecycle_api_group_delete._observe', side_effect=observe):
            self.run_delete(self.plan())
        self.assertEqual(observed, [(1, False), (0, True)])

    def test_candidate_dependency_scope_native_and_db_binding_rejects(self):
        self.create_group(False)
        prepared = self.plan()
        with self.bindings.writer.gate.hold(), self.assertRaisesRegex(StorageError, 'reverse'):
            self.run_delete(prepared)
        with repository_transaction(), self.assertRaisesRegex(StorageError, 'reverse'):
            self.plan()
        for candidate in ('not-a-candidate', replace(prepared, session_lock=None),
                          replace(prepared, canonical_path=Path('relative')), replace(prepared, command=None),
                          replace(prepared, command=replace(prepared.command, principal='bob'))):
            with self.subTest(candidate=type(candidate)), self.assertRaises(StorageError):
                self.run_delete(candidate)
        for key in ('codex_store', 'upload_dir', 'usage_ledger'):
            with self.subTest(key=key), self.assertRaisesRegex(StorageError, 'external'):
                self.run_delete(prepared, **{key: object()})
        authority = fixture_authority(self.cfg, self.folder / 'wrong.sqlite')
        with self.assertRaisesRegex(StorageError, 'authority binding'):
            versions.delete_versions(authority, ROOT, relay_db=self.db, deletion=prepared)
        other = self.folder / 'redirect.sqlite'
        with closing(sqlite3.connect(other)) as conn:
            conn.execute('CREATE TABLE unrelated (id INTEGER)')
        with patch.object(ConfigWriter, '_connect', return_value=sqlite3.connect(other)):
            with self.assertRaisesRegex(StorageError, 'canonical connection path mismatch'):
                self.run_delete(prepared)

    def test_group_cleanup_preserves_exact_aa_admission_receipt(self):
        from backend.api_web_generation_admission import Admission, TABLE

        self.create_group(False)
        original = Admission.from_body('aa-group-fixture', {'api_session': ROOT, 'text': 'extra turn'},
                                       max_text=64000)
        msg = self.store.accept_idempotent(original, context_metadata=dict)
        self.store.claim(ROOT, msg['id'], msg['text'])
        self.store.finish(ROOT, msg['id'], status='completed')
        receipt = self.sql(f'SELECT * FROM {TABLE}')
        self.assertEqual(self.run_delete(self.plan()).state, 'committed')
        self.assertEqual(self.sql(f'SELECT * FROM {TABLE}'), receipt)
        self.assertFalse(self.sql('SELECT 1 FROM messages WHERE id=?', (msg['id'],)))
        with self.assertRaisesRegex(ApiGenerationError, 'admission_conflict'):
            self.store.accept_idempotent(original, context_metadata=dict)

    def test_group_cleanup_rejects_inexact_aa_receipt_schema(self):
        from backend.api_web_generation_admission import TABLE

        self.create_group(False)
        self.sql(f'CREATE TABLE {TABLE} (request_id TEXT PRIMARY KEY)')
        with self.assertRaisesRegex(StorageError, 'invalid group cleanup receipt schema'):
            self.plan()

    def test_group_cleanup_preserves_terminal_ab_attempts_after_job_removal(self):
        from backend.api_provider_dispatch_attempts import ProviderAttemptStore
        from backend.tests import test_api_provider_dispatch_attempts as ab

        self.create_group(False)
        mid = self.store.accept(ROOT, 'provider fixture', {'api_session': ROOT, 'attachments': [],
                                'channel': 'web', 'source': 'relay'})['id']
        self.assertTrue(self.store.claim(ROOT, mid, 'provider fixture'))
        evidence = ProviderAttemptStore(self.db, identity_key=ab.KEY)
        evidence.initialize()
        attempt = evidence.prepare(ROOT, mid, ab.EPOCH, surface='ordinary', protocol='chat', route=ab.ROUTE)
        attempt.move('dispatching')
        attempt.move('response_received', status=200)
        attempt.move('completed')
        self.store.finish(ROOT, mid, status='completed')
        original = evidence.attempts_for(mid)
        self.assertEqual(self.run_delete(self.plan()).state, 'committed')
        self.assertFalse(self.sql('SELECT 1 FROM messages WHERE id=?', (mid,)))
        self.assertIsNone(self.store.read(ROOT, mid))
        self.assertEqual(evidence.attempts_for(mid), original)

    def test_group_cleanup_rejects_inexact_ab_attempt_schema(self):
        from backend.api_provider_dispatch_attempts import TABLE

        self.create_group(False)
        self.sql(f'CREATE TABLE {TABLE} (message_id INTEGER PRIMARY KEY)')
        with self.assertRaisesRegex(StorageError, 'invalid group cleanup receipt schema'):
            self.plan()

    def test_group_cleanup_preserves_ab_and_ac_evidence(self):
        from backend.api_provider_dispatch_attempts import ProviderAttemptStore
        from backend.tests import test_api_provider_dispatch_attempts as ab

        self.create_group(False)
        mid = self.store.accept(ROOT, 'provider fixture', {'api_session': ROOT, 'attachments': [],
                                'channel': 'web', 'source': 'relay'})['id']
        self.assertTrue(self.store.claim(ROOT, mid, 'provider fixture'))
        evidence = ProviderAttemptStore(self.db, identity_key=ab.KEY, response_evidence=True)
        evidence.initialize()
        attempt = evidence.prepare(ROOT, mid, ab.EPOCH, surface='ordinary', protocol='chat', route=ab.ROUTE)
        attempt.move('dispatching')
        attempt.move('response_received', status=200)
        attempt.observe_response_identity({'model': 'returned', 'id': 'generic-1'})
        attempt.move('completed')
        self.store.finish(ROOT, mid, status='completed')
        before = evidence.attempts_for(mid), evidence.response_evidence_for(mid)
        self.assertEqual(self.run_delete(self.plan()).state, 'committed')
        self.assertFalse(self.sql('SELECT 1 FROM messages WHERE id=?', (mid,)))
        self.assertIsNone(self.store.read(ROOT, mid))
        self.assertEqual((evidence.attempts_for(mid), evidence.response_evidence_for(mid)), before)
        self.assertEqual(before[1][0]['provider_response_id'], 'generic-1')

    def test_group_cleanup_rejects_inexact_ac_schema(self):
        from backend.api_provider_response_evidence import TABLE

        self.create_group(False)
        self.sql(f'CREATE TABLE {TABLE} (message_id INTEGER PRIMARY KEY)')
        with self.assertRaisesRegex(StorageError, 'invalid group cleanup receipt schema'):
            self.plan()

    def test_b2_fence_triggers_remain_atomic_with_cleanup(self):
        self.create_group(False)
        self.sql(CORE_V1_TABLE_DDL['generation_jobs'])
        for ddl in FENCE_SCHEMA.values():
            self.sql(ddl)
        self.sql('INSERT INTO gm02b2_fence_generation VALUES (1,1,0)')
        self.assertEqual(self.run_delete(self.plan()).state, 'committed')
        self.assertEqual(self.sql('SELECT value FROM gm02b2_fence_generation'), [(10,)])

    def test_default_legacy_delete_versions_unmodified(self):
        authority = fixture_authority(self.cfg, self.db)
        body = dict(request_id=str(uuid.uuid4()), mode='regenerate', message_id=4)
        edge = versions.prepare(authority, ROOT, body, relay_db=self.db)
        fork_conversation(authority, ROOT, body, relay_db=self.db)
        versions.finish(authority, edge['version_id'], relay_db=self.db, select=True)
        record = versions.delete_versions(authority, ROOT, relay_db=self.db)
        self.assertEqual(set(record['deleted_ids']), {ROOT, edge['version_id']})
        self.assertFalse(self.sql("SELECT 1 FROM sqlite_schema WHERE name='gm02l_group_deletions'"))
