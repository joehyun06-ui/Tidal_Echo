"""GM-02Y private provider config requests with explicit replacement material resupply."""

from _thread import RLock
from dataclasses import asdict
import hmac
from pathlib import Path

from fastapi import HTTPException

from . import deployment_config, provider_settings
from .session_lifecycle_codec import StorageError, check, sha256
from .session_lifecycle_command_bindings import ConfigCommandBindings, check_lock_order
from .session_lifecycle_commands import ConfigMutationCommand, _id
from .session_lifecycle_config_writer import WriteReceipt
from .session_lifecycle_private_create_delete import _authority, _fields
from .session_lifecycle_private_fork_selection import _COMMAND_FIELDS, _command_evidence, _json_data
from .session_lifecycle_private_packets import (
    SCHEMA, VERSION, PacketAccess, PacketConflict, PacketIngressBinding, PacketNamespace, PacketReference,
    PrivateRequestPacketStore, _created_at,
)


ACTION = 'provider.api.config.v1'
TARGET = 'primary-api-route'
POLICY = 'provider-api-config-v1'
CONTRACT = 'provider-api-config.v1'
_CONTRACT_VERSION = 1
_BODY_FIELDS = ('url', 'model', 'material_mode', 'material_binding', 'source_route_digest', 'target_route_digest')


class ProviderConfigConflict(StorageError):
    """The frozen route or replacement material differs."""


def provider_config_packet_access(bindings, *, request_id, principal, auth_context):
    return PacketAccess(
        request_id, ACTION, TARGET, bindings.context_digest(['gm02y-principal', _id(principal)]),
        bindings.context_digest(['gm02y-auth-context', _id(auth_context)]),
    )


def provider_material_binding(bindings, material):
    return bindings.context_digest(['gm02y-provider-material-v1', material])


def _source_digest(bindings, config):
    return bindings.context_digest(['gm02y-source-provider-route-v1', 'main_chain' in config,
                                    config.get('main_chain')])


def _target_digest(bindings, chain):
    return bindings.context_digest(['gm02y-target-provider-route-v1', chain])


def _candidate_text(value, limit):
    result = provider_settings.text(value, limit)
    try:
        result.encode('utf-8')
    except UnicodeError:
        provider_settings.fail('provider_settings_invalid')
    return result


def replacement_material(value):
    return _candidate_text(value, 8192)


def prepare_fields(body):
    url, model, supplied = provider_settings.api_config_fields(body)
    _candidate_text(url, 2048)
    _candidate_text(model, 512)
    if supplied is None or supplied == '':
        return url, model, 'reuse', None
    return url, model, 'replace', replacement_material(supplied)


def _reject_echo(values, materials):
    # Exact echoes are forbidden regardless of length. Check embedded credentials
    # without treating common short strings as secrets in unrelated URL/model text.
    if any(value == material or (len(material) >= 8 and material in value)
           for material in materials if material for value in values):
        provider_settings.fail('provider_settings_invalid')


