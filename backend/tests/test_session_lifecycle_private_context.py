"""Private Z packets and SQL-only receipts against a canonical fixture."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
from unittest.mock import patch
import sqlite3
import subprocess
import sys
from threading import Barrier, RLock
import unittest

from backend import session_lifecycle_private_context as z, web_session_context as context
from backend.session_lifecycle_codec import StorageError
from backend.session_lifecycle_private_packets import PacketConflict, PacketReference
from backend.tests import test_session_lifecycle_private_provider_config as support
from backend.tests.test_session_lifecycle_api_fork import fixture_authority
from backend.tests.test_session_lifecycle_private_publish_metadata import bindings_at, store_at
from backend.session_lifecycle_coordination import fcntl
from backend import web_message_versions

ROOT = 'api-root'
IDS, STAMP = support.IDS, support.STAMP
BODY = {'revision': 0, 'config': context.defaults() | {'tone': 'first'}}


def adapter_at(folder, fault=lambda _: None):
    bindings = bindings_at(folder, True)
    db = folder / 'relay.db'
    authority = fixture_authority(folder / 'loop.json', db)
    return z.PrivateApiSessionContextSave(authority, db, bindings=bindings, session_lock=RLock(),
                                         packet_store=store_at(folder, bindings), enabled=True, fault=fault)


def access(adapter, rid, sid=ROOT):
    return z.context_packet_access(adapter._bindings, sid, request_id=rid, **IDS)


def execute(adapter, ref, sid=ROOT, recover=False):
    return adapter.execute(sid, ref, access=access(adapter, ref.request_id, sid), recover=recover, **IDS)


@unittest.skipUnless(os.name == 'posix' and fcntl is not None, 'private POSIX fixture')
class PrivateContextTests(support.ProviderFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.adapter = adapter_at(self.folder)
        stack = ExitStack()
        self.addCleanup(stack.close)
        support.block_network(stack)

    def sql(self, stmt, params=()):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            return conn.execute(stmt, params).fetchall()

    def schema(self):
        return self.sql("SELECT name FROM sqlite_schema ORDER BY name")

    def prepare(self, rid, body=BODY, sid=ROOT, basis=None, **options):
        basis = self.adapter.basis(sid) if basis is None else basis
        return self.adapter.prepare(sid, body, basis['state_sha'], request_id=rid,
                                    created_at=options.get('created_at', STAMP), access=access(self.adapter, rid, sid), **IDS)

    def topology(self, *sessions):
        self.advance(lambda config: config | {'sessions': [*config['sessions'], *sessions]})

    def test_get_snapshot_and_basis_leave_missing_schema_and_bytes_untouched(self):
        before = self.unchanged_snapshot()
        schema = self.schema()
        with self.assertRaises(StorageError):
            z.PrivateApiSessionContextSave().basis(ROOT)
        self.assertEqual(context.get(self.db, ROOT), dict(ok=True, contract_version=1, root_id=ROOT,
                         revision=0, updated_at=None, config=context.defaults()))
        self.assertEqual(context.snapshot(self.db, ROOT)['revision'], 0)
        with context.readonly_database(self.db) as conn:
            self.assertEqual(conn.execute('PRAGMA query_only').fetchone()[0], 1)
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute('CREATE TABLE forbidden (x)')
        self.assertEqual(self.adapter.basis(ROOT)['revision'], 0)
        self.assertEqual(self.schema(), schema)
        self.assertEqual(self.unchanged_snapshot(), before)
        self.assertFalse(self.packet_files())

    def test_prepare_only_exact_arguments_and_prepared_recovery(self):
        old = self.unchanged_snapshot()
        basis = self.adapter.basis(ROOT)
        ref = self.prepare('r', basis=basis)
        packet = json.loads(self.packet_files()[0].read_bytes())
        args = packet['arguments']
        self.assertEqual(packet['contract'], z.CONTRACT)
        self.assertEqual(packet['scope']['target'], ROOT)
        self.assertEqual((args['root_id'], args['expected_revision'], args['source_state_sha']),
                         (ROOT, 0, basis['state_sha']))
        self.assertEqual(args['target_config'], BODY['config'])
        self.assertEqual(args['target_config_sha'], z._target_sha(BODY['config']))
        self.assertEqual(execute(self.adapter, ref, recover=True).state, 'absent')
        self.assertEqual(self.unchanged_snapshot(), old)
        self.assertNotIn(('gm02z_context_receipt',), self.schema())

    def test_revision_state_and_storage_presence_are_independent_fences(self):
        no_table = self.adapter.basis(ROOT)
        self.sql(context.CONTEXT_SQL)
        no_row = self.adapter.basis(ROOT)
        self.sql("INSERT INTO web_session_context VALUES (?,0,?,?)",
                 (ROOT, json.dumps(context.defaults()), STAMP))
        present = self.adapter.basis(ROOT)
        self.assertEqual(len({no_table['state_sha'], no_row['state_sha'], present['state_sha']}), 3)
        with self.assertRaises(z.ContextConflict):
            self.prepare('stale', basis=no_table)
        with self.assertRaises(z.ContextConflict):
            self.prepare('wrong-rev', BODY | {'revision': 2})
        self.assertFalse(self.packet_files())

    def test_old_basis_rejected_and_exact_retry_after_later_edit(self):
        basis = self.adapter.basis(ROOT)
        ref = self.prepare('first', basis=basis)
        context.save(self.db, ROOT, BODY | {'config': context.defaults() | {'tone': 'later'}})
        self.assertEqual(self.prepare('first', basis=basis), ref)
        self.assertEqual(self.prepare('first', BODY | {'config': BODY['config'] | {'tone': ' first '}}, basis=basis), ref)
        for body in (BODY | {'config': context.defaults()}, BODY | {'revision': 1}):
            with self.assertRaises(PacketConflict):
                self.prepare('first', body, basis=basis)
        before = self.unchanged_snapshot()
        with self.assertRaises(z.ContextConflict):
            self.prepare('expired', basis=basis)
        with self.assertRaises(z.ContextConflict):
            execute(self.adapter, ref)
        self.assertEqual(self.unchanged_snapshot(), before)
        self.assertEqual(len(self.packet_files()), 1)

    def test_fixed_updated_at_history_and_sql_only_receipt(self):
        old = self.path.read_bytes()
        first = self.prepare('first')
        receipt = execute(self.adapter, first)
        self.assertEqual((receipt.state, receipt.revision, receipt.updated_at),
                         ('committed', 1, '2026-12-01T07:00:00.123000+00:00'))
        second = self.prepare('second', {'revision': 1, 'config': BODY['config'] | {'tone': 'second'}})
        execute(self.adapter, second)
        before = self.unchanged_snapshot()
        for recover in (True, False):
            self.assertEqual(execute(self.adapter, first, recover=recover).state, 'already_committed')
        self.assertEqual(context.get(self.db, ROOT)['config']['tone'], 'second')
        self.assertEqual(self.unchanged_snapshot(), before)
        self.assertEqual(self.path.read_bytes(), old)
        self.assertEqual(self.writer.observe().generation, 0)
        self.assertEqual(self.journal(), [])
        fields = self.sql('PRAGMA table_info(gm02z_context_receipt)')
        self.assertEqual(len(fields), 10)
        self.assertFalse(any(row[1] == 'config' for row in fields))

    def test_version_writes_root_and_branch_copy_remains_independent(self):
        self.topology({'id': 'version-a'}, {'id': 'branch-a'}, {'id': 'native', 'provider': 'codex'})
        with closing(web_message_versions.connect(self.db)) as conn, conn:
            conn.execute("INSERT INTO web_message_versions VALUES ('version-a',?,?,'edit',1,1,1)", (ROOT, ROOT))
        context.copy_branch(self.db, ROOT, 'branch-a')
        with self.assertRaises(StorageError):
            self.prepare('native', sid='native')
        self.assertEqual(self.adapter.basis('version-a')['root_id'], ROOT)
        first = self.prepare('first', sid='version-a')
        execute(self.adapter, first, sid='version-a')
        self.assertEqual(context.get(self.db, ROOT), context.get(self.db, 'version-a'))
        self.assertEqual(context.get(self.db, 'branch-a')['config']['tone'], '')
        branch = self.prepare('branch', BODY | {'revision': 1}, sid='branch-a')
        execute(self.adapter, branch, sid='branch-a')
        self.assertEqual(self.sql('SELECT root_id,revision FROM web_session_context ORDER BY root_id'),
                         [(ROOT, 1), ('branch-a', 2)])

    def test_same_revision_drift_rejected(self):
        context.save(self.db, ROOT, BODY)
        ref = self.prepare('one', BODY | {'revision': 1})
        self.sql('UPDATE web_session_context SET updated_at=?,config=? WHERE root_id=?',
                 (STAMP, json.dumps(context.defaults()), ROOT))
        before = self.unchanged_snapshot()
        with self.assertRaises(z.ContextConflict):
            execute(self.adapter, ref)
        self.assertEqual(self.unchanged_snapshot(), before)
        self.assertNotIn(('gm02z_context_receipt',), self.schema())

    def test_root_drift_rejects_without_transactional_ddl(self):
        self.topology({'id': 'api-other'})
        with closing(web_message_versions.connect(self.db)):
            pass
        ref = self.prepare('r')
        self.sql("INSERT INTO web_message_versions VALUES (?,'api-other','api-other','edit',1,1,1)", (ROOT,))
        before = self.unchanged_snapshot()
        with self.assertRaises(z.ContextConflict):
            execute(self.adapter, ref)
        self.assertEqual(self.unchanged_snapshot(), before)
        self.assertNotIn(('web_session_context',), self.schema())
        self.assertNotIn(('gm02z_context_receipt',), self.schema())

    def test_concurrent_distinct_refs_have_one_winner(self):
        refs = self.prepare('first'), self.prepare('second')
        gate = Barrier(2)

        def run(ref):
            adapter = adapter_at(self.folder)
            gate.wait(timeout=10)
            try:
                return execute(adapter, ref).state
            except z.ContextConflict:
                return 'conflict'

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(run, refs)), ['committed', 'conflict'])
        self.assertEqual(context.get(self.db, ROOT)['revision'], 1)
        self.assertEqual(self.sql('SELECT count(*) FROM gm02z_context_receipt'), [(1,)])

    def test_same_request_concurrent_fresh_commits_once(self):
        ref = self.prepare('one')
        gate = Barrier(2)

        def run(_):
            adapter = adapter_at(self.folder)
            gate.wait(timeout=10)
            return execute(adapter, ref).state

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(run, range(2))), ['already_committed', 'committed'])
        self.assertEqual(context.get(self.db, ROOT)['revision'], 1)

    def test_receipt_tamper_fails_closed(self):
        ref = self.prepare('r')
        execute(self.adapter, ref)
        for field, value in (('request_sha', '0' * 64), ('committed_revision', 2), ('target_config_sha', '1' * 64),
                             ('updated_at', 'changed'), ('receipt_seal', '2' * 64)):
            original = self.sql(f'SELECT {field} FROM gm02z_context_receipt')[0][0]
            self.sql(f'UPDATE gm02z_context_receipt SET {field}=?', (value,))
            with self.assertRaises(z.ContextConflict):
                execute(self.adapter, ref, recover=True)
            self.sql(f'UPDATE gm02z_context_receipt SET {field}=?', (original,))

    def test_canonical_binding_and_contract_are_required(self):
        ref = self.prepare('r')
        with closing(sqlite3.connect(self.folder / 'other.db')) as conn:
            with self.assertRaises(StorageError):
                self.writer._canonical_binding(conn)
        with self.assertRaises(StorageError):
            execute(self.adapter, ref, sid='different')
        from backend.session_lifecycle_private_provider_config import provider_config_packet_access
        alien = self.adapter._store.prepare(provider_config_packet_access(self.adapter._bindings, request_id='alien', **IDS),
                                            contract='provider-api-config.v1', contract_version=1,
                                            created_at=STAMP, arguments={})
        with self.assertRaises(StorageError):
            execute(self.adapter, alien)

    def test_fresh_requires_current_api_authority_and_history_survives_removal(self):
        earlier = self.prepare('earlier')
        execute(self.adapter, earlier)
        new = self.prepare('new', BODY | {'revision': 1})
        self.advance(lambda cfg: cfg | {'sessions': [{'id': ROOT, 'provider': 'codex'}]})
        with self.assertRaises(StorageError):
            execute(self.adapter, new)
        self.advance(lambda cfg: cfg | {'sessions': []})
        with self.assertRaises(StorageError):
            execute(self.adapter, new)
        self.assertEqual(execute(self.adapter, earlier, recover=True).state, 'already_committed')
        self.assertEqual(self.sql('SELECT request_id FROM gm02z_context_receipt'), [('earlier',)])

    def test_receipt_replay_requires_current_packet_authorization(self):
        from backend.session_lifecycle_private_packets import PacketAuthorizationError
        ref = self.prepare('one')
        execute(self.adapter, ref)
        before = self.unchanged_snapshot()
        with patch.object(self.adapter._store, '_authorize', lambda _: False):
            with self.assertRaises(PacketAuthorizationError):
                execute(self.adapter, ref, recover=True)
        self.assertEqual(self.unchanged_snapshot(), before)

    def test_sql_crash_before_and_after_commit(self):
        for point, expected in (('before_commit', 'absent'), ('after_commit', 'already_committed')):
            with self.subTest(point=point):
                ref = self.prepare(point)
                child = subprocess.run([sys.executable, '-m', 'backend.tests.test_session_lifecycle_private_context',
                                        str(self.folder), point, ref.request_id, ref.packet_sha],
                                       timeout=20, capture_output=True)
                self.assertEqual(child.returncode, 77, child.stderr.decode())
                receipt = execute(adapter_at(self.folder), ref, recover=True)
                self.assertEqual(receipt.state, expected)
                self.assertEqual(context.get(self.db, ROOT)['revision'], int(point == 'after_commit'))
                if point == 'before_commit':
                    self.assertNotIn(('web_session_context',), self.schema())
                    self.assertNotIn(('gm02z_context_receipt',), self.schema())


if __name__ == '__main__':
    folder, point, rid, sha = sys.argv[1:]
    with ExitStack() as stack:
        support.block_network(stack)
        execute(adapter_at(Path(folder), lambda step: os._exit(77) if step == point else None),
                PacketReference(rid, sha))
