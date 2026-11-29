"""Canonical and runtime fence tests with isolated, file-backed fixtures only."""

import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from backend.api_web_generation import Store
from backend.channel_store import CORE_V1_TABLE_DDL, RELAY_TABLE_DDL
from backend.codex_generation_store import initialize as initialize_native
from backend.session_lifecycle import Lifecycle, Snapshot, Target, digest, encode
from backend.session_lifecycle_codec import Checkpoint, StorageError
from backend.session_lifecycle_fence import LifecycleFence, PreparedFence
from backend.session_lifecycle_runtime_observation import FixtureProgress, boundary
from backend.session_lifecycle_storage import JsonAuthorityReader, SQLiteLifecycleRepository
from backend.web_message_versions import connect as version_connection


class LifecycleFenceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        for target in ('socket.socket.connect', 'socket.socket.connect_ex', 'socket.getaddrinfo'):
            self.enterContext(patch(target, side_effect=AssertionError('network denied')))
        self.directory = Path(temp.name)
        self.db = self.directory / 'relay.db'
        self.config = self.directory / 'authority.json'
        self.config_write()
        with closing(version_connection(self.db)) as conn:
            conn.execute(RELAY_TABLE_DDL["messages"])
            conn.execute(CORE_V1_TABLE_DDL["generation_jobs"])
        self.store = Store(self.db)
        self.store.initialize()
        self.mid = self.store.accept('A', 'test-only', {'api_session': 'A', 'channel': 'web', 'source': 'relay'})['id']
        self.repo, self.fence = self.reopen()
        self.repo.install_schema()
        self.fence.install_fixture_schema()
        self.binding = self.repo.observe('A', 'A', self.mid, (self.mid,))
        self.target = Target('conversation', 'fixture-owner', 'synthetic-window', 0)
        self.machine = Lifecycle.create_fixture(self.directory / 'lifecycle.db', self.target)
        turn = dict(provider='api', window=self.target.window, message='m1', generation='api-gen-m1', reply='r1')
        self.machine.fixture_turn(dict(turn, status='completed', upstream_unknown=False),
                                  dict(turn, canonical=True))
        self.close = self.machine.closeout(self.target, 'closeout', Snapshot(('pending',), '', (), ()))
        self.checkpoint = self.checkpoint_for('close')

    def checkpoint_for(self, kind, package=None):
        return Checkpoint(self.target, self.close, package, self.machine.reconcile(self.target, 'closeout', kind))

    def connect(self, timeout=1):
        return sqlite3.connect(self.db.as_uri() + '?mode=rw', uri=True, isolation_level=None, timeout=timeout)

    def reopen(self, **kwargs):
        repo = SQLiteLifecycleRepository(self.connect, JsonAuthorityReader(self.config), enabled=True)
        return repo, LifecycleFence(repo, enabled=True, **kwargs)

    def config_write(self, provider='api', changed=False):
        swap = self.config.with_suffix('.new')
        swap.write_text(encode({'sessions': [{'id': sid, 'provider': provider} for sid in ('A', 'B')],
                                'active_session': 'B' if changed else 'A'}))
        os.chmod(swap, 0o600)
        swap.replace(self.config)

    def execute(self, statement, parameters=()):
        with closing(self.connect()) as conn:
            return conn.execute(statement, parameters).fetchall()

    def prepare(self, name='checkpoint', **kwargs):
        defaults = dict(expected_revision=0, runtime_message_id=self.mid)
        defaults.update(kwargs)
        return self.fence.prepare(name, digest(name), self.checkpoint, self.binding, **defaults)

    def test_default_disabled_does_not_open_database(self):
        repo = SQLiteLifecycleRepository(lambda: self.fail('database opened'), self.repo.authority, enabled=True)
        fence = LifecycleFence(repo)
        with self.assertRaisesRegex(StorageError, 'disabled'):
            fence.install_fixture_schema()
        with self.assertRaisesRegex(StorageError, 'disabled'):
            fence.generation()

    def test_generation_aba_rejects_identical_final_selection(self):
        self.execute("INSERT INTO web_message_versions VALUES ('B','A','A','edit',?,?,?)", (self.mid,) * 3)
        self.execute("INSERT INTO web_version_selections VALUES ('A','A')")
        old = self.prepare()
        for version in ('B', 'A'):
            self.execute("UPDATE web_version_selections SET version_id=? WHERE root_id='A'", (version,))
        self.assertEqual(self.repo.observe('A', 'A', self.mid, (self.mid,)), old.snapshot.binding)
        self.assertEqual(self.fence.generation(), old.snapshot.canonical_generation + 2)
        self.assertEqual(self.fence.commit(old, self.checkpoint).state, 'rejected')
        self.assertIsNone(self.repo.load('conversation', 'fixture-owner'))

    def test_generation_rolls_back_with_writer_transaction(self):
        old = self.prepare()
        with closing(self.connect()) as conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute('UPDATE messages SET text=? WHERE id=?', ('uncommitted', self.mid))
            self.assertEqual(conn.execute('SELECT value FROM gm02b2_fence_generation').fetchone(),
                             (old.snapshot.canonical_generation + 1,))
            conn.rollback()
        self.assertEqual(self.fence.generation(), old.snapshot.canonical_generation)
        self.assertEqual(self.fence.commit(old, self.checkpoint).state, 'committed')

    def test_generation_persists_after_independent_process_commits(self):
        code = """import sqlite3, sys
with sqlite3.connect(sys.argv[1]) as db:
    db.execute('UPDATE messages SET text=? WHERE id=?', ('writer', int(sys.argv[2])))
"""
        old = self.fence.generation()
        subprocess.run([sys.executable, '-c', code, str(self.db), str(self.mid)], check=True, timeout=10)
        _, reopened = self.reopen()
        self.assertEqual(reopened.generation(), old + 1)

    def test_two_processes_serialize_writer_even_without_same_rlock(self):
        code = """import sqlite3, sys
with sqlite3.connect(sys.argv[1]) as db:
    db.execute('BEGIN IMMEDIATE')
    db.execute('UPDATE messages SET text=? WHERE id=?', ('child', int(sys.argv[2])))
    print('ready', flush=True)
    input()
"""
        initial = self.fence.generation()
        pid = subprocess.Popen([sys.executable, '-u', '-c', code, str(self.db), str(self.mid)],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        with pid:
            try:
                self.assertEqual(pid.stdout.readline().strip(), 'ready')
                with closing(self.connect(timeout=0.01)) as conn:
                    with self.assertRaisesRegex(sqlite3.OperationalError, 'locked'):
                        conn.execute('UPDATE messages SET text=? WHERE id=?', ('parent', self.mid))
                self.assertEqual(self.fence.generation(), initial)
                pid.communicate('\n', timeout=10)
                self.assertEqual(pid.returncode, 0)
            finally:
                if pid.poll() is None:
                    pid.kill()
        self.execute('UPDATE messages SET text=? WHERE id=?', ('parent', self.mid))
        self.assertEqual(self.fence.generation(), initial + 2)

    def test_message_update_invalidates_fence_even_with_same_cursor(self):
        old = self.prepare()
        self.execute('UPDATE messages SET text=? WHERE id=?', ('edited', self.mid))
        self.assertEqual(self.fence.commit(old, self.checkpoint).reason, 'stale canonical generation')

    def test_independent_existing_api_writer_invalidates_fence(self):
        old = self.prepare()
        self.store.route(self.mid, 'queued-no-write')
        self.assertEqual(self.fence.generation(), old.snapshot.canonical_generation)
        self.store.stop('A', self.mid)
        self.assertEqual(self.fence.generation(), old.snapshot.canonical_generation + 1)
        self.assertEqual(self.fence.commit(old, self.checkpoint).state, 'rejected')

    def test_telegram_job_mutations_are_observed_in_same_database(self):
        old = self.prepare()
        self.execute("""INSERT INTO generation_jobs
           (inbound_message_id,canonical_message_id,channel,external_account_id,external_conversation_id,
            api_session,status,created_at,updated_at)
           VALUES (1,?,'telegram','a','c','A','queued','now','now')""", (self.mid,))
        self.assertEqual(self.fence.commit(old, self.checkpoint).reason, 'stale canonical generation')

    def test_second_prepared_fence_rejects_changed_lifecycle_revision(self):
        first, second = self.prepare('first'), self.prepare('second')
        self.assertEqual(self.fence.commit(first, self.checkpoint).committed_revision, 1)
        self.assertEqual(self.fence.commit(second, self.checkpoint).reason, 'stale lifecycle revision')

    def test_json_change_before_commit_rejected(self):
        old = self.prepare()
        self.config_write(changed=True)
        self.assertEqual(self.fence.commit(old, self.checkpoint).reason, 'JSON authority changed')

    def test_json_aba_never_asserts_monotonic_generation(self):
        old = self.prepare()
        self.config_write(changed=True)
        self.config_write(changed=False)
        self.assertEqual(self.repo.authority.observe('A', 'A').sha256, old.snapshot.binding.authority.sha256)
        self.assertIsNone(self.fence.json_writer_generation)
        self.assertFalse(self.fence.cross_store_atomic)
        self.assertEqual(self.fence.commit(old, self.checkpoint).state, 'rejected')

    def test_post_commit_authority_change_keeps_receipt_and_requires_reconciliation(self):
        prepared = self.prepare()

        def change(_):
            self.config_write(changed=True)

        receipt = self.fence.commit(prepared, self.checkpoint, after_commit=change)
        self.assertEqual((receipt.state, receipt.committed_revision), ('reconcile_required', 1))
        self.assertEqual(self.fence.reconcile('checkpoint', digest('checkpoint')), receipt)

    def test_runtime_progress_change_rejects_even_with_same_sql_generation(self):
        progress = FixtureProgress()
        progress.put(f'api-gen-{self.mid}', 'epoch', 1)
        self.repo, self.fence = self.reopen(fixture_progress=progress)
        old = self.prepare()
        progress.put(f'api-gen-{self.mid}', 'epoch', 2)
        self.assertEqual(self.fence.generation(), old.snapshot.canonical_generation)
        self.assertEqual(self.fence.commit(old, self.checkpoint).reason, 'runtime observation changed')

    def test_api_readonly_observation_verifies_local_completion_without_consumed_cursor(self):
        self.store.finish('A', self.mid, status='completed', text='fixture reply')
        last = self.execute('SELECT max(id) FROM messages')[0][0]
        self.binding = self.repo.observe('A', 'A', last, (self.mid, last))
        before = self.fence.generation()
        observed = self.fence.runtime_observation(self.binding, self.mid)
        self.assertEqual((observed.state, observed.completion), ('durable', 'completion_confirmed'))
        self.assertIsNone(observed.consumed_message_cursor)
        self.assertIsNone(observed.consumed_source_cursor)
        self.assertEqual(self.fence.generation(), before)

    def test_consumed_cursor_unavailable_prevents_safe_switch(self):
        package = self.machine.reentry(self.target, 'closeout')
        self.machine.safe_commit_point(self.target, 'closeout', package['version'])
        self.checkpoint = self.checkpoint_for('switch', package)
        with self.assertRaisesRegex(StorageError, 'consumed cursors missing'):
            self.prepare()
        self.assertFalse(self.fence.automatic_switch_ready)

    def test_unbound_codex_is_unsupported_without_api_fallback(self):
        self.config_write(provider='codex')
        self.binding = self.repo.observe('A', 'A', self.mid, (self.mid,))
        observation = self.fence.runtime_observation(self.binding, self.mid)
        self.assertEqual((observation.provider, observation.state, observation.identity),
                         ('codex', 'unsupported', ()))
        with self.assertRaisesRegex(StorageError, 'codex runtime observation unsupported'):
            self.prepare()
        self.assertIsNone(self.fence.reconcile('checkpoint', digest('checkpoint')))

    def test_bound_codex_identity_never_promotes_unknown_completion(self):
        native = self.directory / 'native.db'
        initialize_native(native)
        created = self.execute("""INSERT INTO messages(ts,direction,kind,text,meta)
            VALUES ('now','in','user','native fixture',?) RETURNING id""",
                               (encode({'api_session': 'A', 'channel': 'web', 'source': 'relay'}),))
        self.mid = created[0][0]
        with sqlite3.connect(native) as conn:
            conn.execute("""INSERT INTO codex_sessions
              (api_session,provider,status,model,model_provider,persona_hash,thread_attempt_id,thread_id,cwd,
               created_at,updated_at)
              VALUES ('A','codex','active','synthetic','synthetic',?,'attempt','thread','/fixture','now','now')""",
                         ('a' * 64,))
            conn.execute("""INSERT INTO codex_generation_jobs
             (generation_id,callback_identity,client_message_id,api_session,canonical_message_id,
              input_digest,status,thread_attempt_id,thread_id,cwd,turn_id,created_at,updated_at)
             VALUES ('native','callback','client','A',?,?,'completed','attempt','thread','/fixture',
                     'turn','now','now')""", (self.mid, 'b' * 64))
        self.config_write(provider='codex')
        self.binding = self.repo.observe('A', 'A', self.mid, (self.mid,))
        _, self.fence = self.reopen(codex_connect=lambda: sqlite3.connect(native.as_uri() + '?mode=ro', uri=True))
        rt = self.fence.runtime_observation(self.binding, self.mid)
        self.assertEqual(rt.identity, ('A', 'native', 'client', 'thread', 'turn', 'attempt'))
        self.assertEqual(rt.completion, 'completion_unknown')
        self.assertIsNone(rt.consumed_source_cursor)
        with self.assertRaisesRegex(StorageError, 'codex runtime observation unknown'):
            self.prepare()

    def test_runtime_unknown_after_prepare_does_not_resend(self):
        old = self.prepare()
        self.store.finish('A', self.mid, status='failed', unknown=True)
        self.assertEqual(self.fence.runtime_observation(self.binding, self.mid).dispatch_state,
                         'dispatch_started_unknown')
        first = self.fence.commit(old, self.checkpoint)
        self.assertEqual((first.state, first.dispatch_state), ('rejected', 'dispatch_not_started'))
        self.assertEqual(self.fence.commit(old, self.checkpoint), first)
        self.assertEqual(self.fence.reconcile('checkpoint', digest('checkpoint')), first)

    def test_atomic_state_and_both_receipts_roll_back(self):
        prepared = self.prepare()
        original = self.repo._save_on

        def fail_after_staging(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError('fixture rollback')

        with patch.object(self.repo, '_save_on', fail_after_staging):
            with self.assertRaisesRegex(RuntimeError, 'rollback'):
                self.fence.commit(prepared, self.checkpoint)
        self.assertEqual(self.fence.reconcile('checkpoint', digest('checkpoint')).state, 'prepared')
        self.assertIsNone(self.repo.load('conversation', 'fixture-owner'))
        self.assertIsNone(self.repo.reconcile('conversation', 'fixture-owner', 'gm02b2:checkpoint',
                                              digest('checkpoint')))

    def test_response_loss_then_restart_reconcile_and_no_duplicate_mutation(self):
        prepared = self.prepare()
        self.assertIsInstance(prepared, PreparedFence)

        def lost(_):
            raise EOFError('response lost')

        with self.assertRaises(EOFError):
            self.fence.commit(prepared, self.checkpoint, after_commit=lost)
        self.repo, self.fence = self.reopen()
        recovered = self.fence.reconcile('checkpoint', digest('checkpoint'))
        self.assertEqual((recovered.state, recovered.committed_revision, recovered.safe_to_switch),
                         ('committed', 1, False))
        self.assertEqual(self.prepare(), recovered)
        self.assertEqual(self.fence.commit(prepared, self.checkpoint), recovered)
        self.assertEqual(self.repo.load('conversation', 'fixture-owner').revision, 1)
        with self.assertRaisesRegex(StorageError, 'digest conflict'):
            self.fence.reconcile('checkpoint', digest('different'))

    def test_lost_post_commit_observation_read_only_reconcile_detects_drift(self):
        prepared = self.prepare()

        def lost(_):
            self.config_write(changed=True)
            raise EOFError('response lost')

        with self.assertRaises(EOFError):
            self.fence.commit(prepared, self.checkpoint, after_commit=lost)
        _, self.fence = self.reopen()
        self.assertEqual(self.fence.reconcile('checkpoint', digest('checkpoint')).state, 'reconcile_required')
        self.assertEqual(self.execute("SELECT state FROM gm02b2_fence_operations"), [('committed',)])

    def test_reverse_lock_order_is_rejected_before_opening_sqlite(self):
        with boundary('runtime'), patch.object(self.repo, 'connect', side_effect=AssertionError('opened')):
            with self.assertRaisesRegex(StorageError, 'reverse lifecycle lock order'):
                self.fence.generation()

    def test_write_lock_blocks_runtime_observation_and_process_local_lock_is_scoped(self):
        progress = FixtureProgress()
        with self.fence._tx(write=True):
            with self.assertRaisesRegex(StorageError, 'reverse lifecycle lock order'):
                progress.observe(f'api-gen-{self.mid}')
        observed = self.fence.generation()
        with progress._lock:
            subprocess.run([sys.executable, '-c',
                            "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); "
                            "c.execute('UPDATE messages SET text=text'); c.commit()",
                            str(self.db)], check=True, timeout=10)
        self.assertEqual(self.fence.generation(), observed + 1)

    def test_partial_trigger_set_is_rejected(self):
        self.execute('DROP TRIGGER gm02b2_fence_messages_update')
        with self.assertRaisesRegex(StorageError, 'partial'):
            self.fence.install_fixture_schema()
        with self.assertRaisesRegex(StorageError, 'partial'):
            self.prepare()

    def test_fenced_reentry_checkpoint_does_not_switch_window(self):
        self.assertEqual(self.fence.commit(self.prepare(), self.checkpoint).state, 'committed')
        package = self.machine.reentry(self.target, 'closeout')
        self.checkpoint = self.checkpoint_for('prepare', package)
        prepared = self.prepare('reentry', expected_revision=1)
        result = self.fence.commit(prepared, self.checkpoint)
        self.assertEqual((result.state, result.dispatch_state, result.safe_to_switch),
                         ('committed', 'dispatch_not_started', False))
        self.assertEqual(self.repo.load(self.target.conversation, self.target.owner).checkpoint.package, package)
