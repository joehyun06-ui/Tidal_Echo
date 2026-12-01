"""GM-02Y private packet, credential-free journal and publication restart proofs."""

from contextlib import ExitStack, closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import RLock
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from backend import session_lifecycle_private_provider_config as provider
from backend.channel_store import RELAY_TABLE_DDL
from backend.session_lifecycle_codec import StorageError
from backend.session_lifecycle_command_bindings import ConfigAuthorizationError
from backend.session_lifecycle_config_writer import WriteRequest
from backend.session_lifecycle_coordination import fcntl
from backend.session_lifecycle_private_packets import PacketAuthorizationError, PacketConflict, PacketReference
from backend.tests.test_session_lifecycle_private_packets import NETWORK_CALLS
from backend.tests.test_session_lifecycle_private_publish_metadata import bindings_at, store_at

STAMP = '2026-12-01T07:00:00.123Z'
IDS = dict(principal='alice', auth_context='fixture-epoch')
URL, NEW_URL = 'https://provider-a.test/v1', 'https://provider-b.test/v1'
K1 = 'synthetic-y-provider-material-original'
K2 = 'synthetic-y-provider-material-rotated'
K3 = 'synthetic-y-provider-material-later'
MODEL = 'original-model'
INITIAL = {'history_n': 23, 'main_chain': [{'url': URL, 'key': K1, 'model': MODEL}],
           'sessions': [{'id': 'api-root', 'provider': 'api', 'title': 'Keep'}], 'active_session': 'api-root'}
ALL_NETWORK = (*NETWORK_CALLS, 'httpx.AsyncClient.request', 'httpx.AsyncClient.stream', 'httpx.Client.request')


def block_network(stack):
    for name in ALL_NETWORK:
        stack.enter_context(patch(name, side_effect=AssertionError('provider network forbidden')))


def fixture(folder, *, fault=lambda _: None, env_routes=lambda: [], canonical=True):
    bindings = bindings_at(folder, canonical, fault=fault)

    def configured(config):
        routes = config.get('main_chain')
        return [r for r in routes if isinstance(r, dict) and r.get('url') and r.get('key') and r.get('model')
                ] if isinstance(routes, list) else []

    authority = SimpleNamespace(LOOP_CONFIG=folder / 'loop.json', _configured_routes=configured,
                                env_routes=env_routes, RENDER_TELEGRAM_MVP=False)
    adapter = provider.PrivateProviderApiConfig(authority, bindings=bindings, packet_store=store_at(folder, bindings),
                                               session_lock=RLock(), enabled=True)
    return adapter, bindings


class ProviderFixture:
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.path, self.db = self.folder / 'loop.json', self.folder / 'relay.db'
        self.packets = self.folder / 'packets'
        self.packets.mkdir(mode=0o700)
        self.path.touch(mode=0o600)
        self.path.write_text(json.dumps(INITIAL))
        self.db.touch(mode=0o600)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(RELAY_TABLE_DDL['messages'])
        self.adapter, self.bindings = fixture(self.folder)
        self.writer = self.bindings.writer
        self.writer.install_fixture()

    def access(self, rid):
        return provider.provider_config_packet_access(self.bindings, request_id=rid, **IDS)

    def prepare(self, rid, body, time=STAMP):
        return self.adapter.prepare(body, request_id=rid, created_at=time, access=self.access(rid), **IDS)

    def execute(self, ref, **kwargs):
        return self.adapter.execute(ref, access=self.access(ref.request_id), **IDS, **kwargs)

    def packet_files(self):
        return sorted(self.packets.glob('packet-*'))

    def journal(self):
        with closing(sqlite3.connect(self.db)) as conn:
            return conn.execute('SELECT request_id,request,state,stage_name,committed_generation '
                                'FROM gm02c_intent ORDER BY request_id').fetchall()

    def unchanged_snapshot(self):
        return self.path.read_bytes(), self.db.read_bytes(), sorted(self.folder.glob('.gm02c-stage-*'))

    def advance(self, transform):
        head = self.writer.observe()
        request = WriteRequest(f'fixture-{head.generation}', 'fixture.change', 'root', head, '1' * 64, 0, 0)
        return self.writer.write(request, transform)

    def assert_request_media_safe(self, payload):
        for forbidden in (K1, K2, K3, '"key"', 'Authorization', 'Bearer', '"main_chain"'):
            self.assertNotIn(forbidden.encode(), payload)


