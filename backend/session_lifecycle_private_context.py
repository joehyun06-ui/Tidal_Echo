"""Revision-bound API context packets and receipts in canonical relay SQLite."""

from _thread import RLock
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime
import hmac
import json
import sqlite3
from pathlib import Path

from . import web_session_context as context
from .session_lifecycle import digest, noop
from .session_lifecycle_codec import StorageError, check, integer, sha256
from .session_lifecycle_command_bindings import ConfigCommandBindings, check_lock_order
from .session_lifecycle_commands import _id
from .session_lifecycle_coordination import repository_transaction
from .session_lifecycle_private_packets import (
    PacketAccess, PacketConflict, PacketIngressBinding, PacketNamespace, PacketReference,
    PrivateRequestPacketStore, _created_at,
)
from .web_session_provider_authority import _safe_session_id


ACTION = 'session.context.save.v1'
CONTRACT = 'api-session-context-save.v1'
BASIS_SCHEMA = 'gm02-context-basis-v1'
RECEIPT_VERSION = 1
_RECEIPT_SQL = (
    'CREATE TABLE gm02z_context_receipt (request_id TEXT PRIMARY KEY, request_sha TEXT NOT NULL, '
    'session_id TEXT NOT NULL, root_id TEXT NOT NULL, expected_revision INTEGER NOT NULL, '
    'committed_revision INTEGER NOT NULL, source_state_sha TEXT NOT NULL, target_config_sha TEXT NOT NULL, '
    'updated_at TEXT NOT NULL, receipt_seal TEXT NOT NULL)'
)
_FIELDS = {'session_id', 'root_id', 'expected_revision', 'source_state_sha', 'target_config',
           'target_config_sha', 'updated_at', 'canonical_db_binding', 'receipt_version'}


class ContextConflict(StorageError):
    """The context fence or immutable receipt differs."""


@dataclass(frozen=True)
class ContextReceipt:
    state: str
    revision: int | None = None
    updated_at: str | None = None


def context_packet_access(bindings, session_id, *, request_id, principal, auth_context):
    return PacketAccess(
        request_id, ACTION, session_id,
        bindings.context_digest(['gm02z-context-principal-v1', _id(principal)]),
        bindings.context_digest(['gm02z-context-auth-v1', _id(auth_context)]),
    )


def _table(conn, name, sql):
    objects = [tuple(row) for row in conn.execute(
        'SELECT type,name,sql FROM main.sqlite_schema WHERE name=? OR tbl_name=?', (name, name)
    ) if row[2] is not None]
    check(not objects or objects == [('table', name, sql)], 'unexpected context schema')
    return bool(objects)


def _state(conn, session_id):
    root = _safe_session_id(context.root_id(conn, session_id))
    present = _table(conn, 'web_session_context', context.CONTEXT_SQL)
    row = context.context_row(conn, root) if present else None
    revision = integer(row['revision']) if row is not None else 0
    updated_at = row['updated_at'] if row is not None else None
    config = context.validate(json.loads(row['config'])) if row is not None else context.defaults()
    state_sha = digest(['gm02z-context-state-v1', root, present, row is not None, revision, updated_at, config])
    return dict(root_id=root, revision=revision, updated_at=updated_at, config=config, state_sha=state_sha)


def _target_sha(config):
    return digest(['gm02z-context-config-v1', config])


