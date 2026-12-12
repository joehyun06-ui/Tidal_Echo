"""Read-only planning and fixed SQL for fixture API content cleanup."""

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import math
import sqlite3

from .api_web_generation import TERMINAL
from .session_lifecycle_api_fork import _rows, _schema
from .session_lifecycle_api_namespace import _bounded_payloads, _validate_table, inspect_namespace
from .session_lifecycle_codec import check, integer, strictly_load
from .web_session_delete import DELETED_KIND, _DELETED_API_SESSION, _chunks, _quote_identifier

RECEIPT_SQL = ('CREATE TABLE gm02i_deletions (request_id TEXT PRIMARY KEY, target TEXT NOT NULL UNIQUE, '
               'evidence TEXT NOT NULL, seal TEXT NOT NULL)')
CLOSED_SQL = 'CREATE TABLE api_web_closed_sessions (session_id TEXT PRIMARY KEY)'
CLOSED = 'api_web_closed_sessions'
RECEIPT = 'gm02i_deletions'
_OWNED = {'api_web_generations': 'session_id', 'web_session_context': 'root_id',
          'web_context_observations': 'session_id', 'web_session_forks': 'target'}
_UNSUPPORTED = {
    'web_mcp_chat_settings': 'session_id', 'web_mcp_actions': 'session_id', 'web_mcp_codex_actions': 'session_id',
    'codex_sessions': 'api_session', 'codex_generation_jobs': 'api_session',
    'web_codex_compactions': 'session_id', 'usage_ledger': 'session_id', 'usage_ledger_events': 'session_id',
    'usage_ledger_attempts': 'session_id', 'usage_ledger_issues': 'session_id',
    'usage_ledger_retired': 'session_id', 'usage_ledger_retired_modes': 'session_id',
    'usage_ledger_manual_compactions': 'session_id', 'usage_ledger_manual_purges': 'session_id',
}
# Steer receipts point at the original question. They are not owned by
# lifecycle cleanup and must never be detached from their message.
_STEER_TABLE = 'api_web_steer_receipts'
_STEER_SCHEMA = """CREATE TABLE api_web_steer_receipts (
                message_id INTEGER NOT NULL, request_id TEXT NOT NULL, revision INTEGER NOT NULL,
                text_sha256 TEXT NOT NULL, PRIMARY KEY(message_id, request_id))"""
_MESSAGE_POINTERS = {
    _STEER_TABLE: ('message_id',),
    'api_web_generations': ('message_id', 'reply_id'),
    'web_message_versions': ('message_id', 'point_key', 'prompt_key'),
    'web_mcp_actions': ('message_id',), 'web_mcp_codex_actions': ('message_id',),
    'web_codex_fork_turns': ('message_id',),
    'external_messages': ('canonical_message_id',),
    'generation_jobs': ('canonical_message_id', 'reply_message_id'),
    'codex_generation_jobs': ('canonical_message_id', 'assistant_message_id'),
}
_MEMORY_REFS = frozenset({'memory_evidence_events', 'memory_sources', 'memory_action_requests',
                          'memory_candidate_sources', 'memory_auto_formation_runs'})
_REDACTED = json.dumps({'api_session': _DELETED_API_SESSION, 'deleted': True}, separators=(',', ':'))
_MAX_ROWS = 5000
_MAX_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True)
class CleanupPlan:
    deleted_ids: tuple[int, ...]
    redacted_ids: tuple[int, ...]
    original_digest: str
    redacted_digest: str
    references_digest: str
    owned_digest: str
    context_digest: str
    job_count: int
    context_count: int
    fork_count: int
    schema_digest: str
    closed_schema_digest: str
    cascade_tables: tuple[str, ...]

    @property
    def message_ids(self):
        return tuple(sorted(self.deleted_ids + self.redacted_ids))


