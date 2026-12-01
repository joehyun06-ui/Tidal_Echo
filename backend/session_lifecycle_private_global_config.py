"""Explicit private packets for the existing D history and E model commands."""

from _thread import RLock
from dataclasses import asdict, fields
from pathlib import Path

from . import provider_model_migration as provider_model
from .session_lifecycle_codec import StorageError, check, sha256
from .session_lifecycle_command_bindings import ConfigCommandBindings, check_lock_order
from .session_lifecycle_commands import ConfigMutationCommand, _id, canonical_parameters
from .session_lifecycle_model_migration import (
    MIGRATE, POLICY, ROLLBACK, TARGET, ModelReceipt, _route, rollback_primary_provider_model, route_identity,
    validate_source_migration_receipt,
)
from .session_lifecycle_private_create_delete import _authority, _fields
from .session_lifecycle_private_fork_selection import _COMMAND_FIELDS, _command_evidence, _json_data
from .session_lifecycle_private_packets import (
    SCHEMA, VERSION, PacketAccess, PacketConflict, PacketNamespace, PacketReference, PrivateRequestPacketStore,
    PrivateRequestPacketV1,
)

HISTORY_ACTION = 'api-history-update'
HISTORY_TARGET = 'api-config'
HISTORY_CONTRACT = 'api-history-update.v1'
MIGRATE_CONTRACT = 'provider-model-migrate.v1'
ROLLBACK_CONTRACT = 'provider-model-rollback.v1'
_CONTRACT_VERSION = 1
_RECEIPT_FIELDS = tuple(field.name for field in fields(ModelReceipt))
_MODEL_FIELDS = ('expected_model', 'model', 'route_digest')


def _access(bindings, action, target, request_id, principal, auth_context):
    return PacketAccess(request_id, action, target,
                        bindings.context_digest(['gm02s-principal', action, _id(principal)]),
                        bindings.context_digest(['gm02s-auth-context', action, _id(auth_context)]))


def history_packet_access(bindings, *, request_id, principal, auth_context):
    return _access(bindings, HISTORY_ACTION, HISTORY_TARGET, request_id, principal, auth_context)


def migration_packet_access(bindings, *, request_id, principal, auth_context):
    return _access(bindings, MIGRATE, TARGET, request_id, principal, auth_context)


def rollback_packet_access(bindings, *, request_id, principal, auth_context):
    return _access(bindings, ROLLBACK, TARGET, request_id, principal, auth_context)


def _history_body(body):
    check(type(body) is dict and body.keys() == {'history_n'}, 'history packet requires only history_n')
    value = body['history_n']
    check(value is None or type(value) in (bool, int, float, str), 'history packet requires a scalar value')
    # D still validates the input and applies its original bounds. Do not persist unrelated text.
    if type(value) is str and value:
        try:
            int(value)
        except ValueError:
            raise StorageError('history packet requires numeric text') from None
    return {'history_n': value}


def _model_pair(before, after):
    before = provider_model.validate_model_request({'model': before})
    after = provider_model.validate_model_request({'model': after})
    check(before != after and all('://' not in model for model in (before, after)),
          'distinct model identifiers required')
    return before, after


def _rollback_body(source):
    return dict(expected_model=source.migrated_model, model=source.previous_model, route_digest=source.route_digest,
                source_request_id=source.request_id, source_signature=source.signature)


