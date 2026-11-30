"""Synthetic contract and crash tests for the explicit API version creator."""

from contextlib import ExitStack, closing
from dataclasses import replace
import hashlib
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
from backend.api_web_generation import Store
from backend.channel_store import CORE_V1_TABLE_DDL, RELAY_TABLE_DDL
from backend.session_lifecycle_api_versions import (
    ApiVersionCreation, ApiVersionCreationAllocation, prepare_api_version_creation,
)
from backend.session_lifecycle_codec import StorageError
from backend.session_lifecycle_command_bindings import ConfigAuthorizationError
from backend.session_lifecycle_config_writer import WriteRequest
from backend.session_lifecycle_coordination import _GATE, _SQLITE, fcntl, repository_transaction
from backend.session_lifecycle_fence import SCHEMA as FENCE_SCHEMA
from backend.tests.test_session_lifecycle_version_selection import (
    allow, binding, fixture_authority, plan as selection_plan, select as select_version,
)
from backend.web_session_fork import fork_conversation

ROOT = 'api-root'
TARGET = 'api-fixed-version'
STAMP = '2026-11-30T11:28:00Z'


def allocation(**changes):
    return ApiVersionCreationAllocation(**(dict(
        request_id='version-create-1', principal='alice', auth_context='epoch-1', root=ROOT, source=ROOT,
        message_id=4, mode='regenerate', target=TARGET, title='Fixed version', created_at=STAMP, select=True,
    ) | changes))


def plan(config, db, a, *, guard=allow, bindings=None, lock=None):
    bindings = bindings or binding(config, db)
    lock = lock or RLock()
    snap, cmd = prepare_api_version_creation(a, relay_db=db, bindings=bindings, guard=guard, session_lock=lock)
    return ApiVersionCreation(a, snap, cmd, bindings, guard, db, lock)


def publish(config, db, planned, *, authority=None):
    return versions.create_api_version(authority or fixture_authority(config, db), relay_db=db, creation=planned)


WORKER = """
import json, os, sys
from pathlib import Path
from backend.tests.test_session_lifecycle_api_versions import allocation, binding, plan, publish
config, db = map(Path, sys.argv[1:3])
phase, kwargs = sys.argv[3:]
bindings = binding(config, db, fault=lambda point: os._exit(73) if point == phase else None)
planned = plan(config, db, allocation(**json.loads(kwargs)), bindings=bindings)
if phase == 'race':
    print('ready', flush=True)
    input()
print(publish(config, db, planned).state, flush=True)
"""


