"""File-backed non-production tests using GM-02A outputs and the relay schema."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch

from backend.channel_store import RELAY_TABLE_DDL
from backend.session_lifecycle import Denied, Lifecycle, Snapshot, SourceRef, Target, digest, encode
from backend.session_lifecycle_codec import (
    MAX_PAYLOAD, Checkpoint, StorageError, decode_checkpoint, decode_snapshot, decode_source_ref,
    encode_checkpoint, encode_snapshot, encode_source_ref,
)
from backend.session_lifecycle_storage import CONFIG_LIMIT, JsonAuthorityReader, SQLiteLifecycleRepository
from backend.web_message_versions import connect as version_connection


class SimulatedCrash(RuntimeError):
    pass


class LifecycleStorageTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        for name in ('connect', 'connect_ex'):
            self.enterContext(patch.object(socket.socket, name, side_effect=AssertionError('network')))
        self.enterContext(patch.object(socket, 'getaddrinfo', side_effect=AssertionError('DNS')))
        directory = Path(directory.name)
        self.path = directory / 'relay.db'
        self.config = directory / 'authority.json'
        self.fixture_path = directory / 'machine.db'
        self.config_data = {'sessions': [{'id': sid, 'provider': 'api'} for sid in ('root', 'alt', 'other')],
                            'active_session': 'root',
                            'main_chain': [{'key': 'synthetic-redaction-marker'}]}
        self.set_config()
        with closing(version_connection(self.path)) as db:
            db.execute(RELAY_TABLE_DDL['messages'])
        self.target = Target('logical-chat', 'trusted-fixture-owner', 'synthetic-window', 0)
        self.snapshot = Snapshot(('pending',), 'active', ('anchor',), ('derived summary',))
        self.machine = Lifecycle.create_fixture(self.fixture_path, self.target)
        generation = dict(provider='api', window=self.target.window, message='m1',
                          generation='api-gen-m1', reply='r1')
        self.machine.fixture_turn(dict(generation, status='completed', upstream_unknown=False),
                                  dict(generation, canonical=True))
        self.repo = self.repository()
        self.repo.install_schema()
        self.first = self.message('root')
        self.last = self.message('root')
        self.binding = self.repo.observe('root', 'root', self.last, (self.first, self.last))

    def connect(self, timeout=2):
        return sqlite3.connect(self.path.as_uri() + '?mode=rw', uri=True,
                               isolation_level=None, timeout=timeout)

    def repository(self):
        return SQLiteLifecycleRepository(self.connect, JsonAuthorityReader(self.config), enabled=True)

    def sql(self, sql, args=()):
        with closing(self.connect()) as db:
            return db.execute(sql, args).fetchall()

    def message(self, scope):
        return self.sql("""INSERT INTO messages(ts,direction,kind,text,meta)
                           VALUES ('now','in','user','synthetic',?) RETURNING id""",
                        (json.dumps({'api_session': scope}),))[0][0]

    def set_config(self, content=None):
        path = self.config.with_suffix('.new')
        path.write_bytes(encode(self.config_data).encode() if content is None else content)
        os.chmod(path, 0o600)
        path.replace(self.config)

    def change_authority(self):
        self.config_data['active_session'] = 'other'
        self.set_config()

    def select(self, version):
        self.sql('INSERT OR REPLACE INTO web_version_selections VALUES (?,?)', ('root', version))

    def alternative(self):
        self.sql('INSERT INTO web_message_versions VALUES (?,?,?,?,?,?,?)',
                 ('alt', 'root', 'root', 'edit', self.first, self.first, self.first))
        self.select('alt')
        msg = self.message('alt')
        return self.repo.observe('root', 'alt', msg, (msg,))

    def closeout(self, *, fault=None):
        close = self.machine.closeout(self.target, 'closeout-1', self.snapshot,
                                      **({'fault': fault} if fault else {}))
        return self.checkpoint('close', close)

    def checkpoint(self, kind, closeout=None, package=None):
        return Checkpoint(self.target, closeout, package,
                          self.machine.reconcile(self.target, 'closeout-1', kind))

    def save(self, checkpoint=None, *, revision=0, request='store-1', binding=None, **kwargs):
        return self.repo.save(checkpoint or self.closeout(), binding or self.binding,
                              expected_revision=revision, request_id=request,
                              request_digest=kwargs.pop('request_digest', digest(request)), **kwargs)

    def load(self):
        return self.repo.load(self.target.conversation, self.target.owner)

    def reconcile(self, request='store-1'):
        return self.repo.reconcile(self.target.conversation, self.target.owner, request, digest(request))

    def test_strict_dataclass_round_trip(self):
        self.assertEqual(decode_snapshot(encode_snapshot(self.snapshot)), self.snapshot)
        self.assertIsInstance(decode_snapshot(encode_snapshot(self.snapshot)).pending, tuple)
        ref = SourceRef(1, 'source-event', 2, '0' * 64)
        self.assertEqual(decode_source_ref(encode_source_ref(ref)), ref)
        checkpoint = self.closeout()
        self.assertEqual(decode_checkpoint(encode_checkpoint(checkpoint)), checkpoint)

    def test_round_trip_real_close_prepare_delta_final_and_pending(self):
        close = self.closeout()
        self.assertEqual(self.save(close).receipt.revision, 1)
        package = self.machine.reentry(self.target, 'closeout-1')
        prepared = self.checkpoint('prepare', close.closeout, package)
        self.save(prepared, revision=1, request='prepare-store')
        first = SourceRef(1, 'g3-fixture-1', 1, 'a' * 64)
        second = SourceRef(2, 'g3-fixture-2', 2, 'b' * 64)
        for ref in (first, second):
            self.machine.fixture_source(ref, owner=self.target.owner)
        with self.assertRaises(Denied):
            self.machine.reentry_delta(self.target, 'closeout-1', [second])
        package = self.machine.reentry_delta(self.target, 'closeout-1', [first, second])
        self.save(self.checkpoint('prepare', close.closeout, package), revision=2, request='delta-store')
        receipt = self.machine.safe_commit_point(self.target, 'closeout-1', package['version'])
        final = self.checkpoint('switch', close.closeout, package)
        self.save(final, revision=3, request='final-store')
        self.repo = self.repository()
        stored = self.load()
        self.assertEqual(stored.checkpoint, final)
        self.assertEqual(stored.checkpoint.operation['final_receipt'], receipt)
        self.assertEqual(stored.checkpoint.package['pending'], ['pending'])
        self.assertEqual(stored.checkpoint.package['source_refs'], [asdict(first), asdict(second)])
        self.assertEqual(self.reconcile('final-store').receipt.revision, 4)

    def test_unknown_phase_preserved_after_restart(self):
        def fail(where):
            if where == 'dispatch':
                raise SimulatedCrash()
        with self.assertRaises(SimulatedCrash):
            self.closeout(fault=fail)
        state = self.checkpoint('close')
        self.save(state)
        self.repo = self.repository()
        observed = self.load().checkpoint.operation
        self.assertEqual(observed['phase'], 'UNKNOWN_POST_BOUNDARY')
        self.assertTrue(observed['reconcile_only'])
        self.assertIsNone(observed['final_receipt'])
        with self.assertRaises(Denied):
            self.closeout()

    def test_pre_boundary_failure_preserved_then_completed_with_fixed_candidate(self):
        def fail(where):
            if where == 'pre_boundary':
                raise SimulatedCrash()
        with self.assertRaises(SimulatedCrash):
            self.closeout(fault=fail)
        old = self.checkpoint('close')
        self.save(old)
        self.assertEqual(self.load().checkpoint.operation['phase'], 'FAILED_PRE_BOUNDARY')
        completed = self.closeout()
        self.assertEqual(old.operation['candidate'], completed.operation['candidate'])
        self.save(completed, revision=1, request='observed-completed')
        self.assertEqual(self.load().checkpoint, completed)

    def test_state_without_receipt_rolls_back(self):
        def fail(where):
            if where == 'after_state':
                raise SimulatedCrash()
        with self.assertRaises(SimulatedCrash):
            self.save(fault=fail)
        self.assertIsNone(self.load())
        self.assertIsNone(self.reconcile())

    def test_pre_boundary_switch_rollback_allows_updated_package_for_same_candidate(self):
        close = self.closeout()
        self.save(close)
        package = self.machine.reentry(self.target, 'closeout-1')
        self.save(self.checkpoint('prepare', close.closeout, package), revision=1, request='prepared')

        def fail(where):
            if where == 'final_insert':
                raise SimulatedCrash()

        with self.assertRaises(SimulatedCrash):
            self.machine.safe_commit_point(self.target, 'closeout-1', package['version'], fault=fail)
        failed = self.checkpoint('switch', close.closeout, package)
        self.assertEqual(failed.operation['phase'], 'FAILED_PRE_BOUNDARY')
        self.assertIsNone(failed.operation['final_receipt'])
        self.save(failed, revision=2, request='failed-switch')

        self.repo = self.repository()
        ref = SourceRef(1, 'fixture-after-rollback', 1, 'a' * 64)
        self.machine.fixture_source(ref, owner=self.target.owner)
        refreshed = self.machine.reentry_delta(self.target, 'closeout-1', [ref])
        prepared = self.checkpoint('prepare', close.closeout, refreshed)
        self.save(prepared, revision=3, request='refreshed')
        self.assertEqual(refreshed['candidate'], package['candidate'])
        self.assertNotEqual(refreshed['version'], package['version'])
        receipt = self.machine.safe_commit_point(self.target, 'closeout-1', refreshed['version'])
        self.save(self.checkpoint('switch', close.closeout, refreshed), revision=4, request='final')
        self.assertEqual(self.load().checkpoint.operation['final_receipt'], receipt)

    def test_subprocess_exit_after_commit_reconcile_and_read_back(self):
        code = """
