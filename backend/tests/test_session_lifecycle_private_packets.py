"""Private original-request packet invariants and exact process-reopen recovery."""

from contextlib import closing
from dataclasses import asdict, replace
import hashlib
import importlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from backend import session_lifecycle_private_packets as packets
from backend.session_lifecycle_codec import StorageError, sha256
from backend.session_lifecycle_command_bindings import ConfigAuthorizationError, ConfigCommandBindings
from backend.session_lifecycle_commands import AuthorizationDecision, ConfigMutationCommand
from backend.session_lifecycle_config_writer import Authority, ConfigWriter
from backend.session_lifecycle_coordination import CommonConfigGate, fcntl

CREATED = '2026-11-30T12:00:00Z'
ACTION = 'api-history-update'
TARGET = 'api-config'
POLICY = 'api-history-v1:local'
CONTRACT = 'history-request'
KEY = b'synthetic config binding key for packet fixtures'
ROUTES = [{'url': 'https://fixture.invalid/v1', 'model': 'fixture-model', 'key': 'fixture-key-never-in-packet'}]
NETWORK_CALLS = ('socket.socket.connect', 'socket.socket.connect_ex', 'socket.create_connection', 'socket.getaddrinfo')


def hexdigest(data):
    return hashlib.sha256(data).hexdigest()


def access(**changes):
    fields = dict(request_id='request-1', action=ACTION, target=TARGET, principal_digest=hexdigest(b'alice'),
                  auth_context_digest=hexdigest(b'epoch-1'))
    return packets.PacketAccess(**(fields | changes))


def writer_at(base):
    return ConfigWriter(CommonConfigGate(base, enabled=True), base / 'loop.json', canonical_path=base / 'relay.db')


def make_store(base, *, writer=None, authorize=lambda _: True, validator=lambda _: True):
    namespace = packets.PacketNamespace.for_coordinator(writer or writer_at(base))
    return packets.PrivateRequestPacketStore(base / 'packets', namespace=namespace, authorize=authorize,
                                            validate_arguments=validator, enabled=True), namespace.binding


def save(store, args=None, *, actor=None, **kwargs):
    fields = dict(contract=CONTRACT, contract_version=1, created_at=CREATED,
                  arguments={'title': 'private original title'} if args is None else args)
    return store.prepare(actor or access(), **(fields | kwargs))


def choose_history_contract(packet):
    """Fixed test adapter schema. Only the public history count and exact CAS evidence enter the packet."""
    args = packet.arguments
    if (packet.contract, packet.contract_version, packet.access.action, packet.access.target) != (
        CONTRACT, 1, ACTION, TARGET,
    ):
        return False
    if set(args) != {'body', 'expected', 'fallback_digest', 'command_digest',
                     'validation_policy', 'canonical_generation', 'lifecycle_revision', 'version'}:
        return False
    body, expected = args['body'], args['expected']
    return (set(body) == {'history_n'} and type(body['history_n']) is int
            and set(expected) == {'generation', 'identity'}
            and type(expected['generation']) is int and type(expected['identity']) is tuple
            and args['validation_policy'] == POLICY and args['version'] == 1
            and bool(sha256(args['fallback_digest'])) and bool(sha256(args['command_digest'])))


def decision(command):
    return AuthorizationDecision(command.principal, command.action, command.target, command.provider,
                                 command.command_digest, command.auth_context)


def make_bindings(writer, *, guard=decision, fault=lambda _: None):
    return ConfigCommandBindings(writer, guard, identity_key=KEY, enabled=True, fault=fault)


def original_request(bindings):
    body = {'history_n': 31}
    initial = ConfigMutationCommand.create(
        body=body, request_id=access().request_id, action=ACTION, target=TARGET, provider='api',
        principal='alice', auth_context='epoch-1', expected=bindings.writer.observe(), validation_policy=POLICY,
        fallback_digest=bindings.context_digest({'history_default': 24, 'routes': ROUTES}),
    )
    args = dict(expected=asdict(initial.expected), body=body, fallback_digest=initial.fallback_digest,
                command_digest=initial.command_digest, validation_policy=initial.validation_policy,
                lifecycle_revision=initial.lifecycle_revision, canonical_generation=initial.canonical_generation,
                version=initial.version)
    args['expected']['identity'] = list(args['expected']['identity'])
    return initial, args


