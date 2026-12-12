"""Offline qualification with real WAL databases and temporary operator mailboxes."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import sqlite3
import stat
from tempfile import TemporaryDirectory
from threading import Barrier, Event
import time
import unittest
from unittest.mock import patch

from backend.tests.test_usage_ledger import record
from backend import usage_ledger_snapshot_hook as snapshot_hook
from backend.usage_ledger import Ledger, LedgerError
from backend.usage_ledger_snapshot_hook import SnapshotHook, snapshot_from_connection
from backend.usage_ledger_storage import maintain

MODULE = 'backend.usage_ledger_snapshot_hook'
REQUEST_ID = '12' * 16


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode('ascii')).hexdigest()


def baseline(conn):
    schema = conn.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name,tbl_name"
    ).fetchall()
    tables = [row[1] for row in schema if row[0] == 'table' and not row[1].startswith('sqlite_')]
    counts = {table: conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0] for table in tables}
    return digest(schema), conn.execute('PRAGMA user_version').fetchone()[0], counts


def arm(ledger, root, **changes):
    with closing(sqlite3.connect(ledger.path)) as conn:
        schema, version, _ = baseline(conn)
    request = {'request_id': REQUEST_ID, 'schema_digest': schema, 'user_version': version, **changes}
    path = root / 'request.json'
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as stream:
        json.dump(request, stream)
    return request


def append_in_process(path, root, request_id, start=None, interrupt=False):
    ledger = Ledger(path, snapshot_hook=SnapshotHook(root))
    if start is not None and not start.wait(5):
        raise RuntimeError('test start timeout')
    if interrupt:
        # Exit after real backup and validation, before atomic publication.
        with patch(f'{MODULE}.snapshot_from_connection', side_effect=_backup_then_exit):
            ledger.append(record(request_id=request_id))
    elif not ledger.append(record(request_id=request_id)):
        raise RuntimeError('expected new fixture record')


def _backup_then_exit(*args, **kwargs):
    snapshot_from_connection(*args, **kwargs)
    os._exit(71)


class ObservedConnection(sqlite3.Connection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.commits = self.rollbacks = self.closes = self.backups = 0

    def commit(self):
        self.commits += 1
        return super().commit()

    def rollback(self):
        self.rollbacks += 1
        return super().rollback()

    def close(self):
        self.closes += 1
        return super().close()

    def backup(self, target, **kwargs):
        self.backups += 1
        return super().backup(target, **kwargs)


@unittest.skipUnless(hasattr(os, 'geteuid') and hasattr(os, 'O_NOFOLLOW'), 'POSIX private control directory')
class SnapshotHookTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.control = self.root / 'private-control'
        self.control.mkdir(mode=0o700)
        self.source = self.root / 'ledger.sqlite'
        self.ledger = Ledger(self.source, snapshot_hook=SnapshotHook(self.control))
        self.claim = self.control / REQUEST_ID
        self.completed = self.claim / 'complete'
        self.snapshot = self.completed / 'snapshot.sqlite'

    def test_constructor_creates_only_missing_private_root(self):
        root = self.root / 'new-control'
        before = set(self.root.iterdir())
        self.assertFalse(root.exists())
        self.assertEqual(SnapshotHook(root).root, root)
        info = root.lstat()
        self.assertTrue(stat.S_ISDIR(info.st_mode))
        self.assertEqual(stat.S_IMODE(info.st_mode), 0o700)
        self.assertEqual(info.st_uid, os.geteuid())
        self.assertEqual(set(self.root.iterdir()) - before, {root})
        self.assertEqual(list(root.iterdir()), [])

    def test_constructor_preserves_existing_private_root(self):
        marker = self.control / 'existing'
        marker.touch()
        before = self.control.stat()
        SnapshotHook(self.control)
        self.assertEqual(self.control.stat().st_ino, before.st_ino)
        self.assertEqual(stat.S_IMODE(self.control.stat().st_mode), 0o700)
        self.assertEqual(list(self.control.iterdir()), [marker])

    def test_constructor_rejects_wrong_mode_without_chmod(self):
        self.control.chmod(0o750)
        with self.assertRaisesRegex(LedgerError, '^snapshot_control_directory_invalid$'):
            SnapshotHook(self.control)
        self.assertEqual(stat.S_IMODE(self.control.stat().st_mode), 0o750)

    def test_constructor_rejects_regular_file_without_overwriting(self):
        regular = self.root / 'regular'
        regular.write_text('leave intact')
        with self.assertRaisesRegex(LedgerError, '^snapshot_control_directory_invalid$'):
            SnapshotHook(regular)
        self.assertEqual(regular.read_text(), 'leave intact')

    def test_constructor_rejects_symlinks_at_leaf_and_parent(self):
        link = self.root / 'link'
        link.symlink_to(self.control, target_is_directory=True)
        for path in (link, link / 'new-control'):
            with self.subTest(path=path), self.assertRaisesRegex(LedgerError, '^snapshot_control_directory_invalid$'):
                SnapshotHook(path)
        self.assertTrue(link.is_symlink())
        self.assertEqual(list(self.control.iterdir()), [])

    def test_constructor_rejects_unsafe_or_missing_parent_without_creating_child(self):
        unsafe = self.root / 'unsafe'
        unsafe.mkdir()
        unsafe.chmod(0o777)
        for parent in (unsafe, self.root / 'missing-parent'):
            with self.subTest(parent=parent), self.assertRaisesRegex(LedgerError, '^snapshot_control_directory_invalid$'):
                SnapshotHook(parent / 'new-control')
            self.assertFalse((parent / 'new-control').exists())
        self.assertEqual(list(unsafe.iterdir()), [])
        self.assertFalse((self.root / 'missing-parent').exists())

    def test_constructor_rejects_noncanonical_paths(self):
        for path in (Path('relative'), self.root / '..' / 'control'):
            with self.subTest(path=path), self.assertRaisesRegex(LedgerError, '^snapshot_control_directory_invalid$'):
                SnapshotHook(path)

    def test_concurrent_constructor_validates_same_created_directory(self):
        root = self.root / 'shared-control'
        before = set(self.root.iterdir())
        gate = Barrier(2)
        mkdir = os.mkdir

        def competing_mkdir(name, mode, *, dir_fd):
            gate.wait(timeout=5)
            return mkdir(name, mode, dir_fd=dir_fd)

        with patch(f'{MODULE}.os.mkdir', side_effect=competing_mkdir) as create, \
             patch(f'{MODULE}._private_root', wraps=snapshot_hook._private_root) as check, \
             ThreadPoolExecutor(max_workers=2) as pool:
            hooks = list(pool.map(SnapshotHook, (root, root)))
        self.assertEqual([hook.root for hook in hooks], [root, root])
        self.assertEqual(create.call_count, 2)
        self.assertEqual([call.args for call in check.call_args_list], [(root,), (root,)])
        self.assertEqual(set(self.root.iterdir()) - before, {root})
        self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o700)
        self.assertEqual(list(root.iterdir()), [])

    def test_constructor_rejects_symlink_winning_creation_race(self):
        root = self.root / 'raced-control'
        mkdir = os.mkdir

        def competing_mkdir(name, mode, *, dir_fd):
            os.symlink(self.control, name, dir_fd=dir_fd, target_is_directory=True)
            return mkdir(name, mode, dir_fd=dir_fd)

        with patch(f'{MODULE}.os.mkdir', side_effect=competing_mkdir), \
             self.assertRaisesRegex(LedgerError, '^snapshot_control_directory_invalid$'):
            SnapshotHook(root)
        self.assertTrue(root.is_symlink())
        self.assertEqual(list(self.control.iterdir()), [])

    def check_completed(self, *, expected):
        self.assertEqual(set(self.completed.iterdir()), {self.snapshot, self.completed / 'evidence.json'})
        self.assertEqual(stat.S_IMODE(self.completed.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.snapshot.stat().st_mode), 0o600)
        evidence = json.loads((self.completed / 'evidence.json').read_text())
        self.assertEqual(evidence, {
            'request_id': REQUEST_ID, 'schema_digest': expected[0], 'user_version': expected[1],
            'table_counts_digest': digest(expected[2]), 'integrity': 'ok', 'foreign_key_violations': 0,
            'sha256': hashlib.sha256(self.snapshot.read_bytes()).hexdigest(),
            'size_bytes': self.snapshot.stat().st_size,
        })
        with closing(sqlite3.connect(self.snapshot)) as target:
            self.assertEqual(baseline(target), expected)
            self.assertEqual(target.execute('PRAGMA integrity_check').fetchall(), [('ok',)])
            self.assertEqual(target.execute('PRAGMA foreign_key_check').fetchall(), [])
            return [row[0] for row in target.execute('SELECT request_id FROM usage_ledger ORDER BY request_id')]

    def test_default_off_uses_same_connection_and_has_no_new_files(self):
        default = Ledger(self.source)
        self.assertIsNone(default._snapshot_hook)
        arm(self.ledger, self.control)
        files = set(self.root.rglob('*'))
        with patch(f'{MODULE}._request', side_effect=AssertionError('no control filesystem access')), \
             patch.object(default, 'connect', wraps=default.connect) as connect:
            self.assertTrue(default.append(record()))
            self.assertFalse(default.append(record()))
        self.assertEqual(connect.call_count, 2)
        self.assertEqual(set(self.root.rglob('*')), files)
        self.assertEqual(len(default.records('api')), 1)

    def test_post_commit_borrow_and_close_preserve_sqlite_settings(self):
        arm(self.ledger, self.control)
        trace = []

        def settings(conn):
            return {name: conn.execute(f'PRAGMA {name}').fetchone()[0]
                    for name in ('busy_timeout', 'journal_mode', 'wal_autocheckpoint', 'foreign_keys')}

        source = sqlite3.connect(self.source, timeout=3, factory=ObservedConnection)
        source.row_factory = sqlite3.Row
        # Use nondefault values to detect a hook that resets settings.
        source.execute('PRAGMA wal_autocheckpoint=123')
        source.execute('PRAGMA foreign_keys=ON')
        original = settings(source)

        def check(conn, *args, **kwargs):
            self.assertIs(conn, source)
            self.assertFalse(conn.in_transaction)
            self.assertEqual((conn.commits, conn.rollbacks, conn.closes), (1, 0, 0))
            self.assertEqual(settings(conn), original)
            conn.set_trace_callback(trace.append)
            try:
                with patch(f'{MODULE}.sqlite3.connect', wraps=sqlite3.connect) as opened_target:
                    summary = snapshot_from_connection(conn, *args, **kwargs)
                    opened_target.assert_called_once_with(args[0], timeout=.1)
            finally:
                conn.set_trace_callback(None)
            self.assertEqual(settings(conn), original)
            self.assertFalse(conn.in_transaction)
            return summary

        with patch.object(self.ledger, 'connect', return_value=source) as opened, \
             patch(f'{MODULE}.snapshot_from_connection', side_effect=check) as copied:
            self.assertTrue(self.ledger.append(record()))
            copied.assert_called_once()
            opened.assert_called_once()
        self.assertEqual((source.commits, source.rollbacks, source.closes, source.backups), (1, 0, 1, 1))
        self.assertEqual(trace, [])
        with closing(sqlite3.connect(self.source)) as witness:
            self.assertEqual(self.check_completed(expected=baseline(witness)), ['request-1'])

    def test_duplicate_rejected_and_failed_append_leave_request_armed(self):
        self.assertTrue(self.ledger.append(record()))
        arm(self.ledger, self.control)
        self.assertFalse(self.ledger.append(record()))
        with closing(sqlite3.connect(self.source)) as conn, conn:
            conn.execute("CREATE TRIGGER reject_sequence BEFORE INSERT ON usage_ledger_sequence "
                         "WHEN NEW.request_id = 'abort' BEGIN SELECT RAISE(ABORT, 'synthetic'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.ledger.append(record(request_id='abort'))
        self.assertFalse(self.claim.exists())
        self.assertEqual([row['request_id'] for row in self.ledger.records('api')], ['request-1'])

    def test_committed_wal_and_uncommitted_concurrent_writer(self):
        arm(self.ledger, self.control)
        entered, proceed = Event(), Event()
        original_main = self.source.read_bytes()

        def delay(conn, *args, **kwargs):
            self.assertFalse(conn.in_transaction)
            entered.set()
            self.assertTrue(proceed.wait(5))
            return snapshot_from_connection(conn, *args, **kwargs)

        with patch(f'{MODULE}.snapshot_from_connection', side_effect=delay), ThreadPoolExecutor() as pool:
            future = pool.submit(self.ledger.append, record(request_id='committed'))
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(self.source.read_bytes(), original_main)
                self.assertGreater(Path(str(self.source) + '-wal').stat().st_size, 0)
                with closing(self.ledger.connect()) as other, closing(sqlite3.connect(self.source)) as witness:
                    other.execute('BEGIN IMMEDIATE')
                    other.execute("INSERT INTO usage_ledger SELECT mode,provider_id,'uncommitted',session_id,at,payload FROM usage_ledger")
                    self.assertEqual(other.execute('SELECT COUNT(*) FROM usage_ledger').fetchone()[0], 2)
                    expected = baseline(witness)
                    self.assertEqual(expected[2]['usage_ledger'], 1)
                    proceed.set()
                    self.assertTrue(future.result(timeout=5))
                    self.assertTrue(other.in_transaction)
                    self.assertEqual(self.check_completed(expected=expected), ['committed'])
                    other.rollback()
            finally:
                proceed.set()

    def test_sidecars_can_churn_between_natural_append_connections(self):
        wal = Path(str(self.source) + '-wal')
        shm = Path(str(self.source) + '-shm')
        original = self.ledger._snapshot_hook
        windows = []

        class Observe:
            def after_commit(self, conn):
                windows.append((wal.exists(), shm.exists()))
                original.after_commit(conn)

        self.ledger._snapshot_hook = Observe()
        for index in range(4):
            self.assertFalse(wal.exists())
            self.assertFalse(shm.exists())
            if index == 3:
                arm(self.ledger, self.control)
            self.assertTrue(self.ledger.append(record(request_id=f'usage-{index}')))
            self.assertFalse(wal.exists())
            self.assertFalse(shm.exists())
        self.assertEqual(windows, [(True, True)] * 4)
        with closing(sqlite3.connect(self.source)) as witness:
            self.assertEqual(self.check_completed(expected=baseline(witness)),
                             ['usage-0', 'usage-1', 'usage-2', 'usage-3'])

    def test_event_purge_and_maintenance_overlap_hook_without_taking_its_claim(self):
        self.assertTrue(self.ledger.append(record(request_id='remove', session_id='remove-session')))
        arm(self.ledger, self.control)
        entered, proceed = Event(), Event()

        def delay(conn, *args, **kwargs):
            entered.set()
            self.assertTrue(proceed.wait(5))
            return snapshot_from_connection(conn, *args, **kwargs)

        with patch(f'{MODULE}.snapshot_from_connection', side_effect=delay) as copy, ThreadPoolExecutor() as pool:
            future = pool.submit(self.ledger.append, record(request_id='keep'))
            try:
                self.assertTrue(entered.wait(5))
                self.assertTrue(self.ledger.event({'event_id': 'observed', 'session_id': 's-1', 'mode': 'api',
                                                   'kind': 'context', 'status': 'observed', 'at': record()['at']}))
                self.ledger.purge_session('remove-session', retire=True)
                maintained = maintain(self.ledger, 'api', raw_before='2026-10-24T00:00:00Z')
                self.assertEqual(maintained['raw_records'], 1)
                with closing(sqlite3.connect(self.source)) as witness:
                    expected = baseline(witness)
                proceed.set()
                self.assertTrue(future.result(timeout=5))
                copy.assert_called_once()
            finally:
                proceed.set()
        self.assertEqual(expected[2]['usage_ledger_events'], 1)
        self.assertEqual(expected[2]['usage_ledger_retired'], 1)
        self.assertEqual(self.check_completed(expected=expected), ['keep'])
        with closing(sqlite3.connect(self.snapshot)) as snapshot:
            self.assertIsNone(json.loads(snapshot.execute('SELECT payload FROM usage_ledger').fetchone()[0])['raw_usage'])

    def test_concurrent_and_replayed_request_is_consumed_once_across_processes(self):
        arm(self.ledger, self.control)
        context = multiprocessing.get_context('spawn')
        start = context.Event()
        processes = [context.Process(target=append_in_process, args=(self.source, self.control, f'proc-{i}', start))
                     for i in range(4)]
        for process in processes:
            process.start()
        try:
            start.set()
            for process in processes:
                process.join(10)
                self.assertEqual(process.exitcode, 0)
        finally:
            for process in processes:
                if process.is_alive():
                    process.terminate()
                process.join()
        before = self.snapshot.read_bytes()
        self.assertEqual(set(self.control.iterdir()), {self.claim, self.control / 'request.json'})
        self.assertEqual(set(self.claim.iterdir()), {self.completed})
        with patch(f'{MODULE}.snapshot_from_connection', side_effect=AssertionError('request already claimed')) as backup:
            self.assertTrue(self.ledger.append(record(request_id='replay')))
            backup.assert_not_called()
        self.assertEqual(self.snapshot.read_bytes(), before)
        self.assertEqual(len(self.ledger.records('api')), 5)

    def test_actual_process_exit_keeps_claim_and_never_publishes_staging(self):
        arm(self.ledger, self.control)
        process = multiprocessing.get_context('spawn').Process(
            target=append_in_process, args=(self.source, self.control, 'interrupted', None, True))
        process.start()
        try:
            process.join(10)
            self.assertEqual(process.exitcode, 71)
        finally:
            if process.is_alive():
                process.terminate()
            process.join()
        self.assertFalse(self.completed.exists())
        self.assertEqual(len(list(self.claim.glob('.staging-*/snapshot.sqlite'))), 1)
        self.assertTrue(self.ledger.has_record('api', 'provider-a', 'interrupted'))
        self.assertTrue(self.ledger.append(record(request_id='after-interrupt')))
        self.assertFalse(self.completed.exists())

    def test_deadline_interrupts_the_online_backup_progress_callback(self):
        progress_called = Event()

        class SlowBackup(sqlite3.Connection):
            def backup(self, target, **options):
                handler = options['progress']

                def progress(*args):
                    progress_called.set()
                    time.sleep(.24)
                    handler(*args)

                super().backup(target, **{**options, 'progress': progress})

        def short_deadline(conn, *args, **options):
            return snapshot_from_connection(conn, *args, **{**options, 'deadline': time.monotonic() + .2})

        arm(self.ledger, self.control)
        src = sqlite3.connect(self.source, factory=SlowBackup)
        src.row_factory = sqlite3.Row
        with patch.object(self.ledger, 'connect', return_value=src), \
             patch(f'{MODULE}.snapshot_from_connection', side_effect=short_deadline), \
             self.assertLogs(MODULE, 'WARNING') as logs:
            self.assertTrue(self.ledger.append(record()))
        self.assertIn('snapshot_timeout', ''.join(logs.output))
        self.assertTrue(progress_called.is_set())
        self.assertEqual(list(self.claim.iterdir()), [])
        self.assertTrue(self.ledger.has_record('api', 'provider-a', 'request-1'))

    def test_destination_create_failure_keeps_commit_and_cleans_staging(self):
        arm(self.ledger, self.control)
        open_file = os.open

        def deny_destination(path, *args, **kwargs):
            if Path(path).name == 'snapshot.sqlite':
                raise PermissionError(13, 'synthetic filesystem denial')
            return open_file(path, *args, **kwargs)

        with patch(f'{MODULE}.os.open', side_effect=deny_destination), self.assertLogs(MODULE, 'WARNING'):
            self.assertTrue(self.ledger.append(record()))
        self.assertEqual(list(self.claim.iterdir()), [])
        self.assertTrue(self.ledger.has_record('api', 'provider-a', 'request-1'))

    def test_backup_failure_leaves_no_completed_snapshot(self):
        class FailingBackup(sqlite3.Connection):
            def backup(self, target, **options):
                raise sqlite3.OperationalError('sensitive synthetic message')

        arm(self.ledger, self.control)
        src = sqlite3.connect(self.source, factory=FailingBackup)
        src.row_factory = sqlite3.Row
        with patch.object(self.ledger, 'connect', return_value=src), self.assertLogs(MODULE, 'WARNING') as logs:
            self.assertTrue(self.ledger.append(record()))
        self.assertNotIn('sensitive synthetic message', ''.join(logs.output))
        self.assertEqual(list(self.claim.iterdir()), [])
        self.assertTrue(self.ledger.has_record('api', 'provider-a', 'request-1'))

    def test_helper_rejects_an_active_source_without_ending_transaction(self):
        request = arm(self.ledger, self.control)
        target = self.control / 'never.sqlite'
        with closing(sqlite3.connect(self.source)) as conn:
            conn.execute('BEGIN IMMEDIATE')
            with self.assertRaisesRegex(LedgerError, 'snapshot_source_transaction_active'):
                snapshot_from_connection(conn, target, request=request, deadline=time.monotonic() + 1)
            self.assertTrue(conn.in_transaction)
            conn.rollback()
        self.assertFalse(target.exists())

    def test_invalid_permissions_cannot_arm_hook(self):
        arm(self.ledger, self.control)
        (self.control / 'request.json').chmod(0o644)
        with self.assertLogs('backend.usage_ledger', 'WARNING'):
            self.assertTrue(self.ledger.append(record()))
        self.assertFalse(self.claim.exists())

    def test_foreign_key_violation_blocks_publication(self):
        with closing(sqlite3.connect(self.source)) as conn, conn:
            conn.execute('PRAGMA foreign_keys=OFF')
            conn.execute('CREATE TABLE usage_ledger_parent (id INTEGER PRIMARY KEY)')
            conn.execute('CREATE TABLE usage_ledger_child (parent REFERENCES usage_ledger_parent(id))')
            conn.execute('INSERT INTO usage_ledger_child VALUES (9)')
        arm(self.ledger, self.control)
        with self.assertLogs(MODULE, 'WARNING') as logs:
            self.assertTrue(self.ledger.append(record()))
        self.assertIn('snapshot_foreign_key_failed', ''.join(logs.output))
        self.assertEqual(list(self.claim.iterdir()), [])

    def test_exclusive_target_does_not_overwrite_existing_file(self):
        request = arm(self.ledger, self.control)
        target = self.control / 'existing.sqlite'
        target.write_bytes(b'synthetic existing file')
        with closing(sqlite3.connect(self.source)) as source, self.assertRaises(FileExistsError):
            snapshot_from_connection(source, target, request=request, deadline=time.monotonic() + 1)
        self.assertEqual(target.read_bytes(), b'synthetic existing file')

    def test_schema_and_version_mismatch_block_publication(self):
        for index, mismatch in enumerate(({'schema_digest': '0' * 64}, {'user_version': 1})):
            with self.subTest(mismatch=mismatch):
                request_id = f'{43 + index:032x}'
                arm(self.ledger, self.control, request_id=request_id, **mismatch)
                with self.assertLogs(MODULE, 'WARNING') as logs:
                    self.assertTrue(self.ledger.append(record(request_id=f'mismatch-{index}')))
                self.assertIn('snapshot_' + next(iter(mismatch)).replace('_digest', '') + '_mismatch', ''.join(logs.output))
                self.assertEqual(list((self.control / request_id).iterdir()), [])
                (self.control / 'request.json').unlink()
