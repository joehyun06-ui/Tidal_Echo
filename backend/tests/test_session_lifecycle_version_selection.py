"""Synthetic acceptance for API version selection and its canonical SQL receipt."""

from contextlib import closing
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

from backend import web_message_versions as versions
from backend.api_web_generation import Store
from backend.channel_store import CORE_V1_TABLE_DDL, RELAY_TABLE_DDL
from backend.provider_model_migration import migrate_primary_provider_model
from backend.session_lifecycle_api_creation import ApiSessionCreation, prepare_api_session_creation
from backend.session_lifecycle_api_delete import ApiDeletion, ApiSessionDeletionRequest, prepare_api_deletion
from backend.session_lifecycle_api_fork import ApiBranch, ApiBranchAllocation, prepare_api_branch
from backend.session_lifecycle_fence import SCHEMA as FENCE_SCHEMA
from backend.session_lifecycle_model_migration import MIGRATE, POLICY as MODEL_POLICY, TARGET, route_identity
from backend.session_lifecycle_session_bulk import POLICY as BULK_POLICY, SAVE, metadata_save_parameters
from backend.tests.test_session_lifecycle_api_creation import allocation
from backend.web_session_delete import delete_conversation
from backend.session_lifecycle_codec import StorageError
from backend.session_lifecycle_command_bindings import ConfigAuthorizationError, ConfigCommandBindings
from backend.session_lifecycle_commands import ConfigMutationCommand
from backend.session_lifecycle_config_writer import ConfigWriter, WriteRequest
from backend.session_lifecycle_coordination import _GATE, _SQLITE, CommonConfigGate, fcntl, repository_transaction
from backend.session_lifecycle_version_selection import (
    ACTION, POLICY, ApiVersionSelection, read_api_version_selection_snapshot, selection_command_body,
)
from backend.tests.test_session_lifecycle_api_fork import allow, authorize, fixture_authority
from backend.web_session_fork import fork_conversation

KEY = b'gm02j fixture command and receipt seals'
ROOT = 'api-root'
RID = 'selection-test-1'
STAMP = '2026-11-30T10:00:00Z'


def binding(config, db, *, fault=lambda _: None, guard=authorize):
    writer = ConfigWriter(CommonConfigGate(config.parent, enabled=True), config, canonical_path=db)
    return ConfigCommandBindings(writer, guard, identity_key=KEY, enabled=True, fault=fault)


def plan(db, target, bindings, lock, *, request_id=RID, guard=allow, root=ROOT):
    snap = read_api_version_selection_snapshot(root, target, relay_db=db, bindings=bindings, guard=guard,
                                               principal='alice', auth_context='epoch-1', session_lock=lock)
    command = ConfigMutationCommand.create(body=selection_command_body(snap), request_id=request_id,
                                           action=ACTION, principal=snap.principal, auth_context=snap.auth_context,
                                           target=root, provider='api', expected=snap.authority,
                                           validation_policy=POLICY, fallback_digest=bindings.context_digest(None))
    return ApiVersionSelection(snap, command, bindings, guard, db, lock)


def select(authority, planned, **kwargs):
    options = {'relay_db': planned.canonical_path, 'selection': planned} | kwargs
    return versions.select_version(authority, planned.snapshot.root, {'version_id': planned.snapshot.target},
                                   **options)


WORKER = """
import os, sys
from pathlib import Path
from threading import RLock
from backend.session_lifecycle_codec import StorageError
from backend.tests.test_session_lifecycle_version_selection import binding, fixture_authority, plan, select
config, db = map(Path, sys.argv[1:3])
phase, target, request_id = sys.argv[3:]
bindings = binding(config, db, fault=lambda point: os._exit(73) if point == phase else None)
selection = plan(db, target, bindings, RLock(), request_id=request_id)
if phase == 'race':
    print('ready', flush=True)
    input()
try:
    result = select(fixture_authority(config, db), selection)
except StorageError as exc:
    if str(exc) != 'stale config generation or identity':
        raise
    print('stale', flush=True)
else:
    print(result.state, flush=True)
"""