def restore_history(packet):
    """Test-only explicit rehydration from the saved bytes, using current authenticated identities."""
    if packet.access != access() or not choose_history_contract(packet):
        raise AssertionError('wrong history adapter scope')
    saved = packet.arguments
    expected = Authority(saved['expected']['generation'], saved['expected']['identity'])
    body = dict(saved['body'])
    command = ConfigMutationCommand.create(
        body=body, request_id=packet.access.request_id, action=ACTION, target=TARGET, provider='api',
        principal='alice', auth_context='epoch-1', expected=expected, validation_policy=saved['validation_policy'],
        fallback_digest=saved['fallback_digest'], canonical_generation=saved['canonical_generation'],
        lifecycle_revision=saved['lifecycle_revision'], version=saved['version'],
    )
    if command.command_digest != saved['command_digest']:
        raise AssertionError('original command digest disagrees')
    return body, command


WORKER = """
from contextlib import ExitStack
from dataclasses import asdict
import importlib, json, os, sys
from pathlib import Path
from unittest.mock import patch
from backend.tests.test_session_lifecycle_private_packets import (
    NETWORK_CALLS, ROUTES, choose_history_contract, make_bindings, make_store, original_request, save, writer_at,
)

base, phase, data = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
with ExitStack() as stack:
    for name in NETWORK_CALLS:
        stack.enter_context(patch(name, side_effect=AssertionError('network blocked in child')))
    if phase in ('before-link', 'after-link', 'race'):
        store, _ = make_store(base)
        if phase == 'race':
            print('ready', flush=True)
            input()
        else:
            name = 'link' if phase == 'before-link' else 'unlink'
            stack.enter_context(patch('backend.session_lifecycle_private_packets.os.' + name,
                                      side_effect=lambda *a, **kw: os._exit(71)))
        try:
            reference = save(store, {'title': data})
        except Exception as error:
            from backend.session_lifecycle_private_packets import PacketConflict
            if not isinstance(error, PacketConflict):
                raise
            print('conflict', flush=True)
        else:
            print(json.dumps(asdict(reference)), flush=True)
    else:
        writer = writer_at(base)
        bindings = make_bindings(writer, fault=lambda name: os._exit(73) if name == phase else None)
        command, args = original_request(bindings)
        store, _ = make_store(base, writer=writer, validator=choose_history_contract)
        reference = save(store, args)
        print(json.dumps(asdict(reference)), flush=True)
        if phase != 'packet-only':
            os.environ.update(LOOP_CONFIG=str(writer.path), RENDER_TELEGRAM_MVP='false',
                              API_LOOP_INTERNAL_TOKEN='gm02m-test-internal-token-00000000')
            api = importlib.import_module('examples.api_loop')
            api.HISTORY_N = 24
            api.env_routes = lambda: ROUTES
            api.update_config(args['body'], command=command, bindings=bindings)
"""


class DisabledPacketStoreTests(unittest.TestCase):
    def test_default_is_disabled_with_zero_filesystem_io(self):
        with patch.object(os, 'open', side_effect=AssertionError('open')) as opened, \
             patch.object(os, 'stat', side_effect=AssertionError('stat')), \
             patch.object(os, 'lstat', side_effect=AssertionError('lstat')), \
             patch.object(os, 'mkdir', side_effect=AssertionError('mkdir')):
            store = packets.PrivateRequestPacketStore()
            with self.assertRaisesRegex(StorageError, 'disabled'):
                save(store)
            with self.assertRaisesRegex(StorageError, 'disabled'):
                store.load(None, None, expected_namespace=None)
            opened.assert_not_called()


