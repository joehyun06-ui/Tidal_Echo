"""Offline K + M binding acceptance, including actual process exits and reopen."""

from contextlib import ExitStack
from dataclasses import asdict, replace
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
from backend.session_lifecycle_private_group_delete import group_delete_packet_access
from backend.session_lifecycle_private_packets import (
    PacketAuthorizationError, PacketConflict, PacketReference, PrivateRequestPacketStore,
)
from backend.session_lifecycle_private_version_create import (
    CONTRACT, PrivateApiVersionCreate, version_create_packet_access,
)
from backend.tests import test_session_lifecycle_api_versions as fixture
from backend.tests.test_session_lifecycle_private_packets import NETWORK_CALLS, ROUTES, make_store
from backend.tests.test_session_lifecycle_version_selection import (
    allow, binding, fixture_authority, plan as selection_plan, select as select_version,
)

ROOT, TARGET = fixture.ROOT, fixture.TARGET
NESTED = 'api-nested-fixed'
allocation = fixture.allocation
ADAPTER = 'backend.session_lifecycle_private_version_create.'
K = 'backend.session_lifecycle_api_versions.'


def access_at(bindings, item):
    return version_create_packet_access(bindings, target=item.target, request_id=item.request_id,
                                        principal=item.principal, auth_context=item.auth_context)


def adapter_at(folder, bindings, lock, *, guard=allow, packet_guard=allow, store=None, authority=None):
    config, db = folder / 'loop.json', folder / 'relay.db'
    if store is None:
        store, _ = make_store(folder, writer=bindings.writer, authorize=packet_guard)
    return PrivateApiVersionCreate(authority or fixture_authority(config, db), relay_db=db, bindings=bindings,
                                   guard=guard, session_lock=lock, packet_store=store, enabled=True)


def execute_adapter(adapter, bindings, item, ref, *, recover=False):
    return adapter.execute(item.root, item.target, ref, access=access_at(bindings, item),
                           principal=item.principal, auth_context=item.auth_context, recover=recover)


WORKER = """
from contextlib import ExitStack
from dataclasses import asdict
import json, os, sys
from pathlib import Path
from threading import RLock
from types import SimpleNamespace
from unittest.mock import patch
from backend.tests.test_session_lifecycle_private_version_create import (
    ADAPTER, K, NETWORK_CALLS, access_at, adapter_at, allocation, binding, execute_adapter, fixture,
)
from backend.session_lifecycle_private_packets import PacketReference

folder, phase = Path(sys.argv[1]), sys.argv[2]
identity = json.loads(sys.argv[3])
item = SimpleNamespace(**identity) if phase in ('recover', 'race') else allocation(**identity)
bindings = binding(folder / 'loop.json', folder / 'relay.db',
                   fault=lambda point: os._exit(75) if point == phase else None)
with ExitStack() as stack:
    for name in NETWORK_CALLS:
        stack.enter_context(patch(name, side_effect=AssertionError('network blocked in child')))
    stack.enter_context(fixture.ApiVersionCreationTests.legacy_disabled(None))
    adapter = adapter_at(folder, bindings, RLock())
    if phase in ('recover', 'race'):
        ref = PacketReference(**json.loads(sys.argv[4]))
        stack.enter_context(patch(ADAPTER + 'prepare_api_version_creation',
                                  side_effect=AssertionError('O attempted fresh preflight')))
        if phase == 'recover':
            for name in ('_observe', '_plan_copy', 'CanonicalVersionCreationEffect.apply'):
                stack.enter_context(patch(K + name, side_effect=AssertionError('K attempted fresh effect')))
        else:
            print('ready', flush=True)
            input()
        print(json.dumps(asdict(execute_adapter(adapter, bindings, item, ref, recover=phase == 'recover'))),
              flush=True)
    else:
        ref = adapter.prepare(item, access=access_at(bindings, item))
        print(json.dumps(asdict(ref)), flush=True)
        if phase != 'prepare-only':
            execute_adapter(adapter, bindings, item, ref)
"""


class DisabledPrivateVersionCreateTests(unittest.TestCase):
    def test_disabled_by_default_with_no_io(self):
        adapter = PrivateApiVersionCreate()
        with patch.object(os, 'stat', side_effect=AssertionError('filesystem touched')), \
             patch(ADAPTER + 'prepare_api_version_creation', side_effect=AssertionError('K prepare called')), \
             patch(ADAPTER + 'publish_api_version', side_effect=AssertionError('K publish called')):
            with self.assertRaisesRegex(StorageError, 'disabled'):
                adapter.prepare(allocation(), access=None)
            with self.assertRaisesRegex(StorageError, 'disabled'):
                adapter.execute(ROOT, TARGET, None, principal='alice', auth_context='epoch-1', access=None)


