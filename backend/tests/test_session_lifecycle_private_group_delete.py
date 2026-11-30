"""Explicit GM-02N packet execution and real process-reopen tests."""

from contextlib import ExitStack, closing
from dataclasses import asdict
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Lock, RLock
import unittest
from unittest.mock import patch

from backend.api_web_generation import ApiGenerationError
from backend.session_lifecycle_codec import StorageError
from backend.session_lifecycle_command_bindings import ConfigAuthorizationError
from backend.session_lifecycle_coordination import _GATE, _SQLITE, fcntl, repository_transaction
from backend.session_lifecycle_private_group_delete import (
    CONTRACT, PrivateApiGroupDelete, group_delete_packet_access,
)
from backend.session_lifecycle_private_packets import PacketAuthorizationError, PacketConflict, PacketReference
from backend.tests import test_session_lifecycle_api_group_delete as fixture
from backend.tests.test_session_lifecycle_private_packets import NETWORK_CALLS, make_store
from backend.tests.test_session_lifecycle_version_selection import allow, binding, fixture_authority

ROOT, FIRST, SECOND, OUTSIDE = fixture.ROOT, fixture.FIRST, fixture.SECOND, fixture.OUTSIDE
GROUP = (ROOT, FIRST, SECOND)
WHEN = '2026-11-30T12:59:58+00:00'
REQUEST = 'group-cleanup'
PRINCIPAL = 'fixture-group-actor'
CONTEXT = 'fixture-group-context'


def access(bindings, *, root=ROOT, request_id=REQUEST, principal=PRINCIPAL, auth_context=CONTEXT):
    return group_delete_packet_access(bindings, root=root, request_id=request_id,
                                      principal=principal, auth_context=auth_context)


def adapter_at(base, *, bindings=None, session_lock=None, guard=allow, packet_guard=allow):
    config, db = base / 'loop.json', base / 'relay.db'
    bindings = bindings or binding(config, db)
    lock = session_lock if session_lock is not None else RLock()
    store, namespace = make_store(base, writer=bindings.writer, authorize=packet_guard)
    adapter = PrivateApiGroupDelete(
        fixture_authority(config, db), relay_db=db, bindings=bindings, guard=guard,
        session_lock=lock, packet_store=store, enabled=True,
    )
    return adapter, bindings, store, namespace


def prepare(adapter, bindings, **changes):
    arguments = dict(root=ROOT, request_id=REQUEST, principal=PRINCIPAL, auth_context=CONTEXT,
                     deleted_at=WHEN, fallback_session_id=OUTSIDE) | changes
    current = access(bindings, **{key: arguments[key] for key in ('root', 'request_id', 'principal', 'auth_context')})
    return adapter.prepare(access=current, **arguments)


def execute(adapter, bindings, reference, *, recover=False, root=ROOT, principal=PRINCIPAL, auth_context=CONTEXT):
    return adapter.execute(root, reference, recover=recover, principal=principal, auth_context=auth_context,
                           access=access(bindings, root=root, principal=principal, auth_context=auth_context))


WORKER = """
from contextlib import ExitStack
from dataclasses import asdict
import json, os, sys
from pathlib import Path
from unittest.mock import patch
from backend.session_lifecycle_private_packets import PacketReference
from backend.tests.test_session_lifecycle_private_group_delete import (
    NETWORK_CALLS, adapter_at, binding, execute, prepare,
)

base, phase = Path(sys.argv[1]), sys.argv[2]
bindings = binding(base / 'loop.json', base / 'relay.db',
                   fault=lambda event: os._exit(74) if event == phase else None)
with ExitStack() as stack:
    for name in NETWORK_CALLS:
        stack.enter_context(patch(name, side_effect=AssertionError('network blocked in child')))
    adapter, _, _, _ = adapter_at(base, bindings=bindings)
    if phase in ('recover', 'race'):
        reference = PacketReference(**json.loads(sys.argv[3]))
        stack.enter_context(patch(
            'backend.session_lifecycle_private_group_delete.prepare_api_group_deletion',
            side_effect=AssertionError('preflight refreshed in child')))
        if phase == 'recover':
            for name in ('_graph', 'apply_group_cleanup'):
                stack.enter_context(patch('backend.session_lifecycle_api_group_delete.' + name,
                                          side_effect=AssertionError('canonical effects repeated')))
        else:
            print('ready', flush=True)
            input()
        print(json.dumps(asdict(execute(adapter, bindings, reference, recover=phase == 'recover'))), flush=True)
    else:
        reference = prepare(adapter, bindings)
        print(json.dumps(asdict(reference)), flush=True)
        if phase != 'prepare-only':
            execute(adapter, bindings, reference)
"""


