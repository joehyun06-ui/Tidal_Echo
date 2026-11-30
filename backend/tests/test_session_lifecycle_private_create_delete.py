"""Explicit Q packets, real fixture restart, and canonical transaction identity checks."""

from contextlib import closing
from dataclasses import asdict, replace
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from threading import Lock, RLock
import unittest
from unittest.mock import patch

from backend import web_session_context as context
from backend.api_web_generation import ApiGenerationError
from backend.session_lifecycle_api_creation import (
    ApiSessionCreationAllocation, prepare_api_session_creation,
)
from backend.session_lifecycle_codec import StorageError
from backend.session_lifecycle_command_bindings import ConfigAuthorizationError, ConfigCommandBindings
from backend.session_lifecycle_config_writer import ConfigWriter, WriteRequest
from backend.session_lifecycle_coordination import CommonConfigGate, _GATE, _SQLITE, fcntl, repository_transaction
from backend.session_lifecycle_private_create_delete import (
    CREATE_CONTRACT, DELETE_CONTRACT, PrivateApiSessionCreate, PrivateApiSessionDelete,
    create_packet_access, delete_packet_access,
)
from backend.session_lifecycle_private_fork_selection import (
    PrivateApiFork, PrivateVersionSelection, branch_packet_access, selection_packet_access,
)
from backend.session_lifecycle_private_group_delete import PrivateApiGroupDelete, group_delete_packet_access
from backend.session_lifecycle_private_packets import (
    PacketAuthorizationError, PacketConflict, PacketReference, PrivateRequestPacketStore,
)
from backend.session_lifecycle_private_version_create import PrivateApiVersionCreate, version_create_packet_access
from backend.session_lifecycle_session_snapshot import MAX_SESSIONS
from backend.tests import test_session_lifecycle_api_delete as i
from backend.tests.test_session_lifecycle_api_versions import allocation as version_allocation
from backend.tests.test_session_lifecycle_private_packets import NETWORK_CALLS, make_store

Q = 'backend.session_lifecycle_private_create_delete.'
G = 'backend.session_lifecycle_api_creation.'
I = 'backend.session_lifecycle_api_delete.'
PRINCIPAL, EPOCH = 'alice', 'epoch-1'
FRESH = 'api-q-fresh'
CREATED = '2026-11-30T14:25:56.123+00:00'
DELETED = '2026-11-30T14:56:01.321+00:00'


def create_input(**changes):
    return dict(request_id='q-create', session_id=FRESH, title='Fixed Q session', created_at=CREATED,
                activate=False, principal=PRINCIPAL, auth_context=EPOCH) | changes


def delete_input(**changes):
    return dict(request_id=i.RID, target=i.SID, deleted_at=DELETED, next_active=i.NEXT,
                principal=PRINCIPAL, auth_context=EPOCH) | changes


def packet_access(kind, bindings, body):
    helper, field = (create_packet_access, 'session_id') if kind == 'create' else (delete_packet_access, 'target')
    scope = {key: body[key] for key in ('request_id', 'principal', 'auth_context')}
    return helper(bindings, target=body[field], **scope)


def execute_packet(kind, adapter, bindings, body, reference, *, recover=False):
    field = 'session_id' if kind == 'create' else 'target'
    return adapter.execute(body[field], reference, access=packet_access(kind, bindings, body),
                           principal=body['principal'], auth_context=body['auth_context'], recover=recover)


def open_adapter(kind, folder, bindings, lock, *, guard=i.allow, packet_guard=i.allow, store=None, authority=None,
                 relay_db=None):
    cfg, db = folder / 'loop.json', folder / 'relay.db'
    if store is None:
        store, _ = make_store(folder, writer=bindings.writer, authorize=packet_guard)
    cls = PrivateApiSessionCreate if kind == 'create' else PrivateApiSessionDelete
    return cls(authority or i.fixture_authority(cfg, db), relay_db=db if relay_db is None else relay_db,
               bindings=bindings, guard=guard, session_lock=lock, packet_store=store, enabled=True)


WORKER = """
from contextlib import ExitStack
from dataclasses import asdict
import json, os, sys
from pathlib import Path
from threading import RLock
from unittest.mock import patch
from backend.session_lifecycle_command_bindings import ConfigCommandBindings
from backend.session_lifecycle_config_writer import ConfigWriter
from backend.session_lifecycle_coordination import CommonConfigGate
from backend.session_lifecycle_private_packets import PacketReference
from backend.tests.test_session_lifecycle_private_create_delete import (
    G, I, Q, NETWORK_CALLS, execute_packet, i, open_adapter, packet_access,
)

folder, kind, phase = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
body = json.loads(sys.argv[4])
writer = ConfigWriter(CommonConfigGate(folder, enabled=True), folder / 'loop.json',
                      canonical_path=folder / 'relay.db')
bindings = ConfigCommandBindings(writer, i.authorize, identity_key=i.KEY, enabled=True,
                                 fault=lambda step: os._exit(77) if step == phase else None)
with ExitStack() as stack:
    for name in NETWORK_CALLS:
        stack.enter_context(patch(name, side_effect=AssertionError('network blocked in worker')))
    stack.enter_context(patch('backend.web_session_delete.delete_conversation',
                              side_effect=AssertionError('legacy delete routed')))
    adapter = open_adapter(kind, folder, bindings, RLock())
    if phase in ('recover', 'race'):
        ref = PacketReference(**json.loads(sys.argv[5]))
        if phase == 'recover':
            forbidden = (Q + 'prepare_api_session_creation', G + '_append') if kind == 'create' else (
                Q + 'prepare_api_deletion', I + 'plan_cleanup', I + 'cleanup_sql', I + 'CanonicalDeleteEffect.apply',
            )
            for name in forbidden:
                stack.enter_context(patch(name, side_effect=AssertionError('original effect repeated')))
            stack.enter_context(patch.object(adapter, '_read_metadata',
                                             side_effect=AssertionError('snapshot refreshed')))
        else:
            print('ready', flush=True)
            input()
        receipt = execute_packet(kind, adapter, bindings, body, ref, recover=phase == 'recover')
        print(json.dumps(asdict(receipt)), flush=True)
    else:
        ref = adapter.prepare(**body, access=packet_access(kind, bindings, body))
        print(json.dumps(asdict(ref)), flush=True)
        if phase != 'prepare-only':
            execute_packet(kind, adapter, bindings, body, ref)
"""