@unittest.skipUnless(fcntl is not None and os.name == 'posix', 'POSIX private fixture gate')
class ApiVersionCreationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.config = self.directory / 'loop.json'
        self.db = self.directory / 'relay.db'
        self.lock = RLock()
        self.config.touch(mode=0o600)
        self.db.touch(mode=0o600)
        self.root_row = {'id': ROOT, 'title': 'Private root', 'provider': 'api', '_extension': {'preserve': True}}
        self.config.write_text(json.dumps({'sessions': [self.root_row], 'active_session': ROOT, 'unknown': [1, 2]}))
        self.execute(RELAY_TABLE_DDL['messages'])
        self.msg(ROOT, 'in', 'older question', attachments=[{'name': 'ref.txt', 'url': '/files/ref.txt'}])
        self.msg(ROOT, 'out', 'older reply', api={'usage': {'total_tokens': 8}})
        self.msg(ROOT, 'in', 'selected question')
        self.msg(ROOT, 'out', 'selected answer')
        self.bindings = binding(self.config, self.db)
        self.bindings.writer.install_fixture()
        for name in ('socket.socket.connect', 'socket.socket.connect_ex', 'socket.getaddrinfo'):
            self.enterContext(patch(name, side_effect=AssertionError('network blocked')))

    def execute(self, statement, params=()):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            return conn.execute(statement, params).fetchall()

    def msg(self, sid, direction, text, **metadata):
        return self.execute('INSERT INTO messages(ts,direction,kind,text,meta) VALUES (?,?,?,?,?) RETURNING id',
                            (STAMP, direction, 'user' if direction == 'in' else 'reply',
                             text, json.dumps({'api_session': sid, **metadata})))[0][0]

    def current(self):
        return json.loads(self.config.read_text())

    def rows(self, sid=TARGET):
        rows = self.execute("SELECT id,text,meta FROM messages WHERE json_extract(meta,'$.api_session')=? ORDER BY id",
                            (sid,))
        return [(mid, text, json.loads(meta)) for mid, text, meta in rows]

    def selection(self):
        return self.execute('SELECT * FROM web_version_selections')

    def tables(self):
        return dict(self.execute("SELECT name,sql FROM sqlite_schema WHERE type='table'"))

    def dump(self):
        # A normal open recovers a hot rollback journal after the child is killed.
        with closing(sqlite3.connect(self.db)) as conn:
            return self.config.read_bytes(), tuple(conn.iterdump())

    def plan(self, item=None, *, guard=allow, bindings=None):
        return plan(self.config, self.db, item or allocation(), guard=guard, bindings=bindings or self.bindings,
                    lock=self.lock)

    def publish(self, planned, **kwargs):
        return publish(self.config, self.db, planned, **kwargs)

    def restart(self, planned):
        return replace(planned, bindings=binding(self.config, self.db), session_lock=RLock(), recover=True)

    def worker(self, phase, **kwargs):
        return subprocess.Popen([sys.executable, '-u', '-c', WORKER, str(self.config), str(self.db),
                                 phase, json.dumps(kwargs)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)

    def crash(self, phase, **kwargs):
        with self.worker(phase, **kwargs) as process:
            self.assertEqual(process.communicate(timeout=20), ('', ''))
            self.assertEqual(process.returncode, 73)

    def legacy_disabled(self):
        stack = ExitStack()
        for name in ('prepare', 'finish', 'connect', 'public_state'):
            stack.enter_context(patch.object(versions, name, side_effect=AssertionError(f'legacy {name} used')))
        stack.enter_context(patch('backend.web_session_fork.fork_conversation',
                                  side_effect=AssertionError('legacy copy used')))
        return stack

    def test_regenerate_complete_annotated_prefix_and_j_selection_without_legacy_calls(self):
        before = self.dump()
        with self.legacy_disabled():
            planned = self.plan()
            self.assertEqual(self.dump(), before)
            self.assertNotIn('older question', repr(planned.snapshot))
            self.assertNotIn('Private root', repr(planned.snapshot))
            receipt = self.publish(planned)
            self.assertEqual(receipt.state, 'committed')
            self.assertEqual(receipt.generation, 1)
            self.assertEqual(self.selection(), [(ROOT, TARGET)])
            self.assertEqual(self.current(), {'sessions': [self.root_row, planned.allocation.row],
                                             'active_session': ROOT, 'unknown': [1, 2]})
            copied = self.rows()
            self.assertEqual([row[1] for row in copied], ['older question', 'older reply'])
            self.assertEqual([row[2]['version_key'] for row in copied], [1, 2])
            self.assertTrue(all(row[2]['version_copy'] for row in copied))
            self.assertEqual(copied[0][2]['attachments'], [{'name': 'ref.txt', 'url': '/files/ref.txt'}])
            self.assertEqual(copied[1][2]['version_usage'], {'total_tokens': 8})
            self.assertNotIn('web_session_context', self.tables())
            self.assertFalse(any('usage' in name for name in self.tables()))
            self.assertEqual(self.execute('SELECT fingerprint FROM web_session_forks'), [
                (hashlib.sha256(json.dumps([ROOT, 4, 'regenerate']).encode()).hexdigest(),),
            ])
            result = select_version(fixture_authority(self.config, self.db),
                                    selection_plan(self.db, ROOT, self.bindings, self.lock))
            self.assertEqual((result.root, result.resulting_selection), (ROOT, ROOT))
            result = select_version(fixture_authority(self.config, self.db), selection_plan(
                self.db, TARGET, self.bindings, self.lock, request_id='select-new-alternative',
            ))
            self.assertEqual((result.root, result.resulting_selection), (ROOT, TARGET))

    def test_edit_copies_preceding_rows_and_preserves_absent_selection(self):
        planned = self.plan(allocation(message_id=3, mode='edit', select=False))
        self.assertEqual(self.publish(planned).state, 'committed')
        self.assertEqual([text for _, text, _ in self.rows()], ['older question', 'older reply'])
        self.assertEqual(self.selection(), [])
        self.assertEqual(self.execute('SELECT root_id,parent_id,point_key,prompt_key FROM web_message_versions'),
                         [(ROOT, ROOT, 3, 3)])

    def test_first_edit_has_empty_prefix_when_prompt_has_no_attachment(self):
        self.execute("UPDATE messages SET meta=? WHERE id=1", (json.dumps({'api_session': ROOT}),))
        planned = self.plan(allocation(message_id=1, mode='edit'))
        self.assertEqual(planned.snapshot.copy_count, 0)
        self.assertEqual(self.publish(planned).state, 'committed')
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.selection(), [(ROOT, TARGET)])

    def test_nested_regenerate_uses_logical_keys_and_root_context(self):
        context.save(self.db, ROOT, {'revision': 0, 'config': context.defaults()})
        first = self.plan()
        self.publish(first)
        first_input = self.msg(TARGET, 'in', 'modified prompt')
        first_output = self.msg(TARGET, 'out', 'new reply')
        with self.legacy_disabled():
            nested = self.plan(allocation(request_id='second', source=TARGET, target='nested',
                                          message_id=first_output, select=False))
            self.assertEqual((nested.snapshot.new_edge.root_id, nested.snapshot.new_edge.parent_id,
                              nested.snapshot.new_edge.point_key, nested.snapshot.new_edge.prompt_key), (ROOT, TARGET, 4, 3))
            self.assertEqual(self.publish(nested).state, 'committed')
            edit = self.plan(allocation(request_id='third', source=TARGET, target='edited',
                                        mode='edit', message_id=first_input))
            self.assertEqual((edit.snapshot.new_edge.point_key, edit.snapshot.new_edge.prompt_key), (3, 3))
            self.assertEqual(self.publish(edit).state, 'committed')
            self.assertEqual(self.selection(), [(ROOT, 'edited')])
        self.assertEqual(self.execute('SELECT root_id FROM web_session_context'), [(ROOT,)])
        self.assertEqual(context.get(self.db, 'nested')['root_id'], ROOT)
        self.assertEqual([row[2]['version_key'] for row in self.rows('nested')], [1, 2])

    def test_select_false_preserves_exact_existing_selection(self):
        self.publish(self.plan())
        next_plan = self.plan(allocation(request_id='next', target='next-version', select=False))
        self.publish(next_plan)
        self.assertEqual(self.selection(), [(ROOT, TARGET)])
        self.assertEqual(self.execute('SELECT COUNT(*) FROM gm02k_versions'), [(2,)])

    def test_invalid_role_or_missing_prompt_rejects(self):
        for point, mode in ((2, 'edit'), (3, 'regenerate'), (900, 'edit')):
            with self.subTest(point=point, mode=mode), self.assertRaisesRegex(StorageError, 'point role'):
                self.plan(allocation(message_id=point, mode=mode))
        self.execute('DELETE FROM messages WHERE direction=?', ('in',))
        with self.assertRaisesRegex(StorageError, 'prompt missing'):
            self.plan()

    def test_prompt_attachment_rejected_for_edit_and_regenerate(self):
        self.execute("UPDATE messages SET meta=json_set(meta,'$.attachments',json('[{}]')) WHERE id=3")
        for request in (allocation(message_id=3, mode='edit'), allocation()):
            with self.subTest(mode=request.mode), self.assertRaisesRegex(StorageError, 'attachment resend'):
                self.plan(request)

    def test_mismatched_message_kind_is_not_a_valid_user_input(self):
        self.execute("UPDATE messages SET kind='reply' WHERE id=3")
        with self.assertRaisesRegex(StorageError, 'role or kind'):
            self.plan(allocation(message_id=3, mode='edit'))

    def test_first_candidate_uses_query_only_preflight_and_standard_lock_order(self):
        observed = []
        from backend.session_lifecycle_api_versions import _observe

        def observe(conn, *args, **kwargs):
            observed.append((conn.execute('PRAGMA query_only').fetchone()[0], _SQLITE.get()))
            self.assertTrue(self.lock._is_owned())
            self.assertIsNotNone(_GATE.get())
            return _observe(conn, *args, **kwargs)

        with patch('backend.session_lifecycle_api_versions._observe', side_effect=observe):
            self.assertEqual(self.publish(self.plan()).state, 'committed')
        self.assertEqual(observed, [(1, False), (0, True)])

    def test_invalid_allocation_mode_provider_or_timestamp(self):
        for change in (dict(provider='codex'), dict(mode='branch'), dict(created_at='latest'),
                       dict(select=1), dict(target=ROOT)):
            with self.subTest(change=change), self.assertRaises(StorageError):
                allocation(**change)

    def test_partial_or_foreign_ddl_is_rejected_without_repair(self):
        self.execute('CREATE TABLE web_version_selections (root_id TEXT PRIMARY KEY, version_id TEXT NOT NULL)')
        before = self.dump()
        with self.assertRaisesRegex(StorageError, 'partial'):
            self.plan()
        self.assertEqual(self.dump(), before)
        self.execute('CREATE TABLE web_message_versions (wrong TEXT)')
        with self.assertRaisesRegex(StorageError, 'schema|namespace columns'):
            self.plan()

    def test_atomic_rollback_for_edge_copy_effect_and_pending_intent_failure(self):
        for phase in ('after_version_edge', 'after_version_copy_row', 'after_version_effect', 'before_canonical_commit'):
            with self.subTest(phase=phase):
                before = self.dump()

                def fail(point):
                    if point == phase:
                        raise sqlite3.IntegrityError('synthetic SQL failure')

                planned = self.plan(bindings=binding(self.config, self.db, fault=fail))
                with self.assertRaisesRegex(sqlite3.IntegrityError, 'synthetic'):
                    self.publish(planned)
                self.assertEqual(self.dump(), before)
                self.assertNotIn('web_message_versions', self.tables())

    def test_ddl_and_copy_rollback_after_process_exit_inside_transaction(self):
        before = self.dump()
        self.crash('before_canonical_commit')
        self.assertEqual(self.dump(), before)
        self.assertEqual(self.publish(self.plan()).state, 'committed')

    def test_stale_source_append_edit_metadata_or_context_rejects(self):
        for mutation in (
            lambda: self.msg(ROOT, 'in', 'late append'),
            lambda: self.execute("UPDATE messages SET text='after snapshot' WHERE id=4"),
            lambda: self.execute("UPDATE messages SET meta=json_set(meta,'$.updated',1) WHERE id=2"),
            lambda: self.execute("UPDATE messages SET ts='later' WHERE id=3"),
            lambda: context.save(self.db, ROOT, {'revision': 0, 'config': context.defaults()}),
        ):
            with self.subTest(mutation=mutation):
                planned = self.plan()
                mutation()
                with self.assertRaisesRegex(StorageError, 'stale version creation snapshot'):
                    self.publish(planned)
                self.assertNotIn('gm02k_versions', self.tables())

    def test_stale_graph_and_selection_rejects(self):
        self.publish(self.plan())
        next_allocation = allocation(request_id='second', target='next')
        planned = self.plan(next_allocation)
        self.execute('UPDATE web_version_selections SET version_id=? WHERE root_id=?', (ROOT, ROOT))
        with self.assertRaisesRegex(StorageError, 'stale version creation snapshot'):
            self.publish(planned)
        planned = self.plan(next_allocation)
        self.execute('DELETE FROM web_message_versions WHERE version_id=?', (TARGET,))
        with self.assertRaisesRegex(StorageError, 'stale version creation snapshot'):
            self.publish(planned)

    def test_generation_change_and_target_namespace_conflict(self):
        planned = self.plan()
        self.msg(TARGET, 'in', 'target already exists')
        with self.assertRaisesRegex(StorageError, 'namespace|conflict'):
            self.publish(planned)
        self.execute('DELETE FROM messages WHERE id>4')
        planned = self.plan()
        writer = self.bindings.writer
        expected = writer.observe()
        request = WriteRequest('config-change', 'fixture.change', ROOT, expected, '1' * 64, 0, 0)
        writer.write(request, lambda cfg: cfg | {'changed': True})
        with self.assertRaisesRegex(StorageError, 'stale config generation'):
            self.publish(planned)

    def test_group_runtime_blockers(self):
        self.publish(self.plan())
        new = allocation(request_id='second', target='next')
        Store(self.db).initialize()
        for query, params in (
            ("INSERT INTO api_web_generations (message_id,session_id,status,created_at) VALUES (4,?,'running',1)", (ROOT,)),
            ("""INSERT INTO api_web_generations (message_id,session_id,status,created_at,upstream_unknown)
                VALUES (4,?,'failed',1,1)""", (ROOT,)),
        ):
            self.execute(query, params)
            with self.assertRaisesRegex(StorageError, 'unsettled'):
                self.plan(new)
            self.execute('DELETE FROM api_web_generations')
        self.execute('INSERT INTO api_web_closed_sessions VALUES (?)', (TARGET,))
        with self.assertRaisesRegex(StorageError, 'closed member'):
            self.plan(new)
        self.execute('DELETE FROM api_web_closed_sessions')
        self.execute('CREATE TABLE web_mcp_actions (session_id TEXT)')
        self.execute('INSERT INTO web_mcp_actions VALUES (?)', (TARGET,))
        with self.assertRaisesRegex(StorageError, 'unsupported group'):
            self.plan(new)

    def test_unpublished_codex_and_cyclic_group_rejected(self):
        self.publish(self.plan())
        new = allocation(request_id='second', target='next')
        self.execute('UPDATE web_message_versions SET parent_id=? WHERE version_id=?', (TARGET, TARGET))
        with self.assertRaisesRegex(StorageError, 'cycle'):
            self.plan(new)
        self.execute('UPDATE web_message_versions SET parent_id=? WHERE version_id=?', (ROOT, TARGET))
        for suffix in ('codex', 'unpublished'):
            writer = self.bindings.writer
            request = WriteRequest(suffix, 'fixture.change', ROOT, writer.observe(), '1' * 64, 0, 0)
            sessions = [self.root_row] if suffix == 'unpublished' else [
                self.root_row, self.current()['sessions'][-1] | {'provider': 'codex'},
            ]
            writer.write(request, lambda cfg: cfg | {'sessions': sessions})
            with self.assertRaisesRegex(StorageError, 'published API'):
                self.plan(new)

    def test_crash_after_canonical_commit_recovers_without_source_or_legacy_copy(self):
        planned = self.plan()
        with self.legacy_disabled():
            self.crash('after_canonical_commit')
            self.assertEqual(self.selection(), [(ROOT, TARGET)])
            self.assertEqual([row['id'] for row in self.current()['sessions']], [ROOT])
            self.assertEqual(self.execute('SELECT state FROM gm02c_intent'), [('reserved',)])
            copied = self.rows()
            self.assertEqual(len(copied), 2)
            self.execute("UPDATE messages SET text='source changed' WHERE id<=4")
            self.msg(ROOT, 'in', 'source appended')
            with patch('backend.session_lifecycle_api_versions._plan_copy',
                       side_effect=AssertionError('history was re-planned')):
                receipt = self.publish(self.restart(planned))
            self.assertEqual((receipt.state, receipt.recovery), ('committed', 'resumed'))
            self.assertEqual(self.rows(), copied)

    def test_extra_target_ingress_or_tampered_effect_requires_reconciliation(self):
        self.execute('CREATE TABLE api_web_closed_sessions (session_id TEXT PRIMARY KEY)')
        first = self.plan()
        self.crash('after_canonical_commit')
        self.msg(TARGET, 'in', 'bypassed common gate')
        before = self.rows()
        receipt = self.publish(self.restart(first))
        self.assertEqual(receipt.state, 'reconcile_required')
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.selection(), [(ROOT, TARGET)])
        self.assertEqual([row['id'] for row in self.current()['sessions']], [ROOT])

    def test_tampered_proof_annotation_fingerprint_selection_or_target_job_rejected(self):
        # Each corruption is tested against the same durable reservation state.
        Store(self.db).initialize()
        planned = self.plan()
        self.crash('after_canonical_commit')
        with closing(sqlite3.connect(self.db)) as conn, closing(sqlite3.connect(':memory:')) as saved:
            conn.backup(saved)
            corruptions = [
                ("UPDATE gm02k_versions SET seal=?", ('0' * 64,)),
                ("UPDATE messages SET meta=json_remove(meta,'$.version_key') WHERE id>4", ()),
                ("UPDATE web_session_forks SET fingerprint='changed'", ()),
                ("UPDATE web_version_selections SET version_id=?", (ROOT,)),
                ("INSERT INTO api_web_generations (message_id,session_id,status,created_at) VALUES (5,?,'queued',1)",
                 (TARGET,)),
            ]
            for query, params in corruptions:
                with self.subTest(query=query):
                    saved.backup(conn)
                    with conn:
                        conn.execute(query, params)
                    self.assertEqual(self.publish(self.restart(planned)).state, 'reconcile_required')
                    self.assertEqual([row['id'] for row in self.current()['sessions']], [ROOT])

    def test_filesystem_error_keeps_pending_and_canonical_copy(self):
        planned = self.plan()
        with patch('backend.session_lifecycle_config_writer.os.replace', side_effect=OSError('disk error')):
            self.assertEqual(self.publish(planned).state, 'pending')
        self.assertEqual(self.selection(), [(ROOT, TARGET)])
        self.assertEqual(self.execute('SELECT COUNT(*) FROM gm02k_versions'), [(1,)])
        self.assertEqual(self.publish(self.restart(planned)).state, 'committed')

    def test_after_rename_recovery_finalizes_only_and_historical_replay_allows_later_rows(self):
        planned = self.plan()
        self.crash('after_publish')
        self.assertEqual(self.current()['sessions'][-1], planned.allocation.row)
        snap = (self.rows(), self.selection(), self.config.read_bytes())
        with self.legacy_disabled(), patch('backend.session_lifecycle_api_versions._plan_copy',
                                           side_effect=AssertionError('copy repeated')):
            receipt = self.publish(self.restart(planned))
            self.assertEqual((receipt.state, receipt.recovery), ('committed', 'finalized_published'))
            self.assertEqual((self.rows(), self.selection(), self.config.read_bytes()), snap)
            self.msg(TARGET, 'in', 'later target input')
            self.msg(ROOT, 'in', 'later root input')
            before = self.dump()
            self.assertEqual(self.publish(self.restart(planned)).state, 'already_committed')
            self.assertEqual(self.dump(), before)

    def test_response_lost_after_finalize_is_replayed_without_second_effect(self):
        planned = self.plan()
        self.crash('after_finalize')
        before = self.dump()
        self.assertEqual(self.publish(self.restart(planned)).state, 'already_committed')
        self.assertEqual(self.dump(), before)
        self.assertEqual(len(self.rows()), 2)

    def test_authorization_before_read_and_before_canonical_commit(self):
        with patch.object(self.bindings.writer, 'read_clean', side_effect=AssertionError('read before authorization')):
            with self.assertRaises(ConfigAuthorizationError):
                self.plan(guard=lambda _: False)

        def guard(access):
            return not (_SQLITE.get() and access.permission == 'group-metadata-read')

        planned = self.plan(guard=guard)
        before = self.dump()
        with self.assertRaises(ConfigAuthorizationError):
            self.publish(planned)
        self.assertEqual(self.dump(), before)

    def test_authorization_revoked_after_canonical_commit_can_resume(self):
        allowed = True

        def guard(access):
            return allowed or access.permission != 'target-write'

        def revoke(point):
            if point == 'after_canonical_commit':
                nonlocal allowed
                allowed = False

        planned = self.plan(guard=guard, bindings=binding(self.config, self.db, fault=revoke))
        with self.assertRaises(ConfigAuthorizationError):
            self.publish(planned)
        self.assertEqual(self.selection(), [(ROOT, TARGET)])
        self.assertEqual([row['id'] for row in self.current()['sessions']], [ROOT])
        with self.assertRaises(ConfigAuthorizationError):
            self.publish(self.restart(planned))
        allowed = True
        self.assertEqual(self.publish(self.restart(planned)).state, 'committed')

    def test_scope_binding_path_lock_and_disabled_binding_fail_closed(self):
        planned = self.plan()
        with self.bindings.writer.gate.hold(), self.assertRaisesRegex(StorageError, 'reverse'):
            self.publish(planned)
        with repository_transaction(), self.assertRaisesRegex(StorageError, 'reverse'):
            self.plan()
        for malformed in (None, replace(planned, session_lock=None), replace(planned, canonical_path=Path('other')),
                          replace(planned, bindings=None)):
            with self.subTest(malformed=malformed), self.assertRaises(StorageError):
                self.publish(malformed)
        other = fixture_authority(self.config, self.directory / 'wrong.db')
        with self.assertRaisesRegex(StorageError, 'authority binding'):
            self.publish(planned, authority=other)
        self.assertNotIn('gm02k_versions', self.tables())

    def test_concurrent_same_request_has_one_effect(self):
        with self.worker('race') as first, self.worker('race') as second:
            for process in (first, second):
                self.assertEqual(process.stdout.readline(), 'ready\n')
            for process in (first, second):
                process.stdin.write('\n')
                process.stdin.flush()
            statuses = [p.communicate(timeout=20) for p in (first, second)]
        self.assertCountEqual(statuses, [('committed\n', ''), ('already_committed\n', '')])
        self.assertEqual(len(self.rows()), 2)
        self.assertEqual(self.execute('SELECT COUNT(*) FROM gm02k_versions'), [(1,)])

    def test_replay_requires_exact_identity_and_new_request_cannot_take_same_target(self):
        planned = self.plan()
        other = self.plan(allocation(request_id='other'))
        different = [self.plan(allocation(**change)) for change in (
            dict(select=False), dict(title='different'), dict(created_at='2025-01-01T01:02:03Z'),
            dict(principal='bob'), dict(auth_context='different'),
        )]
        self.publish(planned)
        for stale in different:
            with self.assertRaisesRegex(StorageError, 'request identity or digest conflict'):
                self.publish(stale)
        with self.assertRaisesRegex(StorageError, 'stale config'):
            self.publish(other)
        with self.assertRaisesRegex(StorageError, 'config conflict|canonical session ID conflict'):
            self.plan(allocation(request_id='next'))
        self.assertEqual(self.execute('SELECT COUNT(*) FROM gm02k_versions'), [(1,)])

    def test_existing_b2_triggers_integrate_and_preserve_atomic_selection(self):
        with closing(versions.connect(self.db)):
            pass
        Store(self.db).initialize()
        self.execute(CORE_V1_TABLE_DDL['generation_jobs'])
        for ddl in FENCE_SCHEMA.values():
            self.execute(ddl)
        self.execute('INSERT INTO gm02b2_fence_generation VALUES (1,1,0)')
        planned = self.plan()
        self.assertEqual(self.publish(planned).state, 'committed')
        self.assertEqual(self.execute('SELECT value FROM gm02b2_fence_generation'), [(4,)])

    def test_default_legacy_prepare_fork_finish_still_works(self):
        path, db = self.config, self.db
        authority = fixture_authority(path, db)
        body = dict(request_id=str(uuid.uuid4()), mode='regenerate', message_id=4)
        edge = versions.prepare(authority, ROOT, body, relay_db=db)
        self.assertFalse(self.rows(edge['version_id']))
        fork_conversation(authority, ROOT, body, relay_db=db)
        self.assertTrue(all('version_copy' not in row[2] for row in self.rows(edge['version_id'])))
        versions.finish(authority, edge['version_id'], relay_db=db, select=True)
        self.assertEqual([row[2]['version_key'] for row in self.rows(edge['version_id'])], [1, 2])
        self.assertEqual(self.selection(), [(ROOT, edge['version_id'])])
        self.assertNotIn('gm02k_versions', self.tables())
