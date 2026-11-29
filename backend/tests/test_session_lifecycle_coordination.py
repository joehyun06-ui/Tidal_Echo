"""Isolated multiprocessing and read-only runtime-store proofs for GM-02C."""

from contextlib import closing
from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from backend.api_web_generation import Store
from backend.channel_store import RELAY_TABLE_DDL
from backend.codex_generation_store import initialize as initialize_native
from backend.session_lifecycle import Lifecycle, Snapshot, Target, digest
from backend.session_lifecycle_codec import Checkpoint, StorageError
from backend.session_lifecycle_config_writer import ConfigWriter, WriteRequest
from backend.session_lifecycle_coordination import CommonConfigGate, fcntl, repository_transaction
from backend.session_lifecycle_runtime_store_observation import RuntimeStoreReader
from backend.session_lifecycle_storage import JsonAuthorityReader, SQLiteLifecycleRepository
from backend.web_message_versions import connect as version_connection


WRITER_PROCESS = """
from dataclasses import asdict
import json, os, sys
from pathlib import Path
from backend.session_lifecycle import digest
from backend.session_lifecycle_config_writer import Authority, ConfigWriter, WriteRequest
from backend.session_lifecycle_coordination import CommonConfigGate
from backend.session_lifecycle_codec import StorageError
base, rid, field, value, raw, fault_at, refresh = sys.argv[1:]
gate = CommonConfigGate(base, enabled=True, timeout=3)
writer = ConfigWriter(gate, Path(base) / 'config.json')
if raw == 'hold':
    with gate.hold():
        print('held', flush=True)
        input()
    sys.exit()
raw = json.loads(raw)
head = Authority(raw['generation'], tuple(raw['identity']))
def apply(command, expected):
    req = WriteRequest(command, 'set', 'root', expected, digest([field, value]), 0, 0)
    return writer.write(req, lambda config: {**config, field: value},
                        fault=lambda point: os._exit(77) if point == fault_at else None)
if fault_at == 'race':
    print('ready', flush=True)
    input()
try:
    receipt = apply(rid, head)
except StorageError as exc:
    if str(exc) != 'stale config generation or identity':
        raise
    if refresh == 'refresh':
        receipt = apply(rid + '-new-intent', writer.observe())
    else:
        print('stale', flush=True)
        sys.exit()
print(json.dumps(asdict(receipt)), flush=True)
"""

BYPASS_PROCESS = """
import json, os, sys
from pathlib import Path
path = Path(sys.argv[1])
old = path.read_bytes()
def publish(data):
    stage = path.with_suffix('.outside')
    stage.write_bytes(data)
    stage.chmod(0o600)
    os.replace(stage, path)
publish(json.dumps({**json.loads(old), 'outside': True}).encode())
if sys.argv[2] == 'restore':
    publish(old)
"""


class IsolatedTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        for target in ('socket.socket.connect', 'socket.socket.connect_ex', 'socket.getaddrinfo'):
            self.enterContext(patch(target, side_effect=AssertionError('network denied')))


