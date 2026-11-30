"""R authority seams, original editing fences and real private packet restart."""

from contextlib import ExitStack, closing
from dataclasses import asdict, replace
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from threading import RLock
import unittest
from unittest.mock import Mock, patch

from backend.channel_store import RELAY_TABLE_DDL
from backend.session_lifecycle_api_creation import publish_api_session
from backend.session_lifecycle_codec import StorageError
from backend.session_lifecycle_command_bindings import ConfigAuthorizationError, ConfigCommandBindings
from backend.session_lifecycle_config_writer import ConfigWriter, WriteRequest
from backend.session_lifecycle_coordination import CommonConfigGate, _GATE, _SQLITE, fcntl, repository_transaction
from backend.session_lifecycle_private_create_delete import (
    PrivateApiSessionCreate, PrivateApiSessionDelete, create_packet_access, delete_packet_access,
)
from backend.session_lifecycle_private_fork_selection import PrivateApiFork, branch_packet_access
from backend.session_lifecycle_private_group_delete import PrivateApiGroupDelete, group_delete_packet_access
from backend.session_lifecycle_private_version_create import PrivateApiVersionCreate, version_create_packet_access
from backend.session_lifecycle_private_packets import PacketAuthorizationError, PacketConflict, PacketNamespace
from backend.session_lifecycle_private_packets import PacketReference, PrivateRequestPacketStore
from backend.session_lifecycle_private_publish_metadata import (
    METADATA_CONTRACT, ROW_CONTRACT, PrivateApiRowPublish, PrivateSessionMetadataSave,
    metadata_packet_access, row_packet_access,
)
from backend.session_lifecycle_session_bulk import metadata_save_parameters, save_session_metadata
from backend.tests.test_session_lifecycle_api_fork import allow, authorize, fixture_authority
from backend.tests.test_session_lifecycle_api_versions import allocation as version_allocation
from backend.tests.test_session_lifecycle_private_packets import NETWORK_CALLS
from backend.web_session_provider_authority import WebSessionProviderAuthority, WebSessionProviderAuthorityError

R = 'backend.session_lifecycle_private_publish_metadata.'
F = 'backend.session_lifecycle_session_bulk.'
G = 'backend.session_lifecycle_api_creation.'
KEY = b'gm02r synthetic binding key for fixture writers'
ACTOR, EPOCH = 'alice', 'epoch-1'
STAMP = '2026-11-30T17:45:22.123+00:00'
TARGET = 'api-r-fixed'
ROWS = [{'id': 'root'}, {'id': 'other'}]


def fixed_row(**changes):
    return dict(id=TARGET, title='Fixed row', created_at=STAMP, provider='api', since_id=0, pinned=False) | changes


def bindings_at(folder, canonical, *, fault=lambda _: None):
    writer = ConfigWriter(CommonConfigGate(folder, enabled=True), folder / 'loop.json',
                          canonical_path=folder / 'relay.db' if canonical else None)
    return ConfigCommandBindings(writer, authorize, identity_key=KEY, enabled=True, fault=fault)


def store_at(folder, bindings, guard=allow):
    namespace = PacketNamespace.for_coordinator(bindings.writer, allow_sidecar=True)
    return PrivateRequestPacketStore(folder / 'packets', namespace=namespace, authorize=guard,
                                     validate_arguments=allow, enabled=True)


def adapter_at(kind, folder, bindings, lock, *, authority=None, guard=allow, packet_guard=allow, store=None,
               native_path=None, relay_db=None):
    db = folder / 'relay.db'
    cls = PrivateApiRowPublish if kind == 'row' else PrivateSessionMetadataSave
    if relay_db is None and bindings.writer.canonical is not None:
        relay_db = db
    return cls(authority or fixture_authority(folder / 'loop.json', db), relay_db=relay_db,
               bindings=bindings, guard=guard, session_lock=lock, native_path=native_path,
               packet_store=store or store_at(folder, bindings, packet_guard), enabled=True)


def access_for(kind, bindings, body):
    scope = {name: body[name] for name in ('request_id', 'principal', 'auth_context')}
    if kind == 'row':
        return row_packet_access(bindings, target=body['target'], **scope)
    return metadata_packet_access(bindings, **scope)


def prepare_packet(kind, adapter, bindings, body):
    arguments = {k: v for k, v in body.items() if k != 'target'}
    return adapter.prepare(**arguments, access=access_for(kind, bindings, body))


def execute_packet(kind, adapter, bindings, body, reference, *, recover=False):
    arguments = dict(principal=body['principal'], auth_context=body['auth_context'],
                     access=access_for(kind, bindings, body), recover=recover)
    if kind == 'row':
        return adapter.execute(body['target'], reference, **arguments)
    return adapter.execute(reference, **arguments)


