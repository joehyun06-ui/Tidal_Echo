"""Read-only checks for known session references in one canonical fixture DB."""

from pathlib import Path
import sqlite3

from .session_lifecycle_codec import MAX_PAYLOAD, StorageError, check, strictly_load
from .session_lifecycle_coordination import inode, private_file
from .session_lifecycle_fence import OPERATIONS, _snapshot
from .session_lifecycle_runtime_store_observation import _store
from .session_lifecycle_storage import _decode_binding
from .web_session_provider_authority import WebSessionProviderAuthorityError, _safe_session_id


# Static identifiers from the stores that can share the canonical relay DB.
_REFERENCES = {
    'channel_conversations': ('api_session',),
    'web_message_versions': ('version_id', 'root_id', 'parent_id'),
    'web_version_selections': ('root_id', 'version_id'),
    'web_session_context': ('root_id',),
    'web_context_observations': ('session_id',),
    'companion_context_snapshots': ('api_session',),
    'web_session_forks': ('target',),
    'gm02h_forks': ('target',),
    'gm02i_deletions': ('target',),
    'web_codex_forks': ('target',),
    'api_web_generations': ('session_id',),
    'api_web_closed_sessions': ('session_id',),
    'generation_jobs': ('api_session',),
    'kelivo_clients': ('api_session',),
    'kelivo_requests': ('api_session',),
    'gm02b_lifecycle_state': ('conversation',),
    'gm02b_lifecycle_receipts': ('conversation',),
}
_MESSAGE_LIMIT = 50_000
_META_LIMIT = 64 * 1024
_META_TOTAL = 16 * 1024 * 1024


def _validate_table(conn, name, columns, *, blob=None):
    row = conn.execute('SELECT type,sql FROM main.sqlite_schema WHERE name=? COLLATE NOCASE', (name,)).fetchone()
    if row is None:
        check(name != 'messages', 'canonical messages table unavailable')
        return None
    check(row[0] == 'table' and isinstance(row[1], str) and row[1].lstrip().upper().startswith('CREATE TABLE '),
          'invalid canonical namespace schema')
    declared = {col[1].lower(): (col[2].upper(), col[6]) for col in
                conn.execute(f'PRAGMA main.table_xinfo("{name}")')}
    check(all(declared.get(col) == ('TEXT', 0) for col in columns), 'invalid canonical namespace columns')
    if blob is not None:
        check(declared.get(blob) == ('BLOB', 0), 'invalid canonical namespace columns')
    return row[1]


def _bounded_payloads(conn, table, column, storage_type, limit):
    total = 0
    sql = f'''SELECT CASE WHEN typeof("{column}")=? AND length(CAST("{column}" AS BLOB)) BETWEEN 1 AND ?
                         THEN CAST("{column}" AS BLOB) END FROM main."{table}" LIMIT ?'''
    for count, (raw,) in enumerate(conn.execute(sql, (storage_type, limit, _MESSAGE_LIMIT + 1)), 1):
        check(count <= _MESSAGE_LIMIT and raw is not None, 'canonical metadata outside inspection bounds')
        total += len(raw)
        check(total <= _META_TOTAL, 'canonical metadata outside inspection bounds')
        yield raw


def _check_messages(conn, target, *, copied=False):
    for raw in _bounded_payloads(conn, 'messages', 'meta', 'text', _META_LIMIT):
        meta = strictly_load(raw, _META_LIMIT)
        check(type(meta) is dict, 'invalid canonical message metadata')
        if meta.keys() == {'api_session', 'deleted'} and meta['api_session'] == '__deleted__' and meta['deleted'] is True:
            continue  # Known legacy/GM-02I retained-parent metadata carries no session reference.
        api_session, session_id = meta.get('api_session'), meta.get('session_id')
        if api_session not in (None, '') and session_id not in (None, ''):
            check(api_session == session_id, 'ambiguous canonical message session aliases')
        origin = meta.get('branch_origin')
        check(origin is None or (type(origin) is dict and 'session_id' in origin), 'ambiguous message branch origin')
        keys = ('session_id', 'root_id', 'version_id') if copied and api_session == target else (
            'api_session', 'session_id', 'root_id', 'version_id')
        refs = [meta.get(key) for key in keys]
        if origin is not None:
            refs.append(_safe_session_id(origin['session_id']))
        for ref in refs:
            if ref is not None and ref != '':
                _safe_session_id(ref)
                check(ref != target, 'canonical session ID conflict')