def _schema_objects(conn):
    rows = conn.execute("""SELECT type,name,tbl_name,sql FROM main.sqlite_schema
                              WHERE sql IS NOT NULL ORDER BY name LIMIT 513""").fetchall()
    check(len(rows) <= 512 and sum(len(row[3]) for row in rows) <= _MAX_BYTES, 'cleanup schema bounds exceeded')
    return [tuple(row) for row in rows]


def _columns(conn, table):
    return conn.execute(f'PRAGMA main.table_xinfo({_quote_identifier(table)})').fetchall()


def _schema_for_cleanup(conn, *, extra_owned=(), reviewed_triggers=None):
    objects = _schema_objects(conn)
    tables = {name.lower(): name for kind, name, _, _ in objects if kind == 'table'}
    columns = _columns(conn, tables.get('messages', 'messages'))
    check({c[1].lower(): (c[2].upper(), c[5], c[6]) for c in columns} ==
          dict(id=('INTEGER', 1, 0), **{key: ('TEXT', 0, 0) for key in ('ts','direction','kind','text','meta')}),
          'unsupported canonical messages schema')
    touched = {'messages', CLOSED, RECEIPT, *_OWNED, *extra_owned}
    check(not any(kind == 'trigger' and owner.lower() in touched
                  and (reviewed_triggers or {}).get(name) != sql for kind, name, owner, sql in objects),
          'unsupported cleanup trigger')
    if _STEER_TABLE in tables:
        check(_schema(conn, _STEER_TABLE) == _STEER_SCHEMA, 'invalid steer receipt schema')
        check(conn.execute("SELECT 1 FROM main.api_web_steer_receipts "
                           "WHERE typeof(message_id) != 'integer' OR message_id < 1 LIMIT 1").fetchone() is None,
              'invalid steer receipt pointer')
    if CLOSED in tables:
        check([(col[1].lower(), col[2].upper(), col[5], col[6]) for col in _columns(conn, CLOSED)]
              == [('session_id', 'TEXT', 1, 0)], 'invalid API closed marker schema')
    if RECEIPT in tables:
        check(_schema(conn, RECEIPT) == RECEIPT_SQL, 'invalid deletion proof schema')
    return objects, tables


def _wire(value):
    if isinstance(value, bytes):
        check(len(value) <= _MAX_BYTES, 'cleanup value too large')
        return {'blob': hashlib.sha256(value).hexdigest(), 'size': len(value)}
    check(value is None or type(value) in (str, int) or (type(value) is float and math.isfinite(value)),
          'invalid cleanup row value')
    check(type(value) is not str or len(value.encode()) <= _MAX_BYTES, 'cleanup value too large')
    return value


def _bounded(cursor):
    result, size = [], 0
    for row in cursor:
        check(len(result) < _MAX_ROWS, 'cleanup row limit exceeded')
        values = [_wire(value) for value in row]
        size += len(json.dumps(values, ensure_ascii=False).encode())
        check(size <= _MAX_BYTES, 'cleanup byte limit exceeded')
        result.append(values)
    return result


def _pointer_rows(conn, table, column, ids, *, select='*'):
    rows, size = [], 0
    name, field = _quote_identifier(table), _quote_identifier(column)
    for chunk in _chunks(list(ids)):
        args = ','.join('?' for _ in chunk)
        values = _bounded(conn.execute(f'SELECT {select} FROM main.{name} WHERE {field} IN ({args})', chunk))
        size += len(json.dumps(values, ensure_ascii=False).encode())
        rows.extend(values)
        check(len(rows) <= _MAX_ROWS and size <= _MAX_BYTES, 'cleanup reference limit exceeded')
    return sorted(rows, key=json.dumps)


def _structural_message_reference(conn, table, column):
    columns = _columns(conn, table)
    return (len(columns) in (1, 2) and all(c[2].upper() == 'INTEGER' and c[6] == 0 for c in columns)
            and any(c[5] == 1 for c in columns)
            and all(c[1].lower() == column.lower() or c[5] == 1 for c in columns)
            and table.lower() not in _MESSAGE_POINTERS)


