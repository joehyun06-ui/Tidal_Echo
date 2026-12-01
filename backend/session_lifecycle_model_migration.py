"""Coordinated model-only changes on an explicitly opted-in private fixture."""

from dataclasses import asdict, dataclass
import hmac
import json

from fastapi import HTTPException

from . import deployment_config
from .provider_model_migration import validate_model_request
from .provider_settings import base_url
from .session_lifecycle_codec import StorageError, check, fields, integer, sha256, strictly_load
from .session_lifecycle_command_bindings import ConfigCommandBindings
from .session_lifecycle_commands import ConfigMutationCommand, _id
from .session_lifecycle_config_writer import ConfigProof

MIGRATE = 'provider.model.migrate.v1'
ROLLBACK = 'provider.model.rollback.v1'
TARGET = 'primary-api-route'
POLICY = 'provider-model-cas-v1'


@dataclass(frozen=True)
class ModelReceipt:
    request_id: str
    command_digest: str
    action: str
    principal_digest: str
    target: str
    route_digest: str
    previous_model: str
    migrated_model: str
    base_generation: int
    committed_generation: int
    input_digest: str
    input_config_digest: str
    output_config_digest: str
    output_identity_digest: str
    completion: str
    signature: str


def _seal(bindings, request, generation, identity):
    return bindings.context_digest(['gm02e-committed-model', request, generation, identity])


def _receipt_signature(bindings, value):
    return bindings.context_digest(['gm02e-model-receipt', value])


def validate_source_migration_receipt(bindings, source, principal):
    """Check supplied receipt structure and signature without claiming it is current in the journal."""
    check(type(source) is ModelReceipt, 'source migration receipt required')
    _id(source.request_id)
    check((source.action, source.target, source.completion, source.principal_digest) ==
          (MIGRATE, TARGET, 'committed', bindings.context_digest(['gm02e-principal', _id(principal)])),
          'source migration receipt scope mismatch')
    check(integer(source.committed_generation) == integer(source.base_generation) + 1,
          'invalid source migration generation')
    for name in ('command_digest', 'route_digest', 'input_digest', 'input_config_digest',
                 'output_config_digest', 'output_identity_digest', 'signature'):
        sha256(getattr(source, name))
    previous = validate_model_request({'model': source.previous_model})
    migrated = validate_model_request({'model': source.migrated_model})
    check(previous != migrated and all('://' not in model for model in (previous, migrated)),
          'distinct model identifiers required')
    value = asdict(source)
    signature = value.pop('signature')
    check(hmac.compare_digest(signature, _receipt_signature(bindings, value)), 'invalid source migration signature')


def _receipt(bindings, committed):
    check(committed is not None, 'source migration receipt is not committed')
    check(hmac.compare_digest(committed.seal,
                              _seal(bindings, committed.request, committed.generation, committed.identity)),
          'invalid committed model seal')
    request = strictly_load(committed.request.encode(), 8192)
    check(request.get('action') in (MIGRATE, ROLLBACK) and request.get('target') == TARGET
          and type(request.get('attestation')) is str, 'invalid committed model record')
    proof = fields(strictly_load(request['attestation'].encode(), 4096), 'principal_digest',
                   'route_digest', 'previous_model', 'migrated_model')
    expected = request['expected']
    base = integer(expected['generation'])
    check(committed.generation == base + 1, 'invalid committed model generation')
    value = dict(request_id=request['request_id'], command_digest=sha256(request['command_digest']),
                 action=request['action'], target=request['target'], base_generation=base,
                 committed_generation=committed.generation, input_digest=sha256(request['input_digest']),
                 input_config_digest=sha256(expected['identity'][-1]),
                 output_config_digest=sha256(committed.identity[-1]),
                 output_identity_digest=bindings.context_digest(['gm02e-output-identity', committed.identity]),
                 completion='committed', **proof)
    return ModelReceipt(**value, signature=_receipt_signature(bindings, value))


def _route(config):
    try:
        deployment_config.validate_loop_config_payload(config, render_mvp=True)
    except deployment_config.DeploymentConfigError as exc:
        raise StorageError('unsupported materialized primary route') from exc
    chain = config.get('main_chain')
    check(type(chain) is list and len(chain) == 1, 'one materialized primary route required')
    try:
        base_url(chain[0]['url'])
    except HTTPException:
        raise StorageError('unsupported materialized primary route') from None
    return chain[0]