class _PacketFixture:
    """Shared fixture binding and strict serialization for the three fixed seams."""

    cross_store_atomic = False
    production_supported = False
    automatic_recovery_supported = False

    def __init__(self, *, bindings=None, session_lock=None, packet_store=None, enabled=False):
        self._bindings = bindings
        self._lock = session_lock
        self._store = packet_store
        self._enabled = enabled

    def _namespace(self):
        check(self._enabled is True, 'private global config adapter disabled')
        check(type(self._bindings) is ConfigCommandBindings and self._bindings.enabled is True
              and isinstance(self._lock, RLock), 'explicit global config fixture dependencies required')
        check_lock_order()
        check(type(self._store) is PrivateRequestPacketStore, 'explicit private packet store required')
        self._store._check()
        namespace = PacketNamespace.for_coordinator(self._bindings.writer, allow_sidecar=True)
        check(namespace == self._store._namespace, 'global config packet namespace mismatch')
        return namespace

    def _prepare_access(self, access, action, target, request_id, principal, auth_context):
        wanted = _access(self._bindings, action, target, request_id, principal, auth_context)
        check(type(access) is PacketAccess and access == wanted, 'global config packet access mismatch')

    def _execute_access(self, reference, recover, access, action, target, principal, auth_context):
        check(type(reference) is PacketReference and type(recover) is bool, 'explicit S packet reference required')
        self._prepare_access(access, action, target, reference.request_id, principal, auth_context)

    def _command(self, body, access, principal, auth_context, expected, policy, fallback_context=None):
        return ConfigMutationCommand.create(
            body=body, request_id=access.request_id, action=access.action, target=access.target, provider='api',
            principal=principal, auth_context=auth_context, expected=expected, validation_policy=policy,
            fallback_digest=self._bindings.context_digest(fallback_context),
        )

    def _save(self, access, contract, created_at, body, command, **evidence):
        self._bindings.authorize(command)
        arguments = _json_data(dict(body=body, expected=asdict(command.expected),
                                    command=_command_evidence(command), **evidence))
        return self._store.prepare(access, contract=contract, contract_version=_CONTRACT_VERSION,
                                   created_at=created_at, arguments=arguments)

    def _retry_prepare(self, access, contract, created_at, principal, auth_context, original_body, policy):
        def verify(arguments):
            args = _fields(arguments, 'body', 'expected', 'command')
            body = original_body(args['body'])
            command = self._restore_command(args, body, access, principal, auth_context, policy(args))
            self._bindings.authorize(command)

        return self._store._retry_prepare(access, contract=contract, contract_version=_CONTRACT_VERSION,
                                         created_at=created_at, verify_original=verify)

    def _load(self, reference, access, namespace, contract, *names):
        packet = self._store.load(reference, access, expected_namespace=namespace.binding)
        check(type(packet) is PrivateRequestPacketV1
              and (packet.schema, packet.version, packet.contract, packet.contract_version) ==
              (SCHEMA, VERSION, contract, _CONTRACT_VERSION) and packet.access == access
              and packet.access.request_id == reference.request_id, 'invalid S packet contract or scope')
        return _fields(packet.arguments, 'body', 'expected', 'command', *names)

    def _restore_command(self, args, body, access, principal, auth_context, policy):
        evidence = _fields(args['command'], *_COMMAND_FIELDS, 'command_digest')
        digest = sha256(evidence.pop('command_digest'))
        check((evidence['request_id'], evidence['action'], evidence['target'],
               evidence['provider'], evidence['validation_policy']) ==
              (access.request_id, access.action, access.target, 'api', policy), 'global config command scope mismatch')
        if access.action in (MIGRATE, ROLLBACK):
            check(evidence['fallback_digest'] == self._bindings.context_digest(None), 'invalid model command fallback')
        command = ConfigMutationCommand(principal=principal, auth_context=auth_context,
                                        expected=_authority(args['expected']), parameters=canonical_parameters(body),
                                        **evidence)
        check(command.command_digest == digest, 'global config packet command digest mismatch')
        return command


class PrivateHistoryConfigUpdate(_PacketFixture):
    """Apply the exact history-only body through the existing API loop."""

    def _loop(self):
        from examples import api_loop

        check(Path(api_loop.LOOP_CONFIG).absolute() == self._bindings.writer.path,
              'history config authority mismatch')
        check(not getattr(api_loop, '_CODEX_CANARY_SESSION_LOCK_INSTALLED', False),
              'unwrapped API config binding required')
        return api_loop

    def prepare(self, body, *, request_id, principal, auth_context, created_at, access, retry=False):
        self._namespace()
        check(type(retry) is bool, 'explicit prepare retry flag required')
        body = _history_body(body)
        self._prepare_access(access, HISTORY_ACTION, HISTORY_TARGET, request_id, principal, auth_context)
        loop = self._loop()

        def original_body(value):
            original = _history_body(_fields(value, 'history_n'))
            if canonical_parameters(original) != canonical_parameters(body):
                raise PacketConflict('immutable packet request conflict')
            return original

        def retry_original():
            def original_policy(args):
                policy = args['command'].get('validation_policy')
                check(policy in ('api-history-v1:local', 'api-history-v1:render'), 'invalid history command policy')
                return policy
            return self._retry_prepare(access, HISTORY_CONTRACT, created_at, principal, auth_context, original_body,
                                       original_policy)

        with self._lock:
            if retry:
                original = retry_original()
                if original is not None:
                    return original
            try:
                expected = self._bindings.writer.observe()
                policy = 'api-history-v1:render' if loop.RENDER_TELEGRAM_MVP else 'api-history-v1:local'
                command = self._command(body, access, principal, auth_context, expected, policy,
                                        loop._history_command_context())
                return self._save(access, HISTORY_CONTRACT, created_at, body, command)
            except PacketConflict:
                if retry:
                    original = retry_original()
                    if original is not None:
                        return original
                raise

    def execute(self, reference, *, access, principal, auth_context, recover=False):
        namespace = self._namespace()
        self._execute_access(reference, recover, access, HISTORY_ACTION, HISTORY_TARGET, principal, auth_context)
        loop = self._loop()
        with self._lock:
            args = self._load(reference, access, namespace, HISTORY_CONTRACT)
            body = _history_body(_fields(args['body'], 'history_n'))
            policy = 'api-history-v1:render' if loop.RENDER_TELEGRAM_MVP else 'api-history-v1:local'
            command = self._restore_command(args, body, access, principal, auth_context, policy)
            return loop.update_config(body, command=command, bindings=self._bindings, recover=recover)