@unittest.skipUnless(fcntl is not None and os.name == 'posix', 'POSIX private fixture gate')
class PrivateVersionCreateTests(unittest.TestCase):
    execute = fixture.ApiVersionCreationTests.execute
    msg = fixture.ApiVersionCreationTests.msg
    current = fixture.ApiVersionCreationTests.current
    rows = fixture.ApiVersionCreationTests.rows
    selection = fixture.ApiVersionCreationTests.selection
    tables = fixture.ApiVersionCreationTests.tables
    dump = fixture.ApiVersionCreationTests.dump
    legacy_disabled = fixture.ApiVersionCreationTests.legacy_disabled

    def setUp(self):
        fixture.ApiVersionCreationTests.setUp(self)
        self.change_config('fixture-routes', lambda config: config | {'main_chain': ROUTES})
        self.packet_root = self.directory / 'packets'
        self.packet_root.mkdir(mode=0o700)
        self.store, self.namespace = make_store(self.directory, writer=self.bindings.writer)
        self.adapter = adapter_at(self.directory, self.bindings, self.lock, store=self.store)
        self.enterContext(patch('socket.create_connection', side_effect=AssertionError('network blocked')))

    def change_config(self, request_id, transform):
        writer = self.bindings.writer
        req = WriteRequest(request_id, 'fixture.change', ROOT, writer.observe(), '1' * 64, 0, 0)
        writer.write(req, transform)

    def prepare(self, item=None, adapter=None):
        item = item or allocation()
        return (adapter or self.adapter).prepare(item, access=access_at(self.bindings, item))

    def run_packet(self, ref, item=None, *, recover=False, adapter=None):
        return execute_adapter(adapter or self.adapter, self.bindings, item or allocation(), ref, recover=recover)

    def packet(self, ref, item):
        return self.store.load(ref, access_at(self.bindings, item), expected_namespace=self.namespace)

    def worker(self, phase, item, ref=None):
        fields = asdict(item)
        if ref is not None:
            names = ('root', 'target', 'request_id', 'principal', 'auth_context')
            fields = {name: fields[name] for name in names}
        options = [sys.executable, '-u', '-c', WORKER, str(self.directory), phase, json.dumps(fields)]
        if ref is not None:
            options.append(json.dumps(asdict(ref)))
        return subprocess.Popen(options, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True)

    def child_prepare(self, phase, item):
        with self.worker(phase, item) as child:
            stdout, stderr = child.communicate(timeout=30)
            self.assertEqual(child.returncode, 0 if phase == 'prepare-only' else 75, stderr)
            self.assertEqual(stderr, '')
            return PacketReference(**json.loads(stdout))

    def child_recover(self, item, ref):
        with self.worker('recover', item, ref) as child:
            stdout, stderr = child.communicate(timeout=30)
            self.assertEqual(child.returncode, 0, stderr)
            self.assertEqual(stderr, '')
            return json.loads(stdout)

    def nested(self, **changes):
        first = allocation(request_id='make-parent', select=True)
        self.assertEqual(self.run_packet(self.prepare(first), first).state, 'committed')
        self.msg(TARGET, 'in', 'later private alternative question')
        point = self.msg(TARGET, 'out', 'later private alternative answer')
        return allocation(**(dict(request_id='make-nested', source=TARGET, target=NESTED,
                                  message_id=point, select=False) | changes))

    def alternate(self, item, modify, *, version=1):
        ref = self.prepare(item)
        raw = json.loads((self.packet_root / self.store._slot(ref.request_id)).read_bytes())
        arguments = raw['arguments']
        modify(arguments)
        directory = tempfile.TemporaryDirectory(dir=self.directory, prefix='alternate-packets-')
        self.addCleanup(directory.cleanup)
        path = Path(directory.name)
        store = PrivateRequestPacketStore(path, namespace=self.store._namespace, authorize=allow,
                                          validate_arguments=allow, enabled=True)
        adapter = adapter_at(self.directory, self.bindings, self.lock, store=store)
        return adapter, store.prepare(access_at(self.bindings, item), contract=CONTRACT,
                                      contract_version=version, created_at=raw['created_at'], arguments=arguments)

    def test_root_edit_and_regenerate_prepare_have_only_the_packet_side_effect(self):
        before = self.dump()
        for item in (allocation(), allocation(request_id='edit', message_id=3, mode='edit',
                                               select=False, created_at='2026-11-30T11:28:00+00:00')):
            with self.subTest(mode=item.mode), self.legacy_disabled():
                with patch(ADAPTER + 'publish_api_version', side_effect=AssertionError('prepare invoked publish')):
                    ref = self.prepare(item)
                self.assertEqual(self.dump(), before)
                slot = self.packet_root / self.store._slot(ref.request_id)
                value = json.loads(slot.read_bytes())
                original = asdict(item)
                for name in ('principal', 'auth_context'):
                    self.assertNotIn(name, value['arguments']['allocation'])
                    original.pop(name)
                self.assertEqual(value['arguments']['allocation'], original)
                self.assertEqual(value['scope']['target'], item.target)
                self.assertEqual(value['namespace_binding'], self.namespace)
                self.assertEqual(value['created_at'], '2026-11-30T11:28:00Z')
                raw = slot.read_bytes()
                for private in (ROUTES[0]['key'], ROUTES[0]['url'], 'older question', 'older reply',
                                'selected question', 'selected answer', item.principal, item.auth_context):
                    self.assertNotIn(private.encode(), raw)
        self.assertEqual(len(list(self.packet_root.iterdir())), 2)

    def test_nested_packet_round_trips_exact_k_objects_and_only_fixed_entrypoint(self):
        item = self.nested()
        before = self.dump()
        original = fixture.plan(self.config, self.db, item, bindings=self.bindings, lock=self.lock)
        ref = self.prepare(item)
        raw = self.packet(ref, item).arguments
        snap = raw['snapshot']
        self.assertEqual(snap['group'], (ROOT, TARGET))
        self.assertEqual(dict(snap['edges'][0]), asdict(original.snapshot.edges[0]))
        self.assertEqual(dict(snap['new_edge']), asdict(original.snapshot.new_edge))
        for key in ('source_history_digest', 'copy_digest', 'copy_count', 'context_digest', 'graph_digest',
                    'canonical_evidence_digest', 'seal'):
            self.assertEqual(snap[key], getattr(original.snapshot, key))
        self.assertEqual(raw['command']['command_digest'], original.command.command_digest)
        with patch(ADAPTER + 'publish_api_version', return_value=object()) as call, \
             patch(ADAPTER + 'prepare_api_version_creation', side_effect=AssertionError('preflight repeated')):
            self.assertIs(self.run_packet(ref, item), call.return_value)
        self.assertEqual(call.call_count, 1)
        authority, db, creation = call.call_args.args
        self.assertEqual(db, self.db)
        self.assertEqual((creation.allocation, creation.snapshot, creation.command),
                         (original.allocation, original.snapshot, original.command))
        self.assertIs(creation.session_lock, self.lock)
        self.assertEqual(self.dump(), before)

    def test_lock_order_and_namespace_and_authority_checks(self):
        item = allocation()
        actual_prepare, actual_load = self.store.prepare, self.store.load

        def packet_io(method, *args, **kwargs):
            self.assertTrue(self.lock._is_owned())
            self.assertFalse(_GATE.get())
            self.assertFalse(_SQLITE.get())
            return method(*args, **kwargs)

        with patch.object(self.store, 'prepare', side_effect=lambda *a, **kw: packet_io(actual_prepare, *a, **kw)), \
             patch.object(self.store, 'load', side_effect=lambda *a, **kw: packet_io(actual_load, *a, **kw)):
            ref = self.prepare()
            self.assertEqual(self.run_packet(ref, recover=True).state, 'absent')
        with self.bindings.writer.gate.hold(), self.assertRaisesRegex(StorageError, 'reverse'):
            self.prepare()
        with repository_transaction(), self.assertRaisesRegex(StorageError, 'reverse'):
            self.run_packet(ref)
        malformed = (
            (adapter_at(self.directory, self.bindings, Lock()), 'dependencies'),
            (adapter_at(self.directory, self.bindings, self.lock, guard=None), 'dependencies'),
            (adapter_at(self.directory, self.bindings, self.lock,
                        authority=fixture_authority(self.config, self.directory / 'other.db')), 'resource mismatch'),
            (adapter_at(self.directory, self.bindings, self.lock,
                        authority=fixture_authority(self.directory / 'other.json', self.db)), 'resource mismatch'),
        )
        for adapter, error in malformed:
            with self.subTest(error=error), self.assertRaisesRegex(StorageError, error):
                self.prepare(item, adapter)
        other_db = self.directory / 'other.db'
        other_db.touch(mode=0o600)
        wrong_store, _ = make_store(self.directory, writer=binding(self.config, other_db).writer)
        wrong = adapter_at(self.directory, self.bindings, self.lock, store=wrong_store)
        with self.assertRaisesRegex(StorageError, 'namespace mismatch'):
            self.run_packet(ref, adapter=wrong)

    def test_authorization_for_modes_target_entire_group_and_select(self):
        denied = adapter_at(self.directory, self.bindings, self.lock,
                            guard=lambda ticket: ticket.permission != 'target-create')
        for item in (allocation(), allocation(mode='edit', message_id=3)):
            with self.subTest(mode=item.mode), self.assertRaises(ConfigAuthorizationError):
                self.prepare(item, denied)
        self.assertEqual(list(self.packet_root.iterdir()), [])
        nested = self.nested()
        before = self.dump()
        denied = adapter_at(self.directory, self.bindings, self.lock, guard=lambda ticket: ticket.session_id != TARGET)
        with self.assertRaises(ConfigAuthorizationError):
            self.prepare(nested, denied)
        denied = adapter_at(self.directory, self.bindings, self.lock,
                            guard=lambda ticket: ticket.permission != 'root-selection-write')
        with self.assertRaises(ConfigAuthorizationError):
            self.prepare(replace(nested, select=True), denied)
        self.prepare(nested, denied)
        self.assertEqual(self.dump(), before)

    def test_execute_requires_current_packet_and_k_authorization(self):
        ref = self.prepare()
        before = self.dump()
        blocked_packet = adapter_at(self.directory, self.bindings, self.lock, packet_guard=lambda _: False)
        with self.assertRaises(PacketAuthorizationError):
            self.run_packet(ref, adapter=blocked_packet)
        blocked_k = adapter_at(self.directory, self.bindings, self.lock,
                               guard=lambda ticket: ticket.permission != 'source-history-read')
        with self.assertRaises(ConfigAuthorizationError):
            self.run_packet(ref, adapter=blocked_k)
        self.assertEqual(self.dump(), before)

    def test_request_id_cannot_change_any_allocation_or_identity_fields(self):
        item = self.nested()
        another = self.msg(TARGET, 'out', 'another valid source point')
        self.msg('different-root', 'in', 'another root')
        reply = self.msg('different-root', 'out', 'another root answer')
        other_row = dict(id='different-root', title='Different root', provider='api')
        self.change_config('fixture-add-root', lambda config: config | {'sessions': [*config['sessions'], other_row]})
        ref = self.prepare(item)
        slot = self.packet_root / self.store._slot(item.request_id)
        before = slot.read_bytes()
        for other in (
            replace(item, source=ROOT, message_id=4),
            replace(item, root='different-root', source='different-root', message_id=reply),
            replace(item, mode='edit', message_id=item.message_id - 1),
            replace(item, message_id=another),
            replace(item, target='different-target'),
            replace(item, title='Different title'),
            replace(item, created_at='2026-11-30T11:29:00Z'),
            replace(item, select=True),
            replace(item, principal='other-actor'),
            replace(item, auth_context='other-epoch'),
        ):
            with self.subTest(other=other), self.assertRaises(PacketConflict):
                self.prepare(other)
        self.assertEqual(slot.read_bytes(), before)
        self.assertEqual(self.prepare(item), ref)

    def test_strict_envelope_rejects_extra_and_missing_keys_bad_edge_and_non_boolean_select(self):
        item = allocation()
        before = self.dump()
        for edit, error in (
            (lambda data: data.update(method='finish'), 'packet fields'),
            (lambda data: data.update(recover=True), 'packet fields'),
            (lambda data: data['allocation'].pop('source'), 'packet fields'),
            (lambda data: data['allocation'].update(select=1), 'fixed API version allocation'),
            (lambda data: data['allocation'].update(provider='codex'), 'fixed API version allocation'),
            (lambda data: data['snapshot']['new_edge'].update(parent_id='unrelated'), 'edge and allocation'),
            (lambda data: data['snapshot'].update(group=[ROOT, ROOT]), 'packet group'),
            (lambda data: data['command'].update(action='version.selection.api.v1'), 'command scope'),
        ):
            with self.subTest(error=error), patch(ADAPTER + 'publish_api_version',
                                                 side_effect=AssertionError('bad packet reached K')):
                adapter, ref = self.alternate(item, edit)
                with self.assertRaisesRegex(StorageError, error):
                    self.run_packet(ref, adapter=adapter)
        self.assertEqual(self.dump(), before)

    def test_wrong_reference_sha_root_target_or_actor_and_cross_action_reject(self):
        item = allocation()
        before = self.dump()
        ref = self.prepare(item)
        with self.assertRaisesRegex(StorageError, 'SHA mismatch'):
            self.run_packet(replace(ref, packet_sha='0' * 64), item)
        with self.assertRaisesRegex(StorageError, 'allocation mismatch'):
            self.run_packet(ref, replace(item, root='different-root'))
        for other in (replace(item, target='different-target'), replace(item, principal='other-actor'),
                      replace(item, auth_context='other-context')):
            with self.subTest(other=other), self.assertRaisesRegex(StorageError, 'packet scope'):
                self.run_packet(ref, other)
        other = group_delete_packet_access(self.bindings, root=TARGET, request_id='delete-packet',
                                           principal=item.principal, auth_context=item.auth_context)
        delete_ref = self.store.prepare(other, contract='api-version-group-delete.v1', contract_version=1,
                                        created_at=item.created_at, arguments={'root': TARGET})
        with self.assertRaisesRegex(StorageError, 'packet scope'):
            self.run_packet(delete_ref, replace(item, request_id='delete-packet'))
        self.assertEqual(self.dump(), before)

    def test_contract_version_and_original_seal_still_checked(self):
        item = allocation()
        adapter, ref = self.alternate(item, lambda _: None, version=2)
        with self.assertRaisesRegex(StorageError, 'contract or scope'):
            self.run_packet(ref, adapter=adapter)
        adapter, ref = self.alternate(item, lambda args: args['snapshot'].update(copy_count=0))
        with self.assertRaisesRegex(StorageError, 'version creation command mismatch'):
            self.run_packet(ref, adapter=adapter)
        self.assertNotIn('gm02k_versions', self.tables())

    def test_fresh_edit_preserves_absent_selection_and_j_accepts_complete_version(self):
        item = allocation(mode='edit', message_id=3, select=False)
        with self.legacy_disabled():
            self.assertEqual(self.run_packet(self.prepare(item), item).state, 'committed')
            self.assertEqual(self.selection(), [])
            self.assertEqual(self.current()['sessions'][-1], item.row)
            copied = self.rows()
            self.assertEqual([m[1] for m in copied], ['older question', 'older reply'])
            self.assertTrue(all(m[2]['version_copy'] for m in copied))
            self.assertEqual([m[2]['version_key'] for m in copied], [1, 2])
            self.assertEqual([m[2]['branch_origin']['session_id'] for m in copied], [ROOT, ROOT])
            planned = selection_plan(self.db, TARGET, self.bindings, self.lock)
            self.assertEqual(planned.snapshot.group, (ROOT, TARGET))
            chosen = select_version(fixture_authority(self.config, self.db), planned)
            self.assertEqual((chosen.root, chosen.resulting_selection), (ROOT, TARGET))

    def test_fresh_packet_does_not_refresh_after_source_append_metadata_or_context(self):
        for at, change in enumerate((
            lambda: self.msg(ROOT, 'in', 'late append'),
            lambda: self.execute("UPDATE messages SET meta=json_set(meta,'$.late',1) WHERE id=2"),
            lambda: context.save(self.db, ROOT, {'revision': 0, 'config': context.defaults()}),
        )):
            item = allocation(request_id=f'stale-{at}')
            ref = self.prepare(item)
            change()
            before = self.dump()
            with self.subTest(at=at), patch(ADAPTER + 'prepare_api_version_creation',
                                            side_effect=AssertionError('preflight refreshed')):
                with self.assertRaisesRegex(StorageError, 'stale version creation snapshot'):
                    self.run_packet(ref, item)
                self.assertEqual(self.dump(), before)
        self.assertNotIn('gm02k_versions', self.tables())

    def test_fresh_packet_rejects_changed_selection_or_graph(self):
        item = self.nested(source=ROOT, message_id=4)
        ref = self.prepare(item)
        self.execute('UPDATE web_version_selections SET version_id=? WHERE root_id=?', (ROOT, ROOT))
        with self.assertRaisesRegex(StorageError, 'stale version creation snapshot'):
            self.run_packet(ref, item)
        item = replace(item, request_id='stale-graph')
        ref = self.prepare(item)
        self.execute("UPDATE web_message_versions SET mode='edit', message_id=3, point_key=3 WHERE version_id=?",
                     (TARGET,))
        with self.assertRaisesRegex(StorageError, 'stale version creation snapshot'):
            self.run_packet(ref, item)
        self.assertEqual(self.execute('SELECT target FROM gm02k_versions'), [(TARGET,)])

    def test_fresh_packet_rejects_config_generation_and_target_occupation(self):
        item = allocation()
        ref = self.prepare(item)
        mid = self.msg(TARGET, 'in', 'target already occupied')
        with self.assertRaisesRegex(StorageError, 'namespace|conflict'):
            self.run_packet(ref, item)
        self.execute('DELETE FROM messages WHERE id=?', (mid,))
        self.change_config('bump-config', lambda cfg: cfg | {'changed': True})
        with self.assertRaisesRegex(StorageError, 'stale config generation'):
            self.run_packet(ref, item)
        self.assertNotIn('gm02k_versions', self.tables())

    def test_prepared_only_recovery_in_a_new_process_is_absent(self):
        item = allocation()
        before = self.dump()
        ref = self.child_prepare('prepare-only', item)
        self.assertEqual(self.child_recover(item, ref)['state'], 'absent')
        self.assertEqual(self.dump(), before)

    def test_nested_restart_uses_original_effect_after_source_changes(self):
        item = self.nested(created_at='2026-11-30T12:45:10.123+00:00')
        ref = self.child_prepare('after_canonical_commit', item)
        self.assertEqual([row['id'] for row in self.current()['sessions']], [ROOT, TARGET])
        self.assertEqual(self.execute('SELECT state FROM gm02c_intent WHERE request_id=?', (item.request_id,)),
                         [('reserved',)])
        edge = self.execute('SELECT * FROM web_message_versions WHERE version_id=?', (NESTED,))
        selection = self.selection()
        copied = self.rows(NESTED)
        self.assertEqual(edge[0][:4], (NESTED, ROOT, TARGET, 'regenerate'))
        self.assertEqual(selection, [(ROOT, TARGET)])
        self.assertEqual(len(copied), 2)
        self.msg(TARGET, 'in', 'later source input')
        self.execute("UPDATE messages SET text='changed source after commit' WHERE id=?", (item.message_id,))
        slot = self.packet_root / self.store._slot(ref.request_id)
        immutable = slot.stat().st_ino, slot.read_bytes()
        receipt = self.child_recover(item, ref)
        self.assertEqual((receipt['state'], receipt['recovery']), ('committed', 'resumed'))
        self.assertEqual(self.current()['sessions'][-1], item.row)
        self.assertEqual(self.selection(), selection)
        self.assertEqual(self.execute('SELECT * FROM web_message_versions WHERE version_id=?', (NESTED,)), edge)
        self.assertEqual(self.rows(NESTED), copied)
        self.assertEqual((slot.stat().st_ino, slot.read_bytes()), immutable)

    def test_revoked_pending_recovery_preserves_effect_and_restored_auth_resumes(self):
        item = allocation()
        ref = self.child_prepare('after_canonical_commit', item)
        before = self.dump()
        blocked_packet = adapter_at(self.directory, self.bindings, self.lock, packet_guard=lambda _: False)
        with self.assertRaises(PacketAuthorizationError):
            self.run_packet(ref, item, recover=True, adapter=blocked_packet)
        blocked_k = adapter_at(self.directory, self.bindings, self.lock,
                               guard=lambda ticket: ticket.permission != 'target-write')
        with self.assertRaises(ConfigAuthorizationError):
            self.run_packet(ref, item, recover=True, adapter=blocked_k)
        self.assertEqual(self.dump(), before)
        self.assertEqual(self.child_recover(item, ref)['state'], 'committed')
        self.assertEqual(self.current()['sessions'][-1], item.row)

    def assert_reconciliation_only(self, item, ref):
        config, before = self.dump()
        self.assertEqual(self.child_recover(item, ref)['state'], 'reconcile_required')
        after_config, after = self.dump()
        self.assertEqual(after_config, config)
        prefix = 'INSERT INTO "gm02c_intent"'
        self.assertEqual([entry for entry in after if not entry.startswith(prefix)],
                         [entry for entry in before if not entry.startswith(prefix)])
        self.assertEqual(self.execute('SELECT state FROM gm02c_intent WHERE request_id=?', (item.request_id,)),
                         [('reconcile_required',)])

    def test_pending_target_ingress_drift_requires_reconciliation_without_deleting_it(self):
        item = allocation()
        ref = self.child_prepare('after_canonical_commit', item)
        self.msg(TARGET, 'in', 'direct writer input')
        self.assert_reconciliation_only(item, ref)

    def test_pending_proof_corruption_and_missing_packet_fail_closed(self):
        item = allocation()
        ref = self.child_prepare('after_canonical_commit', item)
        self.execute("UPDATE gm02k_versions SET seal=?", ('0' * 64,))
        self.assert_reconciliation_only(item, ref)
        (self.packet_root / self.store._slot(ref.request_id)).unlink()
        before = self.dump()
        with self.assertRaisesRegex(StorageError, 'original request packet unavailable'):
            self.run_packet(ref, item, recover=True)
        self.assertEqual(self.dump(), before)

    def test_pending_source_title_change_that_breaks_config_publication_reconciles(self):
        item = allocation()
        ref = self.child_prepare('after_canonical_commit', item)
        altered = self.current()
        altered['sessions'][0]['title'] = 'Later title bypass'
        self.config.write_text(json.dumps(altered))
        self.assert_reconciliation_only(item, ref)

    def test_published_recovery_finalizes_only_and_historical_replay_keeps_later_messages_and_selection(self):
        item = allocation()
        ref = self.child_prepare('after_publish', item)
        self.assertEqual(self.current()['sessions'][-1], item.row)
        original = self.rows(), self.selection(), self.config.stat().st_ino, self.config.read_bytes()
        receipt = self.child_recover(item, ref)
        self.assertEqual((receipt['state'], receipt['recovery']), ('committed', 'finalized_published'))
        self.assertEqual((self.rows(), self.selection(), self.config.stat().st_ino, self.config.read_bytes()), original)
        self.msg(TARGET, 'in', 'later target data')
        planned = selection_plan(self.db, ROOT, self.bindings, self.lock)
        self.assertEqual(select_version(fixture_authority(self.config, self.db), planned).resulting_selection, ROOT)
        before = self.dump()
        self.assertEqual(self.child_recover(item, ref)['state'], 'already_committed')
        self.assertEqual(self.run_packet(ref, item).state, 'already_committed')
        self.assertEqual(self.dump(), before)

    def test_two_explicit_processes_share_one_creation_effect(self):
        item = allocation()
        ref = self.prepare(item)
        with self.worker('race', item, ref) as left, self.worker('race', item, ref) as right:
            for process in (left, right):
                self.assertEqual(process.stdout.readline(), 'ready\n')
            for process in (left, right):
                process.stdin.write('\n')
                process.stdin.flush()
            states = []
            for process in (left, right):
                stdout, stderr = process.communicate(timeout=30)
                self.assertEqual((process.returncode, stderr), (0, ''))
                states.append(json.loads(stdout)['state'])
        self.assertCountEqual(states, ['committed', 'already_committed'])
        self.assertEqual(len(self.rows()), 2)
        self.assertEqual(self.execute('SELECT target FROM gm02k_versions'), [(TARGET,)])
        self.assertEqual(self.execute('SELECT version_id FROM web_message_versions'), [(TARGET,)])
        self.assertEqual([row['id'] for row in self.current()['sessions']], [ROOT, TARGET])

    def test_no_reference_discovery_or_automatic_adapter_entrypoint(self):
        self.prepare()
        before = self.dump()
        reopened = adapter_at(self.directory, self.bindings, self.lock)
        with self.assertRaisesRegex(StorageError, 'explicit version create packet reference'):
            self.run_packet(None, recover=True, adapter=reopened)
        self.assertEqual({name for name in dir(reopened) if not name.startswith('_')},
                         {'prepare', 'execute', 'automatic_recovery_supported',
                          'production_supported', 'cross_store_atomic'})
        self.assertEqual(self.dump(), before)
