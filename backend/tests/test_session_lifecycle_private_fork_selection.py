"""Offline tests for the two fixed H/J adapters and their different reopen semantics."""

from contextlib import ExitStack
from dataclasses import asdict, replace
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Lock, RLock
import unittest
from unittest.mock import patch

from backend import web_session_context as context
from backend.session_lifecycle_codec import StorageError
from backend.session_lifecycle_command_bindings import ConfigAuthorizationError
from backend.session_lifecycle_config_writer import WriteRequest
from backend.session_lifecycle_coordination import _GATE, _SQLITE, fcntl, repository_transaction
from backend.session_lifecycle_private_fork_selection import (
    BRANCH_CONTRACT, SELECTION_CONTRACT, PrivateApiFork, PrivateVersionSelection,
    branch_packet_access, selection_packet_access,
)
from backend.session_lifecycle_private_group_delete import PrivateApiGroupDelete, group_delete_packet_access
from backend.session_lifecycle_private_packets import (
    PacketAuthorizationError, PacketConflict, PacketReference, PrivateRequestPacketStore,
)
from backend.session_lifecycle_private_version_create import PrivateApiVersionCreate, version_create_packet_access
from backend.tests import test_session_lifecycle_api_fork as h
from backend.tests import test_session_lifecycle_version_selection as j
from backend.tests.test_session_lifecycle_api_versions import allocation as version_allocation
from backend.tests.test_session_lifecycle_private_packets import NETWORK_CALLS, make_store

P = 'backend.session_lifecycle_private_fork_selection.'
H = 'backend.session_lifecycle_api_fork.'
J = 'backend.session_lifecycle_version_selection.'
PRINCIPAL, EPOCH = 'alice', 'epoch-1'


def adapter_at(kind, folder, bindings, lock, *, guard=h.allow, packet_guard=h.allow, store=None, authority=None):
    cfg, db = folder / 'loop.json', folder / 'relay.db'
    if store is None:
        store, _ = make_store(folder, writer=bindings.writer, authorize=packet_guard)
    return kind(authority or h.fixture_authority(cfg, db), relay_db=db, bindings=bindings, guard=guard,
                session_lock=lock, packet_store=store, enabled=True)


def branch_input(**changes):
    return dict(source=h.SID, message_id=2, target=h.TARGET, title=h.TITLE, request_id=h.RID,
                created_at=h.STAMP, principal=PRINCIPAL, auth_context=EPOCH) | changes


def selection_input(target, **changes):
    return dict(root=j.ROOT, version_id=target, request_id=j.RID, created_at=j.STAMP,
                principal=PRINCIPAL, auth_context=EPOCH) | changes


def prepare_branch(adapter, bindings, body):
    scope = {k: body[k] for k in ('target', 'request_id', 'principal', 'auth_context')}
    return adapter.prepare(**body, access=branch_packet_access(bindings, **scope))


def prepare_selection(adapter, bindings, body):
    scope = {k: body[k] for k in ('root', 'request_id', 'principal', 'auth_context')}
    return adapter.prepare(**body, access=selection_packet_access(bindings, **scope))


def execute_branch(adapter, bindings, body, reference, *, recover=False):
    scope = {k: body[k] for k in ('target', 'request_id', 'principal', 'auth_context')}
    return adapter.execute(body['source'], body['target'], reference, access=branch_packet_access(bindings, **scope),
                           principal=body['principal'], auth_context=body['auth_context'], recover=recover)


def execute_selection(adapter, bindings, body, reference, *, recover=False):
    scope = {k: body[k] for k in ('root', 'request_id', 'principal', 'auth_context')}
    return adapter.execute(body['root'], body['version_id'], reference, access=selection_packet_access(bindings, **scope),
                           principal=body['principal'], auth_context=body['auth_context'], recover=recover)