class DisabledCreateDeleteTests(unittest.TestCase):
    def test_both_adapters_disabled_without_io(self):
        with patch.object(os, 'stat', side_effect=AssertionError('filesystem accessed')):
            for cls, body in ((PrivateApiSessionCreate, create_input()), (PrivateApiSessionDelete, delete_input())):
                with self.subTest(cls=cls):
                    with self.assertRaisesRegex(StorageError, 'disabled'):
                        cls().prepare(**body, access=None)
                    with self.assertRaisesRegex(StorageError, 'disabled'):
                        cls().execute('target', None, access=None, principal=PRINCIPAL, auth_context=EPOCH)


class BoundFixture:
    reset = i.PlainApiDeleteTests.reset
    binding = i.PlainApiDeleteTests.binding
    sql = i.PlainApiDeleteTests.sql
    dump = i.PlainApiDeleteTests.dump
    current = i.PlainApiDeleteTests.current
    message = i.PlainApiDeleteTests.message
    target_rows = i.PlainApiDeleteTests.target_rows
    closed = i.PlainApiDeleteTests.closed

    def setUp(self):
        i.PlainApiDeleteTests.setUp(self)
        self.lock = RLock()
        self.packet_root = self.root / 'packets'
        self.packet_root.mkdir(mode=0o700)
        self.packets, self.namespace = make_store(self.root, writer=self.writer)
        self.creator = self.adapter('create', store=self.packets)
        self.deleter = self.adapter('delete', store=self.packets)
        self.enterContext(patch('socket.create_connection', side_effect=AssertionError('network blocked')))

    def adapter(self, kind, **kwargs):
        return open_adapter(kind, self.root, self.bindings, kwargs.pop('lock', self.lock), **kwargs)

    def choose(self, kind):
        return self.creator if kind == 'create' else self.deleter

    def prepare(self, kind, body, *, adapter=None):
        return (adapter or self.choose(kind)).prepare(**body, access=packet_access(kind, self.bindings, body))

    def execute(self, kind, body, ref, *, recover=False, adapter=None):
        return execute_packet(kind, adapter or self.choose(kind), self.bindings, body, ref, recover=recover)

    def freeze(self):
        return self.path.read_bytes(), self.db.read_bytes(), self.dump()

    def slot(self, ref):
        return self.packet_root / self.packets._slot(ref.request_id)

    def change(self, transform):
        head = self.writer.observe()
        request = WriteRequest(f'fixture-edit-{head.generation}', 'fixture.patch', i.NEXT, head, '1' * 64, 0, 0)
        self.writer.write(request, transform)

    def generation(self):
        return self.sql('SELECT generation FROM gm02c_head')[0][0]

    def child(self, kind, phase, body, ref=None):
        if ref is not None:
            field = 'session_id' if kind == 'create' else 'target'
            body = {key: body[key] for key in (field, 'request_id', 'principal', 'auth_context')}
        args = [sys.executable, '-u', '-c', WORKER, str(self.root), kind, phase, json.dumps(body)]
        if ref is not None:
            args.append(json.dumps(asdict(ref)))
        return subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def crash_or_prepare(self, kind, phase, body):
        with self.child(kind, phase, body) as child:
            stdout, stderr = child.communicate(timeout=30)
            self.assertEqual((child.returncode, stderr), (0 if phase == 'prepare-only' else 77, ''), stderr)
            return PacketReference(**json.loads(stdout))

    def restart(self, kind, body, ref):
        with self.child(kind, 'recover', body, ref) as child:
            stdout, stderr = child.communicate(timeout=30)
            self.assertEqual((child.returncode, stderr), (0, ''), stderr)
            return json.loads(stdout)

    def malformed(self, kind, body, ref, change, *, version=1, contract=None):
        raw = json.loads(self.slot(ref).read_bytes())
        directory = tempfile.TemporaryDirectory(dir=self.root, prefix='alternate-packet-')
        self.addCleanup(directory.cleanup)
        store = PrivateRequestPacketStore(Path(directory.name), namespace=self.packets._namespace,
                                          authorize=i.allow, validate_arguments=i.allow, enabled=True)
        arguments = raw['arguments']
        change(arguments)
        new = store.prepare(packet_access(kind, self.bindings, body), contract=contract or raw['contract'],
                            contract_version=version, created_at=raw['created_at'], arguments=arguments)
        return self.adapter(kind, store=store), new