def inspect_namespace(conn, target, *, copied=False, owned=(), message_ids=(), version_root=None):
    """Inspect known namespaces on a caller-owned SQLite snapshot."""
    try:
        return _inspect_namespace(conn, target, copied, owned, set(message_ids), version_root)
    except WebSessionProviderAuthorityError as exc:
        raise StorageError('invalid canonical message session reference') from exc
    except sqlite3.Error as exc:
        raise StorageError('canonical session namespace unavailable') from exc
    finally:
        conn.set_progress_handler(None, 0)


def _inspect_namespace(conn, target, copied, owned, message_ids, version_root):
    # Bound work on malformed or unexpectedly large fixture databases.
    remaining = 2000

    def budget():
        nonlocal remaining
        remaining -= 1
        return remaining <= 0

    conn.set_progress_handler(budget, 1000)
    schemas = {'messages': _validate_table(conn, 'messages', ('meta',))}
    _check_messages(conn, target, copied=copied)
    for table, columns in _REFERENCES.items():
        blob = 'binding' if table == 'gm02b_lifecycle_state' else None
        schema = _validate_table(conn, table, columns, blob=blob)
        # Keep the pre-GM-02I wire digest when this optional table is absent.
        if table != 'gm02i_deletions' or schema is not None:
            schemas[table] = schema
        if schema is None:
            continue
        # Allow the exact branch-owned row only. The branch verifier checks its contents.
        branch_owned = copied and version_root is None and table in ('gm02h_forks', 'web_session_context')
        own_row = branch_owned or table in owned
        pairs = ' OR '.join(
            f"""typeof("{col}")<>'text' OR length("{col}") NOT BETWEEN 1 AND 160
                OR trim("{col}") COLLATE BINARY=?""" for col in columns
        )
        params = (target,) * len(columns)
        if own_row:
            pairs = f'({pairs}) AND "{columns[0]}" COLLATE BINARY IS NOT ?'
            params += (target,)
        if version_root is not None and table == 'web_version_selections':
            # The version verifier separately checks this root's exact stored selection.
            pairs = f'({pairs}) AND NOT (root_id COLLATE BINARY IS ? AND version_id COLLATE BINARY IS ?)'
            params += (version_root, target)
        conflict = conn.execute(f'SELECT 1 FROM main."{table}" WHERE {pairs} LIMIT 1', params).fetchone()
        check(conflict is None, 'canonical session ID conflict or ambiguous reference')
        if blob is not None:
            for raw in _bounded_payloads(conn, table, blob, 'blob', MAX_PAYLOAD):
                binding = _decode_binding(raw)
                authority = binding.authority
                check(target not in (authority.root, authority.selected) and not message_ids.intersection(binding.message_refs),
                      'canonical session ID conflict')
    schemas[OPERATIONS] = _validate_table(conn, OPERATIONS, (), blob='snapshot')
    if schemas[OPERATIONS] is not None:
        for raw in _bounded_payloads(conn, OPERATIONS, 'snapshot', 'blob', MAX_PAYLOAD):
            marker = _snapshot(raw)
            authority = marker.binding.authority
            check(target not in (marker.conversation_id, authority.root, authority.selected)
                  and not message_ids.intersection(marker.binding.message_refs), 'canonical session ID conflict')
    return schemas


def namespace_digest(path, target, bindings):
    """Bind a target-specific absence observation to a known store and its visible schemas."""
    path = Path(path).absolute()
    try:
        info = path.lstat()
        private_file(info)
        with _store(path) as conn:
            check(conn is not None, 'canonical session namespace unavailable')
            schemas = inspect_namespace(conn, target)
            last = path.lstat()
            private_file(last)
            check(inode(last) == inode(info), 'canonical namespace identity changed')
            return bindings.context_digest(['gm02g-namespace-v1', str(path), inode(info), target, schemas])
    except WebSessionProviderAuthorityError as exc:
        raise StorageError('invalid canonical message session reference') from exc
    except (OSError, sqlite3.Error) as exc:
        raise StorageError('canonical session namespace unavailable') from exc