def route_identity(bindings, config):
    route = _route(config)
    return bindings.context_digest(['gm02e-primary-api-route', route['url'], route['key']])


def _space(text, pos):
    while pos < len(text) and text[pos] in ' \t\r\n':
        pos += 1
    return pos


def _member_span(text, start, wanted):
    """Find one object member in already strictly decoded JSON."""
    parse = json.JSONDecoder().raw_decode
    check(text[start] == '{', 'invalid model JSON object')
    pos = _space(text, start + 1)
    while text[pos] != '}':
        key, end = parse(text, pos)
        colon = _space(text, end)
        check(text[colon] == ':', 'invalid model JSON member')
        value_start = _space(text, colon + 1)
        _, value_end = parse(text, value_start)
        if key == wanted:
            return value_start, value_end
        pos = _space(text, value_end)
        if text[pos] != ',':
            break
        pos = _space(text, pos + 1)
    raise StorageError('model JSON member missing')


def _model_bytes(raw, replacement):
    text = raw.decode('utf-8')
    chain, _ = _member_span(text, _space(text, 0), 'main_chain')
    check(text[chain] == '[', 'invalid model JSON chain')
    start, end = _member_span(text, _space(text, chain + 1), 'model')
    model = json.dumps(replacement['main_chain'][0]['model'], ensure_ascii=True)
    return (text[:start] + model + text[end:]).encode('utf-8')


def _change(path, body, command, bindings, *, action, recover, source=None):
    check(type(command) is ConfigMutationCommand and type(bindings) is ConfigCommandBindings
          and bindings.enabled is True, 'explicit model command and authorization bindings required')
    names = ('expected_model', 'model', 'route_digest')
    if action == ROLLBACK:
        names += ('source_request_id', 'source_signature')
        check(type(source) is ModelReceipt, 'source migration receipt required')
    fields(body, *names)
    before = validate_model_request({'model': body['expected_model']})
    after = validate_model_request({'model': body['model']})
    route_digest = sha256(body['route_digest'])
    check(before != after and '://' not in before and '://' not in after, 'distinct model identifiers required')
    actor = bindings.context_digest(['gm02e-principal', command.principal])
    if action == ROLLBACK:
        check(body['source_request_id'] == source.request_id and body['source_signature'] == sha256(source.signature)
              and command.request_id != source.request_id, 'rollback must reference a separate signed migration')

    metadata = json.dumps(dict(principal_digest=actor, route_digest=route_digest,
                               previous_model=before, migrated_model=after), sort_keys=True)

    def verify(head, live, published, committed):
        if source is not None:
            actual = _receipt(bindings, committed)
            check(actual == source and hmac.compare_digest(actual.signature, source.signature),
                  'source migration receipt mismatch')
            check(actual.action == MIGRATE and actual.target == TARGET
                  and actual.principal_digest == actor and actual.route_digest == route_digest,
                  'source migration scope mismatch')
            check((actual.migrated_model, actual.previous_model) == (before, after),
                  'rollback models do not match migration receipt')
            check(head.generation == actual.committed_generation and head.identity == committed.identity,
                  'rollback requires the original committed generation and config identity')

        route = _route(live)
        check(route['model'] == (after if published else before), 'model CAS precondition failed')
        check(hmac.compare_digest(route_identity(bindings, live), route_digest), 'primary route identity changed')
        check(all(route['key'] not in model and route['url'] not in model for model in (before, after)),
              'model identifier conflicts with private route data')

    def transform(config, parameters, provider, context):
        route = dict(_route(config))
        route['model'] = after
        return {**config, 'main_chain': [route]}, None

    proof = ConfigProof(metadata, source.request_id if source else None, _model_bytes, verify,
                        lambda request, generation, identity: _seal(bindings, request, generation, identity))
    result = bindings.run(command, action=action, target=TARGET, provider='api', body=body, policy=POLICY,
                          path=path, transform=transform, validate=lambda *_: None, context=lambda: None,
                          recover=recover, proof=proof)
    return _receipt(bindings, result.committed) if result.committed is not None else result


def migrate_model(loop_config, payload, *, command, bindings, recover=False):
    return _change(loop_config, payload, command, bindings, action=MIGRATE, recover=recover)


def rollback_primary_provider_model(loop_config, payload, *, source_receipt=None, command=None,
                                    bindings=None, recover=False):
    """Issue a separately authorized model-only compensating command."""
    return _change(loop_config, payload, command, bindings, action=ROLLBACK,
                   recover=recover, source=source_receipt)