def _ref_evidence(conn, tables, ids, *, extra_owned=(), strict=False):
    retained, evidence, cascade = set(), [], set()
    size = 0
    for table in sorted(tables.values()):
        groups = {}
        for fk in conn.execute(f'PRAGMA main.foreign_key_list({_quote_identifier(table)})'):
            parent = fk[2].lower()
            if parent in {CLOSED, RECEIPT, *_OWNED, *extra_owned} and (strict or parent in tables):
                check(False, 'unsupported reference to cleanup-owned table')
            if parent == 'messages':
                groups.setdefault(fk[0], []).append(tuple(fk))
        for group in groups.values():
            check(len(group) == 1 and (group[0][4] is None or group[0][4].lower() == 'id'),
                  'unsupported canonical message foreign key')
            fk = group[0]
            check(fk[6] in ('NO ACTION', 'RESTRICT', 'CASCADE'), 'unsupported message foreign key delete action')
            if fk[6] == 'CASCADE':
                cascade.add(table.lower())
            column = fk[3]
            references = _pointer_rows(conn, table, column, ids)
            if not references and (not strict or table.lower() == 'kelivo_requests'):
                continue
            # Known memory references and payload-free structural references
            # can retain a redacted parent. Unknown FK semantics fail closed.
            check((table.lower() in _MEMORY_REFS and column.lower() == 'canonical_message_id')
                  or _structural_message_reference(conn, table, column), 'unsupported shared message reference')
            if not references:
                continue
            keys = _pointer_rows(conn, table, column, ids, select=_quote_identifier(column))
            retained.update(integer(key[0], 1) for key in keys)
            item = [table, list(fk), references]
            size += len(json.dumps(item, ensure_ascii=False).encode())
            check(size <= _MAX_BYTES, 'cleanup shared reference budget exceeded')
            evidence.append(item)
    return retained, evidence, tuple(sorted(cascade))


def _unsupported(conn, target, tables, ids):
    for table, column in _UNSUPPORTED.items():
        if _validate_table(conn, table, (column,)) is not None:
            check(conn.execute(f'SELECT 1 FROM main."{table}" WHERE trim("{column}")=? LIMIT 1',
                               (target,)).fetchone() is None, 'unsupported target cleanup dependency')
    for table, columns in (('usage_ledger_continuations', ('source_id', 'target_id')),
                           ('usage_ledger_continuation_creations', ('source_id', 'target_id', 'version_id'))):
        if _validate_table(conn, table, columns) is not None:
            predicate = ' OR '.join(f'trim("{col}")=?' for col in columns)
            check(conn.execute(f'SELECT 1 FROM main."{table}" WHERE {predicate} LIMIT 1',
                               (target,) * len(columns)).fetchone() is None, 'unsupported continuation relationship')
    for table, columns in _MESSAGE_POINTERS.items():
        if table not in tables:
            continue
        declared = {c[1].lower(): c[2].upper() for c in _columns(conn, table)}
        check(all(declared.get(column) == 'INTEGER' for column in columns), 'unsupported message pointer schema')
        for column in columns:
            select = 'session_id' if table == 'api_web_generations' else '1'
            refs = _pointer_rows(conn, table, column, ids, select=select)
            check(not refs or (table == 'api_web_generations' and all(row == [target] for row in refs)),
                  'unsupported cross-session message relationship')


def _message_links(conn, target, ids):
    if not ids:
        return
    paths = ('reply_to', 'canonical_message_id', 'parent_message_id', 'source_message_id', 'reply_message_id')
    ids_text = {str(mid) for mid in ids}
    for raw in _bounded_payloads(conn, 'messages', 'meta', 'text', 65536):
        meta = strictly_load(raw, 65536)
        if meta.get('api_session') == target:
            continue
        for path in paths:
            pointer = meta.get(path)
            check(type(pointer) not in (int, str) or str(pointer) not in ids_text,
                  'unsupported cross-session message metadata reference')


def _owns(conn, target, tables):
    return {table: _bounded(conn.execute(f'SELECT * FROM main."{table}" WHERE "{column}"=? LIMIT ?',
                                       (target, _MAX_ROWS + 1))) if table in tables else []
            for table, column in _OWNED.items()}