WORKER = """
from contextlib import ExitStack
from dataclasses import asdict
import json, os, sys
from pathlib import Path
from threading import RLock
from unittest.mock import patch
from backend.session_lifecycle_private_packets import PacketReference
from backend.tests.test_session_lifecycle_private_fork_selection import (
    H, J, P, NETWORK_CALLS, PrivateApiFork, PrivateVersionSelection,
    adapter_at, execute_branch, execute_selection, h, j, prepare_branch, prepare_selection,
)

folder, kind, phase = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
args = json.loads(sys.argv[4])
fault = lambda name: os._exit(76) if name == phase else None
cfg, db = folder / 'loop.json', folder / 'relay.db'
if kind == 'branch':
    from backend.session_lifecycle_command_bindings import ConfigCommandBindings
    from backend.session_lifecycle_config_writer import ConfigWriter
    from backend.session_lifecycle_coordination import CommonConfigGate

    writer = ConfigWriter(CommonConfigGate(folder, enabled=True), cfg, canonical_path=db)
    bindings = ConfigCommandBindings(writer, h.authorize, identity_key=h.KEY, enabled=True, fault=fault)
    adapter_type, prepare, execute = PrivateApiFork, prepare_branch, execute_branch
    preflight, core = 'prepare_api_branch', H
    repeated = ('_prefix', 'CanonicalBranchEffect.apply')
else:
    bindings = j.binding(cfg, db, fault=fault)
    adapter_type, prepare, execute = PrivateVersionSelection, prepare_selection, execute_selection
    preflight, core, repeated = 'read_api_version_selection_snapshot', J, ('_observe', 'CanonicalSelectionEffect.apply')

with ExitStack() as stack:
    for name in NETWORK_CALLS:
        stack.enter_context(patch(name, side_effect=AssertionError('network blocked in worker')))
    for name in ('backend.web_session_fork.fork_conversation', 'backend.web_message_versions.select_version',
                 'backend.web_message_versions.prepare', 'backend.web_message_versions.finish'):
        stack.enter_context(patch(name, side_effect=AssertionError('legacy entry point reached')))
    lock = RLock()
    adapter = adapter_at(adapter_type, folder, bindings, lock)
    if phase in ('recover', 'race'):
        ref = PacketReference(**json.loads(sys.argv[5]))
        stack.enter_context(patch(P + preflight, side_effect=AssertionError('preflight repeated')))
        if phase == 'recover':
            for name in repeated:
                stack.enter_context(patch(core + name, side_effect=AssertionError('effect repeated')))
            if kind == 'branch':
                from backend.session_lifecycle_api_fork import _context

                def target_context(conn, session, schemas):
                    assert session == args['target'], 'source context read during recovery'
                    return _context(conn, session, schemas)

                stack.enter_context(patch(H + '_context', side_effect=target_context))
        else:
            print('ready', flush=True)
            input()
        receipt = execute(adapter, bindings, args, ref, recover=phase == 'recover')
        print(json.dumps(asdict(receipt)), flush=True)
    else:
        ref = prepare(adapter, bindings, args)
        print(json.dumps(asdict(ref)), flush=True)
        if phase != 'prepare-only':
            execute(adapter, bindings, args, ref)
"""


class DisabledPacketAdapterTests(unittest.TestCase):
    def test_both_adapters_disabled_before_any_io(self):
        with patch.object(os, 'stat', side_effect=AssertionError('filesystem touched')):
            with self.assertRaisesRegex(StorageError, 'disabled'):
                PrivateApiFork().prepare(**branch_input(), access=None)
            with self.assertRaisesRegex(StorageError, 'disabled'):
                PrivateVersionSelection().prepare(**selection_input('version'), access=None)
            for cls in (PrivateApiFork, PrivateVersionSelection):
                with self.subTest(cls=cls), self.assertRaisesRegex(StorageError, 'disabled'):
                    cls().execute(j.ROOT, h.TARGET, None, access=None, principal=PRINCIPAL, auth_context=EPOCH)


class ReopenFixture:
    def init_packets(self):
        self.packet_root = self.root / 'packets'
        self.packet_root.mkdir(mode=0o700)
        self.packet_store, self.namespace = make_store(self.root, writer=self.bindings.writer)
        self.adapter = self.new_adapter(store=self.packet_store)
        self.enterContext(patch('socket.create_connection', side_effect=AssertionError('network blocked')))

    def new_adapter(self, **options):
        return adapter_at(self.adapter_type, self.root, self.bindings, self.lock, **options)

    def slot(self, ref):
        return self.packet_root / self.packet_store._slot(ref.request_id)

    def child(self, phase, body, ref=None):
        if ref is not None:
            identity_keys = ('source', 'target') if self.kind == 'branch' else ('root', 'version_id')
            keys = (*identity_keys, 'request_id', 'principal', 'auth_context')
            body = {key: body[key] for key in keys}
        args = [sys.executable, '-u', '-c', WORKER, str(self.root), self.kind, phase, json.dumps(body)]
        if ref is not None:
            args.append(json.dumps(asdict(ref)))
        return subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)

    def child_prepare(self, phase, body):
        with self.child(phase, body) as process:
            stdout, stderr = process.communicate(timeout=30)
            self.assertEqual((process.returncode, stderr), (0 if phase == 'prepare-only' else 76, ''), stderr)
            return PacketReference(**json.loads(stdout))

    def child_recover(self, body, ref):
        with self.child('recover', body, ref) as process:
            stdout, stderr = process.communicate(timeout=30)
            self.assertEqual((process.returncode, stderr), (0, ''), stderr)
            return json.loads(stdout)

    def change_config(self, transform):
        writer = self.bindings.writer
        current = writer.observe()
        rid = f'fixture-{current.generation}'
        writer.write(WriteRequest(rid, 'fixture.change', j.ROOT, current, '1' * 64, 0, 0), transform)

    def freeze_state(self):
        return self.path.read_bytes(), self.db.read_bytes(), self.dump()

    def alternate_packet(self, ref, access, change, *, version=1, contract=None):
        value = json.loads(self.slot(ref).read_bytes())
        directory = tempfile.TemporaryDirectory(dir=self.root, prefix='alternate-packets-')
        self.addCleanup(directory.cleanup)
        store = PrivateRequestPacketStore(Path(directory.name), namespace=self.packet_store._namespace,
                                          authorize=h.allow, validate_arguments=h.allow, enabled=True)
        args = value['arguments']
        change(args)
        other = store.prepare(access, contract=contract or value['contract'], contract_version=version,
                              created_at=value['created_at'], arguments=args)
        return self.new_adapter(store=store), other


