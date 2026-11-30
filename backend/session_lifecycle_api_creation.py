"""Stable, opt-in publication of one fresh empty API session config row."""

from dataclasses import dataclass, replace
from datetime import datetime
import hmac
import json
from pathlib import Path
import re
from typing import Callable

from .session_lifecycle_api_namespace import namespace_digest
from .session_lifecycle_codec import StorageError, check, sha256, strictly_load
from .session_lifecycle_command_bindings import ConfigCommandBindings, check_lock_order
from .session_lifecycle_commands import ConfigMutationCommand, PARAMETER_LIMIT, _id
from .session_lifecycle_config_writer import Authority, ConfigProof
from .session_lifecycle_session_snapshot import (
    MAX_SESSIONS, SCOPES, SessionMetadataRow, SessionMetadataSnapshot, inspect_metadata, require_access, snapshot_seal,
)
from .web_session_provider_authority import DELETED_SESSIONS_KEY, WebSessionProviderAuthorityError, _safe_title


CREATE = 'session.create.api.v1'
POLICY = 'session-create-api-v1'
_UNSET = object()
_UTC = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)')


@dataclass(frozen=True)
class ApiSessionCreationAllocation:
    request_id: str
    principal: str
    auth_context: str
    session_id: str
    title: str
    created_at: str
    activate: bool
    expected: Authority
    metadata_digest: str
    snapshot_identity: str
    version: int = 1
    policy: str = POLICY
    provider: str = 'api'
    since_id: int = 0
    pinned: bool = False

    def __post_init__(self):
        for value in (self.request_id, self.principal, self.auth_context, self.session_id):
            _id(value)
        check(type(self.version) is int and self.version == 1 and type(self.policy) is str and self.policy == POLICY,
              'invalid creation version or policy')
        check(type(self.activate) is bool and type(self.provider) is str and self.provider == 'api'
              and type(self.since_id) is int and self.since_id == 0 and self.pinned is False,
              'only a fresh empty API row can be published')
        check(type(self.title) is str and self.title == _safe_title(self.title), 'invalid normalized creation title')
        check(type(self.created_at) is str and _UTC.fullmatch(self.created_at), 'invalid UTC creation timestamp')
        try:
            datetime.fromisoformat(self.created_at)
        except ValueError:
            check(False, 'invalid UTC creation timestamp')
        check(type(self.expected) is Authority, 'invalid creation authority')
        sha256(self.metadata_digest)
        sha256(self.snapshot_identity)

    @property
    def row(self):
        return {'id': self.session_id, 'title': self.title, 'created_at': self.created_at,
                'provider': 'api', 'since_id': 0, 'pinned': False}


@dataclass(frozen=True)
class ApiSessionCreation:
    """Explicit trusted fixture dependencies, supplied only by candidate callers."""

    allocation: ApiSessionCreationAllocation
    snapshot: SessionMetadataSnapshot
    command: ConfigMutationCommand
    bindings: ConfigCommandBindings
    creation_guard: Callable
    canonical_path: str | Path
    native_path: str | Path | None = None
    recover: bool = False


def _verify_scope(allocation, snapshot, bindings, guard, scope):
    check(type(allocation) is ApiSessionCreationAllocation and type(snapshot) is SessionMetadataSnapshot
          and type(bindings) is ConfigCommandBindings and bindings.enabled is True and callable(guard),
          'fresh API creation dependencies required')
    check(scope in SCOPES and snapshot.scope == scope and snapshot.version == 1
          and type(snapshot.rows) is tuple and len(snapshot.rows) < MAX_SESSIONS
          and (allocation.principal, allocation.auth_context, allocation.expected, allocation.metadata_digest,
               allocation.snapshot_identity) ==
              (snapshot.principal, snapshot.auth_context, snapshot.authority, snapshot.digest, snapshot.seal),
          'creation snapshot scope or identity mismatch')
    check(hmac.compare_digest(snapshot.seal, snapshot_seal(bindings, snapshot)), 'invalid creation snapshot seal')
    check(allocation.session_id not in snapshot.ordered_ids
          and allocation.session_id != (snapshot.stored_active or '').strip(), 'config session ID conflict')


def _authorize(allocation, snapshot, guard, command_digest=None):
    def require(permission, row=None):
        require_access(guard, snapshot.scope, allocation.principal, allocation.auth_context,
                       permission, row, command_digest)

    require('create')
    require('list')
    for row in snapshot.rows:
        require('read', row)
        if allocation.activate and row.id == snapshot.stored_active:
            require('active', row)
    target = SessionMetadataRow(allocation.session_id, allocation.title, False, 'api')
    require('write', target)
    if allocation.activate:
        require('active', target)


def _parameters(allocation, namespace):
    return {'row': allocation.row, 'activate': allocation.activate, 'snapshot': allocation.snapshot_identity,
            'metadata_digest': allocation.metadata_digest, 'namespace': namespace, 'version': allocation.version}