class PrivateProviderModelMigration(_PacketFixture):
    """Bind an existing materialized route to one explicit E migration."""

    def prepare(self, *, request_id, expected_model, model, principal, auth_context, created_at, access):
        return self._prepare(request_id, model, principal, auth_context, created_at, access,
                             expected_model=expected_model)

    def prepare_current(self, *, request_id, model, principal, auth_context, created_at, access):
        """Prepare a model change against a server-observed basis, with exact prepare retries."""
        return self._prepare(request_id, model, principal, auth_context, created_at, access, observe_current=True)

    def _prepare(self, request_id, model, principal, auth_context, created_at, access, *,
                 expected_model=None, observe_current=False):
        self._namespace()
        self._prepare_access(access, MIGRATE, TARGET, request_id, principal, auth_context)
        if observe_current:
            before, after = None, provider_model.validate_model_request({'model': model})
        else:
            before, after = _model_pair(expected_model, model)

        def inspect(head, config):
            route = _route(config)
            current = route['model']
            check(observe_current or current == before, 'model CAS precondition failed')
            _model_pair(current, after)
            check(all(route['key'] not in value and route['url'] not in value for value in (current, after)),
                  'model identifier conflicts with private route data')
            return head, current, route_identity(self._bindings, config)

        def original_body(value):
            original = _fields(value, *_MODEL_FIELDS)
            if original['model'] != after:
                raise PacketConflict('immutable packet request conflict')
            _model_pair(original['expected_model'], original['model'])
            sha256(original['route_digest'])
            return original

        def retry_original():
            return self._retry_prepare(access, MIGRATE_CONTRACT, created_at, principal, auth_context, original_body,
                                       lambda _: POLICY)

        with self._lock:
            if observe_current:
                original = retry_original()
                if original is not None:
                    return original
            try:
                expected, current, evidence = self._bindings.writer.read_clean(lambda: None, inspect)
                body = dict(expected_model=current, model=after, route_digest=evidence)
                command = self._command(body, access, principal, auth_context, expected, POLICY)
                return self._save(access, MIGRATE_CONTRACT, created_at, body, command)
            except PacketConflict:
                if observe_current:
                    original = retry_original()
                    if original is not None:
                        return original
                raise

    def execute(self, reference, *, access, principal, auth_context, recover=False):
        namespace = self._namespace()
        self._execute_access(reference, recover, access, MIGRATE, TARGET, principal, auth_context)
        with self._lock:
            args = self._load(reference, access, namespace, MIGRATE_CONTRACT)
            body = _fields(args['body'], *_MODEL_FIELDS)
            _model_pair(body['expected_model'], body['model'])
            sha256(body['route_digest'])
            command = self._restore_command(args, body, access, principal, auth_context, POLICY)
            return provider_model.migrate_primary_provider_model(
                self._bindings.writer.path, body, command=command, bindings=self._bindings, recover=recover,
            )


class PrivateProviderModelRollback(_PacketFixture):
    """Bind an exact signed source receipt to a separately authorized E rollback."""

    def prepare(self, *, request_id, source_receipt, principal, auth_context, created_at, access):
        self._namespace()
        self._prepare_access(access, ROLLBACK, TARGET, request_id, principal, auth_context)
        validate_source_migration_receipt(self._bindings, source_receipt, principal)
        check(request_id != source_receipt.request_id, 'rollback must use a new request ID')
        with self._lock:
            body = _rollback_body(source_receipt)
            expected = self._bindings.writer.observe()
            command = self._command(body, access, principal, auth_context, expected, POLICY)
            return self._save(access, ROLLBACK_CONTRACT, created_at, body, command, source=asdict(source_receipt))

    def execute(self, reference, *, access, principal, auth_context, recover=False):
        namespace = self._namespace()
        self._execute_access(reference, recover, access, ROLLBACK, TARGET, principal, auth_context)
        with self._lock:
            args = self._load(reference, access, namespace, ROLLBACK_CONTRACT, 'source')
            source = ModelReceipt(**_fields(args['source'], *_RECEIPT_FIELDS))
            validate_source_migration_receipt(self._bindings, source, principal)
            body = _fields(args['body'], *_MODEL_FIELDS, 'source_request_id', 'source_signature')
            check(reference.request_id != source.request_id and body == _rollback_body(source),
                  'rollback packet differs from its signed source migration')
            command = self._restore_command(args, body, access, principal, auth_context, POLICY)
            return rollback_primary_provider_model(
                self._bindings.writer.path, body, source_receipt=source, command=command,
                bindings=self._bindings, recover=recover,
            )