@unittest.skipUnless(os.name == 'posix' and fcntl is not None, 'private POSIX fixtures')
class PrivateBranchTests(ReopenFixture, unittest.TestCase):
    adapter_type = PrivateApiFork
    kind = 'branch'
    reset = h.ApiBranchTests.reset
    sql = h.ApiBranchTests.sql
    message = h.ApiBranchTests.message
    binding = h.ApiBranchTests.binding
    target_rows = h.ApiBranchTests.target_rows
    dump = h.ApiBranchTests.dump
    state = h.ApiBranchTests.state
    tables = h.ApiBranchTests.tables
    current = h.ApiBranchTests.current

    def setUp(self):
        h.ApiBranchTests.setUp(self)
        self.lock = RLock()
        self.init_packets()

    def prepare(self, body=None, adapter=None):
        return prepare_branch(adapter or self.adapter, self.bindings, body or branch_input())

    def execute(self, reference, body=None, *, recover=False, adapter=None):
        return execute_branch(adapter or self.adapter, self.bindings, body or branch_input(), reference, recover=recover)

    def test_prepare_preserves_exact_h_metadata_allocation_and_command_without_writes(self):
        before = self.freeze_state()
        expected = h.fixture_branch(self.path, self.db, bindings=self.bindings)
        ref = self.prepare()
        self.assertEqual(self.freeze_state(), before)
        packet = json.loads(self.slot(ref).read_bytes())
        self.assertEqual((packet['contract'], packet['scope']['target'], packet['namespace_binding']),
                         (BRANCH_CONTRACT, h.TARGET, self.namespace))
        args = packet['arguments']
        allocation = asdict(expected.allocation)
        metadata = asdict(expected.snapshot.metadata)
        for fields in (allocation['target'], metadata):
            del fields['principal'], fields['auth_context']
        json_struct = lambda value: json.loads(json.dumps(value))
        self.assertEqual(args['allocation'], json_struct(allocation))
        self.assertEqual(args['metadata'], json_struct(metadata))
        evidence = asdict(expected.snapshot)
        del evidence['metadata']
        self.assertEqual(args['snapshot'], json_struct(evidence))
        self.assertEqual(args['command']['command_digest'], expected.command.command_digest)
        for literal in (b'First', b'Second', b'fixture.txt', EPOCH.encode()):
            self.assertNotIn(literal, self.slot(ref).read_bytes())
        with patch(P + 'publish_api_branch', return_value=object()) as publish, \
             patch(P + 'prepare_api_branch', side_effect=AssertionError('fresh preflight on execute')):
            self.assertIs(self.execute(ref), publish.return_value)
        authority, source, body, path, restored = publish.call_args.args
        self.assertEqual((source, body, path), (h.SID, {'request_id': h.RID, 'message_id': 2, 'mode': 'branch'}, self.db))
        self.assertEqual((restored.allocation, restored.snapshot, restored.command),
                         (expected.allocation, expected.snapshot, expected.command))
        self.assertEqual(self.freeze_state(), before)
        self.assertEqual(list(self.packet_root.iterdir()), [self.slot(ref)])

    def test_h_rejects_version_relationship_and_non_api_source(self):
        self.sql('CREATE TABLE web_message_versions (version_id TEXT, root_id TEXT, parent_id TEXT)')
        self.sql('INSERT INTO web_message_versions VALUES (?,?,?)', ('alternative', h.SID, h.SID))
        with self.assertRaisesRegex(StorageError, 'version'):
            self.prepare()
        self.sql('DROP TABLE web_message_versions')
        self.change_config(lambda cfg: cfg | {'sessions': [cfg['sessions'][0] | {'provider': 'codex'}]})
        with self.assertRaisesRegex(StorageError, 'ordinary API branch source'):
            self.prepare()
        self.assertEqual(list(self.packet_root.iterdir()), [])

    def test_h_rejects_stale_prefix_context_and_generation_without_refresh(self):
        actions = (
            lambda: self.sql("UPDATE messages SET text='changed boundary' WHERE id=2"),
            lambda: context.save(self.db, h.SID, {'revision': 0, 'config': context.defaults()}),
            lambda: self.change_config(lambda cfg: cfg | {'history_n': 8}),
        )
        for index, change in enumerate(actions):
            body = branch_input(request_id=f'stale-branch-{index}')
            ref = self.prepare(body)
            change()
            before = self.freeze_state()
            with self.subTest(index=index), patch(P + 'prepare_api_branch', side_effect=AssertionError('refresh')):
                with self.assertRaisesRegex(StorageError, 'prefix or context changed|stale config|namespace changed'):
                    self.execute(ref, body)
            self.assertEqual(self.freeze_state(), before)
        self.assertNotIn('gm02h_forks', self.tables())

    def test_h_rejects_target_namespace_occupation_and_tombstone(self):
        ref = self.prepare()
        self.message('preexisting target', sid=h.TARGET)
        with self.assertRaisesRegex(StorageError, 'namespace|conflict'):
            self.execute(ref)
        self.sql('DELETE FROM messages WHERE id>2')
        self.change_config(lambda cfg: cfg | {'deleted_sessions': [*cfg['deleted_sessions'],
                            {'id': h.TARGET, 'provider': 'api', 'deleted_at': h.STAMP}]})
        with self.assertRaisesRegex(StorageError, 'stale config|tombstone'):
            self.execute(ref)
        self.assertNotIn('gm02h_forks', self.tables())

    def test_prepared_branch_rejects_a_new_source_version_relationship(self):
        ref = self.prepare()
        self.sql('CREATE TABLE web_message_versions (version_id TEXT, root_id TEXT, parent_id TEXT)')
        self.sql('INSERT INTO web_message_versions VALUES (?,?,?)', ('alternative', h.SID, h.SID))
        before = self.freeze_state()
        with self.assertRaisesRegex(StorageError, 'version|namespace'):
            self.execute(ref)
        self.assertEqual(self.freeze_state(), before)

    def test_branch_packet_rejects_bad_allocation_metadata_and_command(self):
        ref = self.prepare()
        access = branch_packet_access(self.bindings, target=h.TARGET, request_id=h.RID,
                                      principal=PRINCIPAL, auth_context=EPOCH)
        before = self.freeze_state()
        for change, error in (
            (lambda args: args['allocation']['target'].update(activate=True), 'inactive ordinary'),
            (lambda args: args['metadata']['rows'][0].pop('provider'), 'packet fields'),
            (lambda args: args['snapshot'].update(message_ids=[2, 2]), 'prefix evidence'),
            (lambda args: args['command'].update(action='version.selection.api.v1'), 'command scope'),
            (lambda args: args.update(method='fork_conversation'), 'packet fields'),
        ):
            with self.subTest(error=error):
                adapter, malformed = self.alternate_packet(ref, access, change)
                with self.assertRaisesRegex(StorageError, error):
                    self.execute(malformed, adapter=adapter)
        self.assertEqual(self.freeze_state(), before)

    def test_prepared_only_reopen_returns_absent_without_copy(self):
        body = branch_input()
        before = self.freeze_state()
        ref = self.child_prepare('prepare-only', body)
        self.assertEqual(self.child_recover(body, ref)['state'], 'absent')
        self.assertEqual(self.freeze_state(), before)

    def test_real_post_copy_crash_reopens_exact_row_and_context_without_recopy(self):
        source_context = {**context.defaults(), 'tone': 'original H context'}
        context.save(self.db, h.SID, {'revision': 0, 'config': source_context})
        body = branch_input(title='Caller fixed · 分支', created_at='2026-11-30T08:00:01.123+00:00')
        ref = self.child_prepare('after_canonical_commit', body)
        self.assertEqual([row['id'] for row in self.current()['sessions']], [h.SID])
        target_rows = self.target_rows()
        target_context = self.sql('SELECT * FROM web_session_context WHERE root_id=?', (h.TARGET,))
        self.assertEqual(len(target_rows), 2)
        self.assertEqual(len(target_context), 1)
        self.assertEqual(json.loads(target_context[0][2])['tone'], 'original H context')
        self.message('Later source message')
        before_packet = self.slot(ref).read_bytes()
        result = self.child_recover(body, ref)
        self.assertEqual((result['state'], result['recovery']), ('committed', 'resumed'))
        self.assertEqual(self.current()['sessions'][-1], {'id': h.TARGET, 'title': body['title'], 'since_id': 0,
                         'created_at': body['created_at'], 'provider': 'api', 'pinned': False})
        self.assertEqual(self.current()['active_session'], h.SID)
        self.assertEqual(self.target_rows(), target_rows)
        self.assertEqual(self.sql('SELECT * FROM web_session_context WHERE root_id=?', (h.TARGET,)), target_context)
        self.assertEqual(self.slot(ref).read_bytes(), before_packet)

    def test_pending_ingress_reconciles_and_preserves_target_messages(self):
        body = branch_input()
        ref = self.child_prepare('after_canonical_commit', body)
        self.message('bypass target input', sid=h.TARGET)
        before = self.path.read_bytes(), self.target_rows()
        self.assertEqual(self.child_recover(body, ref)['state'], 'reconcile_required')
        self.assertEqual((self.path.read_bytes(), self.target_rows()), before)
        self.assertEqual(self.sql('SELECT COUNT(*) FROM gm02h_forks'), [(1,)])

    def test_historical_branch_replay_leaves_later_target_history_and_missing_ref_cannot_scan(self):
        ref = self.prepare()
        self.assertEqual(self.execute(ref).state, 'committed')
        self.message('later target history', sid=h.TARGET)
        before = self.freeze_state()
        self.assertEqual(self.child_recover(branch_input(), ref)['state'], 'already_committed')
        self.assertEqual(self.freeze_state(), before)
        with self.assertRaisesRegex(StorageError, 'explicit P packet reference'):
            self.execute(None, recover=True)
        self.assertEqual({name for name in dir(self.adapter) if not name.startswith('_')},
                         {'prepare', 'execute', 'cross_store_atomic', 'production_supported',
                          'automatic_recovery_supported'})

    def test_h_pending_recovery_uses_current_packet_and_domain_authorization(self):
        body = branch_input()
        ref = self.child_prepare('after_canonical_commit', body)
        before = self.freeze_state()
        with self.assertRaises(PacketAuthorizationError):
            self.execute(ref, recover=True, adapter=self.new_adapter(packet_guard=lambda _: False))
        with self.assertRaises(ConfigAuthorizationError):
            self.execute(ref, recover=True,
                         adapter=self.new_adapter(guard=lambda ticket: ticket.permission != 'context-copy'))
        self.assertEqual(self.freeze_state(), before)
        self.assertEqual(self.child_recover(body, ref)['state'], 'committed')

    def test_real_h_snapshot_over_256_kib_is_rejected_without_truncation(self):
        rows = [{'id': f'extra-session-{i:03d}', 'title': '🌊' * 120, 'provider': 'api'} for i in range(502)]
        self.change_config(lambda cfg: cfg | {'sessions': [*cfg['sessions'], *rows]})
        before = self.freeze_state()
        with self.assertRaisesRegex(StorageError, 'packet exceeds byte limit'):
            self.prepare()
        self.assertEqual(self.freeze_state(), before)
        self.assertEqual(list(self.packet_root.iterdir()), [])

    def test_existing_o_version_create_reference_cannot_invoke_either_p_entrypoint(self):
        self.message('Unattached prompt')
        self.message('Versionable response', kind='reply', direction='out')
        item = version_allocation(message_id=4)
        other = adapter_at(PrivateApiVersionCreate, self.root, self.bindings, self.lock, store=self.packet_store)
        ref = other.prepare(item, access=version_create_packet_access(
            self.bindings, target=item.target, request_id=item.request_id, principal=item.principal,
            auth_context=item.auth_context,
        ))
        with self.assertRaisesRegex(StorageError, 'packet scope'):
            self.execute(ref, branch_input(target=item.target, request_id=item.request_id))
        select = adapter_at(PrivateVersionSelection, self.root, self.bindings, self.lock, store=self.packet_store)
        with self.assertRaisesRegex(StorageError, 'packet scope'):
            execute_selection(select, self.bindings, selection_input(item.target, request_id=item.request_id), ref)