class DisabledPrivateGroupDeleteTests(unittest.TestCase):
    def test_disabled_adapter_has_no_filesystem_or_l_side_effect(self):
        adapter = PrivateApiGroupDelete()
        with patch.object(os, 'stat', side_effect=AssertionError('filesystem accessed')), \
             patch('backend.session_lifecycle_private_group_delete.prepare_api_group_deletion',
                   side_effect=AssertionError('L prepare invoked')):
            with self.assertRaisesRegex(StorageError, 'disabled'):
                adapter.prepare(root=ROOT, request_id=REQUEST, principal=PRINCIPAL,
                                auth_context=CONTEXT, deleted_at=WHEN, access=None)
            with self.assertRaisesRegex(StorageError, 'disabled'):
                adapter.execute(ROOT, None, principal=PRINCIPAL, auth_context=CONTEXT, access=None)


@unittest.skipUnless(os.name == 'posix' and fcntl is not None, 'private POSIX fixtures')
class PrivateGroupDeleteTests(unittest.TestCase):
    # Reuse L fixture setup without inheriting any of its test cases.
    sql = fixture.ApiVersionGroupDeletionTests.sql
    msg = fixture.ApiVersionGroupDeletionTests.msg
    config = fixture.ApiVersionGroupDeletionTests.config
    dump = fixture.ApiVersionGroupDeletionTests.dump
    adjust_config = fixture.ApiVersionGroupDeletionTests.adjust_config
    create_group = fixture.ApiVersionGroupDeletionTests.create_group
    create_another_member = fixture.ApiVersionGroupDeletionTests.create_another_member
    rows = fixture.ApiVersionGroupDeletionTests.rows
    assert_canonical_cleanup = fixture.ApiVersionGroupDeletionTests.assert_canonical_cleanup

    def setUp(self):
        fixture.ApiVersionGroupDeletionTests.setUp(self)
        self.packet_root = self.folder / 'packets'
        self.packet_root.mkdir(mode=0o700)
        self.enterContext(patch('socket.create_connection', side_effect=AssertionError('network blocked')))
        self.adapter, _, self.packet_store, self.namespace = self.open_adapter()
        self.create_group()

    def open_adapter(self, **options):
        baseline = dict(bindings=self.bindings, session_lock=self.lock)
        return adapter_at(self.folder, **(baseline | options))

    def worker(self, phase, reference=None):
        args = [sys.executable, '-u', '-c', WORKER, str(self.folder), phase]
        if reference is not None:
            args.append(json.dumps(asdict(reference)))
        return subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)

    def child_prepare(self, phase):
        with self.worker(phase) as child:
            stdout, stderr = child.communicate(timeout=30)
            self.assertEqual(child.returncode, 0 if phase == 'prepare-only' else 74, stderr)
            self.assertEqual(stderr, '')
            return PacketReference(**json.loads(stdout))

    def child_recover(self, ref):
        with self.worker('recover', ref) as child:
            stdout, stderr = child.communicate(timeout=30)
            self.assertEqual(child.returncode, 0, stderr)
            self.assertEqual(stderr, '')
            return json.loads(stdout)

    def packet(self, ref):
        return self.packet_store.load(ref, access(self.bindings), expected_namespace=self.namespace)

    def slot(self):
        return self.packet_root / self.packet_store._slot(REQUEST)

    def alternate_packet(self, *, modify=lambda args: args, actor=None, contract=CONTRACT, version=1):
        # Use a distinct private directory to create an independent, properly hashed envelope
        # for malformed-schema cases. Never overwrite a prepared packet.
        from backend.session_lifecycle_private_packets import PacketNamespace, PrivateRequestPacketStore
        ref = prepare(self.adapter, self.bindings)
        original = json.loads(self.slot().read_bytes())
        new = self.folder / 'alternate-packets'
        new.mkdir(mode=0o700, exist_ok=True)
        store = PrivateRequestPacketStore(new, namespace=PacketNamespace.for_coordinator(self.bindings.writer),
                                          authorize=allow, validate_arguments=allow, enabled=True)
        adapter = PrivateApiGroupDelete(
            fixture_authority(self.cfg, self.db), relay_db=self.db, bindings=self.bindings, guard=allow,
            session_lock=self.lock, packet_store=store, enabled=True,
        )
        changed = modify(original['arguments'])
        saved = store.prepare(actor or access(self.bindings), contract=contract, contract_version=version,
                              created_at=original['created_at'], arguments=changed)
        self.assertEqual(prepare(self.adapter, self.bindings), ref)
        return adapter, saved

    def assert_published(self):
        config = self.config()
        self.assertEqual(config['active_session'], OUTSIDE)
        self.assertEqual([row['id'] for row in config['sessions']], [OUTSIDE])
        self.assertEqual(config['deleted_sessions'][1:], [
            {'id': sid, 'provider': 'api', 'deleted_at': WHEN} for sid in GROUP
        ])

    def test_prepare_only_persists_full_exact_l_packet_with_no_canonical_or_config_changes(self):
        before = self.dump()
        config_before, db_before = self.cfg.read_bytes(), self.db.read_bytes()
        with patch('backend.session_lifecycle_private_group_delete.publish_api_group_deletion',
                   side_effect=AssertionError('prepare invoked delete')):
            reference = prepare(self.adapter, self.bindings)
        self.assertEqual(self.dump(), before)
        self.assertEqual((self.cfg.read_bytes(), self.db.read_bytes()), (config_before, db_before))
        self.assertEqual(list(self.packet_root.iterdir()), [self.slot()])
        packet = self.packet(reference)
        self.assertEqual((packet.contract, packet.contract_version, packet.namespace_binding),
                         (CONTRACT, 1, self.namespace))
        self.assertEqual(packet.arguments['request']['deleted_at'], WHEN)
        self.assertEqual(packet.created_at, '2026-11-30T12:59:58Z')
        self.assertEqual(packet.arguments['request']['fallback_session_id'], OUTSIDE)
        original = packet.arguments['snapshot']
        self.assertEqual(original['group'], GROUP)
        self.assertEqual(original['selection'], SECOND)
        self.assertEqual(original['edges'][1]['parent_id'], FIRST)
        self.assertEqual(len(original['cleanup']['deleted_ids']), 10)
        prepared = fixture.plan(self.cfg, self.db, fixture.request(principal=PRINCIPAL, auth_context=CONTEXT,
                                                                   deleted_at=WHEN), bindings=self.bindings)
        self.assertEqual(original['authority']['generation'], prepared.snapshot.authority.generation)
        self.assertEqual(original['graph_digest'], prepared.snapshot.graph_digest)
        self.assertEqual(original['seal'], prepared.snapshot.seal)
        self.assertEqual(packet.arguments['command']['command_digest'], prepared.command.command_digest)
        self.assertEqual(tuple(original['cleanup']['deleted_ids']), prepared.snapshot.cleanup.deleted_ids)
        self.assertEqual(self.sql('SELECT * FROM api_web_closed_sessions'), [])
        self.assertEqual(self.sql("SELECT * FROM gm02c_intent WHERE request_id=?", (REQUEST,)), [])
        raw = self.slot().read_bytes()
        for private in (PRINCIPAL, CONTEXT, 'private q1', 'Private root title', 'not a secret fixture'):
            self.assertNotIn(private.encode(), raw)

    def test_execute_calls_fixed_l_entry_point_with_exact_original_objects_and_scope(self):
        reference = prepare(self.adapter, self.bindings)
        expected = fixture.plan(self.cfg, self.db, fixture.request(principal=PRINCIPAL, auth_context=CONTEXT,
                                                                   deleted_at=WHEN), bindings=self.bindings)
        from backend.session_lifecycle_api_group_delete import publish_api_group_deletion

        def publish(authority, root, path, deletion, **deps):
            self.assertTrue(self.lock._is_owned())
            self.assertIs(deletion.session_lock, self.lock)
            self.assertIs(deletion.bindings, self.bindings)
            self.assertEqual((deletion.request, deletion.snapshot, deletion.command),
                             (expected.request, expected.snapshot, expected.command))
            self.assertEqual(deps, dict(upload_dir=None, codex_store=None, usage_ledger=None))
            return publish_api_group_deletion(authority, root, path, deletion, **deps)

        with patch('backend.session_lifecycle_private_group_delete.prepare_api_group_deletion',
                   side_effect=AssertionError('execute refreshed snapshot')), patch(
                       'backend.session_lifecycle_private_group_delete.publish_api_group_deletion', side_effect=publish
                   ) as selected:
            receipt = execute(self.adapter, self.bindings, reference)
        self.assertEqual(selected.call_count, 1)
        self.assertEqual((receipt.state, receipt.group, receipt.deleted_count), ('committed', GROUP, 10))
        self.assert_canonical_cleanup(GROUP)
        self.assert_published()

    def test_lock_order_holds_session_lock_and_separates_m_io_from_common_gate(self):
        calls = []

        def packet_guard(ticket):
            self.assertTrue(self.lock._is_owned())
            self.assertIsNone(_GATE.get())
            self.assertFalse(_SQLITE.get())
            calls.append(ticket.operation)
            return True

        def l_guard(ticket):
            self.assertTrue(self.lock._is_owned())
            return True

        adapter, _, _, _ = self.open_adapter(guard=l_guard, packet_guard=packet_guard)
        req = prepare(adapter, self.bindings)
        with self.bindings.writer.gate.hold(), self.assertRaisesRegex(StorageError, 'reverse'):
            execute(adapter, self.bindings, req)
        with repository_transaction(), self.assertRaisesRegex(StorageError, 'reverse'):
            prepare(adapter, self.bindings)
        self.assertEqual(execute(adapter, self.bindings, req, recover=True).state, 'absent')
        self.assertEqual(calls, ['prepare', 'load'])

    def test_wrong_lock_canonical_and_config_resource_rejected_before_preflight(self):
        db = self.folder / 'other.db'
        db.touch(mode=0o600)
        cases = (
            dict(session_lock=Lock()), dict(relay_db=db),
            dict(authority=fixture_authority(self.folder / 'other.json', self.db)),
            dict(authority=fixture_authority(self.cfg, db)),
            dict(packet_store=None), dict(bindings=None), dict(guard=None),
        )
        default = dict(authority=fixture_authority(self.cfg, self.db), relay_db=self.db, bindings=self.bindings,
                       guard=allow, packet_store=self.packet_store, session_lock=self.lock, enabled=True)
        with patch('backend.session_lifecycle_private_group_delete.prepare_api_group_deletion',
                   side_effect=AssertionError('preflight ran')):
            for options in cases:
                with self.subTest(options=tuple(options)), self.assertRaises(StorageError):
                    prepare(PrivateApiGroupDelete(**(default | options)), self.bindings)
        self.assertFalse(list(self.packet_root.iterdir()))

    def test_different_packet_namespace_cannot_run_on_current_l_db(self):
        ref = prepare(self.adapter, self.bindings)
        db = self.folder / 'wrong.db'
        db.touch(mode=0o600)
        other_bindings = binding(self.cfg, db)
        store, _ = make_store(self.folder, writer=other_bindings.writer)
        wrong = PrivateApiGroupDelete(fixture_authority(self.cfg, self.db), relay_db=self.db,
                                      bindings=self.bindings, guard=allow, packet_store=store,
                                      session_lock=self.lock, enabled=True)
        for operation in (lambda: prepare(wrong, self.bindings), lambda: execute(wrong, self.bindings, ref)):
            with self.assertRaisesRegex(StorageError, 'namespace'):
                operation()

    def test_prepare_enforces_every_group_and_fallback_permission(self):
        for sid, permission in ((SECOND, 'delete'), (FIRST, 'content-delete'), (OUTSIDE, 'fallback-use')):
            with self.subTest(sid=sid, permission=permission):
                adapter, _, _, _ = self.open_adapter(
                    guard=lambda ticket: (ticket.session_id, ticket.permission) != (sid, permission),
                )
                with self.assertRaises(ConfigAuthorizationError):
                    prepare(adapter, self.bindings)
                self.assertFalse(list(self.packet_root.iterdir()))
        with self.assertRaisesRegex(StorageError, 'fallback'):
            prepare(self.adapter, self.bindings, fallback_session_id=FIRST)

    def test_prepare_rejects_valid_l_snapshot_that_exceeds_m_byte_limit(self):
        # Long unrelated session IDs and high original message IDs produce a valid L
        # plan that cannot be represented within M's unchanged 256 KiB limit.
        extra = [{'id': f'external-{n:03d}-' + 'x' * 114, 'provider': 'api'} for n in range(500)]
        self.adjust_config('grow-fixture', lambda cfg: cfg | {'sessions': [*cfg['sessions'], *extra]})
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.executemany('INSERT INTO messages(id,ts,direction,kind,text,meta) VALUES (?,?,?,?,?,?)',
                             ((10**18 + n, WHEN, 'in', 'user', 'fixture', json.dumps({'api_session': ROOT}))
                              for n in range(4700)))
        raw_before = self.dump()
        with self.assertRaisesRegex(StorageError, 'packet exceeds byte limit'):
            prepare(self.adapter, self.bindings)
        self.assertEqual(self.dump(), raw_before)
        self.assertFalse(list(self.packet_root.iterdir()))

    def test_packet_cannot_set_execution_mode_or_inject_extra_fields(self):
        for field in ('recover', 'method', 'access', 'bindings', 'filesystem_root'):
            with self.subTest(field=field):
                adapter, ref = self.alternate_packet(modify=lambda args: args | {field: True})
                with self.assertRaisesRegex(StorageError, 'fields'):
                    execute(adapter, self.bindings, ref)
                # Give the next negative fixture its own immutable slot.
                for path in (self.folder / 'alternate-packets').iterdir():
                    path.unlink()
        self.assertEqual(self.sql('SELECT * FROM api_web_closed_sessions'), [])

    def test_wrong_contract_version_action_root_actor_context_and_sha_fail(self):
        wrong_contract, ref = self.alternate_packet(contract='api-metadata-save.v1')
        with self.assertRaisesRegex(StorageError, 'contract'):
            execute(wrong_contract, self.bindings, ref)
        for path in (self.folder / 'alternate-packets').iterdir():
            path.unlink()
        wrong_version, ref = self.alternate_packet(version=2)
        with self.assertRaisesRegex(StorageError, 'contract'):
            execute(wrong_version, self.bindings, ref)
        wrong, ref = self.alternate_packet(actor=access(self.bindings, request_id='elsewhere'))
        with self.assertRaisesRegex(StorageError, 'access mismatch'):
            wrong.execute(ROOT, ref, principal=PRINCIPAL, auth_context=CONTEXT, access=access(self.bindings))
        ref = prepare(self.adapter, self.bindings)
        for changes in (dict(root=FIRST), dict(principal='other-principal'), dict(auth_context='old-context')):
            with self.subTest(changes=changes), self.assertRaisesRegex(StorageError, 'scope'):
                execute(self.adapter, self.bindings, ref, **changes)
        with self.assertRaisesRegex(StorageError, 'access mismatch'):
            self.adapter.execute(ROOT, ref, principal=PRINCIPAL, auth_context=CONTEXT,
                                 access=type(access(self.bindings))(REQUEST, 'fork', ROOT, '1' * 64, '2' * 64))
        with self.assertRaisesRegex(StorageError, 'SHA'):
            execute(self.adapter, self.bindings, PacketReference(ref.request_id, '0' * 64))

    def test_hash_valid_packet_cannot_bypass_l_snapshot_seal(self):
        def tamper(args):
            # All values keep their original shapes. The original L seal still covers the config digest.
            args['snapshot']['config_digest'] = '5' * 64
            return args

        adapter, ref = self.alternate_packet(modify=tamper)
        before = self.dump()
        with self.assertRaisesRegex(StorageError, 'snapshot seal'):
            execute(adapter, self.bindings, ref)
        self.assertEqual(self.dump(), before)

    def test_stale_generation_metadata_and_graph_do_not_refresh_packet(self):
        ref = prepare(self.adapter, self.bindings)
        raw = self.slot().read_bytes()
        self.adjust_config('metadata-update', lambda cfg: cfg | {'history': [9]})
        with patch('backend.session_lifecycle_private_group_delete.prepare_api_group_deletion',
                   side_effect=AssertionError('stale generation refreshed')):
            with self.assertRaisesRegex(StorageError, 'stale config generation'):
                execute(self.adapter, self.bindings, ref)
        self.slot().unlink()
        ref = prepare(self.adapter, self.bindings)
        expected = self.slot().read_bytes()
        self.sql('UPDATE web_version_selections SET version_id=?', (FIRST,))
        with self.assertRaisesRegex(StorageError, 'stale group deletion snapshot'):
            execute(self.adapter, self.bindings, ref)
        self.assertEqual(self.slot().read_bytes(), expected)
        self.assertNotEqual(raw, expected)
        self.assertEqual(self.sql('SELECT * FROM api_web_closed_sessions'), [])

    def test_stale_fallback_or_group_membership_do_not_widen_original_preconditions(self):
        ref = prepare(self.adapter, self.bindings)
        self.sql('INSERT INTO api_web_closed_sessions VALUES (?)', (OUTSIDE,))
        with self.assertRaisesRegex(StorageError, 'external visible API survivor'):
            execute(self.adapter, self.bindings, ref)
        self.sql('DELETE FROM api_web_closed_sessions WHERE session_id=?', (OUTSIDE,))
        self.sql('DELETE FROM web_message_versions WHERE version_id=?', (SECOND,))
        self.sql('UPDATE web_version_selections SET version_id=?', (FIRST,))
        with self.assertRaises(StorageError):
            execute(self.adapter, self.bindings, ref)
        self.assertEqual(self.packet(ref).arguments['snapshot']['group'], GROUP)
        self.assertEqual(self.sql('SELECT * FROM api_web_closed_sessions'), [])
        self.assertEqual(self.sql("SELECT * FROM gm02c_intent WHERE request_id=?", (REQUEST,)), [])

    def test_reference_to_another_action_is_not_a_group_delete_packet(self):
        from dataclasses import replace

        forged = replace(access(self.bindings), action='api-history-update')
        ref = self.packet_store.prepare(forged, contract='history-request', contract_version=1,
                                        created_at='2026-11-30T12:59:58Z', arguments={'history_n': 42})
        with self.assertRaisesRegex(StorageError, 'scope'):
            execute(self.adapter, self.bindings, ref)
        self.assertEqual(self.sql('SELECT * FROM api_web_closed_sessions'), [])

    def test_packet_read_authorization_and_independent_l_permission_are_required(self):
        reference = prepare(self.adapter, self.bindings)
        before = self.dump()
        blocked_load, _, _, _ = self.open_adapter(packet_guard=lambda _: False)
        with self.assertRaises(PacketAuthorizationError):
            execute(blocked_load, self.bindings, reference)
        blocked_l, _, _, _ = self.open_adapter(guard=lambda ticket: ticket.session_id != SECOND)
        with self.assertRaises(ConfigAuthorizationError):
            execute(blocked_l, self.bindings, reference)
        self.assertEqual(self.dump(), before)

    def test_prepared_only_packet_reopens_in_new_process_without_starting_delete(self):
        before = self.dump()
        ref = self.child_prepare('prepare-only')
        receipt = self.child_recover(ref)
        self.assertEqual(receipt['state'], 'absent')
        self.assertEqual(self.dump(), before)

    def test_real_pending_exit_and_new_child_reopen_recover_exact_original_packet(self):
        before = self.cfg.read_bytes()
        reference = self.child_prepare('after_canonical_commit')
        self.assertEqual(self.cfg.read_bytes(), before)
        self.assert_canonical_cleanup(GROUP)
        for sid in GROUP:
            with self.assertRaisesRegex(ApiGenerationError, 'generation_not_found'):
                self.store.accept(sid, 'a closed group cannot accept this', {'api_session': sid})
        packet_before = self.slot().stat().st_ino, self.slot().read_bytes()
        receipt = self.child_recover(reference)
        self.assertEqual((receipt['state'], receipt['recovery'], tuple(receipt['group'])),
                         ('committed', 'resumed', GROUP))
        self.assert_published()
        self.assertEqual(self.sql("SELECT COUNT(*) FROM gm02l_group_deletions WHERE request_id=?", (REQUEST,)),
                         [(1,)])
        self.assertEqual((self.slot().stat().st_ino, self.slot().read_bytes()), packet_before)

    def test_pending_intent_does_not_reconstruct_a_missing_packet(self):
        ref = self.child_prepare('after_canonical_commit')
        self.slot().unlink()
        before = self.dump()
        with self.assertRaisesRegex(StorageError, 'original request packet unavailable'):
            execute(self.adapter, self.bindings, ref, recover=True)
        self.assertEqual(self.dump(), before)

    def test_pending_recovery_revocation_and_reauthorization(self):
        reference = self.child_prepare('after_canonical_commit')
        before = self.dump()
        blocked_packet, _, _, _ = self.open_adapter(packet_guard=lambda _: False)
        with self.assertRaises(PacketAuthorizationError):
            execute(blocked_packet, self.bindings, reference, recover=True)
        blocked_l, _, _, _ = self.open_adapter(guard=lambda ticket: ticket.session_id != OUTSIDE)
        with self.assertRaises(ConfigAuthorizationError):
            execute(blocked_l, self.bindings, reference, recover=True)
        self.assertEqual(self.dump(), before)
        self.assertEqual(self.child_recover(reference)['state'], 'committed')
        self.assert_published()

    def test_pending_bypass_ingress_reconciles_without_purging_new_row(self):
        reference = self.child_prepare('after_canonical_commit')
        self.msg(SECOND, text='new bypass data')
        before = self.rows(SECOND), self.cfg.read_bytes()
        receipt = self.child_recover(reference)
        self.assertEqual(receipt['state'], 'reconcile_required')
        self.assertEqual((self.rows(SECOND), self.cfg.read_bytes()), before)

    def test_resume_already_published_and_historical_replay_preserve_later_bypass(self):
        ref = self.child_prepare('after_publish')
        self.assert_published()
        inode = self.cfg.stat().st_ino
        receipt = self.child_recover(ref)
        self.assertEqual((receipt['state'], receipt['recovery']), ('committed', 'finalized_published'))
        self.assertEqual(self.cfg.stat().st_ino, inode)
        self.msg(FIRST, text='later bypass data')
        before = self.dump()
        replay = self.child_recover(ref)
        self.assertEqual((replay['state'], replay['historical']), ('already_committed', True))
        self.assertEqual(self.dump(), before)

    def test_concurrent_explicit_execution_from_same_packet_has_one_l_effect(self):
        reference = prepare(self.adapter, self.bindings)
        with self.worker('race', reference) as left, self.worker('race', reference) as right:
            for child in (left, right):
                self.assertEqual(child.stdout.readline(), 'ready\n')
            for child in (left, right):
                child.stdin.write('\n')
                child.stdin.flush()
            results = [child.communicate(timeout=30) for child in (left, right)]
        self.assertTrue(all(not stderr for _, stderr in results))
        self.assertCountEqual([json.loads(stdout)['state'] for stdout, _ in results],
                              ('committed', 'already_committed'))
        self.assert_canonical_cleanup(GROUP)
        self.assert_published()

    def test_same_request_cannot_replace_original_packet_and_missing_ref_has_no_discovery(self):
        ref = prepare(self.adapter, self.bindings)
        with self.assertRaises(PacketConflict):
            prepare(self.adapter, self.bindings, deleted_at='2026-11-29T12:00:00Z')
        self.assertEqual(prepare(self.adapter, self.bindings), ref)
        with patch.object(os, 'scandir', side_effect=AssertionError('directory searched')), \
             patch.object(os, 'listdir', side_effect=AssertionError('directory listed')):
            with self.assertRaisesRegex(StorageError, 'explicit group delete packet reference'):
                execute(self.adapter, self.bindings, ref.request_id, recover=True)
        self.assertEqual(self.sql('SELECT * FROM api_web_closed_sessions'), [])