class PrivateApiSessionContextSave:
    """No ConfigMutationCommand or JSON publication is used by this adapter."""

    def __init__(self, authority=None, relay_db=None, *, bindings=None, session_lock=None,
                 packet_store=None, enabled=False, fault=noop):
        self._authority, self._db = authority, None if relay_db is None else Path(relay_db)
        self._bindings, self._lock, self._store = bindings, session_lock, packet_store
        self._enabled, self._fault = enabled, fault

    def _namespace(self):
        check(self._enabled is True and type(self._bindings) is ConfigCommandBindings
              and self._bindings.enabled is True and isinstance(self._lock, RLock)
              and type(self._store) is PrivateRequestPacketStore and self._authority is not None,
              'explicit context fixture required')
        check_lock_order()
        writer = self._bindings.writer
        check(self._db is not None and self._db.is_absolute() and self._db == writer.canonical
              and Path(self._authority.legacy.LOOP_CONFIG).absolute() == writer.path,
              'canonical context authority mismatch')
        namespace = PacketNamespace.for_coordinator(writer)
        check(namespace == self._store._namespace, 'context packet namespace mismatch')
        return namespace

    @contextmanager
    def _read(self, writer):
        with writer.gate.hold(), context.readonly_database(self._db) as conn:
            writer._canonical_binding(conn)
            yield conn

    def _live_state(self, conn, session_id):
        rows = {row['id']: row['provider'] for row in self._authority.session_rows()}
        check(rows.get(session_id) == 'api', 'live API context target required')
        state = _state(conn, session_id)
        check(rows.get(state['root_id']) == 'api', 'live API context root required')
        return state

    def basis(self, session_id):
        self._namespace()
        _safe_session_id(session_id)
        writer = self._bindings.writer
        with self._lock, self._read(writer) as conn:
            return dict(ok=True, schema=BASIS_SCHEMA, session_id=session_id,
                        **self._live_state(conn, session_id))

    def _scope(self, access, session_id, request_id, principal, auth_context):
        _safe_session_id(session_id)
        expected = context_packet_access(self._bindings, session_id, request_id=request_id,
                                         principal=principal, auth_context=auth_context)
        check(type(access) is PacketAccess and access == expected, 'context packet scope mismatch')
        return self._bindings.context_digest(['gm02z-context-ingress-v1', asdict(access)])

    def prepare(self, session_id, body, state_sha, *, request_id, created_at, principal, auth_context, access):
        namespace = self._namespace()
        scope = self._scope(access, session_id, request_id, principal, auth_context)
        _created_at(created_at)
        sha256(state_sha)
        revision, config = context.validate_save(body)
        integer(revision + 1, 1)
        updated_at = datetime.fromisoformat(created_at).isoformat()
        target_sha = _target_sha(config)
        ingress = PacketIngressBinding(scope, self._bindings.context_digest(
            ['gm02z-context-prepare-v1', scope, created_at, revision, state_sha, target_sha]))

        def verify_original(args):
            self._arguments(args, session_id, namespace, created_at)
            if (args['expected_revision'], args['source_state_sha'], args['target_config_sha']) != (
                    revision, state_sha, target_sha):
                raise ContextConflict('context prepare differs')

        def retry():
            return self._store._retry_prepare(access, contract=CONTRACT, contract_version=1,
                                              created_at=created_at, verify_original=verify_original, ingress=ingress)

        with self._lock:
            original = retry()
            if original is not None:
                return original
            with self._read(self._bindings.writer) as conn:
                state = self._live_state(conn, session_id)
                self._require_basis(state, revision, state_sha)
            args = dict(session_id=session_id, root_id=state['root_id'], expected_revision=revision,
                        source_state_sha=state_sha, target_config=config, target_config_sha=target_sha,
                        updated_at=updated_at, canonical_db_binding=namespace.binding, receipt_version=RECEIPT_VERSION)
            try:
                return self._store.prepare(access, contract=CONTRACT, contract_version=1, created_at=created_at,
                                           arguments=args, ingress=ingress)
            except (PacketConflict, FileExistsError):
                original = retry()
                if original is None:
                    raise
                return original

    @staticmethod
    def _require_basis(state, revision, state_sha):
        if state['revision'] != revision or not hmac.compare_digest(state['state_sha'], state_sha):
            raise ContextConflict('context basis changed')

    @staticmethod
    def _arguments(args, session_id, namespace, created_at):
        check(set(args) == _FIELDS and args['session_id'] == session_id
              and args['canonical_db_binding'] == namespace.binding
              and type(args['receipt_version']) is int and args['receipt_version'] == RECEIPT_VERSION,
              'invalid context packet arguments')
        _safe_session_id(args['root_id'])
        integer(args['expected_revision'])
        integer(args['expected_revision'] + 1, 1)
        sha256(args['source_state_sha'])
        sha256(args['target_config_sha'])
        _created_at(created_at)
        config = dict(args['target_config'])
        check(args['updated_at'] == datetime.fromisoformat(created_at).isoformat()
              and context.validate(config) == config and _target_sha(config) == args['target_config_sha'],
              'invalid context packet evidence')

    def _receipt_fields(self, reference, args):
        return (reference.request_id, reference.packet_sha, args['session_id'], args['root_id'],
                args['expected_revision'], args['expected_revision'] + 1, args['source_state_sha'],
                args['target_config_sha'], args['updated_at'])

    def _seal(self, values, namespace):
        return self._bindings.context_digest(['gm02z-context-receipt-v1', namespace.binding, *values])

    def _receipt(self, conn, values, namespace):
        if not _table(conn, 'gm02z_context_receipt', _RECEIPT_SQL):
            return None
        row = conn.execute('SELECT * FROM main.gm02z_context_receipt WHERE request_id=?', (values[0],)).fetchone()
        if row is None:
            return None
        seal = row[-1]
        if (tuple(row)[:-1] != values or type(seal) is not str or not seal.isascii()
                or not hmac.compare_digest(seal, self._seal(values, namespace))):
            raise ContextConflict('context receipt mismatch')
        return ContextReceipt('already_committed', values[5], values[8])

    def execute(self, session_id, reference, *, principal, auth_context, access, recover=False):
        namespace = self._namespace()
        check(type(reference) is PacketReference and type(recover) is bool, 'explicit context reference required')
        scope = self._scope(access, session_id, reference.request_id, principal, auth_context)
        writer = self._bindings.writer
        with self._lock:
            packet = self._store.load(reference, access, expected_namespace=namespace.binding, ingress_scope=scope)
            if (packet.contract, packet.contract_version) != (CONTRACT, 1):
                raise ContextConflict('invalid context packet contract')
            args = packet.arguments
            self._arguments(args, session_id, namespace, packet.created_at)
            values = self._receipt_fields(reference, args)
            with self._read(writer) as conn:
                receipt = self._receipt(conn, values, namespace)
            if receipt is not None:
                return receipt
            if recover:
                return ContextReceipt('absent')
            return self._write(writer, session_id, args, values, namespace)

    def _write(self, writer, session_id, args, values, namespace):
        with writer.gate.hold(), closing(writer._connect()) as conn:
            with repository_transaction(reject_nested=True), conn:
                conn.execute('BEGIN IMMEDIATE')
                writer._canonical_binding(conn)
                conn.row_factory = sqlite3.Row
                receipt = self._receipt(conn, values, namespace)
                if receipt is not None:
                    return receipt
                state = self._live_state(conn, session_id)
                if state['root_id'] != args['root_id']:
                    raise ContextConflict('context root changed')
                self._require_basis(state, args['expected_revision'], args['source_state_sha'])
                if not context.context_table_present(conn):
                    conn.execute(context.CONTEXT_SQL)
                if not _table(conn, 'gm02z_context_receipt', _RECEIPT_SQL):
                    conn.execute(_RECEIPT_SQL)
                conn.execute('INSERT OR REPLACE INTO main.web_session_context VALUES (?,?,?,?)',
                             (args['root_id'], values[5], json.dumps(dict(args['target_config']), ensure_ascii=False),
                              args['updated_at']))
                conn.execute('INSERT INTO main.gm02z_context_receipt VALUES (?,?,?,?,?,?,?,?,?,?)',
                             (*values, self._seal(values, namespace)))
                self._fault('before_commit')
            self._fault('after_commit')
        return ContextReceipt('committed', values[5], values[8])
