"""Explicit fixture-only authorization boundary for coordinated config mutations."""

import hmac
import json
from dataclasses import replace
from pathlib import Path

from .session_lifecycle import noop
from .session_lifecycle_codec import check, strictly_load
from .session_lifecycle_commands import (
    AuthorizationDecision, ConfigMutationCommand, PARAMETER_LIMIT, canonical_parameters,
)
from .session_lifecycle_config_writer import ConfigProof, ConfigWriter
from .session_lifecycle_coordination import _GATE, _SQLITE


class ConfigAuthorizationError(RuntimeError):
    """The independently supplied guard did not authorize this exact command."""


def check_lock_order():
    check(_GATE.get() is None and not _SQLITE.get(), 'reverse config command lock order')


class ConfigCommandBindings:
    """The guard is supplied by a trusted fixture, never from an HTTP body or command."""

    production_supported = False
    http_integrated = False
    all_writers_integrated = False

    def __init__(self, writer, guard, *, identity_key, enabled=False, fault=noop):
        check(type(writer) is ConfigWriter and callable(guard), 'invalid command dependencies')
        check(type(identity_key) is bytes and len(identity_key) >= 32, 'fixture context key required')
        self.writer, self.guard, self.enabled = writer, guard, enabled
        self._identity_key, self._fault = identity_key, fault

    def context_digest(self, value):
        # Bind exact fallback identity, including credential rotation, without persisting the credential.
        raw = json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
        return hmac.digest(self._identity_key, b'gm02d-fallback-v1\0' + raw, 'sha256').hex()

    def authorize(self, command):
        check(self.enabled is True and type(command) is ConfigMutationCommand, 'config command binding disabled')
        expected = AuthorizationDecision(command.principal, command.action, command.target, command.provider,
                                         command.command_digest, command.auth_context)
        found = self.guard(command)
        if type(found) is not AuthorizationDecision or found != expected:
            raise ConfigAuthorizationError('config command authorization denied')

    def run(self, command, *, action, target, provider, body, policy, path, transform, validate,
            context, recover=False, proof=None):
        check(self.enabled is True and type(command) is ConfigMutationCommand, 'config command binding disabled')
        check(type(recover) is bool and Path(path).absolute() == self.writer.path, 'config authority path mismatch')
        check((command.action, command.target, command.validation_policy) == (action, target, policy)
              and (provider is None or command.provider == provider), 'config command scope mismatch')
        check(canonical_parameters(body) == command.parameters, 'config command parameters mismatch')
        check_lock_order()
        self.authorize(command)
        locked_context = None

        def verify_locked():
            nonlocal locked_context
            self.authorize(command)
            locked_context = context()
            if not hmac.compare_digest(self.context_digest(locked_context), command.fallback_digest):
                raise ConfigAuthorizationError('config fallback identity changed')

        parameters = strictly_load(command.parameters, PARAMETER_LIMIT)

        def validate_locked(config):
            validate(config, command.provider, parameters)

        request = command.write_request()
        if proof is not None:
            check(type(proof) is ConfigProof, 'invalid config proof hooks')
            request = replace(request, attestation=proof.metadata)
        if recover:
            return self.writer.recover(request, authorization=verify_locked,
                                       validate=validate_locked, fault=self._fault, proof=proof)
        result = None
        def apply(config):
            nonlocal result
            replacement, result = transform(config, parameters, command.provider, locked_context)
            return replacement

        receipt = self.writer.write(request, apply, authorization=verify_locked,
                                    validate=validate_locked, fault=self._fault, proof=proof)
        if proof is not None:
            return receipt
        # Only freshly committed commands return the legacy business response. Recovery/replay is a receipt.
        return result if receipt.state == 'committed' and receipt.recovery is None else receipt