@unittest.skipUnless(fcntl is not None and os.name == 'posix', 'POSIX private fixture gate')
class ApiVersionSelectionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path, self.db = self.root / 'loop.json', self.root / 'relay.db'
        self.lock = RLock()
        self.config = {
            'active_session': ROOT,
            'sessions': [{'id': ROOT, 'title': 'A private title', 'provider': 'api'},
                         {'id': 'external', 'title': 'Unrelated', 'provider': 'api'}],
            'main_chain': [{'key': 'fixture-private-route-key', 'url': 'https://invalid.example', 'model': 'old'}],
            'history_n': 7,
        }
        self.authority = fixture_authority(self.path, self.db)
        self.reset()
        for name in ('socket.socket.connect', 'socket.socket.connect_ex', 'socket.getaddrinfo'):
            self.enterContext(patch(name, side_effect=AssertionError('network blocked')))

    def reset(self):
        for file in self.root.iterdir():
            file.unlink()
        self.path.touch(mode=0o600)
        self.path.write_text(json.dumps(self.config))
        self.db.touch(mode=0o600)
        self.sql(RELAY_TABLE_DDL['messages'])
        self.store = Store(self.db)
        self.store.initialize()
        self.msg(ROOT)
        self.msg(ROOT, outgoing=True)
        self.msg(ROOT)
        self.msg(ROOT, outgoing=True)
        self.a = self.legacy_version(ROOT, 4)
        self.b = self.legacy_version(ROOT, 3, mode='edit')
        self.bindings = binding(self.path, self.db)
        self.bindings.writer.install_fixture()

    def msg(self, session, *, outgoing=False):
        return self.sql('INSERT INTO messages(ts,direction,kind,text,meta) VALUES (?,?,?,?,?) RETURNING id',
                        (STAMP, 'out' if outgoing else 'in', 'reply' if outgoing else 'user',
                         'A private message', json.dumps({'api_session': session})))[0][0]

    def legacy_version(self, parent, point, *, mode='regenerate', finish=True):
        body = dict(message_id=point, mode=mode, request_id=str(uuid.uuid4()))
        edge = versions.prepare(self.authority, parent, body, relay_db=self.db)
        fork_conversation(self.authority, parent, body, relay_db=self.db)
        if finish:
            versions.finish(self.authority, edge['version_id'], relay_db=self.db)
        return edge['version_id']

    def sql(self, query, params=()):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            return conn.execute(query, params).fetchall()

    def current(self):
        return self.sql('SELECT version_id FROM web_version_selections WHERE root_id=?', (ROOT,))

    def journal(self):
        return self.sql('SELECT state,request,stage_identity,committed_generation FROM gm02c_intent ORDER BY created_ns')

    def generation(self):
        return self.sql('SELECT generation FROM gm02c_head')[0][0]

    def dump(self):
        with closing(sqlite3.connect(self.db.as_uri() + '?mode=ro', uri=True)) as conn:
            return tuple(conn.iterdump())

    def observed(self):
        return self.path.read_bytes(), self.db.read_bytes(), self.dump(), set(self.root.iterdir())

    def plan(self, target=None, **kwargs):
        return plan(self.db, target or self.a, kwargs.pop('bindings', self.bindings), self.lock, **kwargs)

    def run_selection(self, planned, **kwargs):
        return select(self.authority, planned, **kwargs)

    def worker(self, phase, *, target=None, request_id=RID):
        return subprocess.Popen([sys.executable, '-u', '-c', WORKER, str(self.path), str(self.db),
                                 phase, target or self.a, request_id], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def crash(self, phase):
        with self.worker(phase) as process:
            self.assertEqual(process.communicate(timeout=15), ('', ''))
            self.assertEqual(process.returncode, 73)

    def test_root_member_root_member_and_aba(self):
        self.assertIsNone(self.plan().snapshot.stored_selection)
        old = self.plan(self.b, request_id='future-old')
        for index, target in enumerate((ROOT, self.a, self.b, self.a, ROOT), 1):
            receipt = self.run_selection(self.plan(target, request_id=f'select-{index}'))
            self.assertEqual((receipt.state, receipt.root, receipt.resulting_selection,
                              receipt.original_generation, receipt.committed_generation),
                             ('committed', ROOT, target, index - 1, index))
            self.assertFalse(receipt.runtime_selection_confirmed)
            self.assertEqual(self.current(), [(target,)])
        self.assertEqual(self.generation(), 5)
        with self.assertRaisesRegex(StorageError, 'stale config'):
            self.run_selection(old)

    def test_nested_parent_remains_under_original_root(self):
        first = self.msg(self.a)
        reply = self.msg(self.a, outgoing=True)
        # Build a legacy nested alternative and refresh the fixture config observation.
        # Install the coordinator after the entire group has been published.
        nested = self.legacy_version(self.a, reply)
        self.sql('DROP TABLE gm02c_intent')
        self.sql('DROP TABLE gm02c_head')
        self.bindings.writer.install_fixture()
        selection = self.plan(nested)
        self.assertIn(first, [row[0] for row in self.sql('SELECT id FROM messages')])
        self.assertIn((self.a, ROOT, nested), [(e.parent_id, e.root_id, e.version_id)
                                               for e in selection.snapshot.edges])
        result = self.run_selection(selection)
        self.assertEqual((result.root, result.resulting_selection), (ROOT, nested))
        self.assertFalse(self.sql('SELECT 1 FROM web_version_selections WHERE root_id=?', (self.a,)))

    def test_snapshot_and_sql_selection_never_call_legacy_readers_or_write_json(self):
        before = self.observed()
        forbidden = AssertionError('legacy version reader or JSON publisher used')
        with patch.object(versions, 'connect', side_effect=forbidden), \
             patch.object(versions, 'public_state', side_effect=forbidden), \
             patch.object(versions, 'finish', side_effect=forbidden), \
             patch.object(self.authority.legacy, 'save_config', side_effect=forbidden), \
             patch.object(ConfigWriter, '_write_stage', side_effect=forbidden):
            selection = self.plan()
            self.assertEqual(self.observed(), before)
            rows = self.sql('SELECT id,meta FROM messages ORDER BY id')
            schema = self.sql('PRAGMA schema_version')
            config_info = self.path.stat()
            receipt = self.run_selection(selection)
            self.assertEqual(receipt.state, 'committed')
            self.assertEqual(self.sql('SELECT id,meta FROM messages ORDER BY id'), rows)
            self.assertEqual(self.sql('PRAGMA schema_version'), schema)
            self.assertEqual(self.path.stat().st_ino, config_info.st_ino)
            self.assertEqual(self.path.stat().st_mtime_ns, config_info.st_mtime_ns)
            self.assertEqual(self.path.read_bytes(), before[0])
            self.assertEqual(set(self.root.iterdir()), before[3])
            self.assertNotIn('private', repr(selection.snapshot))
            self.assertNotIn('invalid.example', repr(self.journal()))
            self.assertNotIn('alice', repr(self.journal()))
            self.assertEqual(self.journal()[0][0], 'committed')

    def test_required_tables_missing_without_repair(self):
        for table in ('web_message_versions', 'web_version_selections', 'messages'):
            with self.subTest(table=table):
                self.reset()
                self.sql(f'DROP TABLE {table}')
                before = self.observed()
                with self.assertRaisesRegex(StorageError, 'required canonical'):
                    self.plan()
                self.assertEqual(self.observed(), before)

    def test_optional_tables_missing_is_recorded_and_not_repaired(self):
        self.sql('DROP TABLE api_web_generations')
        self.sql('DROP TABLE api_web_closed_sessions')
        before = self.observed()
        s = self.plan()
        self.assertIn('api_web_generations', s.snapshot.absent_optional_tables)
        self.assertEqual(self.observed(), before)

    def test_malformed_graph_fails_closed_and_never_repairs(self):
        variants = (
            ('UPDATE web_message_versions SET version_id=? WHERE version_id=?', (ROOT, '@a')),
            ('UPDATE web_message_versions SET parent_id=? WHERE version_id=?', ('missing', '@a')),
            ('UPDATE web_message_versions SET parent_id=? WHERE version_id=?', ('@a', '@a')),
            ('UPDATE web_message_versions SET root_id=? WHERE version_id=?', ('external', '@b')),
            ('UPDATE web_message_versions SET message_id=? WHERE version_id=?', (999, '@a')),
            ('UPDATE web_message_versions SET point_key=? WHERE version_id=?', (999, '@a')),
            ('INSERT INTO web_version_selections VALUES (?,?)', (ROOT, 'external')),
            ('INSERT INTO web_version_selections VALUES (?,?)', ('@a', '@b')),
            ('INSERT INTO web_version_selections VALUES (?,?)', ('external', '@a')),
        )
        for query, params in variants:
            with self.subTest(query=query, params=params):
                self.reset()
                ids = {'@a': self.a, '@b': self.b}
                self.sql(query, tuple(ids.get(value, value) for value in params))
                before = self.observed()
                with self.assertRaises(StorageError):
                    self.plan()
                self.assertEqual(self.observed(), before)

    def test_external_target_and_alternative_as_root(self):
        with self.assertRaisesRegex(StorageError, 'outside'):
            self.plan('external')
        with self.assertRaises(StorageError):
            self.plan(ROOT, root=self.a)

    def test_unpublished_tombstoned_missing_root_and_mixed_providers(self):
        for mutation in ('unpublished', 'deleted', 'missing-root', 'codex-root', 'codex-member'):
            with self.subTest(mutation=mutation):
                self.reset()

                def change(cfg):
                    if mutation in ('unpublished', 'deleted'):
                        cfg['sessions'] = [r for r in cfg['sessions'] if r['id'] != self.a]
                        if mutation == 'deleted':
                            cfg['deleted_sessions'] = [{'id': self.a, 'provider': 'api', 'deleted_at': STAMP}]
                    elif mutation == 'missing-root':
                        cfg['sessions'] = [r for r in cfg['sessions'] if r['id'] != ROOT]
                        cfg.pop('active_session')
                    else:
                        sid = ROOT if mutation == 'codex-root' else self.b
                        next(r for r in cfg['sessions'] if r['id'] == sid)['provider'] = 'codex'
                    return cfg

                self.config_change(mutation, change)
                with self.assertRaisesRegex(StorageError, 'published API'):
                    self.plan()

    def test_incomplete_copied_annotations_are_rejected(self):
        self.sql("""UPDATE messages SET meta=json_remove(meta,'$.version_copy','$.version_key')
                    WHERE json_extract(meta,'$.api_session')=?""", (self.a,))
        before = self.observed()
        with patch.object(versions, 'finish', side_effect=AssertionError('repair attempted')):
            with self.assertRaisesRegex(StorageError, 'annotation'):
                self.plan()
        self.assertEqual(before, self.observed())

    def test_blockers_on_any_group_member(self):
        for blocker in ('closed', 'queued', 'running', 'stopping', 'uncertain', 'unexpected', 'mcp', 'mcp-codex',
                        'mcp-settings', 'unsettled-after-prepare'):
            with self.subTest(blocker=blocker):
                self.reset()
                selection = self.plan()
                if blocker == 'closed':
                    self.sql('INSERT INTO api_web_closed_sessions VALUES (?)', (self.b,))
                elif blocker.startswith('mcp'):
                    table = {'mcp': 'web_mcp_actions', 'mcp-codex': 'web_mcp_codex_actions',
                             'mcp-settings': 'web_mcp_chat_settings'}[blocker]
                    self.sql(f'CREATE TABLE {table} (session_id TEXT)')
                    self.sql(f'INSERT INTO {table} VALUES (?)', (self.b,))
                else:
                    status = {'uncertain': 'completed', 'unsettled-after-prepare': 'queued'}.get(blocker, blocker)
                    self.sql("""INSERT INTO api_web_generations
                                (message_id,session_id,status,created_at,ended_at,upstream_unknown) VALUES (99,?,?,1,2,?)""",
                             (self.b, status, int(blocker == 'uncertain')))
                with self.assertRaises(StorageError):
                    self.plan()
                with self.assertRaises(StorageError):
                    self.run_selection(selection)
                self.assertEqual((self.current(), self.generation(), self.journal()), ([], 0, []))

    def test_settled_job_evidence_change_invalidates_snapshot(self):
        item = self.store.accept(self.a, 'fixture prompt', {'api_session': self.a})
        self.store.finish(self.a, item['id'], status='completed', text='fixture reply')
        selection = self.plan()
        self.sql("UPDATE api_web_generations SET ended_at=ended_at+1 WHERE session_id=?", (self.a,))
        with self.assertRaisesRegex(StorageError, 'stale version selection'):
            self.run_selection(selection)
        self.assertEqual(self.run_selection(self.plan()).state, 'committed')

    def test_stale_latest_graph_or_selection_without_generational_change(self):
        for sql in ('UPDATE web_message_versions SET mode=mode WHERE 0',
                    'INSERT INTO web_version_selections VALUES (?,?)'):
            with self.subTest(sql=sql):
                self.reset()
                planned = self.plan()
                if sql.startswith('UPDATE'):
                    self.sql('DELETE FROM web_message_versions WHERE version_id=?', (self.b,))
                else:
                    self.sql(sql, (ROOT, ROOT))
                before = self.observed()
                with self.assertRaisesRegex(StorageError, 'stale version selection'):
                    self.run_selection(planned)
                self.assertEqual(self.observed(), before)
                self.assertFalse(self.journal())

    def config_change(self, name, transform):
        writer = self.bindings.writer
        return writer.write(WriteRequest(name, 'fixture.config.change', ROOT, writer.observe(), '1' * 64, 0, 0),
                            transform)

    def external_command(self, snap, name, action, policy, target, body):
        return ConfigMutationCommand.create(body=body, request_id=name, action=action, principal='alice',
                                            auth_context='epoch-1', target=target, provider='api',
                                            expected=snap.authority, validation_policy=policy,
                                            fallback_digest=self.bindings.context_digest(None))

    def coordinated_change(self, change):
        deps = dict(bindings=self.bindings, metadata_guard=allow)
        snap = self.authority.read_session_metadata_snapshot(principal='alice', auth_context='epoch-1', **deps)
        if change in ('title', 'pinned', 'active'):
            rows = [{'id': sid} for sid in snap.ordered_ids]
            active = 'external' if change == 'active' else None
            if change != 'active':
                next(row for row in rows if row['id'] == ROOT)[change] = 'Updated' if change == 'title' else True
            body = metadata_save_parameters(snap, rows, active)
            command = self.external_command(snap, change, SAVE, BULK_POLICY, snap.scope, body)
            return self.authority.save_sessions(rows, active, snapshot=snap, command=command, **deps)
        if change == 'history':
            return self.config_change(change, lambda cfg: cfg | {'history_n': 18})
        if change == 'model':
            body = dict(expected_model='old', model='new', route_digest=route_identity(self.bindings, self.config))
            command = self.external_command(snap, change, MIGRATE, MODEL_POLICY, TARGET, body)
            return migrate_primary_provider_model(self.path, body, command=command, bindings=self.bindings)
        if change == 'delete':
            row = next(row for row in snap.rows if row.id == 'external')
            request = ApiSessionDeletionRequest(change, 'external', 'alice', 'epoch-1', STAMP,
                                                snap.authority, snap.digest, row)
            snapshot, command = prepare_api_deletion(request, snap, self.bindings, allow, self.db)
            return delete_conversation(self.authority, 'external', relay_db=self.db, upload_dir=None, codex_store=None,
                                       deletion=ApiDeletion(request, snapshot, command, self.bindings, allow, self.db))
        target = allocation(snap, request_id='71aeab04-4ea7-4617-819b-cd563e4d8748', activate=False)
        if change == 'create':
            command = prepare_api_session_creation(target, snap, self.bindings, allow, self.db)
            creation = ApiSessionCreation(target, snap, command, self.bindings, allow, self.db)
            return self.authority.create_api_session(title=target.title, activate=False, creation=creation)
        request = ApiBranchAllocation(target, 'external', self.msg('external'))
        snapshot, command = prepare_api_branch(request, snap, self.bindings, allow, self.db)
        branch = ApiBranch(request, snapshot, command, self.bindings, allow, self.db)
        return fork_conversation(self.authority, 'external', dict(request_id=target.request_id,
                                 message_id=request.message_id, mode='branch'), relay_db=self.db, branch=branch)

    def test_all_coordinated_config_change_categories_make_selection_stale(self):
        for change in ('title', 'pinned', 'active', 'history', 'model', 'create', 'delete', 'fork'):
            with self.subTest(change=change):
                self.reset()
                expected = self.plan()
                self.coordinated_change(change)
                self.assertEqual(self.generation(), 1)
                with self.assertRaisesRegex(StorageError, 'stale config'):
                    self.run_selection(expected)

    def test_group_authorization_and_command_identity_at_prepare_commit_and_replay(self):
        seen = []
        revoked = set()

        def guard(access):
            seen.append(access)
            return (access.permission, access.session_id) not in revoked

        planned = self.plan(guard=guard)
        self.assertEqual({a.session_id for a in seen if a.permission == 'group-read'}, set(planned.snapshot.group))
        revoked.add(('group-metadata-read', self.b))
        with self.assertRaises(ConfigAuthorizationError):
            self.plan(guard=guard)
        with self.assertRaises(ConfigAuthorizationError):
            self.run_selection(planned)
        self.assertEqual((self.current(), self.journal()), ([], []))
        revoked.clear()
        for command in (replace(planned.command, principal='bob'), replace(planned.command, auth_context='epoch-2'),
                        replace(planned.command, validation_policy='different')):
            with self.assertRaisesRegex(StorageError, 'command mismatch'):
                self.run_selection(replace(planned, command=command))
        self.run_selection(planned)
        revoked.add(('target-use', self.a))
        with self.assertRaises(ConfigAuthorizationError):
            self.run_selection(planned)

    def test_auth_revocation_at_transaction_boundary_rolls_back(self):
        def guard(_):
            return not _SQLITE.get()

        before = self.observed()
        with self.assertRaises(ConfigAuthorizationError):
            self.run_selection(self.plan(guard=guard))
        self.assertEqual(self.observed(), before)

    def test_authorization_rechecked_at_final_commit(self):
        allowed = True

        def guard(_):
            return allowed

        def fault(point):
            nonlocal allowed
            if point == 'before_canonical_commit':
                allowed = False

        planned = self.plan(guard=guard, bindings=binding(self.path, self.db, fault=fault))
        with self.assertRaises(ConfigAuthorizationError):
            self.run_selection(planned)
        self.assertEqual((self.current(), self.generation(), self.journal()), ([], 0, []))

    def test_unauthorized_snapshot_performs_no_config_or_database_read(self):
        with patch.object(ConfigWriter, 'read_clean', side_effect=AssertionError('read before authorization')):
            with self.assertRaises(ConfigAuthorizationError):
                self.plan(guard=lambda _: False)

    def test_historical_replay_same_id_conflict_noop_and_missing_recovery(self):
        first = self.plan()
        self.assertEqual(self.run_selection(replace(first, recover=True)).state, 'absent')
        receipt = self.run_selection(first)
        noop = self.run_selection(self.plan(request_id='same-selection-new-id'))
        self.assertEqual((noop.previous_selection, noop.committed_generation), (self.a, 1))
        newer = self.plan(self.b, request_id='second')
        self.run_selection(newer)
        before = self.observed()
        historical = self.run_selection(first)
        self.assertEqual(historical, replace(receipt, state='already_committed'))
        self.assertEqual(self.current(), [(self.b,)])
        self.assertEqual(self.observed(), before)
        conflicting = self.plan(self.b)
        with self.assertRaisesRegex(StorageError, 'request identity or digest conflict'):
            self.run_selection(conflicting)

    def test_generation_zero_noop_is_durable(self):
        self.sql('INSERT INTO web_version_selections VALUES (?,?)', (ROOT, ROOT))
        first = self.plan(ROOT)
        result = self.run_selection(first)
        self.assertEqual((result.original_generation, result.committed_generation), (0, 0))
        self.assertEqual(self.run_selection(first), replace(result, state='already_committed'))
        self.assertEqual(self.generation(), 0)

    def test_real_sql_failure_after_selection_rolls_back_everything(self):
        queries = []
        conn = sqlite3.connect(self.db)
        conn.set_trace_callback(queries.append)
        conn.set_authorizer(lambda action, table, *_:
                            sqlite3.SQLITE_DENY if (action, table) == (sqlite3.SQLITE_INSERT, 'gm02c_intent')
                            else sqlite3.SQLITE_OK)

        before, planned = self.observed(), self.plan()
        with patch.object(ConfigWriter, '_connect', return_value=conn):
            with self.assertRaisesRegex(sqlite3.DatabaseError, 'not authorized'):
                self.run_selection(planned)
        self.assertTrue(any(q.startswith('INSERT INTO main.web_version_selections') for q in queries))
        self.assertTrue(any(q.startswith('UPDATE gm02c_head') for q in queries))
        self.assertEqual(self.observed(), before)

    def test_process_exit_before_commit_and_after_commit(self):
        first = self.plan()
        before = self.dump(), self.path.read_bytes()
        self.crash('before_canonical_commit')
        self.assertEqual((self.dump(), self.path.read_bytes()), before)
        self.crash('after_canonical_commit')
        self.assertEqual((self.current(), self.generation()), ([(self.a,)], 1))
        replay = replace(first, bindings=binding(self.path, self.db), recover=True)
        result = self.run_selection(replay)
        self.assertEqual((result.state, result.committed_generation), ('already_committed', 1))
        self.assertEqual(len(self.journal()), 1)

    def test_independent_processes_race_one_cas_winner(self):
        with self.worker('race') as p1, self.worker('race', target=self.b, request_id='rival') as p2:
            self.assertEqual(p1.stdout.readline(), 'ready\n')
            self.assertEqual(p2.stdout.readline(), 'ready\n')
            for process in (p1, p2):
                process.stdin.write('\n')
                process.stdin.flush()
            results = [p.communicate(timeout=15) for p in (p1, p2)]
        self.assertCountEqual(results, [('committed\n', ''), ('stale\n', '')])
        self.assertEqual((len(self.journal()), self.generation()), (1, 1))

    def test_lock_order_and_path_binding_fail_closed(self):
        planned = self.plan()
        seen = []

        def fault(point):
            seen.append(point)
            self.assertTrue(self.lock._is_owned())
            self.assertIs(_GATE.get(), self.bindings.writer.gate)
            self.assertEqual(_SQLITE.get(), point != 'after_canonical_commit')

        for kwargs in ({'relay_db': self.root / 'other.db'}, {'relay_db': Path('relay.db')},
                       {'selection': replace(planned, canonical_path=self.root / 'other.db')},
                       {'selection': {}}, {'selection': replace(planned, session_lock=None)}):
            with self.subTest(kwargs=kwargs):
                before = self.observed()
                with self.assertRaises(StorageError):
                    self.run_selection(planned, **kwargs)
                self.assertEqual(self.observed(), before)
        with self.bindings.writer.gate.hold():
            with self.assertRaisesRegex(StorageError, 'reverse'):
                self.run_selection(planned)
        with repository_transaction():
            with self.assertRaisesRegex(StorageError, 'reverse'):
                self.plan()
        self.bindings._fault = fault
        self.assertEqual(self.run_selection(planned).state, 'committed')
        self.assertIn('after_selection_before_receipt', seen)

    def test_redirected_sqlite_connection_rejected(self):
        planned = self.plan()
        other = self.root / 'other.db'
        with closing(sqlite3.connect(other)) as conn:
            conn.execute('CREATE TABLE temp_test(x)')
        with patch.object(ConfigWriter, '_connect', return_value=sqlite3.connect(other)):
            with self.assertRaisesRegex(StorageError, 'canonical connection path mismatch'):
                self.run_selection(planned)

    def test_legacy_default_and_failed_opt_in_does_not_fall_back(self):
        for incomplete in (object(), replace(self.plan(), bindings=None)):
            with self.assertRaises(StorageError):
                self.run_selection(self.plan(), selection=incomplete)
        self.assertEqual(self.current(), [])
        result = versions.select_version(self.authority, ROOT, {'version_id': self.a}, relay_db=self.db)
        self.assertEqual(result, {'ok': True, 'root_id': ROOT, 'version_id': self.a})
        self.assertEqual((self.current(), self.generation(), self.journal()), ([(self.a,)], 0, []))

    def test_unsupported_selection_trigger_rejected(self):
        self.sql("""CREATE TRIGGER unexpected AFTER INSERT ON web_version_selections
                    BEGIN UPDATE messages SET text='rewritten'; END""")
        before = self.observed()
        with self.assertRaisesRegex(StorageError, 'unexpected selection trigger'):
            self.plan()
        self.assertEqual(self.observed(), before)

    def test_b2_selection_triggers_advance_in_same_transaction_when_installed(self):
        self.sql(CORE_V1_TABLE_DDL['generation_jobs'])
        for ddl in FENCE_SCHEMA.values():
            self.sql(ddl)
        self.sql('INSERT INTO gm02b2_fence_generation VALUES (1,1,0)')
        self.run_selection(self.plan())
        self.run_selection(self.plan(self.b, request_id='next'))
        self.run_selection(self.plan(self.b, request_id='noop'))
        self.assertEqual(self.generation(), 2)
        self.assertEqual(self.sql('SELECT value FROM gm02b2_fence_generation'), [(2,)])

    def test_job_referencing_group_message_with_another_session_is_rejected(self):
        self.sql("""INSERT INTO api_web_generations (message_id,session_id,status,created_at)
                    VALUES (1,'external','queued',1)""")
        with self.assertRaisesRegex(StorageError, 'ambiguous group API job'):
            self.plan()

    def test_conflicting_edge_schema_rejected_without_repair(self):
        self.sql('ALTER TABLE web_message_versions RENAME TO duplicate_edges')
        self.sql('CREATE TABLE web_message_versions AS SELECT * FROM duplicate_edges')
        self.sql('INSERT INTO web_message_versions SELECT * FROM duplicate_edges')
        before = self.observed()
        with self.assertRaisesRegex(StorageError, 'invalid version table schema'):
            self.plan()
        self.assertEqual(self.observed(), before)

    def test_corrupted_committed_receipt_is_rejected(self):
        planned = self.plan()
        self.run_selection(planned)
        self.sql("UPDATE gm02c_intent SET stage_identity='{}'")
        with self.assertRaisesRegex(StorageError, 'invalid SQL-only receipt seal'):
            self.run_selection(planned)
