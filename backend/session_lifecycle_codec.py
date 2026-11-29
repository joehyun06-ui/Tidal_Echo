"""Strict checkpoint codec for the sealed GM-02A synthetic interface."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass

from .session_lifecycle import Snapshot, SourceRef, Target, digest, encode


CODEC_VERSION = 1
MAX_PAYLOAD = 256 * 1024
MAX_REFS = 512
MAX_INT = 2**63 - 1
PHASES = frozenset({'FAILED_PRE_BOUNDARY', 'UNKNOWN_POST_BOUNDARY', 'COMMITTED'})
KINDS = frozenset({'close', 'prepare', 'switch'})
EVIDENCE = {
    'FAILED_PRE_BOUNDARY': ('reserved; no dispatch', 'local rollback confirmed; no effect'),
    'UNKNOWN_POST_BOUNDARY': ('dispatch intent',),
    'COMMITTED': ('local commit receipt',),
}


class StorageError(ValueError):
    """A checkpoint or its evidence could not be accepted."""


def check(condition, category='invalid lifecycle checkpoint'):
    if not condition:
        raise StorageError(category)


def fields(value, *names):
    check(type(value) is dict and value.keys() == set(names))
    return value


def integer(value, minimum=0):
    check(type(value) is int and minimum <= value <= MAX_INT)
    return value


def string(value, limit=256, *, empty=False):
    check(type(value) is str and (empty or bool(value)) and '\x00' not in value
          and len(value) <= limit)
    return value


def sha256(value):
    check(type(value) is str and re.fullmatch('[0-9a-f]{64}', value) is not None)
    return value


def strictly_load(raw, limit=MAX_PAYLOAD):
    def pairs(items):
        result = dict(items)
        check(len(result) == len(items), 'duplicate JSON key')
        return result

    def constant(_):
        raise StorageError('invalid JSON number')

    def finite_float(text):
        value = float(text)
        check(value not in (float('inf'), float('-inf')), 'invalid JSON number')
        return value

    check(type(raw) is bytes and 0 < len(raw) <= limit, 'invalid JSON size')
    try:
        return json.loads(raw.decode('utf-8'), object_pairs_hook=pairs,
                          parse_constant=constant, parse_float=finite_float)
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise StorageError('invalid strict JSON') from exc


@dataclass(frozen=True)
class Checkpoint:
    """One handoff observation, using the unmodified GM-02A public outputs."""

    target: Target
    closeout: dict | None
    package: dict | None
    operation: dict


def encode_snapshot(snapshot):
    check(type(snapshot) is Snapshot)
    for values in (snapshot.pending, snapshot.recent_anchors, snapshot.summary_candidates):
        check(type(values) is tuple)
    return _wire('snapshot', asdict(snapshot), _snapshot)


def decode_snapshot(raw):
    return _snapshot(_unwire('snapshot', raw))


def _snapshot(value):
    fields(value, 'pending', 'active_state', 'recent_anchors', 'summary_candidates')
    for name in ('pending', 'recent_anchors', 'summary_candidates'):
        check(type(value[name]) is list and len(value[name]) <= MAX_REFS)
        for item in value[name]:
            string(item, 8192, empty=True)
    return Snapshot(tuple(value['pending']), string(value['active_state'], 8192, empty=True),
                    tuple(value['recent_anchors']), tuple(value['summary_candidates']))


def _source_ref(value):
    fields(value, 'cursor', 'event', 'revision', 'sha256')
    return SourceRef(integer(value['cursor'], 1), string(value['event']),
                     integer(value['revision'], 1), sha256(value['sha256']))


def encode_source_ref(ref):
    check(type(ref) is SourceRef)
    return _wire('source_ref', asdict(ref), _source_ref)


def decode_source_ref(raw):
    return _source_ref(_unwire('source_ref', raw))


SNAPSHOT_FIELDS = ('pending', 'active_state', 'recent_anchors', 'summary_candidates')
CLOSE_FIELDS = SNAPSHOT_FIELDS + (
    'completion_state', 'turn_digest', 'tool_boundary', 'conversation_id', 'window_id',
    'context_epoch', 'closeout_id', 'candidate', 'source_cursor', 'created_at', 'schema_version',
)


def _closeout(value, target, operation):
    fields(value, *CLOSE_FIELDS)
    _snapshot({key: value[key] for key in SNAPSHOT_FIELDS})
    check(type(value['schema_version']) is int and value['schema_version'] == 1)
    check(value['completion_state'] == 'completed' and value['tool_boundary'] == 'settled')
    check((value['conversation_id'], value['window_id'], integer(value['context_epoch'])) ==
          (target.conversation, target.window, target.epoch))
    check((value['closeout_id'], value['candidate']) == (operation['id'], operation['candidate']))
    integer(value['source_cursor'])
    sha256(value['turn_digest'])
    string(value['created_at'], 64)


def _package(value, closeout):
    fields(value, *CLOSE_FIELDS, 'previous_window', 'previous_epoch', 'source_refs',
           'context_budget', 'version')
    check(closeout is not None)
    check(value['previous_window'] == closeout['window_id'])
    check(integer(value['previous_epoch']) == closeout['context_epoch'])
    check(value['window_id'] == closeout['candidate'])
    check(integer(value['context_epoch']) == closeout['context_epoch'] + 1)
    for key in CLOSE_FIELDS:
        if key not in ('window_id', 'context_epoch', 'source_cursor'):
            check(type(value[key]) is type(closeout[key]) and value[key] == closeout[key])
    budget = fields(value['context_budget'], 'usage', 'automatic_threshold')
    check(budget['usage'] == 'unknown' and budget['automatic_threshold'] is False)
    refs = value['source_refs']
    cursor = integer(value['source_cursor'])
    check(type(refs) is list and closeout['source_cursor'] <= cursor == len(refs) <= MAX_REFS)
    events = set()
    for index, ref in enumerate(refs, 1):
        decoded = _source_ref(ref)
        check(decoded.cursor == index and decoded.event not in events)
        events.add(decoded.event)
    check(sha256(value['version']) == digest({k: v for k, v in value.items() if k != 'version'}))


def _operation(value, target, package):
    fields(value, 'id', 'kind', 'request_hash', 'phase', 'crossed', 'evidence', 'candidate',
           'old_window', 'last_confirmed_phase', 'mutation_boundary_crossed', 'reconcile_only',
           'final_receipt')
    check(string(value['kind']) in KINDS and string(value['phase']) in PHASES)
    check(string(value['old_window']) == target.window and string(value['candidate']) != target.window)
    string(value['id'])
    sha256(value['request_hash'])
    phase = value['phase']
    expected_crossed = phase != 'FAILED_PRE_BOUNDARY'
    check(integer(value['crossed']) == int(expected_crossed))
    check(value['mutation_boundary_crossed'] is expected_crossed)
    check(value['reconcile_only'] is (phase == 'UNKNOWN_POST_BOUNDARY'))
    check(value['evidence'] in EVIDENCE[phase] and value['last_confirmed_phase'] == value['evidence'])
    final = value['final_receipt']
    if final is not None:
        fields(final, 'epoch', 'id', 'window', 'version', 'created_at')
        check(phase == 'COMMITTED')
        sha256(final['version'])
        check(package is None or final['version'] == package['version'])
        check((integer(final['epoch']), final['id'], final['window']) ==
              (target.epoch + 1, value['id'], value['candidate']))
        string(final['created_at'], 64)
    else:
        check(value['kind'] != 'switch' or phase != 'COMMITTED')


def _checkpoint(value):
    fields(value, 'target', 'closeout', 'package', 'operation')
    target_value = fields(value['target'], 'conversation', 'owner', 'window', 'epoch')
    target = Target(string(target_value['conversation']), string(target_value['owner']),
                    string(target_value['window']), integer(target_value['epoch']))
    check(target.conversation != target.window)
    operation, closeout, package = value['operation'], value['closeout'], value['package']
    fields(operation, 'id', 'kind', 'request_hash', 'phase', 'crossed', 'evidence', 'candidate',
           'old_window', 'last_confirmed_phase', 'mutation_boundary_crossed', 'reconcile_only',
           'final_receipt')
    if closeout is not None:
        _closeout(closeout, target, operation)
    if package is not None:
        _package(package, closeout)
    _operation(operation, target, package)
    kind, committed = operation['kind'], operation['phase'] == 'COMMITTED'
    if closeout is not None and kind == 'close':
        request = {name: closeout[name] for name in SNAPSHOT_FIELDS}
        check(operation['request_hash'] == digest([asdict(target), operation['id'], kind, request]))
    elif kind in ('prepare', 'switch'):
        request = {} if kind == 'prepare' else package['version'] if package else None
        check(operation['request_hash'] == digest([asdict(target), operation['id'], kind, request]))
    check((closeout is not None) == (kind != 'close' or committed))
    check((package is not None) == (kind == 'switch' or (kind == 'prepare' and committed)))
    return Checkpoint(target, closeout, package, operation)


def _unwire(kind, raw):
    value = fields(strictly_load(raw), 'codec_version', 'kind', 'value')
    check(type(value['codec_version']) is int and value['codec_version'] == CODEC_VERSION,
          'unknown codec version')
    check(value['kind'] == kind)
    return value['value']


def _wire(kind, value, validate):
    try:
        raw = encode({'codec_version': CODEC_VERSION, 'kind': kind, 'value': value}).encode('utf-8')
        validate(_unwire(kind, raw))
        return raw
    except (UnicodeError, TypeError, ValueError, RecursionError, KeyError) as exc:
        if isinstance(exc, StorageError):
            raise
        raise StorageError('invalid lifecycle checkpoint') from exc


def encode_checkpoint(value):
    check(type(value) is Checkpoint and type(value.target) is Target)
    return _wire('checkpoint', asdict(value), _checkpoint)


def decode_checkpoint(raw):
    return _checkpoint(_unwire('checkpoint', raw))