@unittest.skipUnless(os.name == 'posix' and fcntl is not None, 'private POSIX fixtures')
class PrivateSelectionTests(ReopenFixture, unittest.TestCase):
    adapter_type = PrivateVersionSelection
    kind = 'selection'
    reset = j.ApiVersionSelectionTests.reset
    msg = j.ApiVersionSelectionTests.msg
    legacy_version = j.ApiVersionSelectionTests.legacy_version
    sql = j.ApiVersionSelectionTests.sql
    current = j.ApiVersionSelectionTests.current
    generation = j.ApiVersionSelectionTests.generation
    dump = j.ApiVersionSelectionTests.dump
    journal = j.ApiVersionSelectionTests.journal

    def setUp(self):
        j.ApiVersionSelectionTests.setUp(self)
        self.init_packets()

    def prepare(self, body=None, adapter=None):
        return prepare_selection(adapter or self.adapter, self.bindings, body or selection_input(self.a))

    def execute(self, ref, body=None, *, recover=False, adapter=None):
        return execute_selection(adapter or self.adapter, self.bindings, body or selection_input(self.a), ref,
                                 recover=recover)

    def scope(self, body):
        fields = {k: body[k] for k in ('root', 'request_id', 'principal', 'auth_context')}
        return selection_packet_access(self.bindings, **fields)

    def test_j_prepare_persists_exact_snapshot_and_command_without_writes(self):
        original = j.plan(self.db, self.a, self.bindings, self.lock)
        before = self.freeze_state()
        ref = self.prepare()
        self.assertEqual(self.freeze_state(), before)
        raw = self.slot(ref).read_bytes()
        packet = json.loads(raw)
        self.assertEqual((packet['contract'], packet['scope']['target'], packet['scope']['request_id']),
                         (SELECTION_CONTRACT, j.ROOT, j.RID))
        expected = asdict(original.snapshot)
        del expected['principal'], expected['auth_context']
        self.assertEqual(packet['arguments']['snapshot'], json.loads(json.dumps(expected)))
        self.assertEqual(packet['arguments']['command']['command_digest'], original.command.command_digest)
        for literal in (b'A private message', b'A private title', b'fixture-private-route-key', EPOCH.encode()):
            self.assertNotIn(literal, raw)
        with patch(P + 'select_api_version', return_value=object()) as select, \
             patch(P + 'read_api_version_selection_snapshot', side_effect=AssertionError('reobserve')):
            self.assertIs(self.execute(ref), select.return_value)
        _, root, body, db, candidate = select.call_args.args
        self.assertEqual((root, body, db), (j.ROOT, {'version_id': self.a}, self.db))
        self.assertEqual((candidate.snapshot, candidate.command), (original.snapshot, original.command))
        self.assertIs(candidate.session_lock, self.lock)
        self.assertEqual(self.freeze_state(), before)

    def test_j_executes_only_sql_and_leaves_noop_generation_unchanged(self):
        messages = self.sql('SELECT * FROM messages ORDER BY id')
        cfg = self.path.stat().st_ino, self.path.read_bytes()
        first = self.execute(self.prepare())
        self.assertEqual((first.state, first.committed_generation, self.current()), ('committed', 1, [(self.a,)]))
        self.assertFalse(first.runtime_selection_confirmed)
        noop = selection_input(self.a, request_id='select-noop')
        ref = self.prepare(noop)
        no_op = self.execute(ref, noop)
        self.assertEqual((no_op.previous_selection, no_op.committed_generation), (self.a, 1))
        self.assertEqual(self.execute(ref, noop), replace(no_op, state='already_committed'))
        self.assertEqual(self.generation(), 1)
        self.assertEqual(len(self.journal()), 2)
        self.assertEqual((self.path.stat().st_ino, self.path.read_bytes()), cfg)
        self.assertEqual(self.sql('SELECT * FROM messages ORDER BY id'), messages)

    def test_j_rejects_stale_selection_graph_job_and_generation(self):
        original = self.sql('SELECT parent_id FROM web_message_versions WHERE version_id=?', (self.b,))[0][0]
        steps = (
            (lambda: self.sql('INSERT INTO web_version_selections VALUES (?,?)', (j.ROOT, self.b)),
             lambda: self.sql('DELETE FROM web_version_selections'), 'stale version selection'),
            (lambda: self.sql('UPDATE web_message_versions SET parent_id=? WHERE version_id=?', ('missing', self.b)),
             lambda: self.sql('UPDATE web_message_versions SET parent_id=? WHERE version_id=?', (original, self.b)),
             'version parent'),
            (lambda: self.sql('INSERT INTO api_web_closed_sessions VALUES (?)', (self.a,)),
             lambda: self.sql('DELETE FROM api_web_closed_sessions'), 'closed|block'),
            (lambda: self.change_config(lambda cfg: cfg | {'history_n': 99}), lambda: None, 'stale config'),
        )
        for i, (mutate, restore, error) in enumerate(steps):
            body = selection_input(self.a, request_id=f'stale-select-{i}')
            ref = self.prepare(body)
            mutate()
            before = self.freeze_state()
            with self.subTest(i=i), patch(P + 'read_api_version_selection_snapshot',
                                           side_effect=AssertionError('snapshot refresh')):
                with self.assertRaisesRegex(StorageError, error):
                    self.execute(ref, body)
            self.assertEqual(self.freeze_state(), before)
            restore()

    def test_j_honors_changed_job_and_tool_evidence(self):
        item = self.store.accept(self.a, 'fixture prompt', {'api_session': self.a})
        self.store.finish(self.a, item['id'], status='completed', text='fixture reply')
        ref = self.prepare()
        self.sql('UPDATE api_web_generations SET ended_at=ended_at+1 WHERE session_id=?', (self.a,))
        with self.assertRaisesRegex(StorageError, 'stale version selection'):
            self.execute(ref)
        body = selection_input(self.a, request_id='tool-change')
        ref = self.prepare(body)
        self.sql('CREATE TABLE web_mcp_actions (session_id TEXT)')
        self.sql('INSERT INTO web_mcp_actions VALUES (?)', (self.b,))
        before = self.freeze_state()
        with self.assertRaises(StorageError):
            self.execute(ref, body)
        self.assertEqual(self.freeze_state(), before)
        self.assertEqual((self.current(), self.generation(), self.journal()), ([], 0, []))

    def test_current_domain_and_packet_authorization_are_both_required(self):
        ref = self.prepare()
        before = self.freeze_state()
        with self.assertRaises(PacketAuthorizationError):
            self.execute(ref, adapter=self.new_adapter(packet_guard=lambda _: False))
        denied_group = self.new_adapter(guard=lambda ticket: ticket.session_id != self.b)
        with self.assertRaises(ConfigAuthorizationError):
            self.execute(ref, adapter=denied_group)
        with self.assertRaises(ConfigAuthorizationError):
            self.prepare(selection_input(self.a, request_id='denied'), denied_group)
        self.assertEqual(self.freeze_state(), before)
        self.execute(ref)
        with self.assertRaises(ConfigAuthorizationError):
            self.execute(ref, recover=True, adapter=denied_group)

    def test_prepared_only_j_reopens_as_absent_and_does_not_create_a_receipt(self):
        body = selection_input(self.a)
        before = self.freeze_state()
        ref = self.child_prepare('prepare-only', body)
        self.assertEqual(self.child_recover(body, ref)['state'], 'absent')
        self.assertEqual(self.freeze_state(), before)

    def test_lost_response_j_process_replay_does_not_advance_or_replace_newer_selection(self):
        self.sql('INSERT INTO web_version_selections VALUES (?,?)', (j.ROOT, j.ROOT))
        body = selection_input(self.a)
        cfg = self.path.read_bytes()
        ref = self.child_prepare('after_canonical_commit', body)
        self.assertEqual((self.current(), self.generation(), len(self.journal())), ([(self.a,)], 1, 1))
        first = self.child_recover(body, ref)
        self.assertEqual((first['state'], first['previous_selection'], first['committed_generation']),
                         ('already_committed', j.ROOT, 1))
        newer = selection_input(self.b, request_id='newer')
        second = self.execute(self.prepare(newer), newer)
        self.assertEqual((second.previous_selection, second.committed_generation), (self.a, 2))
        before = self.freeze_state()
        self.assertEqual(self.child_recover(body, ref), first)
        self.assertEqual(self.freeze_state(), before)
        self.assertEqual((self.current(), self.generation(), len(self.journal())), ([(self.b,)], 2, 2))
        self.assertEqual(self.path.read_bytes(), cfg)

    def test_two_explicit_j_processes_share_one_effect_and_receipt(self):
        body = selection_input(self.a)
        ref = self.prepare(body)
        with self.child('race', body, ref) as left, self.child('race', body, ref) as right:
            for child in (left, right):
                self.assertEqual(child.stdout.readline(), 'ready\n')
            for child in (left, right):
                child.stdin.write('\n')
                child.stdin.flush()
            receipts = []
            for child in (left, right):
                stdout, stderr = child.communicate(timeout=30)
                self.assertEqual((child.returncode, stderr), (0, ''))
                receipts.append(json.loads(stdout))
        self.assertCountEqual([receipt['state'] for receipt in receipts], ['committed', 'already_committed'])
        self.assertEqual({r['committed_generation'] for r in receipts}, {1})
        self.assertEqual((self.generation(), len(self.journal())), (1, 1))

    def test_same_selection_request_id_cannot_change_target(self):
        ref = self.prepare()
        before = self.slot(ref).read_bytes()
        with self.assertRaises(PacketConflict):
            self.prepare(selection_input(self.b))
        with self.assertRaisesRegex(StorageError, 'root or target mismatch'):
            self.execute(ref, selection_input(self.b))
        self.assertEqual(self.slot(ref).read_bytes(), before)

    def test_branch_selection_and_actual_n_group_delete_references_are_isolated(self):
        self.msg('external')
        branch = adapter_at(PrivateApiFork, self.root, self.bindings, self.lock, store=self.packet_store)
        b_body = branch_input(source='external', message_id=self.sql('SELECT MAX(id) FROM messages')[0][0])
        br = prepare_branch(branch, self.bindings, b_body)
        sr = self.prepare()
        with self.assertRaisesRegex(StorageError, 'packet scope'):
            self.execute(br, selection_input(self.a, request_id=b_body['request_id']))
        with self.assertRaisesRegex(StorageError, 'packet scope'):
            execute_branch(branch, self.bindings, b_body | {'request_id': j.RID}, sr)
        n = adapter_at(PrivateApiGroupDelete, self.root, self.bindings, self.lock, store=self.packet_store)
        identity = dict(root=j.ROOT, request_id='n-other', principal=PRINCIPAL, auth_context=EPOCH)
        nr = n.prepare(**identity, fallback_session_id='external', deleted_at=j.STAMP,
                       access=group_delete_packet_access(self.bindings, **identity))
        with self.assertRaisesRegex(StorageError, 'packet scope'):
            self.execute(nr, selection_input(self.a, request_id=identity['request_id']))
        with self.assertRaisesRegex(StorageError, 'packet scope'):
            execute_branch(branch, self.bindings, b_body | {'request_id': identity['request_id']}, nr)

    def test_strict_packet_schema_command_and_runtime_arguments(self):
        body = selection_input(self.a)
        ref = self.prepare()
        before = self.freeze_state()
        for mutation, error in (
            (lambda a: a.update(method='select_version'), 'packet fields'),
            (lambda a: a.update(recover=True), 'packet fields'),
            (lambda a: a.update(access={}), 'packet fields'),
            (lambda a: a['snapshot'].pop('graph_digest'), 'packet fields'),
            (lambda a: a['snapshot'].update(seal='bad'), 'invalid lifecycle checkpoint'),
            (lambda a: a['snapshot'].update(database=['/other/relay.db', [1, 2]]), 'canonical path mismatch'),
            (lambda a: a['snapshot'].update(seal='0' * 64), 'invalid command input digest'),
            (lambda a: a['command'].update(target=self.a), 'command scope'),
        ):
            with self.subTest(error=error):
                adapter, other = self.alternate_packet(ref, self.scope(body), mutation)
                with self.assertRaisesRegex(StorageError, error):
                    self.execute(other, adapter=adapter)
        for options in ({'version': 2}, {'contract': BRANCH_CONTRACT}):
            other, packet = self.alternate_packet(ref, self.scope(body), lambda _: None, **options)
            with self.assertRaisesRegex(StorageError, 'contract or scope'):
                self.execute(packet, adapter=other)
        slot = self.slot(ref)
        raw = json.loads(slot.read_bytes())
        raw['schema'] = 'invalid-schema'
        encoded = json.dumps(raw, ensure_ascii=False, separators=(',', ':'), sort_keys=True).encode()
        slot.write_bytes(encoded)
        with self.assertRaisesRegex(StorageError, 'unsupported packet schema'):
            self.execute(replace(ref, packet_sha=hashlib.sha256(encoded).hexdigest()))
        self.assertEqual(self.freeze_state(), before)

    def test_wrong_namespace_db_config_lock_principal_epoch_and_sha_fail_closed(self):
        body = selection_input(self.a)
        ref = self.prepare(body)
        before = self.freeze_state()
        with self.assertRaisesRegex(StorageError, 'SHA mismatch'):
            self.execute(replace(ref, packet_sha='0' * 64))
        for change in ({'principal': 'different-principal'}, {'auth_context': 'different-epoch'}):
            with self.subTest(change=change), self.assertRaisesRegex(StorageError, 'packet scope'):
                self.execute(ref, body | change)
        for authority, lock, error in (
            (self.authority, Lock(), 'dependencies'),
            (h.fixture_authority(self.path, self.root / 'different.db'), self.lock, 'resource mismatch'),
            (h.fixture_authority(self.root / 'different.json', self.db), self.lock, 'resource mismatch'),
        ):
            with self.subTest(error=error), self.assertRaisesRegex(StorageError, error):
                self.execute(ref, adapter=adapter_at(PrivateVersionSelection, self.root, self.bindings, lock,
                                                     authority=authority))
        other_db = self.root / 'different.db'
        other_db.touch(mode=0o600)
        other, _ = make_store(self.root, writer=j.binding(self.path, other_db).writer)
        with self.assertRaisesRegex(StorageError, 'namespace mismatch'):
            self.execute(ref, adapter=self.new_adapter(store=other))
        self.assertEqual(self.freeze_state(), before)

    def test_existing_lock_order_for_both_adapters_and_packet_io(self):
        branch = adapter_at(PrivateApiFork, self.root, self.bindings, self.lock, store=self.packet_store)
        with self.bindings.writer.gate.hold():
            with self.assertRaisesRegex(StorageError, 'reverse'):
                self.prepare()
            with self.assertRaisesRegex(StorageError, 'reverse'):
                prepare_branch(branch, self.bindings, branch_input())
        with repository_transaction(), self.assertRaisesRegex(StorageError, 'reverse'):
            self.prepare()
        actual_prepare, actual_load = self.packet_store.prepare, self.packet_store.load

        def packet_io(method, *args, **kwargs):
            self.assertTrue(self.lock._is_owned())
            self.assertFalse(_GATE.get())
            self.assertFalse(_SQLITE.get())
            return method(*args, **kwargs)

        with patch.object(self.packet_store, 'prepare', side_effect=lambda *a, **k: packet_io(actual_prepare, *a, **k)), \
             patch.object(self.packet_store, 'load', side_effect=lambda *a, **k: packet_io(actual_load, *a, **k)):
            self.assertEqual(self.execute(self.prepare(), recover=True).state, 'absent')
            self.msg('external')
            target_id = self.sql('SELECT MAX(id) FROM messages')[0][0]
            body = branch_input(source='external', message_id=target_id)
            ref = prepare_branch(branch, self.bindings, body)
            self.assertEqual(execute_branch(branch, self.bindings, body, ref, recover=True).state, 'absent')

    def test_no_reference_discovery_nor_automatic_selection(self):
        self.prepare()
        before = self.freeze_state()
        with self.assertRaisesRegex(StorageError, 'explicit P packet reference'):
            self.execute(None, recover=True)
        self.assertEqual({name for name in dir(self.adapter) if not name.startswith('_')},
                         {'prepare', 'execute', 'automatic_recovery_supported', 'production_supported',
                          'cross_store_atomic', 'runtime_selection_confirmed'})
        self.assertEqual(self.freeze_state(), before)