@unittest.skipUnless(os.name == 'posix' and fcntl is not None, 'private POSIX fixtures')
class PrivateCreateTests(BoundFixture, unittest.TestCase):
    def test_prepare_both_activation_values_preserves_exact_G_objects_and_only_packet_writes(self):
        before = self.freeze()
        for active in (False, True):
            body = create_input(request_id=f'new-{active}', activate=active)
            original = self.authority.read_session_metadata_snapshot(
                bindings=self.bindings, metadata_guard=i.allow, principal=PRINCIPAL, auth_context=EPOCH,
            )
            allocation = ApiSessionCreationAllocation(body['request_id'], PRINCIPAL, EPOCH, FRESH, body['title'],
                                                       CREATED, active, original.authority, original.digest,
                                                       original.seal)
            cmd = prepare_api_session_creation(allocation, original, self.bindings, i.allow, self.db)
            ref = self.prepare('create', body)
            wire = json.loads(self.slot(ref).read_bytes())
            self.assertEqual((wire['contract'], wire['scope']['target'], wire['namespace_binding']),
                             (CREATE_CONTRACT, FRESH, self.namespace))
            expected_metadata, expected_allocation = asdict(original), asdict(allocation)
            for value in (expected_metadata, expected_allocation):
                del value['principal'], value['auth_context']
            self.assertEqual(wire['arguments']['allocation'], json.loads(json.dumps(expected_allocation)))
            self.assertEqual(wire['arguments']['metadata'], json.loads(json.dumps(expected_metadata)))
            self.assertEqual(wire['arguments']['namespace'], json.loads(cmd.parameters)['namespace'])
            self.assertEqual(wire['arguments']['command']['command_digest'], cmd.command_digest)
            with patch(Q + 'publish_api_session', return_value=object()) as publish, \
                 patch(Q + 'prepare_api_session_creation', side_effect=AssertionError('preflight repeated')):
                self.assertIs(self.execute('create', body, ref), publish.return_value)
            path, scope, candidate = publish.call_args.args
            self.assertEqual((path, scope, publish.call_args.kwargs), (self.path, 'web-sessions', {'relay_path': self.db}))
            self.assertEqual((candidate.allocation, candidate.snapshot, candidate.command), (allocation, original, cmd))
        self.assertEqual(self.freeze(), before)
        self.assertEqual(len(list(self.packet_root.iterdir())), 2)

    def test_create_fresh_success_uses_G_row_and_rejects_target_conflict_without_reserved_id(self):
        body = create_input()
        ref = self.prepare('create', body)
        self.message('target appeared after packet', sid=FRESH)
        before = self.freeze()
        with self.assertRaisesRegex(StorageError, 'namespace|conflict'):
            self.execute('create', body, ref)
        self.assertEqual(self.freeze(), before)
        self.sql("DELETE FROM Messages WHERE json_extract(meta,'$.api_session')=?", (FRESH,))
        result = self.execute('create', body, ref)
        self.assertEqual((result.state, result.generation), ('committed', 1))
        self.assertEqual(self.current()['sessions'][-1], dict(id=FRESH, title=body['title'], created_at=CREATED,
                         provider='api', since_id=0, pinned=False))
        self.assertEqual(self.current()['active_session'], i.SID)

    def test_fresh_create_rejects_stale_generation_active_ordered_rows_and_tombstones(self):
        transitions = (
            lambda c: c | {'active_session': i.NEXT},
            lambda c: c | {'sessions': list(reversed(c['sessions']))},
            lambda c: c | {'extension': {'later': True}},
            lambda c: c | {'deleted_sessions': [*c['deleted_sessions'],
                           {'id': FRESH, 'provider': 'api', 'deleted_at': DELETED}]},
        )
        for index, mutate in enumerate(transitions):
            body = create_input(request_id=f'fresh-{index}', activate=True)
            ref = self.prepare('create', body)
            self.change(mutate)
            before = self.freeze()
            with self.subTest(index=index), patch(Q + 'prepare_api_session_creation',
                                                  side_effect=AssertionError('stale packet refreshed')):
                with self.assertRaisesRegex(StorageError, 'stale config'):
                    self.execute('create', body, ref)
            self.assertEqual(self.freeze(), before)
        with self.assertRaisesRegex(StorageError, 'config session ID conflict'):
            self.prepare('create', create_input(request_id='already-tombstoned'))

    def test_create_can_use_empty_original_metadata_and_preserve_missing_raw_active(self):
        def empty(config):
            value = dict(config, sessions=[])
            del value['active_session']
            return value

        self.change(empty)
        body = create_input()
        self.assertEqual(self.execute('create', body, self.prepare('create', body)).state, 'committed')
        self.assertEqual([row['id'] for row in self.current()['sessions']], [FRESH])
        self.assertNotIn('active_session', self.current())

    def test_fresh_packet_stales_if_another_writer_publishes_its_target_config_row(self):
        body = create_input()
        ref = self.prepare('create', body)
        row = dict(id=FRESH, provider='api', title='Other publication')
        self.change(lambda cfg: cfg | {'sessions': [*cfg['sessions'], row]})
        before = self.freeze()
        with self.assertRaisesRegex(StorageError, 'stale config'):
            self.execute('create', body, ref)
        self.assertEqual(self.freeze(), before)

    def test_prepare_does_not_reserve_session_capacity(self):
        body = create_input()
        ref = self.prepare('create', body)
        rows = [dict(id=f'capacity-{number}', provider='api', title='Fixture capacity')
                for number in range(MAX_SESSIONS - 2)]
        self.change(lambda cfg: cfg | {'sessions': [*cfg['sessions'], *rows]})
        before = self.freeze()
        with self.assertRaisesRegex(StorageError, 'stale config'):
            self.execute('create', body, ref)
        with self.assertRaisesRegex(StorageError, 'creation snapshot scope'):
            self.prepare('create', create_input(request_id='over-capacity'))
        self.assertEqual(self.freeze(), before)

    def test_same_create_request_cannot_replace_title_time_or_activate(self):
        body = create_input()
        ref = self.prepare('create', body)
        old = self.slot(ref).read_bytes()
        for change in ({'title': 'Other'}, {'created_at': '2026-11-30T14:25:57Z'}, {'activate': True}):
            with self.subTest(change=change), self.assertRaises(PacketConflict):
                self.prepare('create', body | change)
        self.assertEqual(self.slot(ref).read_bytes(), old)

    def test_prepared_only_create_restart_is_absent(self):
        before = self.freeze()
        body = create_input(activate=True)
        ref = self.crash_or_prepare('create', 'prepare-only', body)
        self.assertEqual(self.restart('create', body, ref)['state'], 'absent')
        self.assertEqual(self.freeze(), before)

    def test_real_pending_create_restart_preserves_inactive_target_without_duplicate(self):
        body = create_input()
        ref = self.crash_or_prepare('create', 'after_intent', body)
        self.assertNotIn(FRESH, [row['id'] for row in self.current()['sessions']])
        self.assertEqual(self.sql('SELECT state FROM gm02c_intent WHERE request_id=?', (body['request_id'],)),
                         [('staged',)])
        original = self.slot(ref).stat().st_ino, self.slot(ref).read_bytes()
        result = self.restart('create', body, ref)
        self.assertEqual((result['state'], result['generation']), ('committed', 1))
        self.assertEqual(self.current()['active_session'], i.SID)
        self.assertEqual(self.current()['sessions'][-1], dict(id=FRESH, title=body['title'], created_at=CREATED,
                         provider='api', since_id=0, pinned=False))
        self.assertEqual((self.slot(ref).stat().st_ino, self.slot(ref).read_bytes()), original)
        self.assertEqual(self.restart('create', body, ref)['state'], 'already_committed')
        self.assertEqual([s['id'] for s in self.current()['sessions']].count(FRESH), 1)
        self.assertEqual(self.generation(), 1)

    def test_real_postpublish_create_recovery_and_history_do_not_restore_original_title_or_active(self):
        body = create_input(activate=True)
        ref = self.crash_or_prepare('create', 'after_publish', body)
        self.assertEqual(self.current()['active_session'], FRESH)
        image = self.path.stat().st_ino, self.path.read_bytes()
        receipt = self.restart('create', body, ref)
        self.assertEqual((receipt['state'], receipt['recovery']), ('committed', 'finalized_published'))
        self.assertEqual((self.path.stat().st_ino, self.path.read_bytes()), image)
        self.change(lambda c: c | {'active_session': i.NEXT, 'sessions': [
            row | {'title': 'Later title'} if row['id'] == FRESH else row for row in c['sessions']
        ]})
        before = self.freeze()
        self.assertEqual(self.restart('create', body, ref)['state'], 'already_committed')
        self.assertEqual(self.freeze(), before)
        self.assertEqual((self.current()['sessions'][-1]['title'], self.current()['active_session']),
                         ('Later title', i.NEXT))

    def test_two_processes_with_the_same_create_reference_append_only_once(self):
        body = create_input()
        ref = self.prepare('create', body)
        with self.child('create', 'race', body, ref) as left, self.child('create', 'race', body, ref) as right:
            for child in (left, right):
                self.assertEqual(child.stdout.readline(), 'ready\n')
            for child in (left, right):
                child.stdin.write('\n')
                child.stdin.flush()
            outcomes = []
            for child in (left, right):
                stdout, stderr = child.communicate(timeout=30)
                self.assertEqual((child.returncode, stderr), (0, ''), stderr)
                outcomes.append(json.loads(stdout))
        self.assertCountEqual([result['state'] for result in outcomes], ['committed', 'already_committed'])
        self.assertEqual({result['generation'] for result in outcomes}, {1})
        self.assertEqual([s['id'] for s in self.current()['sessions']].count(FRESH), 1)

    def test_creation_active_authorization_is_current_for_source_and_target(self):
        body = create_input(activate=True)
        ref = self.prepare('create', body)
        before = self.freeze()
        for target in (i.SID, FRESH):
            blocked = self.adapter('create', guard=lambda ticket: (ticket.permission, ticket.session_id) != ('active', target))
            with self.subTest(target=target), self.assertRaises(ConfigAuthorizationError):
                self.execute('create', body, ref, adapter=blocked)
            self.assertEqual(self.freeze(), before)
        body = create_input(request_id='active-pending', activate=True)
        pending = self.crash_or_prepare('create', 'after_stage', body)
        before = self.freeze()
        denied = self.adapter('create', guard=lambda ticket: ticket.permission != 'write')
        with self.assertRaises(ConfigAuthorizationError):
            self.execute('create', body, pending, recover=True, adapter=denied)
        self.assertEqual(self.freeze(), before)
        self.assertEqual(self.restart('create', body, pending)['state'], 'committed')
        self.assertEqual(self.current()['active_session'], FRESH)