import os, sqlite3, sys
from pathlib import Path
from backend.session_lifecycle import Lifecycle, Snapshot, Target, digest
from backend.session_lifecycle_codec import Checkpoint
from backend.session_lifecycle_storage import JsonAuthorityReader, SQLiteLifecycleRepository
path, config, machine_path, first, last = sys.argv[1:]
factory = lambda: sqlite3.connect(Path(path).as_uri() + '?mode=rw', uri=True, isolation_level=None)
repo = SQLiteLifecycleRepository(factory, JsonAuthorityReader(config), enabled=True)
binding = repo.observe('root', 'root', int(last), (int(first), int(last)))
target = Target('logical-chat', 'trusted-fixture-owner', 'synthetic-window', 0)
machine = Lifecycle(machine_path)
closeout = machine.closeout(target, 'closeout-1', Snapshot(('pending',), 'active', ('anchor',), ('derived summary',)))
repo.save(Checkpoint(target, closeout, None, machine.reconcile(target, 'closeout-1', 'close')),
          binding, expected_revision=0, request_id='store-1', request_digest=digest('store-1'),
          fault=lambda where: os._exit(73) if where == 'after_commit' else None)
"""
        run = subprocess.run([sys.executable, '-c', code, str(self.path), str(self.config),
                              str(self.fixture_path), str(self.first), str(self.last)], timeout=15)
        self.assertEqual(run.returncode, 73)
        self.repo = self.repository()
        state = self.load()
        receipt = self.reconcile().receipt
        self.assertEqual(state.checkpoint.closeout['pending'], ['pending'])
        self.assertEqual(receipt.revision, state.revision)
        self.assertEqual(self.save(state.checkpoint).receipt, receipt)
        self.assertEqual(self.load().revision, 1)

    def test_duplicate_returns_original_without_write(self):
        saved = self.save()
        repeat = self.save(fault=lambda where: self.fail(where))
        self.assertEqual(saved, repeat)
        self.assertEqual(self.load().revision, 1)
        self.assertEqual(self.sql('SELECT count(*) FROM gm02b_lifecycle_receipts'), [(1,)])

    def test_duplicate_digest_conflict(self):
        self.save()
        with self.assertRaisesRegex(StorageError, 'request digest conflict'):
            self.save(request_digest='f' * 64)

    def test_duplicate_mutation_conflict(self):
        self.save()
        with self.assertRaisesRegex(StorageError, 'request digest conflict'):
            self.save(revision=1)

    def test_stale_expected_revision(self):
        self.save()
        with self.assertRaisesRegex(StorageError, 'stale lifecycle revision'):
            self.save(request='new-request')

    def test_wrong_owner_rejected(self):
        self.save()
        with self.assertRaisesRegex(StorageError, 'owner mismatch'):
            self.repo.load(self.target.conversation, 'another-owner')
        with self.assertRaisesRegex(StorageError, 'receipt identity'):
            self.repo.reconcile(self.target.conversation, 'another-owner', 'store-1', digest('store-1'))

    def test_selection_changed_between_observe_and_save(self):
        self.alternative()
        with self.assertRaisesRegex(StorageError, 'stale selected version'):
            self.save()
        self.assertIsNone(self.load())

    def test_load_rejects_changed_selection(self):
        self.save()
        self.alternative()
        with self.assertRaisesRegex(StorageError, 'stale selected version'):
            self.load()
        self.assertEqual(self.reconcile().status, 'committed_authority_changed_reconcile_required')

    def test_selection_aba_is_not_detectable(self):
        self.alternative()
        self.select('root')
        # No monotonic selection revision exists. Both observed endpoints are A.
        self.assertEqual(self.repo.observe('root', 'root', self.last, (self.first, self.last)), self.binding)
        self.assertEqual(self.save().status, 'committed')

    def test_changed_edge_rejected_even_with_same_root_and_selection(self):
        selected = self.alternative()
        self.sql("UPDATE web_message_versions SET mode='regenerate' WHERE version_id='alt'")
        with self.assertRaisesRegex(StorageError, 'version edge changed'):
            self.save(binding=selected)

    def test_wrong_root_and_missing_version_edge(self):
        selected = self.alternative()
        self.sql("UPDATE web_message_versions SET root_id='other' WHERE version_id='alt'")
        with self.assertRaisesRegex(StorageError, 'invalid version edge'):
            self.save(binding=selected)
        self.sql("DELETE FROM web_message_versions WHERE version_id='alt'")
        with self.assertRaisesRegex(StorageError, 'invalid version edge'):
            self.save(binding=selected)

    def test_deleted_non_cursor_message(self):
        self.sql('DELETE FROM messages WHERE id=?', (self.first,))
        with self.assertRaisesRegex(StorageError, 'canonical message reference changed'):
            self.save()

    def test_other_conversation_message_and_redaction(self):
        self.sql('UPDATE messages SET meta=? WHERE id=?',
                 (json.dumps({'api_session': 'other'}), self.first))
        with self.assertRaisesRegex(StorageError, 'canonical message reference changed'):
            self.save()
        self.sql('UPDATE messages SET meta=?,kind=? WHERE id=?',
                 (json.dumps({'api_session': 'root'}), 'redacted', self.first))
        with self.assertRaisesRegex(StorageError, 'canonical message reference changed'):
            self.save()

    def test_cursor_ahead_behind_and_inconsistent(self):
        cases = ((self.last + 1, (self.first, self.last + 1)),
                 (self.first, (self.first,)), (self.last, (self.first,)),
                 (self.last, (self.last, self.last)), (self.last, (True, self.last)))
        for cursor, refs in cases:
            with self.subTest(cursor=cursor, refs=refs), self.assertRaises(StorageError):
                self.repo.observe('root', 'root', cursor, refs)

    def test_cursor_advanced_by_an_independent_writer(self):
        self.message('root')
        with self.assertRaisesRegex(StorageError, 'stale message cursor'):
            self.save()

    def test_detectable_precommit_json_drift_rolls_back(self):
        def drift(where):
            if where == 'before_final_observation':
                self.change_authority()
        with self.assertRaisesRegex(StorageError, 'JSON authority changed'):
            self.save(fault=drift)
        self.assertIsNone(self.load())
        self.assertIsNone(self.reconcile())

    def test_postcommit_json_drift_is_explicit_and_reconcile_only(self):
        def drift(where):
            if where == 'after_commit':
                self.change_authority()
        result = self.save(fault=drift)
        self.assertEqual(result.status, 'committed_authority_changed_reconcile_required')
        self.assertEqual(self.reconcile(), result)
        self.assertEqual(self.save(fault=lambda where: self.fail(where)), result)
        with self.assertRaisesRegex(StorageError, 'JSON authority changed'):
            self.load()

    def test_json_without_common_fence_after_last_observation(self):
        def drift(where):
            if where == 'after_post_commit_observation':
                self.change_authority()
        self.assertEqual(self.save(fault=drift).status, 'committed')
        self.assertEqual(self.reconcile().status, 'committed_authority_changed_reconcile_required')
        self.assertFalse(self.repo.cross_store_atomic)

    def test_json_replaced_after_precommit_observation_detected_after_commit(self):
        def drift(where):
            if where == 'after_final_observation':
                self.change_authority()
        self.assertEqual(self.save(fault=drift).status, 'committed_authority_changed_reconcile_required')
        self.assertEqual(self.reconcile().receipt.revision, 1)

    def test_missing_provider_and_deleted_session_are_denied(self):
        self.config_data['sessions'][0].pop('provider')
        self.set_config()
        reader = self.repo.authority
        with self.assertRaisesRegex(StorageError, 'provider missing'):
            reader.observe('root', 'root')
        self.config_data['sessions'].pop(0)
        self.config_data['deleted_sessions'] = [
            {'id': 'root', 'provider': 'api', 'deleted_at': 'now'},
        ]
        self.set_config()
        with self.assertRaisesRegex(StorageError, 'missing or deleted'):
            reader.observe('root', 'root')

    def test_config_rejects_bad_duplicate_nonfinite_and_oversize_json(self):
        for raw in (b'bad', b'{"sessions":[],"sessions":[]}', b'{"other":NaN}',
                    b'{"other":1e1000}', b'x' * (CONFIG_LIMIT + 1)):
            with self.subTest(raw=raw[:50]):
                self.set_config(raw)
                with self.assertRaises(StorageError):
                    self.repo.authority.observe('root', 'root')

    @unittest.skipUnless(os.name == 'posix', 'POSIX permission and symlink semantics')
    def test_config_rejects_public_symlink_and_directory(self):
        os.chmod(self.config, 0o644)
        with self.assertRaisesRegex(StorageError, 'not private'):
            self.repo.authority.observe('root', 'root')
        old = self.config.with_suffix('.old')
        self.config.rename(old)
        os.chmod(old, 0o600)
        self.config.symlink_to(old)
        with self.assertRaises(StorageError):
            self.repo.authority.observe('root', 'root')
        self.config.unlink()
        self.config.mkdir()
        with self.assertRaises(StorageError):
            self.repo.authority.observe('root', 'root')

    def test_snapshot_never_projects_secrets(self):
        token = self.repo.authority.observe('root', 'root')
        self.assertEqual(set(asdict(token)), {'root', 'selected', 'provider', 'identity', 'sha256'})
        self.assertNotIn('synthetic-redaction-marker', repr(token))
        self.save()
        self.assertNotIn(b'synthetic-redaction-marker', self.sql(
            'SELECT binding FROM gm02b_lifecycle_state')[0][0])

    def test_bad_codec_values_fail_closed(self):
        base = json.loads(encode_checkpoint(self.closeout()))
        invalid = []
        for key, value in (('codec_version', 99), ('kind', 'receipt')):
            invalid.append(encode(base | {key: value}).encode())
        for key, value in (('phase', 'maybe'), ('crossed', True),
                           ('reconcile_only', 0), ('kind', 'send'), ('unexpected', None)):
            body = base['value'] | {'operation': base['value']['operation'] | {key: value}}
            invalid.append(encode(base | {'value': body}).encode())
        bad_target = base['value']['target'] | {'epoch': False}
        invalid.append(encode(base | {'value': base['value'] | {'target': bad_target}}).encode())
        invalid.extend([b'{"codec_version":1,"codec_version":1}', b'{"value":Infinity}',
                        b'x' * (MAX_PAYLOAD + 1)])
        for raw in invalid:
            with self.subTest(raw=raw[:65]), self.assertRaises(StorageError):
                decode_checkpoint(raw)

    def test_sql_bounds_and_corruption_fail_closed(self):
        self.save()
        binding, original = self.sql('SELECT binding,checkpoint FROM gm02b_lifecycle_state')[0]
        for bad in (b'x' * (MAX_PAYLOAD + 1), 'text instead of blob',
                    original.replace(b'"codec_version":1', b'"codec_version":2'), b'{'):
            raw = bad.encode() if isinstance(bad, str) else bad
            checksum = hashlib.sha256(binding + b'\0' + raw).hexdigest()
            self.sql('UPDATE gm02b_lifecycle_state SET checkpoint=?,checksum=?', (bad, checksum))
            with self.subTest(size=len(bad)), self.assertRaises(StorageError):
                self.load()

    def test_unbound_or_corrupt_state_receipt_rejected(self):
        self.save()
        self.sql('DELETE FROM gm02b_lifecycle_receipts')
        with self.assertRaisesRegex(StorageError, 'missing state receipt'):
            self.load()

    def test_invalid_source_reference_phase_and_digest(self):
        self.machine.closeout(self.target, 'closeout-1', self.snapshot)
        close = self.closeout()
        package = self.machine.reentry(self.target, 'closeout-1')
        invalid = dict(package, source_refs=[{'cursor': True, 'event': 'a', 'revision': 1,
                                             'sha256': '0' * 64}], source_cursor=1)
        invalid['version'] = digest({k: v for k, v in invalid.items() if k != 'version'})
        with self.assertRaises(StorageError):
            encode_checkpoint(self.checkpoint('prepare', close.closeout, invalid))

    def test_empty_install_idempotent_and_rollback_only_owned(self):
        self.repo.install_schema()
        self.repo.rollback_empty_schema()
        self.repo.rollback_empty_schema()
        with self.assertRaisesRegex(StorageError, 'partial or foreign lifecycle schema'):
            self.load()
        self.assertEqual(self.sql('SELECT count(*) FROM messages'), [(2,)])
        self.repo.install_schema()
        self.assertIsNone(self.load())

    def test_reject_partial_foreign_and_unknown_schema(self):
        self.sql('UPDATE gm02b_lifecycle_meta SET version=99')
        with self.assertRaisesRegex(StorageError, 'unknown lifecycle schema version'):
            self.repo.install_schema()
        self.sql('UPDATE gm02b_lifecycle_meta SET version=1')
        self.sql('CREATE INDEX external_index ON gm02b_lifecycle_state(revision)')
        with self.assertRaisesRegex(StorageError, 'partial or foreign lifecycle schema'):
            self.repo.rollback_empty_schema()
        self.sql('DROP INDEX external_index')
        self.sql('DROP TABLE gm02b_lifecycle_receipts')
        with self.assertRaisesRegex(StorageError, 'partial or foreign lifecycle schema'):
            self.repo.install_schema()

    def test_empty_candidate_schema_does_not_repair_missing_canonical_tables(self):
        self.repo.rollback_empty_schema()
        self.sql('DROP TABLE web_version_selections')
        with self.assertRaisesRegex(StorageError, 'canonical schema unavailable'):
            self.repo.install_schema()
        self.assertEqual(self.sql("SELECT name FROM sqlite_schema WHERE name LIKE 'gm02b_lifecycle_%'"), [])

    def test_refuses_to_drop_non_empty_schema(self):
        self.save()
        with self.assertRaisesRegex(StorageError, 'schema is not empty'):
            self.repo.rollback_empty_schema()
        self.assertEqual(self.load().revision, 1)

    def test_disabled_repository_never_opens_connection(self):
        unconfigured = SQLiteLifecycleRepository(lambda: self.fail('opened DB'), self.repo.authority)
        for call in (unconfigured.install_schema, unconfigured.rollback_empty_schema,
                     lambda: unconfigured.load('conversation', 'owner'),
                     lambda: unconfigured.observe('root', 'root', 0, ()),
                     lambda: unconfigured.save(None, None, expected_revision=0, request_id='x',
                                               request_digest='b' * 64)):
            with self.subTest(call=call), self.assertRaisesRegex(StorageError, 'disabled'):
                call()

    def test_independent_canonical_writer_blocked_inside_commit_transaction(self):
        def probe(where):
            if where == 'after_state':
                with closing(self.connect(timeout=0.01)) as writer:
                    with self.assertRaisesRegex(sqlite3.OperationalError, 'locked'):
                        writer.execute("UPDATE messages SET text='blocked' WHERE id=?", (self.last,))
        self.assertEqual(self.save(fault=probe).status, 'committed')
        self.sql("UPDATE messages SET text='after commit' WHERE id=?", (self.last,))
        self.assertEqual(self.sql('SELECT text FROM messages WHERE id=?', (self.last,)), [('after commit',)])

    def test_concurrent_requests_with_same_revision_only_commit_once(self):
        checkpoint = self.closeout()
        gate = threading.Barrier(2)
        outcomes = []

        def worker(request):
            gate.wait(5)
            try:
                outcomes.append(self.save(checkpoint, request=request).status)
            except StorageError as exc:
                outcomes.append(str(exc))

        threads = [threading.Thread(target=worker, args=(str(index),)) for index in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
            self.assertFalse(thread.is_alive())
        self.assertCountEqual(outcomes, ['committed', 'stale lifecycle revision'])
        self.assertEqual(self.sql('SELECT count(*) FROM gm02b_lifecycle_receipts'), [(1,)])


if __name__ == '__main__':
    unittest.main()
