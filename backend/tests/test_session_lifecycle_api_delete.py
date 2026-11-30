"""Fixture acceptance for canonical API cleanup and recoverable tombstones."""

from contextlib import closing
from dataclasses import replace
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

from backend import web_session_context as context
from backend.api_web_generation import ApiGenerationError, Store
from backend.channel_store import MEMORY_TABLE_DDL, RELAY_TABLE_DDL
from backend.session_lifecycle_api_delete import ApiDeletion, ApiSessionDeletionRequest, prepare_api_deletion
from backend.session_lifecycle_codec import StorageError
from backend.session_lifecycle_command_bindings import ConfigAuthorizationError, ConfigCommandBindings
from backend.session_lifecycle_commands import ConfigMutationCommand
from backend.session_lifecycle_config_writer import ConfigWriter
from backend.session_lifecycle_coordination import CommonConfigGate, _SQLITE, fcntl
from backend.session_lifecycle_session_bulk import POLICY as METADATA_POLICY, SAVE, metadata_save_parameters
from backend.tests.test_session_lifecycle_api_fork import allow, authorize, fixture_authority
from backend.web_session_delete import LEGACY_SESSION_ID, delete_conversation

KEY = b'gm02i synthetic authorization and effect seal'
SID = 'api-removal'
NEXT = 'api-next'
RID = 'delete-fixture-1'
STAMP = '2026-11-30T09:10:11.200Z'


def candidate(authority, db, bindings, *, guard=allow, request_id=RID, deleted_at=STAMP, next_active=NEXT):
    meta = authority.read_session_metadata_snapshot(bindings=bindings, metadata_guard=allow,
                                                    principal='alice', auth_context='epoch-1')
    row = next((row for row in meta.rows if row.id == SID), None)
    request = ApiSessionDeletionRequest(request_id, SID, 'alice', 'epoch-1', deleted_at, meta.authority,
                                        meta.digest, row, next_active)
    snap, command = prepare_api_deletion(request, meta, bindings, guard, db)
    return ApiDeletion(request, snap, command, bindings, guard, db)


def publish(authority, planned, **kwargs):
    options = dict(relay_db=planned.canonical_path, upload_dir=None, codex_store=None, usage_ledger=None,
                   deletion=planned)
    return delete_conversation(authority, SID, **(options | kwargs))


WORKER = """
import os,sys
from pathlib import Path
from backend.session_lifecycle_command_bindings import ConfigCommandBindings
from backend.session_lifecycle_commands import ConfigMutationCommand
from backend.session_lifecycle_config_writer import ConfigWriter
from backend.session_lifecycle_coordination import CommonConfigGate
from backend.tests.test_session_lifecycle_api_delete import KEY, authorize, candidate, fixture_authority, publish
path, db=map(Path,sys.argv[1:3])
phase=sys.argv[3]
authority=fixture_authority(path,db)
writer=ConfigWriter(CommonConfigGate(path.parent,enabled=True),path,canonical_path=db)
bindings=ConfigCommandBindings(writer,authorize,identity_key=KEY,enabled=True,
                               fault=lambda step: os._exit(73) if step==phase else None)
plan=candidate(authority,db,bindings)
if phase=='race':
    print('ready',flush=True)
    input()
print(publish(authority,plan).state,flush=True)
"""