WORKER = """
from contextlib import ExitStack
from dataclasses import asdict
import json, os, sys
from pathlib import Path
from threading import RLock
from unittest.mock import patch
from backend.session_lifecycle_private_packets import PacketReference
from backend.tests.test_session_lifecycle_private_publish_metadata import (
    NETWORK_CALLS, F, G, R, adapter_at, bindings_at, execute_packet, prepare_packet,
)

folder, kind, phase = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
canonical = sys.argv[4] == 'canonical'
body = json.loads(sys.argv[5])
bindings = bindings_at(folder, canonical, fault=lambda step: os._exit(78) if step == phase else None)
with ExitStack() as stack:
    for name in NETWORK_CALLS:
        stack.enter_context(patch(name, side_effect=AssertionError('network blocked in worker')))
    adapter = adapter_at(kind, folder, bindings, RLock())
    if phase == 'recover':
        ref = PacketReference(**json.loads(sys.argv[6]))
        stack.enter_context(patch.object(adapter, '_snapshot', side_effect=AssertionError('snapshot refreshed')))
        for name in (R + 'prepare_api_session_creation', G + '_append', F + '_merge'):
            stack.enter_context(patch(name, side_effect=AssertionError('original transform repeated')))
        result = execute_packet(kind, adapter, bindings, body, ref, recover=True)
        print(json.dumps(asdict(result)), flush=True)
    else:
        ref = prepare_packet(kind, adapter, bindings, body)
        print(json.dumps(asdict(ref)), flush=True)
        if phase != 'prepare-only':
            execute_packet(kind, adapter, bindings, body, ref)
"""


class DisabledTests(unittest.TestCase):
    def test_both_default_off_before_io(self):
        with patch.object(os, 'stat', side_effect=AssertionError('filesystem accessed')):
            with self.assertRaisesRegex(StorageError, 'disabled'):
                PrivateApiRowPublish().prepare(fixed_row(), activate=False, request_id='op', principal=ACTOR,
                                               auth_context=EPOCH, access=None)
            with self.assertRaisesRegex(StorageError, 'disabled'):
                PrivateSessionMetadataSave().prepare(ROWS, expected_generation=0, expected_snapshot_sha='0' * 64,
                                                     request_id='op', principal=ACTOR, auth_context=EPOCH,
                                                     created_at=STAMP, access=None)
            with self.assertRaisesRegex(StorageError, 'disabled'):
                PrivateApiRowPublish().execute(TARGET, None, principal=ACTOR, auth_context=EPOCH, access=None)
            with self.assertRaisesRegex(StorageError, 'disabled'):
                PrivateSessionMetadataSave().execute(None, principal=ACTOR, auth_context=EPOCH, access=None)