@unittest.skipUnless(os.name == 'posix' and fcntl is not None, 'private POSIX fixtures')
class PrivatePacketStoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / 'packets'
        self.root.mkdir(mode=0o700)
        self.writer = writer_at(self.base)
        self.writer.path.touch(mode=0o600)
        self.writer.path.write_text(json.dumps({'active_session': 'root', 'sessions': [
            {'id': 'root', 'title': 'Fixture', 'provider': 'api'},
        ]}))
        self.writer.canonical.touch(mode=0o600)
        self.writer.install_fixture()
        self.store, self.namespace = make_store(self.base)
        for name in NETWORK_CALLS:
            self.enterContext(patch(name, side_effect=AssertionError('network blocked')))

    def slot(self):
        return self.root / self.store._slot(access().request_id)

    def read(self, ref, *, who=None, store=None, namespace=None):
        return (store or self.store).load(ref, who or access(), expected_namespace=namespace or self.namespace)

    def raw_write(self, raw):
        path = self.slot()
        path.touch(mode=0o600, exist_ok=True)
        path.write_bytes(raw)
        return packets.PacketReference(access().request_id, hexdigest(raw))

    def db_config(self):
        with closing(sqlite3.connect(self.writer.canonical.as_uri() + '?mode=ro', uri=True)) as conn:
            journal = conn.execute('SELECT request_id,state,request FROM gm02c_intent').fetchall()
        return self.writer.path.read_bytes(), self.writer.canonical.read_bytes(), journal

    def worker(self, phase, data='private original title'):
        return subprocess.Popen([sys.executable, '-u', '-c', WORKER, str(self.base), phase, data],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def run_child(self, phase):
        with self.worker(phase) as child:
            stdout, stderr = child.communicate(timeout=25)
            expected = 0 if phase == 'packet-only' else 73
            self.assertEqual(child.returncode, expected, stderr)
            self.assertEqual(stderr, '')
            return packets.PacketReference(**json.loads(stdout))

    def history_reopen(self, ref, *, packet_guard=lambda _: True, command_guard=decision):
        writer = writer_at(self.base)
        store, namespace = make_store(self.base, writer=writer, authorize=packet_guard,
                                      validator=choose_history_contract)
        packet = self.read(ref, store=store, namespace=namespace)
        with patch.dict(os.environ, LOOP_CONFIG=str(writer.path), RENDER_TELEGRAM_MVP='false',
                        API_LOOP_INTERNAL_TOKEN='gm02m-test-internal-token-00000000'):
            api = importlib.import_module('examples.api_loop')
        bindings = make_bindings(writer, guard=command_guard)
        with patch.multiple(api, LOOP_CONFIG=writer.path, RENDER_TELEGRAM_MVP=False,
                            HISTORY_N=24, env_routes=lambda: ROUTES), \
             patch.object(writer, 'observe', side_effect=AssertionError('CAS refreshed')), \
             patch.object(api, '_apply_history_update', side_effect=AssertionError('transform replayed')), \
             patch.object(writer, 'write', side_effect=AssertionError('command executed during recover')):
            body, command = restore_history(packet)
            return api.update_config(body, command=command, bindings=bindings, recover=True)

    def test_private_modes_canonical_bytes_and_no_canonical_side_effect(self):
        before = self.db_config()
        args = {'title': 'private original title', 'tuple_as_json': [1, {'flag': False}]}
        ref = save(self.store, args)
        packet = self.read(ref)
        self.assertEqual(self.db_config(), before)
        self.assertEqual(stat.S_IMODE(self.slot().stat().st_mode), 0o600)
        self.assertEqual(self.slot().stat().st_nlink, 1)
        raw = self.slot().read_bytes()
        self.assertEqual(hexdigest(raw), ref.packet_sha)
        wire = json.loads(raw)
        self.assertEqual(raw, json.dumps(wire, ensure_ascii=False, sort_keys=True,
                                         separators=(',', ':'), allow_nan=False).encode())
        self.assertEqual(packet.body_sha, hexdigest(packets._encode(args)))
        self.assertEqual(save(self.store, dict(reversed(tuple(args.items())))), ref)
        self.assertEqual(packet.arguments['tuple_as_json'][1]['flag'], False)
        with self.assertRaises(TypeError):
            packet.arguments['tuple_as_json'][1]['flag'] = True
        for item in (ref, packet, packet.access):
            self.assertNotIn(args['title'], repr(item))

    def test_private_directory_must_exist_have_exact_mode_and_not_be_symlink(self):
        self.root.chmod(0o750)
        with self.assertRaisesRegex(StorageError, '0700'):
            save(self.store)
        self.root.rmdir()
        with self.assertRaises(StorageError):
            save(self.store)
        self.assertFalse(self.root.exists())
        other = self.base / 'other-packets'
        other.mkdir(mode=0o700)
        self.root.symlink_to(other, target_is_directory=True)
        with self.assertRaises(StorageError):
            save(self.store)
        self.assertFalse(list(other.iterdir()))

    def test_final_type_permission_and_link_count_fail_closed(self):
        path = self.slot()
        ref = packets.PacketReference(access().request_id, 'a' * 64)
        other = self.base / 'other'
        other.write_text('untouched')
        other.chmod(0o600)
        for make, cleanup in (
            (lambda: path.symlink_to(other), path.unlink),
            (lambda: os.mkfifo(path, 0o600), path.unlink),
            (lambda: path.mkdir(mode=0o700), path.rmdir),
            (lambda: os.link(other, path), path.unlink),
        ):
            with self.subTest(make=make):
                make()
                with self.assertRaisesRegex(StorageError, 'owner-only regular file'):
                    self.read(ref)
                with self.assertRaises(StorageError):
                    save(self.store)
                self.assertEqual(other.read_text(), 'untouched')
                cleanup()
        ref = save(self.store)
        path.chmod(0o640)
        with self.assertRaisesRegex(StorageError, 'owner-only'):
            self.read(ref)
        with self.assertRaises(StorageError):
            save(self.store)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)

    def test_file_identity_checked_after_read(self):
        ref = save(self.store)
        states = []
        original = packets._entry

        def change_on_final_check(directory, name):
            states.append(name)
            if len(states) == 2:
                self.slot().chmod(0o640)
            return original(directory, name)

        with patch.object(packets, '_entry', side_effect=change_on_final_check):
            with self.assertRaisesRegex(StorageError, 'path changed'):
                self.read(ref)

    def test_payload_size_depth_nesting_types_and_credential_fields(self):
        deep = None
        for _ in range(packets.MAX_DEPTH):
            deep = [deep]
        invalid = [
            {'long': 'x' * packets.MAX_PACKET_BYTES},
            {'utf8': '界' * (packets.MAX_PACKET_BYTES // 2)},
            {'deep': deep}, {'wide': [None] * packets.MAX_NODES},
            {'nonfinite': float('nan')}, {'nonfinite': float('inf')},
            {'nonjson': (1, 2)}, {'nonjson': b'bytes'}, {1: 'bad key'},
            {'e\u0301': 'noncanonical key'}, {'too_big': 2**63},
            {'nested': [{'OAuthRefreshToken': 'fixture'}]}, {'credentials': {}},
            {'route_api_secret': 'fixture'}, {'Authorization': 'fixture'},
            {'signing_private_key': 'fixture'}, {'title': 'Bearer fixture'},
            {'title': '-----BEGIN ' + 'PRIVATE KEY-----'},
        ]
        for body in invalid:
            with self.assertRaises(StorageError):
                save(self.store, body)
        oversized = b'x' * (packets.MAX_PACKET_BYTES + 1)
        ref = self.raw_write(oversized)
        with self.assertRaisesRegex(StorageError, 'size'):
            self.read(ref)

    def test_request_bindings_and_created_metadata_cannot_change(self):
        ref = save(self.store)
        raw = self.slot().read_bytes()
        for who in (access(principal_digest='4' * 64), access(auth_context_digest='5' * 64),
                    access(action='other-action'), access(target='other-target')):
            with self.assertRaises(packets.PacketConflict):
                save(self.store, actor=who)
            with self.assertRaisesRegex(StorageError, 'scope'):
                self.read(ref, who=who)
        for kwargs in (dict(contract='other-contract'), dict(contract_version=2),
                       dict(created_at='2025-01-01T00:00:00Z'), dict(arguments={'title': 'different'})):
            with self.assertRaises(packets.PacketConflict):
                save(self.store, **kwargs)
        self.assertEqual(self.slot().read_bytes(), raw)

    def test_namespaces_have_independent_slots_and_embedded_binding(self):
        ref = save(self.store)
        alternate = self.base / 'alternate.db'
        alternate.touch(mode=0o600)
        alternate_writer = ConfigWriter(self.writer.gate, self.writer.path, canonical_path=alternate)
        second, other = make_store(self.base, writer=alternate_writer)
        detached = save(second, {'title': 'second fixture'})
        self.assertNotEqual(ref.packet_sha, detached.packet_sha)
        self.assertEqual(len(list(self.root.iterdir())), 2)
        with self.assertRaisesRegex(StorageError, 'namespace mismatch'):
            self.read(ref, store=second, namespace=self.namespace)
        path = self.root / second._slot(access().request_id)
        path.write_bytes(self.slot().read_bytes())
        with self.assertRaisesRegex(StorageError, 'scope or namespace'):
            self.read(ref, store=second, namespace=other)

    def test_mandatory_reference_no_discovery_or_missing_sha(self):
        with patch.object(os, 'scandir', side_effect=AssertionError('scan')), \
             patch.object(os, 'listdir', side_effect=AssertionError('list')):
            ref = save(self.store)
            with self.assertRaisesRegex(StorageError, 'matching packet reference'):
                self.read(ref.request_id)
            with self.assertRaisesRegex(StorageError, 'matching packet reference'):
                self.read({'request_id': ref.request_id})
            with self.assertRaisesRegex(StorageError, 'matching packet reference'):
                self.read(ref, who=access(request_id='another'))
            self.assertEqual(self.read(ref).access, access())

    def test_corruption_unknown_schema_extra_missing_fields_and_recomputed_sha(self):
        ref = save(self.store)
        raw = self.slot().read_bytes()
        wire = json.loads(raw)
        with self.assertRaisesRegex(StorageError, 'SHA'):
            self.read(replace(ref, packet_sha='b' * 64))
        corruptions = (
            raw[:-2], b'{garbage}', b'\xff', raw + b' ',
            raw.replace(b'"version":1', b'"version":1,"version":1'),
            raw.replace(b'"version":1', b'"version":NaN'),
            packets._encode(wire | {'version': 2}),
            packets._encode(wire | {'schema': 'foreign'}),
            packets._encode(wire | {'extra': True}),
            packets._encode({k: v for k, v in wire.items() if k != 'body_sha'}),
            packets._encode(wire | {'body_sha': '9' * 64}),
        )
        for blob in corruptions:
            with self.assertRaises(StorageError):
                self.read(self.raw_write(blob))
        wrong_request = wire | {'scope': wire['scope'] | {'request_id': 'different'}}
        with self.assertRaisesRegex(StorageError, 'scope'):
            self.read(self.raw_write(packets._encode(wrong_request)))

    def test_explicit_authorization_rechecked_on_prepare_and_load(self):
        seen = []
        enabled = False

        def guard(ticket):
            seen.append(ticket)
            return enabled and ticket.access == access()

        store, _ = make_store(self.base, authorize=guard)
        with self.assertRaises(packets.PacketAuthorizationError):
            save(store)
        self.assertFalse(list(self.root.iterdir()))
        enabled = True
        ref = save(store)
        self.assertEqual(self.read(ref, store=store).access, access())
        enabled = False
        with self.assertRaises(packets.PacketAuthorizationError):
            self.read(ref, store=store)
        with self.assertRaises(packets.PacketAuthorizationError):
            save(store)
        self.assertTrue(self.slot().is_file())
        self.assertEqual([item.operation for item in seen], ['prepare', 'prepare', 'load', 'load', 'prepare'])
        self.assertTrue(all(item.packet_sha == ref.packet_sha and item.namespace_binding == self.namespace
                            and item.access == access() for item in seen))

    def test_fixed_argument_schema_rejects_and_errors_do_not_expose_body(self):
        def bad_contract(packet):
            raise RuntimeError(packet.arguments['title'])

        store, _ = make_store(self.base, validator=bad_contract)
        with self.assertRaisesRegex(StorageError, '^packet argument contract rejected$') as captured:
            save(store)
        self.assertNotIn('private original title', str(captured.exception))
        self.assertFalse(list(self.root.iterdir()))
        ref = save(self.store)
        with self.assertRaisesRegex(StorageError, 'argument contract rejected'):
            self.read(ref, store=store)

    def test_file_fsync_failure_leaves_unpublished_stage_and_exact_retry_recovers(self):
        original = os.fsync

        def sync(fd):
            if stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError('fixture file fsync error')
            original(fd)

        with patch.object(os, 'fsync', side_effect=sync):
            with self.assertRaisesRegex(StorageError, 'outcome uncertain'):
                save(self.store)
        self.assertFalse(self.slot().exists())
        self.assertEqual(len(list(self.root.iterdir())), 1)
        self.assertEqual(self.read(save(self.store)).access, access())
        self.assertEqual(list(self.root.iterdir()), [self.slot()])

    def test_directory_fsync_failure_cannot_allow_a_different_retry(self):
        original = os.fsync

        def sync(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError('fixture directory fsync error')
            original(fd)

        with patch.object(os, 'fsync', side_effect=sync):
            with self.assertRaisesRegex(StorageError, 'outcome uncertain'):
                save(self.store)
        before = self.slot().stat().st_ino, self.slot().read_bytes()
        with self.assertRaises(packets.PacketConflict):
            save(self.store, {'title': 'different'})
        self.assertEqual(save(self.store).packet_sha, hexdigest(before[1]))
        self.assertEqual((self.slot().stat().st_ino, self.slot().read_bytes()), before)

    def test_unknown_double_link_rejected_on_load_and_prepare(self):
        ref = save(self.store)
        alias = self.root / 'unexpected-alias'
        os.link(self.slot(), alias)
        with self.assertRaises(StorageError):
            self.read(ref)
        with self.assertRaisesRegex(StorageError, 'double link'):
            save(self.store)
        self.assertEqual(alias.stat().st_nlink, 2)

    def test_real_crash_before_publish_never_returns_packet_without_reference(self):
        with self.worker('before-link') as child:
            self.assertEqual(child.communicate(timeout=20), ('', ''))
            self.assertEqual(child.returncode, 71)
        self.assertFalse(self.slot().exists())
        self.assertEqual(len(list(self.root.iterdir())), 1)
        reopened, namespace = make_store(self.base)
        with self.assertRaisesRegex(StorageError, 'unavailable'):
            self.read(packets.PacketReference(access().request_id, '0' * 64), store=reopened, namespace=namespace)
        ref = save(reopened)
        self.assertEqual(self.read(ref, store=reopened).access, access())

    def test_incomplete_exact_stage_and_unrelated_orphan_are_left_untouched(self):
        with self.worker('before-link') as child:
            self.assertEqual(child.communicate(timeout=20), ('', ''))
            self.assertEqual(child.returncode, 71)
        stage, = self.root.iterdir()
        stage.write_bytes(b'partial stage')
        other = self.root / '.stage-unrelated'
        other.touch(mode=0o600)
        with self.assertRaisesRegex(StorageError, 'stage requires reconciliation'):
            save(self.store)
        self.assertFalse(self.slot().exists())
        self.assertEqual(stage.read_bytes(), b'partial stage')
        self.assertTrue(other.exists())

    def test_real_crash_after_link_requires_exact_authorized_prepare_for_alias(self):
        with self.worker('after-link') as child:
            self.assertEqual(child.communicate(timeout=20), ('', ''))
            self.assertEqual(child.returncode, 71)
        self.assertEqual(self.slot().stat().st_nlink, 2)
        before = self.slot().read_bytes()
        ref = packets.PacketReference(access().request_id, hexdigest(before))
        reopened, _ = make_store(self.base)
        with self.assertRaises(StorageError):
            self.read(ref, store=reopened)
        with self.assertRaises(packets.PacketConflict):
            save(reopened, {'title': 'different'})
        denied, _ = make_store(self.base, authorize=lambda _: False)
        with self.assertRaises(packets.PacketAuthorizationError):
            save(denied)
        self.assertEqual(self.slot().stat().st_nlink, 2)
        self.assertEqual(save(reopened), ref)
        self.assertEqual(self.slot().stat().st_nlink, 1)
        self.assertEqual(list(self.root.iterdir()), [self.slot()])

    def test_concurrent_identical_and_conflicting_processes(self):
        for differing in (False, True):
            with self.subTest(differing=differing):
                value = 'competing payload' if differing else 'private original title'
                with self.worker('race') as left, self.worker('race', value) as right:
                    for child in (left, right):
                        self.assertEqual(child.stdout.readline(), 'ready\n')
                    for child in (left, right):
                        child.stdin.write('\n')
                        child.stdin.flush()
                    results = [child.communicate(timeout=20) for child in (left, right)]
                self.assertTrue(all(not error for _, error in results))
                values = [out.strip() for out, _ in results]
                if differing:
                    self.assertEqual(values.count('conflict'), 1)
                else:
                    self.assertEqual(values[0], values[1])
                ref = packets.PacketReference(**json.loads(next(v for v in values if v != 'conflict')))
                self.assertEqual(self.slot().stat().st_nlink, 1)
                self.assertEqual(self.read(ref).access, access())
                self.slot().unlink()

    def test_prepared_only_packet_never_creates_intent_or_executes(self):
        before = self.db_config()
        reference = self.run_child('packet-only')
        self.assertEqual(self.db_config(), before)
        receipt = self.history_reopen(reference)
        self.assertEqual(receipt.state, 'absent')
        self.assertEqual(self.db_config(), before)

    def test_real_history_staged_crash_then_exact_authorized_reopen(self):
        reference = self.run_child('after_intent')
        before = self.db_config()
        self.assertEqual(before[2][0][1], 'staged')
        self.assertNotIn(b'fixture-key-never-in-packet', self.slot().read_bytes())
        with self.assertRaises(packets.PacketAuthorizationError):
            self.history_reopen(reference, packet_guard=lambda _: False)
        with self.assertRaises(ConfigAuthorizationError):
            self.history_reopen(reference, command_guard=lambda _: None)
        self.assertEqual(self.db_config(), before)
        receipt = self.history_reopen(reference)
        self.assertEqual((receipt.state, receipt.recovery, receipt.generation), ('committed', 'resumed', 1))
        current = self.writer.path.stat().st_ino, self.db_config()
        self.assertEqual(json.loads(current[1][0])['history_n'], 31)
        self.assertEqual(self.history_reopen(reference).state, 'already_committed')
        self.assertEqual((self.writer.path.stat().st_ino, self.db_config()), current)

    def test_lost_response_after_publish_does_not_replace_again(self):
        reference = self.run_child('after_publish')
        inode = self.writer.path.stat().st_ino
        with patch('backend.session_lifecycle_config_writer.os.replace',
                   side_effect=AssertionError('publication repeated')):
            receipt = self.history_reopen(reference)
            self.assertEqual((receipt.state, receipt.recovery), ('committed', 'finalized_published'))
            self.assertEqual(self.history_reopen(reference).state, 'already_committed')
        self.assertEqual(self.writer.path.stat().st_ino, inode)

    def test_intent_without_packet_cannot_recreate_request(self):
        reference = self.run_child('after_intent')
        self.slot().unlink()
        before = self.db_config()
        with self.assertRaisesRegex(StorageError, 'original request packet unavailable'):
            self.history_reopen(reference)
        self.assertEqual(self.db_config(), before)

    def test_process_exit_after_commit_returns_historical_receipt_only(self):
        reference = self.run_child('after_finalize')
        before = self.writer.path.stat().st_ino, self.db_config()
        with patch('backend.session_lifecycle_config_writer.os.replace',
                   side_effect=AssertionError('publication repeated')):
            self.assertEqual(self.history_reopen(reference).state, 'already_committed')
        self.assertEqual((self.writer.path.stat().st_ino, self.db_config()), before)

    def test_stale_cas_remains_bound_and_does_not_rebase(self):
        reference = self.run_child('packet-only')
        store, _ = make_store(self.base, validator=choose_history_contract)
        found = self.read(reference, store=store)
        original = found.arguments['expected']['generation']
        bindings = make_bindings(self.writer)
        body, command = restore_history(found)
        current_body = {'history_n': 41}
        newer = ConfigMutationCommand.create(
            body=current_body, request_id='other-history', action=ACTION, target=TARGET, provider='api',
            principal=command.principal, auth_context=command.auth_context, expected=command.expected,
            validation_policy=POLICY, fallback_digest=command.fallback_digest,
        )
        with patch.dict(os.environ, LOOP_CONFIG=str(self.writer.path), RENDER_TELEGRAM_MVP='false',
                        API_LOOP_INTERNAL_TOKEN='gm02m-test-internal-token-00000000'):
            api = importlib.import_module('examples.api_loop')
        with patch.multiple(api, LOOP_CONFIG=self.writer.path, RENDER_TELEGRAM_MVP=False,
                            HISTORY_N=24, env_routes=lambda: ROUTES):
            api.update_config(current_body, command=newer, bindings=bindings)
            found = self.read(reference, store=store)
            self.assertEqual(found.arguments['expected']['generation'], original)
            before = self.db_config()
            self.assertEqual(self.history_reopen(reference).state, 'absent')
            with self.assertRaisesRegex(StorageError, 'stale config generation'):
                api.update_config(body, command=command, bindings=bindings)
            self.assertEqual(self.db_config(), before)