def replacement(key=K2, *, url=URL, model=MODEL):
    return {'url': url, 'model': model, 'key': key}


@unittest.skipUnless(os.name == 'posix' and fcntl is not None, 'private POSIX publication fixtures')
class PrivateProviderConfigTests(ProviderFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        stack = ExitStack()
        self.addCleanup(stack.close)
        block_network(stack)

    def packet(self, ref):
        file = self.packets / self.adapter._store._slot(ref.request_id)
        raw = file.read_bytes()
        self.assert_request_media_safe(raw)
        return json.loads(raw)

    def test_default_off_and_both_authorization_layers(self):
        with self.assertRaisesRegex(StorageError, 'disabled'):
            provider.PrivateProviderApiConfig().prepare(replacement(), request_id='r', created_at=STAMP,
                                                        access=self.access('r'), **IDS)
        before = self.unchanged_snapshot()
        ref = self.prepare('r', replacement())
        with patch.object(self.bindings, 'guard', lambda _: None):
            with self.assertRaises(ConfigAuthorizationError):
                self.prepare('r', replacement())
            with self.assertRaises(ConfigAuthorizationError):
                self.execute(ref, material=K2)
        with patch.object(self.adapter._store, '_authorize', lambda _: False):
            with self.assertRaises(PacketAuthorizationError):
                self.execute(ref, recover=True)
        self.assertEqual(self.unchanged_snapshot(), before)

    def test_prepare_packet_only_and_domain_separated_bindings(self):
        before = self.unchanged_snapshot()
        ref = self.prepare('a', replacement())
        same = self.prepare('b', replacement())
        different = self.prepare('c', replacement(K3))
        bodies = [self.packet(item)['arguments']['body'] for item in (ref, same, different)]
        self.assertEqual(bodies[0], bodies[1])
        self.assertNotEqual(bodies[0]['material_binding'], bodies[2]['material_binding'])
        self.assertNotEqual(bodies[0]['target_route_digest'], bodies[2]['target_route_digest'])
        self.assertEqual(bodies[0]['source_route_digest'], bodies[2]['source_route_digest'])
        self.assertEqual(bodies[0]['material_binding'], provider.provider_material_binding(self.bindings, K2))
        self.assertNotEqual(bodies[0]['material_binding'], hashlib.sha256(K2.encode()).hexdigest())
        evidence = self.packet(ref)['arguments']
        self.assertEqual(evidence['expected']['generation'], 0)
        self.assertEqual(evidence['command']['fallback_digest'], self.bindings.context_digest(None))
        self.assertEqual(self.unchanged_snapshot(), before)
        self.assertEqual(self.journal(), [])

    def test_replace_resupply_and_no_intent_on_missing_or_wrong_key(self):
        ref = self.prepare('rotate', replacement())
        before = self.unchanged_snapshot()
        with self.assertRaises(HTTPException):
            self.execute(ref)
        with self.assertRaises(provider.ProviderConfigConflict):
            self.execute(ref, material=K1)
        self.assertEqual(self.unchanged_snapshot(), before)
        self.assertEqual(self.journal(), [])
        self.assertEqual(self.execute(ref, material=K2).state, 'committed')
        self.assertEqual(json.loads(self.path.read_text()), INITIAL | {'main_chain': [replacement()]})
        archived = self.journal()
        self.assertEqual(len(archived), 1)
        self.assert_request_media_safe(archived[0][1].encode())
        self.assertEqual(json.loads(archived[0][1])['action'], provider.ACTION)

    def test_reuse_normalized_forms_and_zero_material_execute(self):
        body = {'url': URL + '/', 'model': 'changed-model'}
        ref = self.prepare('reuse', body)
        for key in (None, ''):
            self.assertEqual(self.prepare('reuse', body | {'key': key}), ref)
        with self.assertRaises(PacketConflict):
            self.prepare('reuse', body | {'key': K1})
        with self.assertRaises(HTTPException):
            self.execute(ref, material=K1)
        self.assertEqual(self.packet(ref)['arguments']['body']['material_mode'], 'reuse')
        self.assertEqual(self.execute(ref).state, 'committed')
        self.assertEqual(json.loads(self.path.read_text())['main_chain'],
                         [replacement(K1, model='changed-model')])

    def test_new_url_requires_new_material_and_wrong_prepare_retries_conflict(self):
        with self.assertRaises(HTTPException) as rejected:
            self.prepare('url', {'url': NEW_URL, 'model': MODEL})
        self.assertEqual(rejected.exception.detail, 'provider_key_required')
        self.assertFalse(self.packet_files())
        ref = self.prepare('url', replacement(url=NEW_URL))
        for body in (replacement(K1, url=NEW_URL), replacement(url=URL),
                     replacement(url=NEW_URL, model='other-model')):
            with self.assertRaises(PacketConflict):
                self.prepare('url', body)
        self.assertEqual(self.execute(ref, material=K2).state, 'committed')
        self.assertEqual(json.loads(self.path.read_text())['main_chain'], [replacement(url=NEW_URL)])

    def test_materializes_route_and_does_not_inherit_from_multiple_routes(self):
        self.advance(lambda cfg: cfg | {'main_chain': [replacement(K1), replacement(K3, url=NEW_URL)]})
        with self.assertRaises(HTTPException) as rejected:
            self.prepare('reuse-many', {'url': URL, 'model': MODEL})
        self.assertEqual(rejected.exception.detail, 'provider_key_required')
        self.advance(lambda cfg: {name: value for name, value in cfg.items() if name != 'main_chain'})
        self.assertEqual(self.execute(self.prepare('materialize', replacement(url=NEW_URL)), material=K2).state,
                         'committed')
        self.assertEqual(json.loads(self.path.read_text())['main_chain'], [replacement(url=NEW_URL)])

    def test_legacy_environment_reuse_is_bound_without_putting_material_in_packet(self):
        self.advance(lambda cfg: {name: value for name, value in cfg.items() if name != 'main_chain'})
        env_routes = [replacement(K1)]
        self.adapter._legacy.env_routes = lambda: env_routes
        ref = self.prepare('env-reuse', {'url': URL, 'model': 'env-model'})
        env_routes[0] = replacement(K2)
        before = self.unchanged_snapshot()
        with self.assertRaises(provider.ProviderConfigConflict):
            self.execute(ref)
        self.assertEqual(self.unchanged_snapshot(), before)
        env_routes[0] = replacement(K1)
        self.assertEqual(self.execute(ref).state, 'committed')
        self.assertEqual(json.loads(self.path.read_text())['main_chain'], [replacement(K1, model='env-model')])

    def test_stale_authority_and_exact_prepare_retry_after_other_writer(self):
        ref = self.prepare('r', replacement())
        self.advance(lambda cfg: cfg | {'history_n': 38, 'main_chain': [replacement(K3)]})
        before = self.unchanged_snapshot()
        self.assertEqual(self.prepare('r', replacement()), ref)
        self.assertEqual(self.execute(ref, recover=True).state, 'absent')
        with self.assertRaisesRegex(StorageError, 'stale config generation'):
            self.execute(ref, material=K2)
        self.assertEqual(self.unchanged_snapshot(), before)

    def test_prepared_only_recovery_has_no_stage_or_intent(self):
        ref = self.prepare('r', replacement())
        before = self.unchanged_snapshot()
        self.assertEqual(self.execute(ref, recover=True).state, 'absent')
        self.assertEqual(self.unchanged_snapshot(), before)
        self.assertEqual(self.journal(), [])

    def test_historical_replay_preserves_new_rotation_without_old_key(self):
        first = self.prepare('first', replacement())
        self.execute(first, material=K2)
        second = self.prepare('second', replacement(K3, url=NEW_URL))
        self.execute(second, material=K3)
        self.advance(lambda cfg: cfg | {'history_n': 45})
        before = self.unchanged_snapshot()
        for recover in (True, False):
            self.assertEqual(self.execute(first, recover=recover).state, 'already_committed')
        self.assertEqual(self.unchanged_snapshot(), before)
        self.assertEqual(json.loads(self.path.read_text())['main_chain'], [replacement(K3, url=NEW_URL)])
        for _, request, *_ in self.journal():
            self.assert_request_media_safe(request.encode())

    def crash(self, ref, point):
        cmd = [sys.executable, '-m', 'backend.tests.test_session_lifecycle_private_provider_config',
               str(self.folder), point, ref.request_id, ref.packet_sha]
        result = subprocess.run(cmd, input=K2, text=True, capture_output=True, timeout=35)
        self.assertEqual(result.returncode, 76, result.stderr)
        self.assert_request_media_safe(result.stdout.encode() + result.stderr.encode())

    def test_reserved_before_stage_cannot_reconstruct_material(self):
        ref = self.prepare('reserved', replacement())
        self.crash(ref, 'before_stage')
        self.assertEqual(self.journal()[0][2], 'reserved')
        self.assertEqual(list(self.folder.glob('.gm02c-stage-*')), [])
        self.assertEqual(self.execute(ref, recover=True).state, 'rejected')
        self.assertEqual(self.execute(ref, material=K2).state, 'rejected')
        self.assertEqual(json.loads(self.path.read_text()), INITIAL)
        self.assertEqual(self.writer.observe().generation, 0)

    def test_stage_and_publication_restart_match_original_bytes(self):
        for index, point in enumerate(('after_intent', 'after_publish')):
            with self.subTest(point=point):
                material = K2
                body = replacement(material, model=f'model-{index}')
                ref = self.prepare(f'crash-{index}', body)
                self.crash(ref, point)
                row = next(r for r in self.journal() if r[0] == ref.request_id)
                self.assertEqual(row[2], 'staged')
                self.assert_request_media_safe(row[1].encode())
                stage = self.folder / row[3]
                if point == 'after_intent':
                    self.assertEqual(stat.S_IMODE(stage.stat().st_mode), 0o600)
                    self.assertEqual(json.loads(stage.read_bytes())['main_chain'], [body])
                else:
                    self.assertFalse(stage.exists())
                    self.assertEqual(json.loads(self.path.read_bytes())['main_chain'], [body])
                with patch.object(provider, 'provider_material_binding',
                                  side_effect=AssertionError('transform replayed')):
                    receipt = self.execute(ref, recover=True)
                self.assertEqual(receipt.state, 'committed')
                self.assertEqual(receipt.recovery, 'resumed' if index == 0 else 'finalized_published')
                self.assertEqual(self.writer.observe().generation, index + 1)
                self.assertEqual(json.loads(self.path.read_bytes())['main_chain'], [body])


if __name__ == '__main__':
    directory, point, rid, sha = sys.argv[1:]
    adapter, bindings = fixture(Path(directory), fault=lambda step: os._exit(76) if step == point else None)
    access = provider.provider_config_packet_access(bindings, request_id=rid, **IDS)
    with ExitStack() as stack:
        block_network(stack)
        adapter.execute(PacketReference(rid, sha), access=access, material=sys.stdin.read(), **IDS)