class PrivateProviderApiConfig:
    """Explicit fixture for the single-route provider settings writer."""

    cross_store_atomic = False
    production_supported = False
    automatic_recovery_supported = False

    def __init__(self, legacy=None, *, bindings=None, session_lock=None, packet_store=None, enabled=False):
        self._legacy = legacy
        self._bindings = bindings
        self._lock = session_lock
        self._store = packet_store
        self._enabled = enabled

    def _namespace(self):
        check(self._enabled is True and type(self._bindings) is ConfigCommandBindings
              and self._bindings.enabled is True and isinstance(self._lock, RLock), 'Y config binding disabled')
        check_lock_order()
        check(type(self._store) is PrivateRequestPacketStore and self._legacy is not None
              and Path(self._legacy.LOOP_CONFIG).absolute() == self._bindings.writer.path,
              'explicit Y authority required')
        self._store._check()
        namespace = PacketNamespace.for_coordinator(self._bindings.writer, allow_sidecar=True)
        check(namespace == self._store._namespace, 'Y packet namespace mismatch')
        return namespace

    def _access(self, access, request_id, principal, auth_context):
        wanted = provider_config_packet_access(self._bindings, request_id=request_id, principal=principal,
                                               auth_context=auth_context)
        check(type(access) is PacketAccess and access == wanted, 'Y packet access mismatch')
        return self._bindings.context_digest(['gm02y-ingress-scope-v1', asdict(access)])

    def _command(self, body, access, principal, auth_context, expected):
        return ConfigMutationCommand.create(
            body=body, request_id=access.request_id, action=ACTION, target=TARGET, provider='api',
            principal=principal, auth_context=auth_context, expected=expected, validation_policy=POLICY,
            fallback_digest=self._bindings.context_digest(None),
        )

    def _restore(self, arguments, access, principal, auth_context):
        fields = _fields(arguments, 'body', 'expected', 'command')
        body = _fields(fields['body'], *_BODY_FIELDS)
        for name in ('material_binding', 'source_route_digest', 'target_route_digest'):
            sha256(body[name])
        check(body['material_mode'] in ('reuse', 'replace')
              and provider_settings.base_url(body['url']) == body['url'], 'invalid Y packet route fields')
        _candidate_text(body['model'], 512)
        command = self._command(body, access, principal, auth_context, _authority(fields['expected']))
        evidence = _fields(fields['command'], *_COMMAND_FIELDS, 'command_digest')
        check(evidence == _command_evidence(command), 'Y packet command digest mismatch')
        return body, command

    def _routes(self, config):
        return self._legacy._configured_routes(config) or self._legacy.env_routes()

    def _inherited(self, url, config):
        return str(provider_settings.inherited_api_material(url, self._routes(config)))

    def _prepare_command(self, url, model, mode, supplied, access, created_at, principal, auth_context):
        bindings = self._bindings

        def inspect(head, config):
            routes = self._routes(config)
            material = str(provider_settings.inherited_api_material(url, routes)) if mode == 'reuse' else supplied
            existing = config.get('main_chain')
            raw_routes = existing if type(existing) is list else []
            source = (str(route.get('key') or '') for route in (*raw_routes, *routes) if type(route) is dict)
            _reject_echo((url, model, access.request_id, created_at), (material, *source))
            chain = [{'url': url, 'key': material, 'model': model}]
            body = {
                'url': url, 'model': model, 'material_mode': mode,
                'material_binding': provider_material_binding(bindings, material),
                'source_route_digest': _source_digest(bindings, config),
                'target_route_digest': _target_digest(bindings, chain),
            }
            command = self._command(body, access, principal, auth_context, head)
            bindings.authorize(command)
            return _json_data(dict(body=body, expected=asdict(head), command=_command_evidence(command)))

        return bindings.writer.read_clean(lambda: None, inspect)

    def prepare(self, body, *, request_id, principal, auth_context, created_at, access):
        self._namespace()
        scope = self._access(access, request_id, principal, auth_context)
        _created_at(created_at)
        url, model, mode, supplied = prepare_fields(body)
        _reject_echo((url, model, request_id, created_at), (supplied,))
        binding = provider_material_binding(self._bindings, supplied) if mode == 'replace' else 'reuse'
        ingress = PacketIngressBinding(scope, self._bindings.context_digest(
            ['gm02y-ingress-request-v1', scope, url, model, mode, binding]))

        def verify_original(arguments):
            saved, command = self._restore(arguments, access, principal, auth_context)
            check((saved['url'], saved['model'], saved['material_mode']) == (url, model, mode)
                  and (mode == 'reuse' or hmac.compare_digest(saved['material_binding'], binding)),
                  'invalid original Y ingress binding')
            self._bindings.authorize(command)

        def retry():
            return self._store._retry_prepare(access, contract=CONTRACT, contract_version=_CONTRACT_VERSION,
                                              created_at=created_at, verify_original=verify_original, ingress=ingress)

        with self._lock:
            existing = retry()
            if existing is not None:
                return existing
            try:
                arguments = self._prepare_command(url, model, mode, supplied, access, created_at,
                                                  principal, auth_context)
                return self._store.prepare(access, contract=CONTRACT, contract_version=_CONTRACT_VERSION,
                                           created_at=created_at, arguments=arguments, ingress=ingress)
            except (PacketConflict, FileExistsError):
                # A concurrent identical prepare may have published the immutable slot.
                existing = retry()
                if existing is None:
                    raise
                return existing

    def _run(self, command, body, *, material=None, recover=False):
        bindings = self._bindings

        def validate(config, _provider, _parameters):
            if (not hmac.compare_digest(_source_digest(bindings, config), body['source_route_digest'])
                    and not hmac.compare_digest(_target_digest(bindings, config.get('main_chain')),
                                                body['target_route_digest'])):
                raise ProviderConfigConflict('frozen provider routes differ')

        def transform(config, _parameters, _provider, _context):
            if not hmac.compare_digest(_source_digest(bindings, config), body['source_route_digest']):
                raise ProviderConfigConflict('frozen source provider route differs')
            if body['material_mode'] == 'reuse':
                try:
                    selected = self._inherited(body['url'], config)
                except HTTPException:
                    raise ProviderConfigConflict('original inherited provider route unavailable') from None
            else:
                selected = material
            if not hmac.compare_digest(provider_material_binding(bindings, selected), body['material_binding']):
                raise ProviderConfigConflict('frozen provider material differs')
            chain = [{'url': body['url'], 'model': body['model'], 'key': selected}]
            if not hmac.compare_digest(_target_digest(bindings, chain), body['target_route_digest']):
                raise ProviderConfigConflict('frozen target provider route differs')
            updated = {**config, 'main_chain': chain}
            deployment_config.validate_loop_config_payload(updated, render_mvp=self._legacy.RENDER_TELEGRAM_MVP)
            return updated, WriteReceipt(command.request_id, 'committed')

        return bindings.run(command, action=ACTION, target=TARGET, provider='api', body=body, policy=POLICY,
                            path=self._legacy.LOOP_CONFIG, transform=transform, validate=validate,
                            context=lambda: None, recover=recover)

    def execute(self, reference, *, access, principal, auth_context, material=None, recover=False):
        namespace = self._namespace()
        check(type(reference) is PacketReference and type(recover) is bool, 'explicit Y packet reference required')
        if recover and material is not None:
            provider_settings.fail('provider_settings_invalid')
        scope = self._access(access, reference.request_id, principal, auth_context)
        with self._lock:
            packet = self._store.load(reference, access, expected_namespace=namespace.binding, ingress_scope=scope)
            check((packet.schema, packet.version, packet.contract, packet.contract_version) ==
                  (SCHEMA, VERSION, CONTRACT, _CONTRACT_VERSION), 'invalid Y packet contract')
            body, command = self._restore(packet.arguments, access, principal, auth_context)
            if body['material_mode'] == 'reuse' and material is not None:
                provider_settings.fail('provider_settings_invalid')
            result = self._run(command, body, recover=True)
            if result.state != 'absent' or recover:
                return result
            if body['material_mode'] == 'replace':
                material = replacement_material(material)
                if not hmac.compare_digest(provider_material_binding(self._bindings, material),
                                           body['material_binding']):
                    raise ProviderConfigConflict('frozen provider material differs')
            return self._run(command, body, material=material)