@unittest.skipUnless(fcntl is not None and os.name == 'posix', 'POSIX gate fixture')
class CoordinationTests(IsolatedTest):
    def setUp(self):
        super().setUp()
        self.config = self.directory / 'config.json'
        self.config.write_text(json.dumps({'sessions': [{'id': 'root', 'provider': 'api'}],
                                           'route_key': 'private-fixture-field'}))
        self.config.chmod(0o600)
        self.writer = self.reopen()
        self.writer.install_fixture()
        self.initial = self.writer.observe()

    def reopen(self, timeout=2):
        return ConfigWriter(CommonConfigGate(self.directory, enabled=True, timeout=timeout), self.config)

    def request(self, rid='one', *, field='x', value='first', expected=None):
        return WriteRequest(rid, 'set', 'root', expected or self.initial, digest([field, value]), 0, 0)

    def write(self, request=None, **kwargs):
        return self.writer.write(request or self.request(), lambda config: {**config, 'x': 'first'}, **kwargs)

    def child(self, *, rid='one', field='x', value='first', point='', refresh='', hold=False):
        body = 'hold' if hold else json.dumps(asdict(self.initial))
        return subprocess.Popen([sys.executable, '-u', '-c', WRITER_PROCESS, str(self.directory),
                                 rid, field, value, body, point, refresh],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def exit_at(self, point):
        with self.child(point=point) as process:
            out, err = process.communicate(timeout=10)
            self.assertEqual(process.returncode, 77, (out, err))

    def run_race(self, same_field):
        children = [self.child(rid=f'op-{index}', field='x' if same_field else f'x{index}',
                               value=str(index), point='race', refresh='' if same_field else 'refresh')
                    for index in range(2)]
        try:
            for process in children:
                self.assertEqual(process.stdout.readline().strip(), 'ready')
            for process in children:
                process.stdin.write('\n')
                process.stdin.flush()
            results = []
            for process in children:
                out, err = process.communicate(timeout=10)
                self.assertEqual(process.returncode, 0, err)
                results.append(out.strip())
            return results
        finally:
            for process in children:
                if process.poll() is None:
                    process.kill()
                process.communicate(timeout=10)

    def bypass(self, restore=False):
        subprocess.run([sys.executable, '-c', BYPASS_PROCESS, str(self.config),
                        'restore' if restore else 'replace'], check=True, timeout=10)

    def test_disabled_does_not_install_or_create(self):
        new_dir = self.directory / 'missing'
        gate = CommonConfigGate(new_dir)
        with self.assertRaisesRegex(StorageError, 'disabled'):
            gate.install_fixture()
        self.assertFalse(new_dir.exists())

    def test_two_processes_write_different_fields_without_losing_update(self):
        results = self.run_race(same_field=False)
        self.assertEqual([json.loads(r)['state'] for r in results], ['committed', 'committed'])
        self.assertEqual(self.writer.observe().generation, 2)
        final = json.loads(self.config.read_text())
        self.assertEqual((final['x0'], final['x1']), ('0', '1'))

    def test_same_field_compare_and_swap_has_one_winner(self):
        results = self.run_race(same_field=True)
        self.assertEqual(results.count('stale'), 1)
        self.assertEqual(self.writer.observe().generation, 1)

    def test_killed_holder_releases_gate_and_timeout_is_bounded(self):
        with self.child(hold=True) as process:
            try:
                self.assertEqual(process.stdout.readline().strip(), 'held')
                with self.assertRaisesRegex(StorageError, 'timed out'):
                    self.reopen(timeout=0.02).observe()
            finally:
                process.kill()
                process.communicate(timeout=10)
        self.assertEqual(self.write().generation, 1)

    def test_fixed_gate_identity_and_private_file(self):
        lock = self.writer.gate.path
        lock.rename(lock.with_suffix('.old'))
        lock.touch(mode=0o600)
        with self.assertRaisesRegex(StorageError, 'lock or authority identity mismatch'):
            self.writer.observe()
        lock.chmod(0o644)
        with self.assertRaisesRegex(StorageError, 'private regular file'):
            self.writer.observe()

    def test_crash_before_intent_leaves_absent_and_old_generation(self):
        self.exit_at('before_intent')
        writer = self.reopen()
        self.assertEqual(writer.recover(self.request()).state, 'absent')
        self.assertEqual(writer.observe(), self.initial)

    def test_crash_before_stage_is_rejected_without_transform_replay(self):
        self.exit_at('before_stage')
        answer = self.reopen().write(self.request(), lambda _: self.fail('transform repeated'))
        self.assertEqual(answer.state, 'rejected')
        self.assertEqual(self.writer.observe(), self.initial)

    def test_crash_after_stage_before_attestation_requires_reconciliation(self):
        self.exit_at('after_stage')
        self.assertEqual(self.reopen().recover(self.request()).state, 'reconcile_required')
        with self.assertRaisesRegex(StorageError, 'unresolved'):
            self.writer.observe()
        self.assertNotIn('x', json.loads(self.config.read_text()))

    def test_crash_after_intent_resumes_exact_stage_without_transform(self):
        self.exit_at('after_intent')
        answer = self.reopen().write(self.request(), lambda _: self.fail('transform repeated'))
        self.assertEqual((answer.state, answer.generation, answer.recovery), ('committed', 1, 'resumed'))

    def test_crash_before_rename_resumes_prepared_stage(self):
        self.exit_at('before_publish')
        self.assertEqual(self.reopen().recover(self.request()).recovery, 'resumed')

    def test_crash_immediately_after_rename_finalizes_without_second_publish(self):
        self.exit_at('after_publish')
        identity = self.config.stat().st_ino
        with patch('backend.session_lifecycle_config_writer.os.replace', side_effect=AssertionError('repeat rename')):
            answer = self.reopen().recover(self.request())
        self.assertEqual((answer.state, answer.generation, answer.recovery), ('committed', 1, 'finalized_published'))
        self.assertEqual(self.config.stat().st_ino, identity)

    def test_crash_before_finalize_checks_published_identity(self):
        self.exit_at('before_finalize')
        self.assertEqual(self.reopen().recover(self.request()).recovery, 'finalized_published')

    def test_lost_success_response_recovers_history_with_one_generation(self):
        self.exit_at('after_finalize')
        writer = self.reopen()
        again = writer.write(self.request(), lambda _: self.fail('duplicate transform'))
        self.assertEqual((again.state, again.generation), ('already_committed', 1))
        self.assertEqual(writer.observe().generation, 1)

    def test_request_digest_conflict_and_stale_generation(self):
        self.write()
        with self.assertRaisesRegex(StorageError, 'request identity or digest conflict'):
            self.writer.recover(self.request(value='different'))
        with self.assertRaisesRegex(StorageError, 'stale config'):
            self.write(self.request('new'))

    def test_generation_increments_on_coordinated_aba(self):
        original = json.loads(self.config.read_text())
        self.write()
        final = self.writer.write(self.request('back', expected=self.writer.observe()), lambda _: original)
        self.assertEqual(final.generation, 2)
        self.assertEqual(json.loads(self.config.read_text()), original)

    def test_stage_content_modified_does_not_publish(self):
        self.exit_at('after_intent')
        stage = self.directory / self.writer._stage_name('one')
        stage.write_text('{"tampered":true}')
        self.assertEqual(self.writer.recover(self.request()).state, 'reconcile_required')
        self.assertNotIn('tampered', self.config.read_text())

    def test_stage_symlink_does_not_publish(self):
        self.exit_at('after_intent')
        stage = self.directory / self.writer._stage_name('one')
        stage.unlink()
        stage.symlink_to(self.config)
        self.assertEqual(self.writer.recover(self.request()).state, 'reconcile_required')
        self.assertNotIn('x', json.loads(self.config.read_text()))

    def test_stage_public_permissions_do_not_publish(self):
        self.exit_at('after_intent')
        (self.directory / self.writer._stage_name('one')).chmod(0o644)
        self.assertEqual(self.writer.recover(self.request()).state, 'reconcile_required')

    def test_journal_stage_path_tamper_is_rejected(self):
        self.exit_at('after_intent')
        with sqlite3.connect(self.writer.metadata) as conn:
            conn.execute("UPDATE gm02c_intent SET stage_name='../config.json'")
        with self.assertRaisesRegex(StorageError, 'invalid stage path'):
            self.writer.recover(self.request())

    def test_intent_contains_no_json_secret(self):
        self.exit_at('after_intent')
        with sqlite3.connect(self.writer.metadata) as conn:
            row = conn.execute("SELECT request,stage_identity FROM gm02c_intent").fetchone()
        self.assertNotIn('private-fixture-field', str(row))
        self.assertEqual(json.loads(row[0])['input_digest'], self.request().input_digest)
        self.assertEqual(len(json.loads(row[1])[-1]), 64)

    def test_external_process_bypasses_lock_and_detected_pre_publish_is_rejected(self):
        def fault(point):
            if point == 'before_publish':
                self.bypass()
        self.assertEqual(self.write(fault=fault).state, 'reconcile_required')
        self.assertTrue(json.loads(self.config.read_text())['outside'])
        self.assertNotIn('x', json.loads(self.config.read_text()))

    def test_external_bypass_after_last_observation_remains_a_race(self):
        def fault(point):
            if point == 'after_finalize':
                self.bypass()
        self.assertEqual(self.write(fault=fault).state, 'committed')
        self.assertTrue(json.loads(self.config.read_text())['outside'])
        self.assertEqual(self.reopen().recover(self.request()).state, 'reconcile_required')
        self.assertFalse(self.writer.cross_store_atomic)

    def test_external_restore_of_same_bytes_is_not_generation_evidence(self):
        before = hashlib.sha256(self.config.read_bytes()).hexdigest()
        with self.writer.gate.hold():
            self.bypass(restore=True)
        self.assertEqual(hashlib.sha256(self.config.read_bytes()).hexdigest(), before)
        with self.assertRaisesRegex(StorageError, 'outside the gate'):
            self.writer.observe()
        self.assertFalse(self.writer.all_writers_integrated)

    def repo_fixture(self):
        relay = self.directory / 'relay.db'
        with closing(version_connection(relay)) as conn:
            conn.execute(RELAY_TABLE_DDL['messages'])
        repo = SQLiteLifecycleRepository(lambda: sqlite3.connect(relay), JsonAuthorityReader(self.config),
                                         enabled=True, config_gate=self.writer)
        repo.install_schema()
        binding = repo.observe('root', 'root', 0, ())
        target = Target('conversation', 'fixture-owner', 'window', 0)
        fixture = Lifecycle.create_fixture(self.directory / 'lifecycle.db', target)
        turn = dict(provider='api', window='window', message='m', generation='api-gen-m', reply='r')
        fixture.fixture_turn(dict(turn, status='completed', upstream_unknown=False), dict(turn, canonical=True))
        close = fixture.closeout(target, 'c', Snapshot((), '', (), ()))
        return repo, binding, Checkpoint(target, close, None, fixture.reconcile(target, 'c', 'close'))

    def test_lifecycle_save_holds_gate_through_post_commit(self):
        repo, binding, checkpoint = self.repo_fixture()

        def verify(point):
            if point in ('after_state', 'after_commit', 'after_post_commit_observation'):
                code = """from backend.session_lifecycle_coordination import CommonConfigGate
from backend.session_lifecycle_codec import StorageError
import sys
try:
    with CommonConfigGate(sys.argv[1], enabled=True, timeout=0).hold():
        raise AssertionError('gate not held')
except StorageError as exc:
    assert str(exc) == 'config gate acquisition timed out'
"""
                subprocess.run([sys.executable, '-c', code, str(self.directory)], check=True, timeout=10)

        result = repo.save(checkpoint, binding, expected_revision=0, request_id='r', request_digest=digest('r'), fault=verify)
        self.assertEqual(result.receipt.revision, 1)
        self.assertEqual(self.writer.observe().generation, 0)

    def test_lifecycle_rollback_does_not_finalize_any_intent(self):
        repo, binding, checkpoint = self.repo_fixture()

        def fail(point):
            if point == 'after_state':
                raise RuntimeError('injected lifecycle failure')

        with self.assertRaisesRegex(RuntimeError, 'injected'):
            repo.save(checkpoint, binding, expected_revision=0, request_id='r', request_digest=digest('r'), fault=fail)
        self.assertIsNone(repo.load('conversation', 'fixture-owner'))
        self.assertEqual(self.writer.recover(self.request()).state, 'absent')
        self.assertEqual(self.writer.observe().generation, 0)

    def test_pending_intent_blocks_repository_and_no_nested_lock(self):
        repo, _, _ = self.repo_fixture()
        self.exit_at('after_intent')
        with self.assertRaisesRegex(StorageError, 'unresolved'):
            repo.load('conversation', 'fixture-owner')
        with repository_transaction():
            with self.assertRaisesRegex(StorageError, 'reverse or nested'):
                self.writer.recover(self.request())
        self.assertEqual(self.writer.recover(self.request()).generation, 1)

    def test_actual_repository_transaction_rejects_reverse_gate_order(self):
        repo, _, _ = self.repo_fixture()
        ungated = SQLiteLifecycleRepository(repo.connect, repo.authority, enabled=True)
        with ungated._tx(write=True):
            with self.assertRaisesRegex(StorageError, 'reverse or nested'):
                self.writer.observe()
            with self.assertRaisesRegex(StorageError, 'reverse or nested'):
                repo.observe('root', 'root', 0, ())

    def test_duplicate_keys_and_nonfinite_output_rejected_before_publication(self):
        before = self.config.read_bytes()
        self.config.write_text('{"dup":0,"dup":1}')
        with self.assertRaisesRegex(StorageError, 'invalid strict JSON'):
            self.writer.observe()
        self.config.write_bytes(before)
        # A fresh installation treats this as a separate fixture authority.
        replacement = self.directory / 'new-fixture'
        replacement.mkdir(mode=0o700)
        config = replacement / 'config.json'
        config.write_bytes(before)
        config.chmod(0o600)
        writer = ConfigWriter(CommonConfigGate(replacement, enabled=True), config)
        writer.install_fixture()
        with self.assertRaisesRegex(StorageError, 'stage unavailable'):
            writer.write(self.request(expected=writer.observe()), lambda _: {'bad': float('nan')})
        self.assertEqual(config.read_bytes(), before)


class RuntimeStoreObservationTests(IsolatedTest):
    def setUp(self):
        super().setUp()
        self.relay = self.directory / 'relay.db'
        self.native = self.directory / 'native.db'
        self.ledger = self.directory / 'ledger.db'
        self.reader = RuntimeStoreReader(enabled=True, relay=self.relay, native=self.native, ledger=self.ledger)

    def managed_job(self, *, unknown=False):
        with sqlite3.connect(self.relay) as conn:
            conn.execute(RELAY_TABLE_DDL['messages'])
        store = Store(self.relay)
        store.initialize()
        mid = store.accept('api', 'synthetic', {'api_session': 'api', 'channel': 'web', 'source': 'relay'})['id']
        store.finish('api', mid, status='failed' if unknown else 'completed',
                     unknown=unknown, text='' if unknown else 'fixture reply')
        return mid

    def native_job(self, status='completed'):
        initialize_native(self.native)
        with sqlite3.connect(self.native) as conn:
            conn.execute("""INSERT INTO codex_sessions
               (api_session,provider,status,model,model_provider,persona_hash,thread_attempt_id,thread_id,cwd,
                created_at,updated_at)
               VALUES ('native','codex','active','fixture','fixture',?,'attempt','thread','/fixture','now','now')""",
                         ('a' * 64,))
            conn.execute("""INSERT INTO codex_generation_jobs
              (generation_id,callback_identity,client_message_id,api_session,canonical_message_id,input_digest,
               status,thread_attempt_id,thread_id,turn_id,cwd,created_at,updated_at)
              VALUES ('job','callback','client','native',1,?,?, 'attempt','thread','turn','/fixture','now','now')""",
                         ('b' * 64, status))
            conn.execute("""CREATE TABLE web_codex_compactions (
               request_id TEXT PRIMARY KEY,session_id TEXT,thread_id TEXT,status TEXT,turn_id TEXT,item_done INT)""")
            conn.execute("INSERT INTO web_codex_compactions VALUES ('compact','native','thread','unknown','turn',0)")

    def stable_state(self, path):
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as conn:
            return (hashlib.sha256(path.read_bytes()).hexdigest(),
                    conn.execute('PRAGMA schema_version').fetchone(), tuple(conn.iterdump()))

    def test_no_runtime_databases_created_when_missing(self):
        self.assertEqual(self.reader.observe_api('api', 1, continuation='req').job.confidence, 'unavailable')
        self.assertEqual(self.reader.observe_codex('native', 1, compaction='compact').job.confidence, 'unavailable')
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_missing_runtime_tables_do_not_initialize_schema(self):
        with sqlite3.connect(self.relay) as conn:
            conn.execute('CREATE TABLE unrelated (id INTEGER)')
        before = self.stable_state(self.relay)
        self.assertEqual(self.reader.observe_api('api', 1).job.confidence, 'unavailable')
        self.assertEqual(self.stable_state(self.relay), before)

    def test_durable_api_terminal_is_local_only_and_data_is_unchanged(self):
        mid = self.managed_job()
        before = self.stable_state(self.relay)
        found = self.reader.observe_api('api', mid)
        self.assertEqual(found.job.confidence, 'confirmed_durable_evidence')
        self.assertTrue(found.local_task_terminal)
        self.assertFalse(found.upstream_unknown)
        self.assertIsNone(found.provider_completion_receipt)
        self.assertIsNone(found.runtime_window_id)
        self.assertIsNone(found.context_epoch)
        self.assertEqual(found.switch_decision, 'denied_consumption_unavailable')
        self.assertEqual(self.stable_state(self.relay), before)

    def test_api_upstream_unknown_is_preserved(self):
        found = self.reader.observe_api('api', self.managed_job(unknown=True))
        self.assertEqual(dict(found.job.values)['status'], 'failed')
        self.assertTrue(found.upstream_unknown)
        self.assertTrue(found.local_task_terminal)
        self.assertEqual(found.provider_completion, 'unknown')

    def test_codex_binding_compaction_and_terminal_do_not_confirm_completion(self):
        self.native_job()
        before = self.stable_state(self.native)
        found = self.reader.observe_codex('native', 1, compaction='compact')
        self.assertEqual(found.thread_turn_binding.confidence, 'partial_evidence')
        self.assertEqual(dict(found.thread_turn_binding.values)['turn_id'], 'turn')
        self.assertEqual(dict(found.compaction.values)['status'], 'unknown')
        self.assertTrue(found.local_task_terminal)
        self.assertEqual(found.provider_completion, 'unknown')
        self.assertIsNone(found.handoff_success)
        self.assertIsNone(found.consumed_message_cursor)
        self.assertIsNone(found.consumed_source_cursor)
        self.assertEqual(found.switch_decision, 'denied_consumption_unavailable')
        self.assertEqual(self.stable_state(self.native), before)

    def test_codex_dispatch_uncertain_and_no_api_fallback(self):
        self.native_job('dispatch_uncertain')
        found = self.reader.observe_codex('native', 1)
        self.assertTrue(found.dispatch_uncertain)
        self.assertFalse(found.local_task_terminal)
        self.assertIsNone(found.upstream_unknown)
        self.assertEqual(self.reader.observe_api('native', 1).job.confidence, 'unavailable')

    def test_continuation_receipts_are_mode_and_session_scoped_readonly(self):
        mid = self.managed_job()
        with sqlite3.connect(self.ledger) as conn:
            conn.execute("""CREATE TABLE usage_ledger_continuations (request_id TEXT PRIMARY KEY,
                source_id TEXT,target_id TEXT,mode TEXT,digest TEXT,key_id TEXT,created_at TEXT,
                input_id INTEGER,received_at TEXT,reply_id INTEGER,ended_at TEXT,result TEXT)""")
            conn.execute("""CREATE TABLE usage_ledger_continuation_creations (request_id TEXT PRIMARY KEY,
                source_id TEXT,version_id TEXT,target_id TEXT,mode TEXT,digest TEXT,key_id TEXT,
                phase TEXT,created_at TEXT)""")
            conn.execute("""INSERT INTO usage_ledger_continuations VALUES
                   ('request','old','api','api','digest','key','now',?,'now',2,'now','completed')""", (mid,))
            conn.execute("""INSERT INTO usage_ledger_continuation_creations VALUES
                   ('request','old','old','api','api','digest','key','ready','now')""")
        before = self.stable_state(self.ledger)
        found = self.reader.observe_api('api', mid, continuation='request')
        self.assertEqual(found.continuation.confidence, 'partial_evidence')
        self.assertEqual(dict(found.continuation.values)['result'], 'completed')
        self.assertEqual(dict(found.continuation_creation.values)['phase'], 'ready')
        self.assertEqual(self.reader.observe_codex('api', mid, continuation='request').continuation.confidence,
                         'unknown')
        self.assertEqual(self.stable_state(self.ledger), before)

    def test_wal_reads_uncheckpointed_job_using_query_only_without_mutating_rows(self):
        mid = self.managed_job()
        with closing(sqlite3.connect(self.relay, isolation_level=None)) as conn:
            self.assertEqual(conn.execute('PRAGMA journal_mode=WAL').fetchone()[0], 'wal')
            conn.execute('PRAGMA wal_autocheckpoint=0')
            conn.execute('UPDATE api_web_generations SET upstream_unknown=1')
            wal = self.relay.with_name(self.relay.name + '-wal')
            before = self.stable_state(self.relay), wal.read_bytes()

            from backend.session_lifecycle_runtime_store_observation import connect_read_only
            def verify_open(*args, **kwargs):
                opened = connect_read_only(*args, **kwargs)
                self.assertEqual(opened.execute('PRAGMA query_only').fetchone()[0], 1)
                with self.assertRaises(sqlite3.OperationalError):
                    opened.execute("UPDATE api_web_generations SET status='failed'")
                return opened

            with patch('backend.session_lifecycle_runtime_store_observation.connect_read_only', side_effect=verify_open):
                self.assertTrue(self.reader.observe_api('api', mid).upstream_unknown)
            self.assertEqual((self.stable_state(self.relay), wal.read_bytes()), before)

    def test_observing_old_queued_row_never_expires_or_requeues_it(self):
        mid = self.managed_job()
        with sqlite3.connect(self.relay) as conn:
            conn.execute("UPDATE api_web_generations SET status='queued',created_at=1")
        before = self.stable_state(self.relay)
        found = self.reader.observe_api('api', mid)
        self.assertEqual(dict(found.job.values)['status'], 'queued')
        self.assertFalse(found.local_task_terminal)
        self.assertEqual(self.stable_state(self.relay), before)