@unittest.skipUnless(os.name == 'posix' and fcntl is not None, 'private POSIX fixtures')
class PrivateDeleteTests(BoundFixture, unittest.TestCase):
    def test_prepare_is_read_only_and_preserves_exact_I_cleanup_objects_without_content(self):
        self.sql('CREATE TABLE retained (id INTEGER PRIMARY KEY, message_id INTEGER REFERENCES Messages(id))')
        self.sql('INSERT INTO retained VALUES (1,1)')
        self.message('separate deleted content', sensitive_field='private meta body')
        context.save(self.db, i.SID, {'revision': 0, 'config': {**context.defaults(), 'tone': 'private context body'}})
        body = delete_input()
        before = self.freeze()
        expected = i.candidate(self.authority, self.db, self.bindings, deleted_at=DELETED)
        ref = self.prepare('delete', body)
        raw = self.slot(ref).read_bytes()
        wire = json.loads(raw)
        self.assertEqual((wire['contract'], wire['scope']['target']), (DELETE_CONTRACT, i.SID))
        req, meta = asdict(expected.request), asdict(expected.snapshot.metadata)
        for value in (req, meta):
            del value['principal'], value['auth_context']
        snapshot = asdict(expected.snapshot)
        del snapshot['metadata']
        self.assertEqual(wire['arguments']['request'], json.loads(json.dumps(req)))
        self.assertEqual(wire['arguments']['metadata'], json.loads(json.dumps(meta)))
        self.assertEqual(wire['arguments']['snapshot'], json.loads(json.dumps(snapshot)))
        self.assertEqual(wire['arguments']['command']['command_digest'], expected.command.command_digest)
        self.assertEqual(wire['arguments']['snapshot']['cleanup']['redacted_ids'], [1])
        self.assertEqual(wire['arguments']['snapshot']['cleanup']['deleted_ids'], [3])
        for item in (b'Fixture private text', b'separate deleted content', b'private meta body',
                     b'private context body', EPOCH.encode()):
            self.assertNotIn(item, raw)
        with patch(Q + 'publish_api_deletion', return_value=object()) as publish, \
             patch(Q + 'prepare_api_deletion', side_effect=AssertionError('preflight repeated')):
            self.assertIs(self.execute('delete', body, ref), publish.return_value)
        _, target, db, deletion = publish.call_args.args
        self.assertEqual((target, db), (i.SID, self.db))
        self.assertEqual((deletion.request, deletion.snapshot, deletion.command),
                         (expected.request, expected.snapshot, expected.command))
        self.assertEqual(publish.call_args.kwargs, dict(upload_dir=None, codex_store=None, usage_ledger=None))
        self.assertEqual(self.freeze(), before)
        self.assertEqual(self.closed(), [])

    def test_wrong_fallback_last_api_and_internal_target_are_rejected(self):
        for fallback in (None, i.SID, 'missing'):
            with self.subTest(fallback=fallback), self.assertRaisesRegex(StorageError, 'explicit next_active'):
                self.prepare('delete', delete_input(next_active=fallback))
        self.change(lambda c: c | {'active_session': i.NEXT})
        with self.assertRaisesRegex(StorageError, 'next_active requires'):
            self.prepare('delete', delete_input())
        self.assertIsInstance(self.prepare('delete', delete_input(next_active=None)), PacketReference)
        self.change(lambda c: c | {'sessions': c['sessions'][:1], 'active_session': i.SID})
        with self.assertRaisesRegex(StorageError, 'last API session'):
            self.prepare('delete', delete_input())
        self.assertEqual(self.closed(), [])
        self.assertEqual(self.sql('SELECT state FROM gm02c_intent WHERE request_id=?', (i.RID,)), [])

    def test_new_version_relationship_and_attachment_work_are_outside_plain_cleanup(self):
        body = delete_input()
        self.sql('CREATE TABLE web_version_selections (root_id TEXT, version_id TEXT)')
        self.sql('INSERT INTO web_version_selections VALUES (?,?)', (i.SID, i.SID))
        with self.assertRaisesRegex(StorageError, 'version|unsupported|canonical session ID conflict'):
            self.prepare('delete', body)
        self.sql('DROP TABLE web_version_selections')
        self.message('has unsupported attachment', attachments=[{'url': '/uploads/fixture'}])
        with self.assertRaisesRegex(StorageError, 'attachment'):
            self.prepare('delete', body)
        self.assertEqual(list(self.packet_root.iterdir()), [])

    def test_external_dependencies_rejected_before_packet_load(self):
        body = delete_input()
        ref = self.prepare('delete', body)
        before = self.freeze()
        for field in ('upload_dir', 'codex_store', 'usage_ledger'):
            with self.subTest(field=field), patch.object(self.packets, 'load', side_effect=AssertionError('loaded')):
                with self.assertRaisesRegex(StorageError, 'external cleanup'):
                    self.deleter.execute(i.SID, ref, access=packet_access('delete', self.bindings, body),
                                         principal=PRINCIPAL, auth_context=EPOCH, **{field: object()})
        self.assertEqual(self.freeze(), before)

    def test_fresh_delete_rejects_content_context_jobs_references_and_config_drift(self):
        changes = (
            (lambda: self.message('new target input'), 'snapshot changed'),
            (lambda: context.save(self.db, i.SID, {'revision': 0, 'config': context.defaults()}), 'snapshot changed'),
            (lambda: self.sql('CREATE TABLE reference (id INTEGER PRIMARY KEY, message_id INTEGER REFERENCES Messages(id))'),
             'snapshot changed'),
            (lambda: self.store.accept(i.SID, 'late job', {'api_session': i.SID}), 'unsettled'),
        )
        for index, (mutate, error) in enumerate(changes):
            body = delete_input(request_id=f'stale-delete-{index}')
            ref = self.prepare('delete', body)
            mutate()
            before = self.freeze()
            with self.subTest(index=index), patch(Q + 'prepare_api_deletion',
                                                  side_effect=AssertionError('stale cleanup refreshed')):
                with self.assertRaisesRegex(StorageError, error):
                    self.execute('delete', body, ref)
            self.assertEqual(self.freeze(), before)
        self.sql('DELETE FROM api_web_generations')
        body = delete_input(request_id='stale-fallback')
        ref = self.prepare('delete', body)
        self.change(lambda c: c | {'active_session': i.NEXT})
        with self.assertRaisesRegex(StorageError, 'stale config generation'):
            self.execute('delete', body, ref)
        self.assertEqual(self.closed(), [])

    def test_prepared_only_delete_restart_does_not_cleanup(self):
        body = delete_input()
        before = self.freeze()
        ref = self.crash_or_prepare('delete', 'prepare-only', body)
        self.assertEqual(self.restart('delete', body, ref)['state'], 'absent')
        self.assertEqual(self.freeze(), before)

    def test_cleanup_commit_process_exit_then_reopens_same_tombstone_and_fallback(self):
        self.sql('CREATE TABLE retained (id INTEGER PRIMARY KEY, message_id INTEGER REFERENCES Messages(id))')
        self.sql('INSERT INTO retained VALUES (1,1)')
        self.message('plain deletion')
        body = delete_input()
        original = self.path.read_bytes()
        ref = self.crash_or_prepare('delete', 'after_canonical_commit', body)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(self.target_rows(), [])
        self.assertEqual(self.closed(), [(i.SID,)])
        self.assertEqual(self.sql('SELECT kind,text FROM Messages WHERE id=1'), [('deleted', '')])
        with self.assertRaisesRegex(ApiGenerationError, 'generation_not_found'):
            self.store.accept(i.SID, 'closed fixture', {'api_session': i.SID})
        target = self.sql('SELECT * FROM Messages ORDER BY id')
        result = self.restart('delete', body, ref)
        self.assertEqual((result['state'], result['recovery']), ('committed', 'resumed'))
        self.assertEqual(self.current()['deleted_sessions'][-1],
                         {'id': i.SID, 'provider': 'api', 'deleted_at': DELETED})
        self.assertEqual(self.current()['active_session'], i.NEXT)
        self.assertEqual(self.sql('SELECT * FROM Messages ORDER BY id'), target)

    def test_delete_pending_bypass_reconciles_without_erasing_new_input(self):
        body = delete_input()
        ref = self.crash_or_prepare('delete', 'after_canonical_commit', body)
        self.message('later direct input')
        before = self.path.read_bytes(), self.target_rows()
        self.assertEqual(self.restart('delete', body, ref)['state'], 'reconcile_required')
        self.assertEqual((self.path.read_bytes(), self.target_rows()), before)
        self.assertEqual(self.closed(), [(i.SID,)])

    def test_historical_delete_does_not_remove_later_direct_data(self):
        body = delete_input()
        ref = self.prepare('delete', body)
        self.assertEqual(self.execute('delete', body, ref).state, 'committed')
        self.message('later preserved input')
        before = self.freeze()
        result = self.restart('delete', body, ref)
        self.assertEqual(result['state'], 'already_committed')
        self.assertNotIn('content_deleted', result)
        self.assertEqual(self.freeze(), before)

    def test_revoked_pending_delete_preserves_effect_and_restore_grant_can_publish(self):
        body = delete_input()
        ref = self.crash_or_prepare('delete', 'after_canonical_commit', body)
        before = self.freeze()
        with self.assertRaises(PacketAuthorizationError):
            self.execute('delete', body, ref, recover=True, adapter=self.adapter('delete', packet_guard=lambda _: False))
        denied = self.adapter('delete', guard=lambda ticket: ticket.permission != 'content-delete')
        with self.assertRaises(ConfigAuthorizationError):
            self.execute('delete', body, ref, recover=True, adapter=denied)
        self.assertEqual(self.freeze(), before)
        self.assertEqual(self.restart('delete', body, ref)['state'], 'committed')
        self.assertEqual(self.closed(), [(i.SID,)])