def _known_jobs(conn, target, ids, count):
    if not count:
        return
    rows = conn.execute("""SELECT message_id,reply_id,status,ended_at,upstream_unknown
                           FROM main.api_web_generations WHERE session_id=?""", (target,)).fetchall()
    check(len(rows) == count, 'API generation evidence changed')
    for mid, reply, state, end, unknown in rows:
        check(state in TERMINAL and type(unknown) is int and unknown == 0
              and type(end) in (float, int) and math.isfinite(end), 'API generation unsettled or upstream unknown')
        check(mid in ids and (reply is None or reply in ids), 'API job references foreign or missing message')


def _no_external_attachments(meta, raw):
    check('attachments' not in meta or meta['attachments'] == [], 'external attachment cleanup required')
    check(not any('attachment' in key.lower() or key.lower() in (
        'audio', 'audio_url', 'voice_url', 'upload', 'upload_url', 'file_id', 'file_path', 'file_url')
                  for key in meta if key != 'attachments') and '/uploads/' not in raw,
          'external attachment cleanup required')



def _plain_messages(rows, fork):
    origins = []
    for row in rows:
        meta = strictly_load(row[-1].encode(), 65536)
        _no_external_attachments(meta, row[-1])
        check(meta.get('channel') in (None, 'web') and meta.get('provider') in (None, 'api')
              and not set(meta).intersection(('version_id', 'version_key', 'version_copy', 'mcp', 'native_session_id')),
              'unsupported canonical message relationship')
        if 'branch_origin' in meta:
            origin = meta['branch_origin']
            check(isinstance(origin, dict) and set(origin) == {'session_id', 'message_id'}
                  and meta.get('source') == 'web_fork', 'unsupported fork message evidence')
            origins.append((origin['session_id'], integer(origin['message_id'], 1)))
    if origins or fork:
        check(len(fork) == 1 and origins and len({source for source, _ in origins}) == 1
              and [mid for _, mid in origins] == sorted({mid for _, mid in origins}),
              'unsupported fork relationship')
        expected = hashlib.sha256(json.dumps([origins[0][0], origins[-1][1], 'branch']).encode()).hexdigest()
        check(len(fork[0]) == 2 and fork[0][1] == expected, 'unsupported fork receipt')


def _schema_digest(bindings, objects):
    return bindings.context_digest(['gm02i-schema', sorted(objects, key=lambda row: row[1])])


def plan_cleanup(conn, target, bindings):
    objects, tables = _schema_for_cleanup(conn)
    inspect_namespace(conn, target, copied=True, owned=tuple(_OWNED))
    # GM-02H records remain live receipt evidence and are outside plain delete.
    check('gm02h_forks' not in tables or conn.execute(
        'SELECT 1 FROM gm02h_forks WHERE trim(target)=? LIMIT 1', (target,)).fetchone() is None,
        'unsupported canonical fork receipt')
    rows, _ = _rows(conn, target)
    ids = {row[0] for row in rows}
    owned = _owns(conn, target, tables)
    _known_jobs(conn, target, ids, len(owned['api_web_generations']))
    _plain_messages(rows, owned['web_session_forks'])
    inspect_namespace(conn, target, copied=True, owned=tuple(_OWNED), message_ids=ids)
    _unsupported(conn, target, tables, ids)
    _message_links(conn, target, ids)
    retained, evidence, cascade = _ref_evidence(conn, tables, sorted(ids))
    redacted = [(mid, ts, direction, DELETED_KIND, '', _REDACTED) for mid, ts, direction, *_ in rows if mid in retained]
    post = list(objects)
    for table, sql in ((CLOSED, CLOSED_SQL), (RECEIPT, RECEIPT_SQL)):
        if table not in tables:
            post.append(('table', table, table, sql))
    return CleanupPlan(tuple(sorted(ids - retained)), tuple(sorted(retained)),
                       bindings.context_digest(['gm02i-original', rows]),
                       bindings.context_digest(['gm02i-redacted', redacted]),
                       bindings.context_digest(['gm02i-references', evidence]),
                       bindings.context_digest(['gm02i-owned', owned]),
                       bindings.context_digest(['gm02i-context', owned['web_session_context'],
                                                owned['web_context_observations']]),
                       len(owned['api_web_generations']),
                       len(owned['web_session_context']) + len(owned['web_context_observations']),
                       len(owned['web_session_forks']), _schema_digest(bindings, objects),
                       _schema_digest(bindings, post), cascade)


