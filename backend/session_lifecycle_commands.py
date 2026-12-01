"""Versioned, immutable command identity for the non-production config binding."""

from dataclasses import asdict, dataclass, field
import json
import re

from .session_lifecycle import digest
from .session_lifecycle_codec import check, integer, sha256, strictly_load
from .session_lifecycle_config_writer import Authority, WriteRequest


SCHEMA_VERSION = 1
PARAMETER_LIMIT = 32 * 1024
_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}')
ACTIONS = frozenset({'api-history-update', 'web-session-patch', 'canary-session-patch',
                     'provider.model.migrate.v1', 'provider.model.rollback.v1', 'provider.api.config.v1',
                     'session.metadata.save.v1',
                     'session.create.api.v1', 'session.branch.api.v1', 'session.delete.api.v1',
                     'version.selection.api.v1', 'version.create.api.v1', 'version.group.delete.api.v1'})


def _id(value):
    check(type(value) is str and _ID.fullmatch(value), 'invalid config command identifier')
    return value


def canonical_parameters(body):
    check(type(body) is dict, 'config command parameters must be an object')
    try:
        raw = json.dumps(body, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    except (ValueError, TypeError, RecursionError) as exc:
        raise ValueError('invalid config command parameters') from exc
    check(strictly_load(raw, PARAMETER_LIMIT) == body, 'invalid config command parameter types')
    return raw


@dataclass(frozen=True)
class ConfigMutationCommand:
    request_id: str
    action: str
    principal: str
    auth_context: str
    target: str
    provider: str
    parameters: bytes = field(repr=False)
    expected: Authority
    input_digest: str
    validation_policy: str
    fallback_digest: str
    lifecycle_revision: int = 0
    canonical_generation: int = 0
    version: int = SCHEMA_VERSION

    def __post_init__(self):
        for name in ('request_id', 'action', 'principal', 'auth_context', 'target',
                     'provider', 'validation_policy'):
            _id(getattr(self, name))
        check(integer(self.version) == SCHEMA_VERSION, 'unsupported config command version')
        check(self.action in ACTIONS and self.provider in ('api', 'codex'), 'invalid config command scope')
        check(type(self.expected) is Authority and type(self.expected.identity) is tuple
              and len(self.expected.identity) == 6
              and all(type(x) is int for x in self.expected.identity[:5]),
              'invalid command authority')
        sha256(self.expected.identity[5])
        for value in (self.expected.generation, self.lifecycle_revision, self.canonical_generation):
            integer(value)
        sha256(self.fallback_digest)
        check(canonical_parameters(strictly_load(self.parameters, PARAMETER_LIMIT)) == self.parameters,
              'invalid canonical command parameters')
        check(sha256(self.input_digest) == digest(self.parameters.decode()), 'invalid command input digest')

    @classmethod
    def create(cls, *, body, **scope):
        parameters = canonical_parameters(body)
        return cls(parameters=parameters, input_digest=digest(parameters.decode()), **scope)

    @property
    def command_digest(self):
        fields = asdict(self)
        fields.pop('parameters')  # input_digest already commits to the canonical parameter bytes.
        return digest(['gm02d-config-command', fields])

    def write_request(self):
        return WriteRequest(self.request_id, self.action, self.target, self.expected, self.input_digest,
                            self.lifecycle_revision, self.canonical_generation, self.command_digest)


@dataclass(frozen=True)
class AuthorizationDecision:
    principal: str
    action: str
    target: str
    provider: str
    command_digest: str
    auth_context: str