class Fixture:
    canonical = True

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path, self.db = self.root / 'loop.json', self.root / 'relay.db'
        self.lock = RLock()
        self.config = {
            'sessions': [
                dict(id='root', title='Original title', pinned=False, provider='api', since_id=19, created_at='earlier',
                     extension={'private-extension': [1, 2]}),
                dict(id='other', title='Other title', pinned=True, provider='api'),
            ],
            'active_session': 'root',
            'routes': [{'key': 'fixture-key-must-stay-private', 'url': 'https://fixture.invalid'}],
        }
        self.path.touch(mode=0o600)
        self.path.write_text(json.dumps(self.config))
        if self.canonical:
            self.db.touch(mode=0o600)
            with closing(sqlite3.connect(self.db)) as conn, conn:
                conn.execute(RELAY_TABLE_DDL['messages'])
        self.bindings = bindings_at(self.root, self.canonical)
        self.writer = self.bindings.writer
        self.writer.install_fixture()
        self.packet_root = self.root / 'packets'
        self.packet_root.mkdir(mode=0o700)
        self.store = store_at(self.root, self.bindings)
        self.authority = fixture_authority(self.path, self.db)
        for name in NETWORK_CALLS:
            self.enterContext(patch(name, side_effect=AssertionError('network blocked')))

    def adapter(self, kind, **kwargs):
        kwargs.setdefault('authority', self.authority)
        if 'packet_guard' not in kwargs:
            kwargs.setdefault('store', self.store)
        return adapter_at(kind, self.root, self.bindings, self.lock, **kwargs)

    def raw(self):
        return json.loads(self.path.read_bytes())

    def freeze(self):
        with closing(sqlite3.connect(self.writer.metadata.as_uri() + '?mode=ro', uri=True)) as conn:
            return self.path.read_bytes(), self.writer.metadata.read_bytes(), tuple(conn.iterdump())

    def change(self, transform):
        head = self.writer.observe()
        request = WriteRequest(f'fixture-change-{head.generation}', 'fixture.patch', 'root', head, '1' * 64, 0, 0)
        self.writer.write(request, transform)

    def snapshot(self, **kwargs):
        authority = kwargs.pop('authority', self.authority)
        return authority.read_session_metadata_snapshot(bindings=self.bindings, metadata_guard=allow,
                                                        principal=ACTOR, auth_context=EPOCH, **kwargs)

    def row_body(self, *, row=None, activate=False, request_id='row-original'):
        row = fixed_row() if row is None else row
        return dict(row=row, activate=activate, target=row['id'], request_id=request_id, principal=ACTOR,
                    auth_context=EPOCH)

    def meta_body(self, rows=None, *, snapshot=None, active=None, request_id='meta-original'):
        snapshot = self.snapshot() if snapshot is None else snapshot
        return dict(requested_rows=ROWS if rows is None else rows, active=active, request_id=request_id,
                    expected_generation=snapshot.authority.generation, expected_snapshot_sha=snapshot.seal,
                    expected_metadata_digest=snapshot.digest, principal=ACTOR, auth_context=EPOCH, created_at=STAMP)

    def prepare(self, kind, body, adapter=None):
        return prepare_packet(kind, adapter or self.adapter(kind), self.bindings, body)

    def execute(self, kind, body, ref, *, recover=False, adapter=None):
        return execute_packet(kind, adapter or self.adapter(kind), self.bindings, body, ref, recover=recover)

    def slot(self, reference):
        return self.packet_root / self.store._slot(reference.request_id)

    def child(self, kind, phase, body, reference=None):
        if reference is not None:
            body = {k: body[k] for k in ('request_id', 'principal', 'auth_context', 'target') if k in body}
        options = [sys.executable, '-u', '-c', WORKER, str(self.root), kind, phase,
                   'canonical' if self.canonical else 'sidecar', json.dumps(body)]
        if reference is not None:
            options.append(json.dumps(asdict(reference)))
        with subprocess.Popen(options, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as child:
            stdout, stderr = child.communicate(timeout=30)
            self.assertEqual((child.returncode, stderr), (0 if phase in ('recover', 'prepare-only') else 78, ''), stderr)
            result = json.loads(stdout)
            return result if reference is not None else PacketReference(**result)

    def alternate(self, kind, body, reference, modify, *, contract=None):
        packet = json.loads(self.slot(reference).read_bytes())
        directory = tempfile.TemporaryDirectory(dir=self.root, prefix='alternate-packets-')
        self.addCleanup(directory.cleanup)
        store = PrivateRequestPacketStore(Path(directory.name), namespace=self.store._namespace, authorize=allow,
                                          validate_arguments=allow, enabled=True)
        modify(packet['arguments'])
        new = store.prepare(access_for(kind, self.bindings, body), contract=contract or packet['contract'],
                            contract_version=1, created_at=packet['created_at'], arguments=packet['arguments'])
        return self.adapter(kind, store=store), new


@unittest.skipUnless(os.name == 'posix' and fcntl is not None, 'private POSIX fixtures')
class PrivateRowTests(Fixture, unittest.TestCase):
    def test_exact_fixed_rows_prepare_for_both_activation_choices_and_only_write_packets(self):
        basis = self.snapshot()
        expected = asdict(basis)
        del expected['principal'], expected['auth_context']
        before = self.freeze()
        for activate in (False, True):
            body = self.row_body(activate=activate, request_id=f'row-{activate}')
            ref = self.prepare('row', body)
            packet = json.loads(self.slot(ref).read_bytes())
            args = packet['arguments']
            self.assertEqual((packet['contract'], args['row'], args['activate']),
                             (ROW_CONTRACT, body['row'], activate))
            self.assertEqual(args['metadata'], json.loads(json.dumps(expected)))
            self.assertEqual(args['allocation']['expected'], json.loads(json.dumps(asdict(basis.authority))))
            self.assertEqual(args['allocation']['snapshot_identity'], basis.seal)
            self.assertEqual(args['allocation']['metadata_digest'], basis.digest)
            self.assertNotIn(b'fixture-key-must-stay-private', self.slot(ref).read_bytes())
        self.assertEqual(self.freeze(), before)
        self.assertEqual(len(list(self.packet_root.iterdir())), 2)

    def test_actual_publish_row_seam_uses_exact_G_candidate_and_never_legacy(self):
        body = self.row_body(activate=True)
        ref = self.prepare('row', body)
        with patch.object(self.authority, 'publish_row', wraps=self.authority.publish_row) as seam, \
             patch(G + 'publish_api_session', wraps=publish_api_session) as g, \
             patch.object(self.authority, 'session_rows', side_effect=AssertionError('legacy publication')), \
             patch.object(self.authority.legacy, 'save_config', side_effect=AssertionError('legacy write')):
            self.assertEqual(self.execute('row', body, ref).state, 'committed')
        seam.assert_called_once()
        g.assert_called_once()
        call = seam.call_args
        self.assertEqual(call.args, (body['row'],))
        candidate = call.kwargs['creation']
        self.assertIs(call.kwargs['activate'], True)
        self.assertEqual((candidate.allocation.row, candidate.canonical_path), (body['row'], self.db))
        self.assertEqual(candidate.command.command_digest,
                         json.loads(self.slot(ref).read_bytes())['arguments']['command']['command_digest'])
        self.assertEqual((self.raw()['sessions'][-1], self.raw()['active_session']), (body['row'], TARGET))

    def test_row_shape_is_checked_before_metadata_read(self):
        before = self.freeze()
        for row, active in ((fixed_row(provider='codex'), False), (fixed_row(pinned=0), False),
                            (fixed_row(since_id=False), False), (fixed_row(extra=1), False),
                            (fixed_row(title=' padded '), False), (fixed_row(created_at='now'), False),
                            (fixed_row(), 0)):
            with self.subTest(row=row, active=active), \
                 patch.object(self.authority, 'read_session_metadata_snapshot', side_effect=AssertionError('snapshot read')):
                with self.assertRaises(StorageError):
                    self.prepare('row', self.row_body(row=row, activate=active))
        self.assertEqual(self.freeze(), before)
        self.assertEqual(list(self.packet_root.iterdir()), [])

    def test_row_uses_original_namespace_and_cas_across_conflicts(self):
        body = self.row_body()
        ref = self.prepare('row', body)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("INSERT INTO messages(ts,direction,kind,text,meta) VALUES ('t','in','user','fixture',?)",
                         (json.dumps({'api_session': TARGET}),))
        before = self.freeze()
        with self.assertRaisesRegex(StorageError, 'canonical session ID conflict'):
            self.execute('row', body, ref)
        self.assertEqual(self.freeze(), before)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute('DELETE FROM messages')
        self.change(lambda cfg: cfg | {'active_session': 'other'})
        with self.assertRaisesRegex(StorageError, 'stale config'):
            self.execute('row', body, ref)
        body = self.row_body(request_id='before-tombstone')
        ref = self.prepare('row', body)
        self.change(lambda cfg: cfg | {'deleted_sessions': [{'id': TARGET, 'provider': 'api', 'deleted_at': STAMP}]})
        with self.assertRaisesRegex(StorageError, 'stale config'):
            self.execute('row', body, ref)
        with self.assertRaisesRegex(StorageError, 'config session ID conflict'):
            self.prepare('row', self.row_body(request_id='tombstoned'))

    def test_row_prepared_only_reopens_absent(self):
        before = self.freeze()
        body = self.row_body(activate=True)
        ref = self.child('row', 'prepare-only', body)
        self.assertEqual(self.child('row', 'recover', body, ref)['state'], 'absent')
        self.assertEqual(self.freeze(), before)

    def test_real_row_pending_restart_and_historical_replay_preserve_later_metadata(self):
        body = self.row_body(activate=False)
        ref = self.child('row', 'after_intent', body)
        self.assertEqual(self.raw(), self.config)
        original_packet = self.slot(ref).read_bytes()
        self.assertEqual(self.child('row', 'recover', body, ref)['state'], 'committed')
        self.assertEqual((self.raw()['sessions'][-1], self.raw()['active_session']), (body['row'], 'root'))
        draft = self.meta_body([*ROWS, {'id': TARGET, 'title': 'Later title', 'pinned': True}], active='other')
        self.assertEqual(self.execute('metadata', draft, self.prepare('metadata', draft)).state, 'committed')
        before = self.freeze()
        self.assertEqual(self.child('row', 'recover', body, ref)['state'], 'already_committed')
        self.assertEqual(self.freeze(), before)
        self.assertEqual(self.slot(ref).read_bytes(), original_packet)
        self.assertEqual([r['id'] for r in self.raw()['sessions']].count(TARGET), 1)
        self.assertEqual((self.raw()['sessions'][-1]['title'], self.raw()['sessions'][-1]['pinned'],
                          self.raw()['active_session']), ('Later title', True, 'other'))

    def test_row_postpublication_restart_preserves_activate_true(self):
        body = self.row_body(activate=True)
        ref = self.child('row', 'after_publish', body)
        image = self.path.stat().st_ino, self.path.read_bytes()
        receipt = self.child('row', 'recover', body, ref)
        self.assertEqual((receipt['state'], receipt['recovery']), ('committed', 'finalized_published'))
        self.assertEqual((self.path.stat().st_ino, self.path.read_bytes()), image)
        self.assertEqual((self.raw()['sessions'][-1], self.raw()['active_session']), (body['row'], TARGET))

    def test_row_current_packet_and_creation_authorization_are_both_required(self):
        body = self.row_body(activate=True)
        ref = self.prepare('row', body)
        before = self.freeze()
        with self.assertRaises(PacketAuthorizationError):
            self.execute('row', body, ref, adapter=self.adapter('row', packet_guard=lambda _: False))
        for permission in ('create', 'write', 'active'):
            with self.subTest(permission=permission), self.assertRaises(ConfigAuthorizationError):
                self.execute('row', body, ref, adapter=self.adapter('row', guard=lambda t: t.permission != permission))
        self.assertEqual(self.freeze(), before)


@unittest.skipUnless(os.name == 'posix' and fcntl is not None, 'private POSIX fixtures')
class PrivateDraftTests(Fixture, unittest.TestCase):
    canonical = False

    def test_sidecar_namespace_is_explicit_and_row_adapter_remains_canonical_only(self):
        with self.assertRaisesRegex(StorageError, 'canonical coordinator'):
            PacketNamespace.for_coordinator(self.writer)
        self.assertEqual(self.store._namespace, PacketNamespace.for_coordinator(self.writer, allow_sidecar=True))
        body = self.meta_body()
        self.assertEqual(self.execute('metadata', body, self.prepare('metadata', body)).state, 'committed')
        with self.assertRaisesRegex(StorageError, 'bound canonical relay path'):
            self.prepare('row', self.row_body())
        self.assertFalse(self.db.exists())

    def test_title_pinned_combined_and_active_are_F_merges_through_authority_seam(self):
        input_rows = ([{'id': 'root', 'title': '  Title change  '}, {'id': 'other'}],
                      [{'id': 'root', 'pinned': True}, {'id': 'other'}],
                      [{'id': 'root', 'title': 'Combined', 'pinned': False}, {'id': 'other'}], ROWS)
        for index, rows in enumerate(input_rows):
            basis = self.snapshot()
            active = 'other' if index == 3 else None
            body = self.meta_body(rows, snapshot=basis, active=active, request_id=f'draft-{index}')
            before = self.freeze()
            ref = self.prepare('metadata', body)
            args = json.loads(self.slot(ref).read_bytes())['arguments']
            snapshot = asdict(basis)
            del snapshot['principal'], snapshot['auth_context']
            self.assertEqual(args['metadata'], json.loads(json.dumps(snapshot)))
            self.assertEqual(args['rows'], rows)
            self.assertEqual(args['active'], active)
            self.assertEqual(args['fence'], dict(generation=basis.authority.generation, snapshot_sha=basis.seal,
                                                metadata_digest=basis.digest))
            for value in (b'fixture-key-must-stay-private', b'private-extension', b'https://fixture.invalid'):
                self.assertNotIn(value, self.slot(ref).read_bytes())
            self.assertEqual(self.freeze(), before)
            with patch.object(self.authority, 'save_sessions', wraps=self.authority.save_sessions) as seam, \
                 patch(F + 'save_session_metadata', wraps=save_session_metadata) as f, \
                 patch.object(self.authority.legacy, 'save_config', side_effect=AssertionError('legacy write')):
                self.assertEqual(self.execute('metadata', body, ref).state, 'committed')
            seam.assert_called_once()
            f.assert_called_once()
            self.assertEqual(seam.call_args.args, (rows, active))
            command = seam.call_args.kwargs['command']
            self.assertEqual(json.loads(command.parameters), metadata_save_parameters(basis, rows, active))
            self.assertEqual(args['command']['command_digest'], command.command_digest)
            base = json.loads(before[0])
            expected = dict(base, sessions=[raw | row for raw, row in zip(base['sessions'],
                            metadata_save_parameters(basis, rows, active)['rows'], strict=True)])
            if active is not None:
                expected['active_session'] = active
            self.assertEqual(self.raw(), expected)

    def test_active_none_preserves_missing_null_and_literal_raw_values(self):
        for index, (present, value) in enumerate(((False, None), (True, None), (True, ' root '))):
            def configure(config):
                out = dict(config)
                if present:
                    out['active_session'] = value
                else:
                    out.pop('active_session', None)
                return out

            self.change(configure)
            body = self.meta_body([{'id': 'root', 'title': 'Rename'}, {'id': 'other'}],
                                  request_id=f'raw-active-{index}')
            ref = self.prepare('metadata', body)
            self.assertEqual(self.execute('metadata', body, ref).state, 'committed')
            self.assertEqual(('active_session' in self.raw(), self.raw().get('active_session')), (present, value))

    def test_original_fence_detects_pre_packet_drift_and_leaves_no_packet(self):
        basis = self.snapshot()
        old = self.meta_body([{'id': 'root', 'title': 'Old draft'}, {'id': 'other'}], snapshot=basis)
        self.change(lambda cfg: cfg | {'active_session': 'other'})
        current = self.meta_body()
        before = self.freeze()
        for body in (old,
                     old | {'expected_snapshot_sha': current['expected_snapshot_sha']},
                     old | {'expected_generation': current['expected_generation']},
                     current | {'expected_metadata_digest': '0' * 64}):
            with self.subTest(fence=body['expected_generation']), self.assertRaisesRegex(StorageError, 'stale metadata draft fence'):
                self.prepare('metadata', body)
        self.assertEqual(list(self.packet_root.iterdir()), [])
        self.assertEqual(self.freeze(), before)

    def test_f_rejects_draft_topology_and_nonmetadata_changes_before_packet(self):
        changes = ([{'id': 'other'}, {'id': 'root'}], [{'id': 'root'}], [*ROWS, {'id': 'new'}],
                   [{'id': 'root', 'provider': 'codex'}, {'id': 'other'}],
                   [{'id': 'root', 'since_id': 0}, {'id': 'other'}],
                   [{'id': 'root', 'created_at': STAMP}, {'id': 'other'}])
        before = self.freeze()
        for rows in changes:
            with self.subTest(rows=rows), self.assertRaisesRegex(StorageError, 'IDs or order|only id, title and pinned'):
                self.prepare('metadata', self.meta_body(rows))
        self.assertEqual(list(self.packet_root.iterdir()), [])
        self.assertEqual(self.freeze(), before)

    def test_older_packet_is_stale_after_newer_title_command_and_cannot_silently_rebase(self):
        basis = self.snapshot()
        old = self.meta_body([{'id': 'root', 'title': 'Old draft'}, {'id': 'other'}], snapshot=basis)
        older_ref = self.prepare('metadata', old)
        newer = self.meta_body([{'id': 'root', 'title': 'Newer title'}, {'id': 'other'}], snapshot=basis,
                              request_id='newer')
        self.assertEqual(self.execute('metadata', newer, self.prepare('metadata', newer)).state, 'committed')
        before = self.freeze()
        with patch.object(self.authority, 'read_session_metadata_snapshot', side_effect=AssertionError('refreshed')):
            with self.assertRaisesRegex(StorageError, 'stale config'):
                self.execute('metadata', old, older_ref)
            self.assertEqual(self.execute('metadata', old, older_ref, recover=True).state, 'absent')
        self.assertEqual(self.freeze(), before)
        self.assertEqual(self.raw()['sessions'][0]['title'], 'Newer title')

    def test_config_provider_and_immutable_changes_make_existing_draft_stale(self):
        for i, fields in enumerate(({'provider': 'codex'}, {'since_id': 3}, {'created_at': 'new date'})):
            body = self.meta_body(request_id=f'stale-field-{i}')
            ref = self.prepare('metadata', body)
            self.change(lambda cfg: cfg | {'sessions': [cfg['sessions'][0] | fields, cfg['sessions'][1]]})
            before = self.freeze()
            with self.subTest(fields=fields), self.assertRaisesRegex(StorageError, 'stale config'):
                self.execute('metadata', body, ref)
            self.assertEqual(self.freeze(), before)

    def test_metadata_prepared_only_reopens_absent(self):
        body = self.meta_body(active='other')
        before = self.freeze()
        ref = self.child('metadata', 'prepare-only', body)
        self.assertEqual(self.child('metadata', 'recover', body, ref)['state'], 'absent')
        self.assertEqual(self.freeze(), before)

    def test_real_sidecar_pending_restart_does_not_reread_or_remerge_and_replay_is_historical(self):
        older = self.meta_body([{'id': 'root', 'title': 'Old title', 'pinned': True}, {'id': 'other'}], active='other')
        old_ref = self.child('metadata', 'after_intent', older)
        self.assertEqual(self.raw(), self.config)
        self.assertEqual(self.child('metadata', 'recover', older, old_ref)['state'], 'committed')
        self.assertEqual((self.raw()['sessions'][0]['title'], self.raw()['sessions'][0]['pinned'],
                          self.raw()['active_session']), ('Old title', True, 'other'))
        newer = self.meta_body([{'id': 'root', 'title': 'New title', 'pinned': False}, {'id': 'other'}],
                               active='root', request_id='newer')
        self.assertEqual(self.execute('metadata', newer, self.prepare('metadata', newer)).state, 'committed')
        before = self.freeze()
        self.assertEqual(self.child('metadata', 'recover', older, old_ref)['state'], 'already_committed')
        self.assertEqual(self.freeze(), before)
        self.assertEqual((self.raw()['sessions'][0]['title'], self.raw()['sessions'][0]['pinned'],
                          self.raw()['active_session']), ('New title', False, 'root'))

    def test_metadata_authorization_covers_requested_fields_and_active_rows_before_prepare_and_execute(self):
        body = self.meta_body([{'id': 'root', 'title': 'Title', 'pinned': True}, {'id': 'other'}], active='other')
        before = self.freeze()
        for target in (('list', None), ('read', 'other'), ('title', 'root'), ('pinned', 'root'),
                       ('active', 'root'), ('active', 'other')):
            guard = self.adapter('metadata', guard=lambda t: (t.permission, t.session_id) != target)
            with self.subTest(target=target), self.assertRaises(ConfigAuthorizationError):
                self.prepare('metadata', body, guard)
        self.assertEqual(list(self.packet_root.iterdir()), [])
        ref = self.prepare('metadata', body)
        with self.assertRaises(PacketAuthorizationError):
            self.execute('metadata', body, ref, adapter=self.adapter('metadata', packet_guard=lambda _: False))
        with self.assertRaises(ConfigAuthorizationError):
            self.execute('metadata', body, ref, adapter=self.adapter('metadata', guard=lambda t: t.permission != 'title'))
        self.assertEqual(self.freeze(), before)

    def test_mixed_provider_native_metadata_evidence_is_trusted_readonly_and_bound(self):
        def omit_provider(config):
            other = dict(config['sessions'][1])
            del other['provider']
            return config | {'sessions': [config['sessions'][0], other]}

        self.change(omit_provider)
        native = self.root / 'native.db'
        native.touch(mode=0o600)
        with closing(sqlite3.connect(native)) as conn, conn:
            conn.execute('CREATE TABLE codex_sessions (api_session TEXT, provider TEXT)')
            conn.execute("INSERT INTO codex_sessions VALUES ('other','codex')")
        resolver = Mock(side_effect=AssertionError('legacy native resolver invoked'))
        authority = WebSessionProviderAuthority(self.authority.legacy, historical_provider=resolver)
        basis = self.snapshot(authority=authority, native_path=native)
        self.assertEqual(basis.rows[-1].provider, 'codex')
        body = self.meta_body([{'id': 'root'}, {'id': 'other', 'pinned': False}], snapshot=basis)
        trusted = self.adapter('metadata', authority=authority, native_path=native)
        before = native.read_bytes()
        ref = self.prepare('metadata', body, trusted)
        alternate = self.root / 'alternate-native.db'
        alternate.touch(mode=0o600)
        alternate.write_bytes(before)
        for replacement in (None, alternate):
            with self.subTest(path=replacement), self.assertRaises((StorageError, WebSessionProviderAuthorityError)):
                self.execute('metadata', body, ref, adapter=self.adapter('metadata', authority=authority,
                                                                         native_path=replacement))
        self.assertEqual(self.execute('metadata', body, ref, adapter=trusted).state, 'committed')
        self.assertEqual(self.raw()['sessions'][1], {'id': 'other', 'title': 'Other title', 'pinned': False})
        self.assertEqual(native.read_bytes(), before)
        packet = self.slot(ref).read_bytes()
        self.assertNotIn(str(native).encode(), packet)
        self.assertIsInstance(json.loads(packet)['arguments']['native_evidence'], str)
        resolver.assert_not_called()

    def test_oversized_metadata_packet_leaves_draft_and_configuration_unchanged(self):
        extra = [dict(id=f'extra-session-{i:03d}', provider='api', title='🌊' * 120) for i in range(502)]
        self.change(lambda cfg: cfg | {'sessions': [*cfg['sessions'], *extra]})
        body = self.meta_body([*ROWS, *[{'id': row['id']} for row in extra]])
        before = self.freeze()
        with self.assertRaisesRegex(StorageError, 'packet exceeds byte limit'):
            self.prepare('metadata', body)
        self.assertEqual(self.freeze(), before)
        self.assertEqual(list(self.packet_root.iterdir()), [])


@unittest.skipUnless(os.name == 'posix' and fcntl is not None, 'private POSIX fixtures')
class SharedBoundaryTests(Fixture, unittest.TestCase):
    def test_actual_canonical_command_connection_identity_checked_for_both_seams(self):
        other = self.root / 'other.db'
        other.touch(mode=0o600)
        with closing(sqlite3.connect(self.db)) as original, closing(sqlite3.connect(other)) as clone:
            original.backup(clone)
        before = self.freeze(), other.read_bytes()
        for kind, body in (('row', self.row_body()), ('metadata', self.meta_body())):
            ref = self.prepare(kind, body)
            with closing(sqlite3.connect(other)) as conn:
                trace = []
                conn.set_trace_callback(trace.append)
                with patch.object(self.writer, '_connect', return_value=conn), \
                     self.assertRaisesRegex(StorageError, 'canonical connection path mismatch'):
                    self.execute(kind, body, ref)
                self.assertIn('PRAGMA database_list', trace)
        self.assertEqual((self.freeze(), other.read_bytes()), before)
        body = self.meta_body(active='other', request_id='canonical-commit')
        self.assertEqual(self.execute('metadata', body, self.prepare('metadata', body)).state, 'committed')

    def test_packet_io_under_same_RLock_and_reverse_acquisition_rejected(self):
        actual_prepare, actual_load = self.store.prepare, self.store.load

        def lock_check(operation, *args, **kwargs):
            self.assertTrue(self.lock._is_owned())
            self.assertFalse(_GATE.get())
            self.assertFalse(_SQLITE.get())
            return operation(*args, **kwargs)

        for kind, body in (('row', self.row_body()), ('metadata', self.meta_body())):
            with patch.object(self.store, 'prepare', side_effect=lambda *a, **k: lock_check(actual_prepare, *a, **k)), \
                 patch.object(self.store, 'load', side_effect=lambda *a, **k: lock_check(actual_load, *a, **k)):
                ref = self.prepare(kind, body)
                self.assertEqual(self.execute(kind, body, ref, recover=True).state, 'absent')
            with self.writer.gate.hold(), self.assertRaisesRegex(StorageError, 'reverse'):
                self.prepare(kind, body)
            with repository_transaction(), self.assertRaisesRegex(StorageError, 'reverse'):
                self.execute(kind, body, ref)

    def test_same_action_Q_creation_and_R_cross_contract_cannot_parlay_references(self):
        q = PrivateApiSessionCreate(self.authority, relay_db=self.db, bindings=self.bindings, guard=allow,
                                    session_lock=self.lock, packet_store=self.store, enabled=True)
        ref = q.prepare(request_id='q-original', session_id=TARGET, title='Fixed row', created_at=STAMP,
                        activate=False, principal=ACTOR, auth_context=EPOCH, access=create_packet_access(
                            self.bindings, target=TARGET, request_id='q-original', principal=ACTOR, auth_context=EPOCH,
                        ))
        row, draft = self.row_body(), self.meta_body()
        row_ref, draft_ref = self.prepare('row', row), self.prepare('metadata', draft)
        before = self.freeze()
        for kind, body, packet in (('row', row, ref), ('metadata', draft, ref), ('row', row, draft_ref),
                                   ('metadata', draft, row_ref)):
            with self.subTest(kind=kind, request=packet.request_id), self.assertRaisesRegex(StorageError, 'packet scope'):
                self.execute(kind, body | {'request_id': packet.request_id}, packet)
        self.assertEqual(self.freeze(), before)

    def test_actual_Q_delete_and_N_O_P_references_are_not_valid_R_inputs(self):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("INSERT INTO messages(ts,direction,kind,text,meta) VALUES ('t','in','user','fixture',?)",
                         (json.dumps({'api_session': 'root'}),))
        fixed = dict(relay_db=self.db, bindings=self.bindings, guard=allow, session_lock=self.lock,
                     packet_store=self.store, enabled=True)
        principal = dict(principal=ACTOR, auth_context=EPOCH)
        delete = PrivateApiSessionDelete(self.authority, **fixed)
        d = dict(target='root', request_id='q-delete', **principal)
        q = delete.prepare(**d, deleted_at=STAMP, next_active='other', access=delete_packet_access(self.bindings, **d))
        branch = PrivateApiFork(self.authority, **fixed)
        b = dict(target='p-independent', request_id='p-branch', **principal)
        p = branch.prepare(**b, source='root', message_id=1, title='Branch', created_at=STAMP,
                           access=branch_packet_access(self.bindings, **b))
        version = PrivateApiVersionCreate(self.authority, **fixed)
        alloc = version_allocation(root='root', source='root', mode='edit', message_id=1)
        access = version_create_packet_access(self.bindings, target=alloc.target, request_id=alloc.request_id,
                                             principal=alloc.principal, auth_context=alloc.auth_context)
        o = version.prepare(alloc, access=access)
        self.assertEqual(version.execute(alloc.root, alloc.target, o, access=access, **principal).state, 'committed')
        group_delete = PrivateApiGroupDelete(self.authority, **fixed)
        g = dict(root='root', request_id='n-delete', **principal)
        n = group_delete.prepare(**g, fallback_session_id='other', deleted_at=STAMP,
                                 access=group_delete_packet_access(self.bindings, **g))
        before = self.freeze()
        for reference in (q, p, o, n):
            for kind, body in (('row', self.row_body()), ('metadata', self.meta_body())):
                with self.subTest(kind=kind, rid=reference.request_id), self.assertRaisesRegex(StorageError, 'packet scope'):
                    self.execute(kind, body | {'request_id': reference.request_id}, reference)
        self.assertEqual(self.freeze(), before)

    def test_current_packet_guard_also_applies_at_prepare_without_leaving_a_packet(self):
        before = self.freeze()
        for kind, body in (('row', self.row_body()), ('metadata', self.meta_body())):
            with self.subTest(kind=kind), self.assertRaises(PacketAuthorizationError):
                self.prepare(kind, body, self.adapter(kind, packet_guard=lambda _: False))
        self.assertEqual(self.freeze(), before)
        self.assertEqual(list(self.packet_root.iterdir()), [])

    def test_strict_packet_schema_rejects_injected_execution_dependencies_and_changed_draft(self):
        for kind, body in (('row', self.row_body()), ('metadata', self.meta_body())):
            ref = self.prepare(kind, body)
            before = self.freeze()
            for edit, error in (
                (lambda args: args.update(recover=True, method='publish_row'), 'packet fields'),
                (lambda args: args.update(native_path='/other/native.db'), 'packet fields'),
                (lambda args: args.pop('command'), 'packet fields'),
                (lambda args: args['command'].update(command_digest='0' * 64), 'command digest mismatch'),
            ):
                with self.subTest(kind=kind, error=error):
                    adapter, fake = self.alternate(kind, body, ref, edit)
                    with self.assertRaisesRegex(StorageError, error):
                        self.execute(kind, body, fake, adapter=adapter)
            with self.assertRaisesRegex(StorageError, 'SHA mismatch'):
                self.execute(kind, body, replace(ref, packet_sha='0' * 64))
            self.assertEqual(self.freeze(), before)
        draft = self.meta_body()
        ref = self.prepare('metadata', draft)
        adapter, edited = self.alternate('metadata', draft, ref, lambda args: args.update(active='other'))
        with self.assertRaisesRegex(StorageError, 'invalid command input digest'):
            self.execute('metadata', draft, edited, adapter=adapter)
        with self.assertRaises(PacketConflict):
            self.prepare('metadata', draft | {'active': 'other'})