def verify_cleanup(conn, target, plan, bindings):
    objects, tables = _schema_for_cleanup(conn)
    check(_schema_digest(bindings, objects) == plan.closed_schema_digest, 'deletion canonical schema drift')
    inspect_namespace(conn, target, owned=(CLOSED, RECEIPT), message_ids=plan.message_ids)
    _unsupported(conn, target, tables, plan.message_ids)
    _message_links(conn, target, plan.message_ids)
    check(conn.execute('SELECT session_id FROM api_web_closed_sessions WHERE session_id=?', (target,)).fetchall()
          == [(target,)], 'API closed marker missing')
    retained, refs, _ = _ref_evidence(conn, tables, plan.message_ids)
    remaining = _pointer_rows(conn, tables['messages'], 'id', plan.message_ids)
    remaining.sort(key=lambda row: row[0])
    check(retained == set(plan.redacted_ids) and bindings.context_digest(['gm02i-references', refs])
          == plan.references_digest, 'retained message references changed')
    check(bindings.context_digest(['gm02i-redacted', remaining]) == plan.redacted_digest, 'canonical cleanup drift')
    check(conn.execute('PRAGMA main.foreign_key_check').fetchone() is None, 'canonical foreign key integrity failed')


def _authorize_sql(action, table, column, database, trigger, cascade=()):
    if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ) and trigger is None:
        return sqlite3.SQLITE_OK
    if trigger is None and database == 'main':
        name = table.lower() if table else ''
        allowed = (action == sqlite3.SQLITE_INSERT and name in (CLOSED, RECEIPT)
                   or action == sqlite3.SQLITE_DELETE and name in {'messages', *_OWNED, *cascade}
                   or action == sqlite3.SQLITE_UPDATE and name == 'messages' and column in ('kind','text','meta'))
        if allowed:
            return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


@contextmanager
def cleanup_sql(conn, target, plan):
    check(conn.in_transaction and conn.execute('PRAGMA foreign_keys').fetchone() == (1,),
          'canonical cleanup transaction requires foreign keys')
    if _schema(conn, CLOSED) is None:
        conn.execute(CLOSED_SQL)
    if _schema(conn, RECEIPT) is None:
        conn.execute(RECEIPT_SQL)
    present = [table for table in _OWNED if _schema(conn, table) is not None]
    conn.set_authorizer(_authorize_sql)
    try:
        conn.execute('INSERT INTO api_web_closed_sessions VALUES (?)', (target,))
        for table in present:
            conn.execute(f'DELETE FROM main."{table}" WHERE "{_OWNED[table]}"=?', (target,))
        # SQLite compiles CASCADE handlers even though these IDs have no child
        # rows. The locked FK plan proved that every referenced ID is retained.
        conn.set_authorizer(lambda *args: _authorize_sql(*args, cascade=plan.cascade_tables))
        for chunk in _chunks(list(plan.deleted_ids)):
            args = ','.join('?' for _ in chunk)
            conn.execute(f'DELETE FROM messages WHERE id IN ({args})', chunk)
        conn.set_authorizer(_authorize_sql)
        for chunk in _chunks(list(plan.redacted_ids)):
            args = ','.join('?' for _ in chunk)
            conn.execute(f"UPDATE messages SET kind=?,text='',meta=? WHERE id IN ({args})",
                         (DELETED_KIND, _REDACTED, *chunk))
        yield
    finally:
        conn.set_authorizer(None)
