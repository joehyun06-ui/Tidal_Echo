"""Opt-in raw metadata merge over a sealed snapshot and the existing config writer."""

from dataclasses import replace
import hmac
import json

from .session_lifecycle_codec import check
from .session_lifecycle_command_bindings import ConfigCommandBindings
from .session_lifecycle_commands import ConfigMutationCommand
from .session_lifecycle_config_writer import ConfigProof
from .session_lifecycle_session_snapshot import (
    MAX_SESSIONS, SCOPES, SessionMetadataSnapshot, inspect_metadata, require_access, snapshot_seal,
)
from .web_session_provider_authority import _safe_session_id, _safe_title

SAVE = 'session.metadata.save.v1'
POLICY = 'session-metadata-v1'


def metadata_save_parameters(snapshot, rows, active=None):
    """Create the exact command body before submission, without touching config or journal."""
    check(type(snapshot) is SessionMetadataSnapshot and type(snapshot.version) is int and snapshot.version == 1,
          'unsupported session metadata snapshot')
    check(type(rows) in (list, tuple) and len(rows) <= MAX_SESSIONS, 'invalid session metadata rows')
    requested = []
    for row in rows:
        check(type(row) is dict and 'id' in row and row.keys() <= {'id', 'title', 'pinned'},
              'session metadata save accepts only id, title and pinned')
        item = {'id': _safe_session_id(row['id'])}
        if 'title' in row:
            check(type(row['title']) is str and len(row['title']) <= 120, 'invalid session metadata title')
            item['title'] = _safe_title(row['title'])
        if 'pinned' in row:
            check(type(row['pinned']) is bool, 'invalid session metadata pinned value')
            item['pinned'] = row['pinned']
        requested.append(item)
    check(type(snapshot.rows) is tuple and len(snapshot.rows) <= MAX_SESSIONS, 'invalid snapshot rows')
    ids = snapshot.ordered_ids
    check(tuple(item['id'] for item in requested) == ids, 'session IDs or order changed')
    if active is not None:
        check(_safe_session_id(active) in ids, 'invalid metadata active selection')
    return {'snapshot': snapshot.seal, 'metadata_digest': snapshot.digest, 'rows': requested, 'stored_active': active}


def _merge(config, changes, active):
    result = dict(config)
    if 'sessions' in config and config['sessions'] is not None:
        result['sessions'] = [{**raw, **change} for raw, change in zip(config['sessions'], changes, strict=True)]
    if active is not None:
        result['active_session'] = active
    return result


def _authorize_metadata_save(snapshot, body, guard, command_digest):
    """Authorize the exact normalized F request at preparation and execution."""
    def require(permission, row=None):
        require_access(guard, snapshot.scope, snapshot.principal, snapshot.auth_context,
                       permission, row, command_digest)

    require('list')
    active = body['stored_active']
    for row, change in zip(snapshot.rows, body['rows'], strict=True):
        require('read', row)
        for key in ('title', 'pinned'):
            if key in change:
                require(key, row)
        if active is not None and row.id in (active, snapshot.stored_active):
            require('active', row)


def save_session_metadata(path, rows, active, *, scope, snapshot, command, bindings, metadata_guard,
                          recover=False, native_path=None):
    check(type(bindings) is ConfigCommandBindings and bindings.enabled is True
          and type(command) is ConfigMutationCommand and callable(metadata_guard),
          'session metadata save dependencies required')
    body = metadata_save_parameters(snapshot, rows, active)
    check(scope in SCOPES and (scope, command.principal, command.auth_context, command.expected) ==
          (snapshot.scope, snapshot.principal, snapshot.auth_context, snapshot.authority),
          'session metadata snapshot scope mismatch')
    check(hmac.compare_digest(snapshot.seal, snapshot_seal(bindings, snapshot)), 'invalid session metadata seal')
    changes = [{key: item[key] for key in ('title', 'pinned') if key in item} for item in body['rows']]
    planned = tuple(replace(row, **change) for row, change in zip(snapshot.rows, changes, strict=True))
    active_after = ((True, active) if active is not None else
                    (snapshot.stored_active_present, snapshot.stored_active))

    def authorize_scope():
        _authorize_metadata_save(snapshot, body, metadata_guard, command.command_digest)

    def verify(head, config, published, _source):
        check(head == snapshot.authority, 'stale session metadata generation or file identity')
        observed, present, stored, digest, immutable = inspect_metadata(config, bindings, native_path, active=active)
        check(immutable == snapshot.immutable_digest, 'session topology or immutable metadata changed')
        if published:
            check(observed == planned and (present, stored) == active_after, 'published session metadata differs')
        else:
            check(digest == snapshot.digest and observed == snapshot.rows, 'stale session metadata digest')

    def seal(request, generation, identity):
        return bindings.context_digest(['gm02f-commit-v1', request, generation, identity])

    def encode(_raw, config):
        return json.dumps(config, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()

    proof = ConfigProof(json.dumps({'snapshot': snapshot.seal}), None, encode, verify, seal)
    receipt = bindings.run(command, action=SAVE, target=scope, provider='api', body=body,
                           policy=POLICY, path=path, context=authorize_scope, recover=recover, proof=proof,
                           validate=lambda *_: None,
                           transform=lambda config, *_: (_merge(config, changes, active), None))
    if receipt.state in ('committed', 'already_committed'):
        committed = receipt.committed
        check(committed is not None and committed.generation == snapshot.authority.generation + 1
              and hmac.compare_digest(committed.seal, seal(committed.request, committed.generation,
                                                          committed.identity)),
              'invalid session metadata commit proof')
    return replace(receipt, committed=None)