@unittest.skipUnless(os.name == 'posix' and fcntl is not None, 'private POSIX fixtures')
class CanonicalAndPacketBoundaryTests(BoundFixture, unittest.TestCase):
    def test_valid_bound_connections_run_database_list_on_real_create_and_delete_writes(self):
        traces = []
        binding_calls = []
        connect, verify = self.writer._connect, self.writer._canonical_binding

        def trace_connect():
            conn = connect()
            conn.set_trace_callback(traces.append)
            return conn

        def trace_verify(conn):
            binding_calls.append(conn.in_transaction)
            return verify(conn)

        for kind, body in (('create', create_input()), ('delete', delete_input())):
            ref = self.prepare(kind, body)
            traces.clear()
            binding_calls.clear()
            with patch.object(self.writer, '_connect', side_effect=trace_connect), \
                 patch.object(self.writer, '_canonical_binding', side_effect=trace_verify):
                self.assertEqual(self.execute(kind, body, ref).state, 'committed')
            self.assertTrue(binding_calls)
            queries = [sql.lower() for sql in traces]
            pragma = queries.index('pragma database_list')
            insertion = next(n for n, sql in enumerate(queries) if 'insert into gm02c_intent' in sql)
            self.assertLess(pragma, insertion)
            if kind == 'delete':
                self.assertIn(True, binding_calls)
                self.assertEqual(self.closed(), [(i.SID,)])

    def test_both_adapters_reject_redirected_connection_to_equally_valid_DB(self):
        other = self.root / 'other.db'
        other.touch(mode=0o600)
        with closing(sqlite3.connect(self.db)) as main, closing(sqlite3.connect(other)) as clone:
            main.backup(clone)
        with closing(sqlite3.connect(other)) as clone:
            self.assertEqual(tuple(clone.iterdump()), self.dump())
            self.assertEqual(clone.execute('PRAGMA integrity_check').fetchone(), ('ok',))
        before = self.freeze(), other.read_bytes()
        for kind, body in (('create', create_input()), ('delete', delete_input())):
            ref = self.prepare(kind, body)
            for recover in (False, True):
                with self.subTest(kind=kind, recover=recover):
                    trace = []
                    with closing(sqlite3.connect(other)) as redirected:
                        redirected.set_trace_callback(trace.append)
                        with patch.object(self.writer, '_connect', return_value=redirected), \
                             self.assertRaisesRegex(StorageError, 'canonical connection path mismatch'):
                            self.execute(kind, body, ref, recover=recover)
                    self.assertIn('PRAGMA database_list', trace)
                    self.assertFalse(any(sql.startswith(('INSERT', 'UPDATE', 'DELETE')) for sql in trace))
        self.assertEqual((self.freeze(), other.read_bytes()), before)

    def test_private_binding_file_mismatch_rejected_for_both_adapters(self):
        refs = [(kind, body, self.prepare(kind, body))
                for kind, body in (('create', create_input()), ('delete', delete_input()))]
        before = self.freeze()
        path = self.root / '.gm02c-canonical-binding'
        real_path, identity = json.loads(path.read_bytes())
        identity[-1] += 1
        path.write_bytes(json.dumps([real_path, identity], separators=(',', ':')).encode())
        for kind, body, ref in refs:
            with self.subTest(kind=kind), self.assertRaisesRegex(StorageError, 'canonical journal binding mismatch'):
                self.execute(kind, body, ref)
        self.assertEqual(self.freeze(), before)

    def test_rejects_relative_ambiguous_DB_paths_and_wrong_authority_or_writer_namespace(self):
        other = self.root / 'other.db'
        other.touch(mode=0o600)
        writer = ConfigWriter(CommonConfigGate(self.root, enabled=True), self.path, canonical_path=other)
        wrong, _ = make_store(self.root, writer=writer)
        malformed = (
            (dict(relay_db=Path('relay.db')), 'absolute canonical path'),
            (dict(relay_db=self.root / 'sub' / '..' / 'relay.db'), 'absolute canonical path'),
            (dict(relay_db=other), 'bound canonical relay path'),
            (dict(authority=i.fixture_authority(self.path, other)), 'authority resource'),
            (dict(authority=i.fixture_authority(self.root / 'other.json', self.db)), 'authority resource'),
            (dict(store=wrong), 'namespace mismatch'),
            (dict(lock=Lock()), 'fixture dependencies'),
        )
        before = self.freeze()
        for kind, body in (('create', create_input()), ('delete', delete_input())):
            ref = self.prepare(kind, body)
            for deps, error in malformed:
                with self.subTest(kind=kind, error=error), self.assertRaisesRegex(StorageError, error):
                    self.execute(kind, body, ref, adapter=self.adapter(kind, **deps))
        self.assertEqual(self.freeze(), before)

    def test_coordinator_namespace_rejects_an_unresolved_canonical_symlink(self):
        alias = self.root / 'canonical-alias.db'
        alias.symlink_to(self.db)
        writer = ConfigWriter(CommonConfigGate(self.root, enabled=True), self.path, canonical_path=alias)
        bindings = self.binding(writer=writer)
        authority = i.fixture_authority(self.path, alias)
        before = self.freeze()
        for kind, body in (('create', create_input()), ('delete', delete_input())):
            adapter = open_adapter(kind, self.root, bindings, self.lock, authority=authority,
                                   relay_db=alias, store=self.packets)
            with self.subTest(kind=kind), self.assertRaisesRegex(StorageError, 'resolved packet coordinator paths'):
                adapter.prepare(**body, access=packet_access(kind, bindings, body))
        self.assertEqual(self.freeze(), before)

    def test_legacy_sidecar_default_still_works_but_Q_requires_canonical(self):
        with tempfile.TemporaryDirectory() as temporary:
            cfg = Path(temporary) / 'loop.json'
            cfg.touch(mode=0o600)
            cfg.write_text('{}')
            legacy = ConfigWriter(CommonConfigGate(cfg.parent, enabled=True), cfg)
            legacy.install_fixture()
            request = WriteRequest('unchanged-mode', 'fixture.legacy', FRESH, legacy.observe(), '2' * 64, 0, 0)
            self.assertEqual(legacy.write(request, lambda c: c | {'test': True}).state, 'committed')
            self.assertEqual(json.loads(cfg.read_text()), {'test': True})
            self.assertIsNone(legacy.canonical)
            self.assertTrue((cfg.parent / '.gm02c-journal.sqlite').exists())
            self.assertFalse((cfg.parent / '.gm02c-canonical-binding').exists())
            bindings = self.binding(writer=legacy)
            for kind, body in (('create', create_input()), ('delete', delete_input())):
                adapter = open_adapter(kind, self.root, bindings, self.lock, store=self.packets)
                with self.subTest(kind=kind), self.assertRaisesRegex(StorageError, 'bound canonical relay path'):
                    adapter.prepare(**body, access=packet_access(kind, bindings, body))

    def test_identity_sha_and_strict_packet_fields_reject_packet_controlled_dependencies(self):
        for kind, body in (('create', create_input()), ('delete', delete_input())):
            ref = self.prepare(kind, body)
            before = self.freeze()
            for change in ({'principal': 'other'}, {'auth_context': 'new-epoch'}):
                with self.subTest(kind=kind, change=change), self.assertRaisesRegex(StorageError, 'packet scope'):
                    self.execute(kind, body | change, ref)
            with self.assertRaisesRegex(StorageError, 'SHA mismatch'):
                self.execute(kind, body, replace(ref, packet_sha='0' * 64))
            for edit, expect in (
                (lambda a: a.update(recover=True), 'packet fields'),
                (lambda a: a.update(access={}, method='dispatch'), 'packet fields'),
                (lambda a: a.update(upload_dir='/elsewhere'), 'packet fields'),
                (lambda a: a.pop('metadata'), 'packet fields'),
                (lambda a: a.update(canonical_path='/different.sqlite'), 'canonical path mismatch'),
                (lambda a: a['command'].update(command_digest='0' * 64), 'command digest mismatch'),
            ):
                with self.subTest(kind=kind, error=expect):
                    adapter, corrupted = self.malformed(kind, body, ref, edit)
                    with self.assertRaisesRegex(StorageError, expect):
                        self.execute(kind, body, corrupted, adapter=adapter)
            wrong_type = DELETE_CONTRACT if kind == 'create' else CREATE_CONTRACT
            for invalid in ({'contract': wrong_type}, {'version': 2}):
                adapter, corrupted = self.malformed(kind, body, ref, lambda _: None, **invalid)
                with self.assertRaisesRegex(StorageError, 'contract or scope'):
                    self.execute(kind, body, corrupted, adapter=adapter)
            self.assertEqual(self.freeze(), before)

    def test_use_of_same_session_lock_and_reversed_order_checks(self):
        actual_prepare, actual_load = self.packets.prepare, self.packets.load

        def around(call, *args, **kwargs):
            self.assertTrue(self.lock._is_owned())
            self.assertFalse(_GATE.get())
            self.assertFalse(_SQLITE.get())
            return call(*args, **kwargs)

        for kind, body in (('create', create_input()), ('delete', delete_input())):
            with patch.object(self.packets, 'prepare', side_effect=lambda *a, **kw: around(actual_prepare, *a, **kw)), \
                 patch.object(self.packets, 'load', side_effect=lambda *a, **kw: around(actual_load, *a, **kw)):
                ref = self.prepare(kind, body)
                self.assertEqual(self.execute(kind, body, ref, recover=True).state, 'absent')
            with self.writer.gate.hold(), self.assertRaisesRegex(StorageError, 'reverse'):
                self.prepare(kind, body)
            with repository_transaction(), self.assertRaisesRegex(StorageError, 'reverse'):
                self.execute(kind, body, ref)

    def test_preexecution_revocation_at_both_layers_is_effect_free(self):
        for kind, body, permission in (
            ('create', create_input(), 'create'),
            ('delete', delete_input(), 'delete'),
        ):
            ref = self.prepare(kind, body)
            before = self.freeze()
            with self.subTest(kind=kind):
                with self.assertRaises(PacketAuthorizationError):
                    self.execute(kind, body, ref, adapter=self.adapter(kind, packet_guard=lambda _: False))
                denied = self.adapter(kind, guard=lambda ticket: ticket.permission != permission)
                with self.assertRaises(ConfigAuthorizationError):
                    self.execute(kind, body, ref, adapter=denied)
                self.assertEqual(self.freeze(), before)

    def test_cross_operation_refs_from_Q_and_actual_N_O_P_are_rejected(self):
        creation, deletion = create_input(), delete_input()
        create_ref = self.prepare('create', creation)
        delete_ref = self.prepare('delete', deletion)
        with self.assertRaisesRegex(StorageError, 'packet scope'):
            self.execute('delete', deletion | {'request_id': create_ref.request_id}, create_ref)
        with self.assertRaisesRegex(StorageError, 'packet scope'):
            self.execute('create', creation | {'request_id': delete_ref.request_id}, delete_ref)
        dependencies = dict(relay_db=self.db, bindings=self.bindings, guard=i.allow, session_lock=self.lock,
                            packet_store=self.packets, enabled=True)
        branch = PrivateApiFork(self.authority, **dependencies)
        b = dict(request_id='branch-other', target='independent', principal=PRINCIPAL, auth_context=EPOCH)
        branch_ref = branch.prepare(**b, source=i.SID, message_id=1, title='Independent', created_at=CREATED,
                                    access=branch_packet_access(self.bindings, **b))
        version = PrivateApiVersionCreate(self.authority, **dependencies)
        alloc = version_allocation(root=i.SID, source=i.SID, mode='edit', message_id=1)
        access = version_create_packet_access(self.bindings, target=alloc.target, request_id=alloc.request_id,
                                             principal=alloc.principal, auth_context=alloc.auth_context)
        version_ref = version.prepare(alloc, access=access)
        self.assertEqual(version.execute(alloc.root, alloc.target, version_ref, access=access,
                                        principal=PRINCIPAL, auth_context=EPOCH).state, 'committed')
        selector = PrivateVersionSelection(self.authority, **dependencies)
        selected = dict(root=i.SID, request_id='selection-other', principal=PRINCIPAL, auth_context=EPOCH)
        selection_ref = selector.prepare(**selected, version_id=alloc.target, created_at=i.STAMP,
                                         access=selection_packet_access(self.bindings, **selected))
        group = PrivateApiGroupDelete(self.authority, **dependencies)
        n = dict(root=i.SID, request_id='group-other', principal=PRINCIPAL, auth_context=EPOCH)
        group_ref = group.prepare(**n, fallback_session_id=i.NEXT, deleted_at=DELETED,
                                  access=group_delete_packet_access(self.bindings, **n))
        before = self.freeze()
        for ref in (branch_ref, selection_ref, version_ref, group_ref):
            for kind, body in (('create', creation), ('delete', deletion)):
                with self.subTest(kind=kind, request=ref.request_id), self.assertRaisesRegex(StorageError, 'packet scope'):
                    self.execute(kind, body | {'request_id': ref.request_id}, ref)
        self.assertEqual(self.freeze(), before)