@unittest.skipUnless(fcntl is not None and os.name == 'posix', 'POSIX private fixture gate')
class PlainApiDeleteTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path, self.db = self.root / 'loop.json', self.root / 'relay.db'
        self.config = {'sessions': [{'id': SID, 'title': 'Remove', 'provider': 'api'},
                                     {'id': NEXT, 'title': 'Keep', 'provider': 'api', 'raw': [1, 2]}],
                       'deleted_sessions': [{'id': 'old', 'provider': 'api', 'deleted_at': STAMP}],
                       'active_session': SID, 'extension': {'keep': [1, 2]}}
        self.authority = fixture_authority(self.path, self.db)
        self.reset()
        for name in ('socket.socket.connect', 'socket.socket.connect_ex', 'socket.getaddrinfo'):
            self.enterContext(patch(name, side_effect=AssertionError('network blocked')))

    def reset(self, *, reject_redaction=False):
        for file in self.root.iterdir():
            file.unlink()
        self.path.touch(mode=0o600)
        self.path.write_text(json.dumps(self.config))
        self.db.touch(mode=0o600)
        schema = RELAY_TABLE_DDL['messages'].replace('CREATE TABLE messages', 'CREATE TABLE Messages')
        if reject_redaction:
            schema = schema.removesuffix(')') + ", CHECK (kind <> 'deleted'))"
        self.sql(schema)
        self.store = Store(self.db)
        self.store.initialize()
        self.message('Fixture private text')
        self.message('Other session text', sid=NEXT)
        self.writer = ConfigWriter(CommonConfigGate(self.root, enabled=True), self.path, canonical_path=self.db)
        self.writer.install_fixture()
        self.bindings = self.binding()

    def binding(self, *, fault=lambda _: None, writer=None):
        return ConfigCommandBindings(writer or self.writer, authorize, identity_key=KEY, enabled=True, fault=fault)

    def plan(self, **kwargs):
        return candidate(self.authority, self.db, self.bindings, **kwargs)

    def sql(self, query, args=()):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute('PRAGMA foreign_keys=ON')
            return conn.execute(query, args).fetchall()

    def message(self, text, *, sid=SID, **extra):
        self.sql("INSERT INTO Messages(ts,direction,kind,text,meta) VALUES (?,'in','user',?,?)",
                 (STAMP, text, json.dumps({'api_session': sid, **extra})))

    def target_rows(self):
        return self.sql("SELECT id,text FROM Messages WHERE json_extract(meta,'$.api_session')=? ORDER BY id", (SID,))

    def current(self):
        return json.loads(self.path.read_text())

    def dump(self):
        with closing(sqlite3.connect(self.db.as_uri()+'?mode=ro', uri=True)) as conn:
            return tuple(conn.iterdump())

    def stage(self):
        return self.sql('SELECT state FROM gm02c_intent WHERE request_id=?', (RID,))

    def closed(self):
        return self.sql('SELECT session_id FROM api_web_closed_sessions')

    def launch(self, phase):
        return subprocess.Popen([sys.executable, '-u', '-c', WORKER, str(self.path), str(self.db), phase],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def crash(self, phase):
        with self.launch(phase) as process:
            self.assertEqual(process.communicate(timeout=15), ('', ''))
            self.assertEqual(process.returncode, 73)

    def restart(self, planned):
        writer = ConfigWriter(CommonConfigGate(self.root, enabled=True), self.path, canonical_path=self.db)
        return replace(planned, bindings=self.binding(writer=writer), recover=True)

    def test_exact_cleanup_tombstone_closed_proof_context_and_terminal_jobs(self):
        item = self.store.accept(SID, 'Synthetic task', {'api_session': SID})
        self.store.finish(SID, item['id'], status='completed', text='Synthetic reply')
        context.save(self.db, SID, {'revision': 0, 'config': {**context.defaults(), 'tone': 'private tone'}})
        context.save(self.db, NEXT, {'revision': 0, 'config': context.defaults()})
        self.sql('CREATE TABLE web_context_observations (session_id TEXT PRIMARY KEY,payload TEXT NOT NULL)')
        self.sql('INSERT INTO web_context_observations VALUES (?,?)', (SID, 'fixture observation'))
        before = (self.dump(), self.path.read_bytes(), self.db.read_bytes())
        planned = self.plan()
        self.assertEqual((self.dump(), self.path.read_bytes(), self.db.read_bytes()), before)
        self.assertNotIn('Fixture private text', repr(planned.snapshot))
        self.assertNotIn('private tone', repr(planned.snapshot))

        def inspect(step):
            if step == 'after_canonical_commit':
                self.assertEqual(self.closed(), [(SID,)])
                self.assertEqual(self.stage(), [('reserved',)])
                self.assertFalse(self.target_rows())
                self.assertTrue(self.sql('SELECT 1 FROM gm02i_deletions'))
                self.assertIsNotNone(self.authority.row_for_session(SID))
                with self.assertRaises(ApiGenerationError) as failure:
                    self.store.accept(SID, 'New fixture input', {'api_session': SID})
                self.assertEqual(failure.exception.category, 'generation_not_found')

        with patch.object(self.authority, 'new_row', side_effect=AssertionError('replacement session created')),              patch.object(self.authority.legacy, 'now_iso', side_effect=AssertionError('time reallocated')):
            result = publish(self.authority, replace(planned, bindings=self.binding(fault=inspect)))
        self.assertEqual((result.state, result.generation), ('committed', 1))
        self.assertEqual(self.stage(), [('committed',)])
        self.assertFalse(self.sql('SELECT 1 FROM api_web_generations'))
        self.assertFalse(self.sql('SELECT 1 FROM web_context_observations'))
        self.assertEqual(self.sql('SELECT root_id FROM web_session_context'), [(NEXT,)])
        self.assertEqual(self.sql('SELECT id,text FROM Messages'), [(2, 'Other session text')])
        expected = {**self.config, 'sessions': self.config['sessions'][1:], 'active_session': NEXT,
                    'deleted_sessions': [*self.config['deleted_sessions'], planned.request.tombstone]}
        self.assertEqual(self.current(), expected)
        proof = json.loads(self.sql('SELECT evidence FROM gm02i_deletions')[0][0])
        self.assertEqual((proof['deleted_count'], proof['removed_job_count'], proof['removed_context_count'],
                          proof['status'], proof['deleted_at']), (3, 1, 2, 'canonical_committed', STAMP))
        self.assertNotIn('Fixture private text', json.dumps(proof))

    def test_mixed_case_explicit_and_implicit_fk_redact_preserve_refs_and_no_cascade(self):
        self.message('Another retained literal')
        self.message('Unreferenced literal')
        self.sql('CREATE TABLE explicit_refs (id INTEGER PRIMARY KEY, mid INTEGER REFERENCES messages(id))')
        self.sql('CREATE TABLE implicit_refs (id INTEGER PRIMARY KEY, mid INTEGER REFERENCES mEsSaGeS ON DELETE CASCADE)')
        self.sql('INSERT INTO explicit_refs VALUES (10,1),(11,2)')
        self.sql('INSERT INTO implicit_refs VALUES (12,3),(13,2)')
        planned = self.plan()
        self.assertEqual((planned.snapshot.cleanup.deleted_ids, planned.snapshot.cleanup.redacted_ids), ((4,), (1, 3)))
        self.assertEqual(publish(self.authority, planned).state, 'committed')
        self.assertEqual(self.sql('SELECT * FROM explicit_refs ORDER BY id'), [(10, 1), (11, 2)])
        self.assertEqual(self.sql('SELECT * FROM implicit_refs ORDER BY id'), [(12, 3), (13, 2)])
        for mid in (1, 3):
            saved = self.sql('SELECT id,ts,direction,kind,text,meta FROM Messages WHERE id=?', (mid,))[0]
            self.assertEqual(saved[:5], (mid, STAMP, 'in', 'deleted', ''))
            self.assertEqual(json.loads(saved[-1]), {'deleted': True, 'api_session': '__deleted__'})
        self.assertFalse(self.sql('PRAGMA foreign_key_check'))
        self.assertFalse(self.sql('SELECT 1 FROM Messages WHERE id=4'))

    def test_real_memory_evidence_fk_retains_shared_evidence_and_redacts_parent(self):
        self.sql(MEMORY_TABLE_DDL['memory_evidence_events'])
        self.sql("""INSERT INTO memory_evidence_events(canonical_message_id,action_id,action_type,action_binding_version,
                 evidence_type,reality_scope,subject_scope,created_by_component,created_at)
                 VALUES (1,?,'remember_explicit_user',1,'explicit_user_memory','real','user','web_adapter',?)""",
                 ('a' * 32, STAMP))
        rows = self.sql('SELECT * FROM memory_evidence_events')
        self.assertEqual(publish(self.authority, self.plan()).state, 'committed')
        self.assertEqual(self.sql('SELECT * FROM memory_evidence_events'), rows)
        self.assertEqual(self.sql('SELECT kind,text FROM Messages WHERE id=1'), [('deleted', '')])
        self.assertFalse(self.sql('PRAGMA foreign_key_check'))

    def test_foreign_non_fk_reply_and_unknown_shared_payload_reject(self):
        self.message('Unrelated reply', sid=NEXT, reply_to='1')
        with self.assertRaisesRegex(StorageError, 'cross-session message metadata'):
            self.plan()
        self.reset()
        self.sql('CREATE TABLE unknown_ref (id INTEGER PRIMARY KEY,mid INTEGER REFERENCES Messages(id),text TEXT)')
        self.sql("INSERT INTO unknown_ref VALUES (1,1,'shared payload')")
        with self.assertRaisesRegex(StorageError, 'unsupported shared message'):
            self.plan()

    def test_last_api_raw_active_and_invalid_successor_reject(self):
        for next_active in (None, 'old', SID, 'missing'):
            with self.subTest(next_active=next_active), self.assertRaisesRegex(StorageError, 'next_active'):
                self.plan(next_active=next_active)
        self.config['sessions'][1]['provider'] = 'codex'
        self.reset()
        with self.assertRaisesRegex(StorageError, 'last API'):
            self.plan()
        self.assertFalse(self.closed())

    def test_nonactive_preserves_absent_null_and_literal_raw_value(self):
        for present, value in ((False, None), (True, None), (True, NEXT), (True, ' missing ')):
            with self.subTest(present=present, value=value):
                if present:
                    self.config['active_session'] = value
                else:
                    self.config.pop('active_session', None)
                self.reset()
                with self.assertRaisesRegex(StorageError, 'raw stored active'):
                    self.plan()
                self.assertEqual(publish(self.authority, self.plan(next_active=None)).state, 'committed')
                self.assertEqual(('active_session' in self.current(), self.current().get('active_session')), (present, value))

    def test_pending_running_stopping_unknown_and_no_terminal_evidence_reject(self):
        for status, unknown, terminal_time in [('queued', 0, None), ('running', 0, None), ('stopping', 1, None),
                                               ('failed', 1, 1), ('unrecognized', 0, 1), ('completed', 0, None)]:
            with self.subTest(status=status, unknown=unknown, ended=terminal_time):
                self.reset()
                self.sql("""INSERT INTO api_web_generations(message_id,session_id,status,created_at,ended_at,upstream_unknown)
                            VALUES (1,?,?,1,?,?)""", (SID, status, terminal_time, unknown))
                with self.assertRaisesRegex(StorageError, 'unsettled or upstream unknown'):
                    self.plan()
                self.assertFalse(self.closed())

    def test_job_became_unsettled_inside_transaction_and_target_snapshot_drift(self):
        plan = self.plan()
        self.store.accept(SID, 'Queued after snapshot', {'api_session': SID})
        with self.assertRaisesRegex(StorageError, 'unsettled'):
            publish(self.authority, plan)
        self.reset()
        plan = self.plan()
        self.sql("UPDATE Messages SET text='changed' WHERE id=1")
        with self.assertRaisesRegex(StorageError, 'canonical snapshot changed'):
            publish(self.authority, plan)
        self.assertFalse(self.stage())

    def test_codex_legacy_and_fixed_time_policy_reject(self):
        plan = self.plan()
        for changes in (dict(target=LEGACY_SESSION_ID), dict(provider='codex'), dict(deleted_at=None),
                        dict(deleted_at='2026-11-30T00:01:00+01:00'), dict(version=2)):
            with self.subTest(changes=changes), self.assertRaises(StorageError):
                replace(plan.request, **changes)
        self.config['sessions'][0]['provider'] = 'codex'
        self.reset()
        with self.assertRaisesRegex(StorageError, 'plain API target'):
            self.plan()

    def test_external_arguments_reject_incomplete_candidate_never_falls_back(self):
        pending = self.plan()
        for arg in ('upload_dir', 'codex_store', 'usage_ledger'):
            with self.subTest(arg=arg), self.assertRaisesRegex(StorageError, 'external cleanup'):
                publish(self.authority, pending, **{arg: object()})
        with self.assertRaisesRegex(StorageError, 'explicit deletion'):
            publish(self.authority, pending, deletion=object())
        self.assertFalse(self.closed())

    def test_attachment_and_native_or_mcp_message_metadata_reject(self):
        for metadata in (dict(attachments=[{'url': '/uploads/fixture'}]), dict(voice_url='/external.wav'),
                         dict(provider='codex'), dict(mcp=True), dict(version_key=1), dict(channel='kelivo')):
            with self.subTest(metadata=metadata):
                self.reset()
                self.message('Blocked', **metadata)
                with self.assertRaisesRegex(StorageError, 'attachment|relationship'):
                    self.plan()

    def test_version_alternative_selection_lifecycle_channel_native_mcp_and_usage_relations_reject(self):
        for table, field in [('web_message_versions','root_id'),('web_message_versions','version_id'),
                             ('web_version_selections','version_id'),('gm02b_lifecycle_receipts','conversation'),
                             ('gm02h_forks','target'),('channel_conversations','api_session'),
                             ('web_mcp_chat_settings','session_id'),('codex_sessions','api_session'),
                             ('usage_ledger','session_id')]:
            with self.subTest(table=table, field=field):
                self.reset()
                fields = {'web_message_versions': ['version_id','root_id','parent_id'],
                          'web_version_selections': ['root_id','version_id']}.get(table, [field])
                self.sql(f'CREATE TABLE {table} ('+', '.join(col+' TEXT' for col in fields)+')')
                self.sql(f'INSERT INTO {table} VALUES ('+', '.join('?' for _ in fields)+')',
                         tuple(SID if col == field else 'other' for col in fields))
                with self.assertRaisesRegex(StorageError, 'conflict|unsupported'):
                    self.plan()

    def test_only_matching_plain_legacy_branch_receipt_is_removed(self):
        self.sql('CREATE TABLE web_session_forks (target TEXT PRIMARY KEY,fingerprint TEXT NOT NULL)')
        self.sql('UPDATE Messages SET meta=? WHERE id=1', (json.dumps(
            {'api_session': SID, 'source': 'web_fork', 'branch_origin': {'session_id': 'another', 'message_id': 8}}),))
        self.sql('INSERT INTO web_session_forks VALUES (?,?)',
                 (SID, hashlib.sha256(json.dumps(['another',8,'regenerate']).encode()).hexdigest()))
        with self.assertRaisesRegex(StorageError, 'fork receipt'):
            self.plan()
        self.sql('UPDATE web_session_forks SET fingerprint=?',
                 (hashlib.sha256(json.dumps(['another',8,'branch']).encode()).hexdigest(),))
        self.assertEqual(publish(self.authority, self.plan()).state, 'committed')
        self.assertFalse(self.sql('SELECT 1 FROM web_session_forks'))

    def test_failed_sql_halfway_rolls_back_closed_marker_proof_pending_and_owned_deletes(self):
        # The second message is retained, but this fixture schema refuses redaction.
        self.reset(reject_redaction=True)
        self.sql('CREATE TABLE a_ref (id INTEGER PRIMARY KEY,mid INTEGER REFERENCES Messages(id))')
        self.sql('INSERT INTO a_ref VALUES (1,1)')
        self.message('Physically removable')
        planned = self.plan()
        before = self.dump()
        with self.assertRaises(sqlite3.IntegrityError):
            publish(self.authority, planned)
        self.assertEqual(self.dump(), before)
        self.assertFalse(self.stage())
        self.assertFalse(self.closed())

    def test_crash_before_canonical_commit_rolls_back_all_then_same_request_can_start(self):
        planned = self.plan()
        before = self.dump(), self.path.read_bytes()
        self.crash('before_canonical_commit')
        self.assertEqual((self.dump(), self.path.read_bytes()), before)
        self.assertEqual(publish(self.authority, self.restart(planned)).state, 'absent')
        self.assertEqual(publish(self.authority, planned).state, 'committed')

    def test_crash_after_commit_stage_publish_or_response_loss_reuses_receipt(self):
        for phase in ('after_canonical_commit', 'after_stage', 'after_publish', 'after_finalize'):
            with self.subTest(phase=phase):
                self.reset()
                planned = self.plan()
                self.crash(phase)
                self.assertEqual(self.closed(), [(SID,)])
                self.assertFalse(self.target_rows())
                self.assertEqual(self.authority.row_for_session(SID) is None, phase in ('after_publish','after_finalize'))
                with patch('backend.session_lifecycle_api_delete.cleanup_sql', side_effect=AssertionError('repeat cleanup')):
                    receipt = publish(self.authority, self.restart(planned))
                    duplicate = publish(self.authority, planned)
                self.assertEqual(receipt.state, 'already_committed' if phase=='after_finalize' else 'committed')
                self.assertEqual(duplicate.state, 'already_committed')
                self.assertEqual(self.current()['deleted_sessions'][-1], planned.request.tombstone)

    def test_revocation_before_transaction_and_after_commit_reauthorization(self):
        planned = self.plan()
        with self.assertRaises(ConfigAuthorizationError):
            publish(self.authority, replace(planned, guard=lambda _: not _SQLITE.get()))
        self.assertTrue(self.target_rows())
        self.assertFalse(self.closed())
        allowed = True

        def revoke(step):
            nonlocal allowed
            if step == 'after_canonical_commit':
                allowed = False

        with self.assertRaises(ConfigAuthorizationError):
            publish(self.authority, replace(planned, bindings=self.binding(fault=revoke), guard=lambda _: allowed))
        self.assertFalse(self.target_rows())
        self.assertEqual(self.closed(), [(SID,)])
        self.assertIsNotNone(self.authority.row_for_session(SID))
        with self.assertRaises(ConfigAuthorizationError):
            publish(self.authority, replace(self.restart(planned), guard=lambda _: False))
        self.assertEqual(publish(self.authority, self.restart(planned)).state, 'committed')

    def test_direct_fixture_writer_can_bypass_closed_and_detection_preserves_rows(self):
        for phase in ('after_canonical_commit','after_publish'):
            with self.subTest(phase=phase):
                self.reset()
                planned = self.plan()

                def bypass(step):
                    if step == phase:
                        self.assertEqual(self.authority.row_for_session(SID) is None, phase == 'after_publish')
                        with self.assertRaises(ApiGenerationError):
                            self.store.accept(SID, 'Rejected through API Store', {'api_session': SID})
                        self.message('Direct fixture writer')

                result = publish(self.authority, replace(planned, bindings=self.binding(fault=bypass)))
                self.assertEqual(result.state, 'reconcile_required')
                self.assertEqual([text for _, text in self.target_rows()], ['Direct fixture writer'])
                self.assertEqual(self.closed(), [(SID,)])

    def test_tombstone_without_proof_closed_marker_missing_and_corrupt_proof(self):
        self.config['sessions'].pop(0)
        self.config['active_session'] = NEXT
        self.config['deleted_sessions'].append({'id': SID, 'provider': 'api', 'deleted_at': STAMP})
        self.reset()
        with self.assertRaisesRegex(StorageError, 'plain API target'):
            self.plan(next_active=None)
        self.config['sessions'].insert(0, {'id': SID, 'title':'Remove', 'provider':'api'})
        self.config['deleted_sessions'].pop()
        self.config['active_session'] = SID
        for sql in ("UPDATE gm02i_deletions SET seal='corrupt'", 'DELETE FROM api_web_closed_sessions'):
            with self.subTest(sql=sql):
                self.reset()
                planned = self.plan()
                self.crash('after_canonical_commit')
                self.sql(sql)
                self.assertEqual(publish(self.authority, self.restart(planned)).state, 'reconcile_required')
                self.assertIsNotNone(self.authority.row_for_session(SID))

    def test_config_drift_even_when_identity_or_generation_changes_does_not_overwrite(self):
        planned = self.plan()
        changed = {**self.config, 'extension': 'changed'}
        self.path.write_text(json.dumps(changed))
        with self.assertRaisesRegex(StorageError, 'authority changed'):
            publish(self.authority, planned)
        self.assertTrue(self.target_rows())
        self.reset()
        planned = self.plan()
        self.crash('after_canonical_commit')
        self.path.write_text(json.dumps(changed))
        self.assertEqual(publish(self.authority, self.restart(planned)).state, 'reconcile_required')
        self.assertEqual(self.current(), changed)
        self.assertFalse(self.target_rows())

    def test_coordinated_generation_change_rejects_stale_canonical_delete(self):
        planned = self.plan()
        meta = planned.snapshot.metadata
        rows = [{'id': SID}, {'id': NEXT, 'pinned': True}]
        command = ConfigMutationCommand.create(body=metadata_save_parameters(meta, rows), action=SAVE,
                                               target='web-sessions', validation_policy=METADATA_POLICY,
                                               request_id='edit-next', principal='alice', auth_context='epoch-1',
                                               provider='api', expected=meta.authority,
                                               fallback_digest=self.bindings.context_digest(None))
        self.authority.save_sessions(rows, snapshot=meta, command=command,
                                     bindings=self.bindings, metadata_guard=allow)
        with self.assertRaisesRegex(StorageError, 'stale config generation'):
            publish(self.authority, planned)
        self.assertTrue(self.target_rows())
        self.assertFalse(self.closed())
        self.assertTrue(self.current()['sessions'][1]['pinned'])

    def test_publication_failure_pending_recovery_and_later_config_historical_only(self):
        planned = self.plan()
        with patch('backend.session_lifecycle_config_writer.os.replace', side_effect=OSError('fixture outage')):
            self.assertEqual(publish(self.authority, planned).state, 'pending')
        self.assertEqual(self.closed(), [(SID,)])
        self.assertEqual(self.current(), self.config)
        self.assertEqual(publish(self.authority, self.restart(planned)).state, 'committed')
        raw = self.current()
        raw['unrelated'] = 'edited after publication'
        self.path.write_text(json.dumps(raw))
        self.assertEqual(publish(self.authority, self.restart(planned)).state, 'already_committed')
        self.assertEqual(self.current(), raw)

    def test_same_request_different_time_principal_or_canonical_path_reject(self):
        planned = self.plan()
        other = self.plan(deleted_at='2026-11-30T12:00:00Z')
        with self.assertRaisesRegex(StorageError, 'canonical path'):
            publish(self.authority, planned, relay_db=self.root / 'wrong.db')
        with self.assertRaisesRegex(StorageError, 'command identity'):
            publish(self.authority, replace(planned, command=replace(planned.command, principal='bob')))
        self.assertEqual(publish(self.authority, planned).state, 'committed')
        with self.assertRaisesRegex(StorageError, 'request identity or digest conflict'):
            publish(self.authority, other)

    def test_legacy_deletion_contract_continues_without_candidate(self):
        result = delete_conversation(self.authority, SID, relay_db=self.db, upload_dir=None, codex_store=None)
        self.assertTrue(result['deleted']['content_deleted'])
        self.assertFalse(self.stage())
        replay = delete_conversation(self.authority, SID, relay_db=self.db, upload_dir=None, codex_store=None)
        self.assertTrue(replay['deleted']['duplicate'])

    def test_two_processes_same_request_cleanup_only_once(self):
        children = []
        try:
            children.extend(self.launch('race') for _ in range(2))
            for child in children:
                self.assertEqual(child.stdout.readline().strip(), 'ready')
            for child in children:
                child.stdin.write('\n')
                child.stdin.flush()
            result = [child.communicate(timeout=15) for child in children]
            self.assertEqual([child.returncode for child in children], [0, 0], result)
            self.assertEqual(sorted(out.strip() for out, _ in result), ['already_committed','committed'])
            self.assertEqual(self.sql('SELECT request_id FROM gm02i_deletions'), [(RID,)])
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                    child.communicate(timeout=5)