def prepare_api_session_creation(allocation, snapshot, bindings, creation_guard, canonical_path, *,
                                 native_path=None):
    """Build a command after authorized read-only observation of both current fixture stores."""
    check(type(snapshot) is SessionMetadataSnapshot, 'invalid creation snapshot')
    _verify_scope(allocation, snapshot, bindings, creation_guard, snapshot.scope)
    check_lock_order()
    check(canonical_path is not None, 'canonical namespace path required')

    def authorize():
        _authorize(allocation, snapshot, creation_guard)

    def observe(head, config):
        _verify_config(allocation, snapshot, bindings, native_path, head, config, False)
        evidence = namespace_digest(canonical_path, allocation.session_id, bindings)
        authorize()
        return evidence

    authorize()
    evidence = bindings.writer.read_clean(authorize, observe)
    return ConfigMutationCommand.create(body=_parameters(allocation, evidence), request_id=allocation.request_id,
                                        action=CREATE, target=allocation.session_id, provider='api',
                                        principal=allocation.principal, auth_context=allocation.auth_context,
                                        expected=allocation.expected, validation_policy=allocation.policy,
                                        fallback_digest=bindings.context_digest(None))


def _verify_config(allocation, snapshot, bindings, native_path, head, config, published):
    check(head == snapshot.authority, 'stale creation generation or file identity')
    raw = config.get('sessions') or []
    sid = allocation.session_id
    if published:
        check(type(raw) is list and raw and _matches_row(raw[-1], allocation), 'published creation row differs')
        wanted = (True, sid) if allocation.activate else (snapshot.stored_active_present, snapshot.stored_active)
        check(('active_session' in config, config.get('active_session')) == wanted, 'published raw active differs')
        # Reconstruct the pre-append metadata view for validation only.
        config = dict(config, sessions=raw[:-1])
        if snapshot.stored_active_present:
            config['active_session'] = snapshot.stored_active
        else:
            config.pop('active_session', None)
    try:
        rows, present, stored, digest, immutable = inspect_metadata(config, bindings, native_path, fresh_id=sid)
    except WebSessionProviderAuthorityError as exc:
        raise StorageError('invalid creation metadata authority') from exc
    tombstones = config.get(DELETED_SESSIONS_KEY) or []
    check(sid not in {row.id for row in rows} and all(row['id'] != sid for row in tombstones)
          and sid != (stored or '').strip(), 'config session ID conflict')
    check(rows == snapshot.rows and present == snapshot.stored_active_present and stored == snapshot.stored_active
          and digest == snapshot.digest and immutable == snapshot.immutable_digest, 'stale creation metadata digest')


def _append(config, allocation):
    result = dict(config, sessions=[*(config.get('sessions') or []), allocation.row])
    if allocation.activate:
        result['active_session'] = allocation.session_id
    return result


def _matches_row(row, allocation):
    expected = allocation.row
    return type(row) is dict and row.keys() == expected.keys() and all(
        type(row[key]) is type(value) and row[key] == value for key, value in expected.items())


def publish_api_session(path, scope, creation, *, title=_UNSET, since_id=0, activate=_UNSET, session_id=None,
                        row=_UNSET, native_path=_UNSET, history_required=False, relay_path=None):
    check(type(creation) is ApiSessionCreation, 'fresh API creation dependencies required')
    allocation, snapshot, command, bindings = creation.allocation, creation.snapshot, creation.command, creation.bindings
    _verify_scope(allocation, snapshot, bindings, creation.creation_guard, scope)
    check(type(command) is ConfigMutationCommand and creation.canonical_path is not None
          and (command.request_id, command.principal, command.auth_context, command.expected) ==
              (allocation.request_id, allocation.principal, allocation.auth_context, allocation.expected),
          'creation command or canonical dependency mismatch')
    check(relay_path is None or Path(relay_path).absolute() == Path(creation.canonical_path).absolute(),
          'creation canonical path is not the configured relay')
    check((title is _UNSET or (type(title) is str and _safe_title(title) == allocation.title))
          and type(since_id) is int and since_id == 0
          and (activate is _UNSET or activate is allocation.activate)
          and (session_id is None or session_id == allocation.session_id)
          and (row is _UNSET or _matches_row(row, allocation)), 'creation arguments disagree with allocation')
    if native_path is _UNSET:
        native_path = creation.native_path
    elif creation.native_path is not None:
        check(native_path is not None and Path(native_path).absolute() == Path(creation.native_path).absolute(),
              'creation native evidence path mismatch')
    check(not history_required or native_path is not None, 'native provider evidence unavailable')
    parameters = strictly_load(command.parameters, PARAMETER_LIMIT)
    evidence = sha256(parameters.get('namespace'))

    def authorize():
        _authorize(allocation, snapshot, creation.creation_guard, command.command_digest)

    def verify(head, config, published, _source):
        _verify_config(allocation, snapshot, bindings, native_path, head, config, published)
        check(namespace_digest(creation.canonical_path, allocation.session_id, bindings) == evidence,
              'canonical namespace evidence changed')

    def seal(encoded_request, generation, identity):
        return bindings.context_digest(['gm02g-commit-v1', encoded_request, generation, identity])

    def encode(_raw, config):
        return json.dumps(config, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()

    check_lock_order()
    authorize()
    proof = ConfigProof(json.dumps({'namespace': evidence}), None, encode, verify, seal, recheck_reservation=True)
    receipt = bindings.run(command, action=CREATE, target=allocation.session_id, provider='api',
                           body=_parameters(allocation, evidence), policy=POLICY, path=path, context=authorize,
                           recover=creation.recover, proof=proof, validate=lambda *_: None,
                           transform=lambda config, *_: (_append(config, allocation), None))
    if receipt.state in ('committed', 'already_committed'):
        committed = receipt.committed
        check(committed is not None and committed.generation == allocation.expected.generation + 1
              and hmac.compare_digest(committed.seal, seal(committed.request, committed.generation,
                                                          committed.identity)), 'invalid API creation commit proof')
    return replace(receipt, committed=None)
