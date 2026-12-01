"""Bounded canonical planning, cleanup and verification for whole API groups."""

from dataclasses import dataclass
import hashlib
import json
import sqlite3

from .api_provider_dispatch_attempts import SCHEMA as ATTEMPT_SQL, TABLE as ATTEMPTS
from .api_provider_response_evidence import SCHEMA as RESPONSE_SQL, TABLE as RESPONSES
from .api_web_generation_admission import RECEIPT_SQL as ADMISSION_SQL, TABLE as ADMISSION_RECEIPTS
from .channel_store import CORE_V1_TABLE_DDL
from .session_lifecycle_api_delete_plan import (
    CLOSED, CLOSED_SQL, _MAX_BYTES, _MAX_ROWS, _MEMORY_REFS, _MESSAGE_POINTERS, _OWNED, _REDACTED,
    _UNSUPPORTED, _bounded, _columns, _no_external_attachments, _pointer_rows, _ref_evidence,
    _schema_digest, _schema_for_cleanup, _structural_message_reference,
)
from .session_lifecycle_api_fork import _RECEIPT_SQL as BRANCH_SQL, _rows, _schema
from .session_lifecycle_api_namespace import _REFERENCES, _bounded_payloads, _validate_table
from .session_lifecycle_api_versions import FORK_SQL, PROOF_SQL as CREATE_PROOF_SQL, PROOF_TABLE as CREATE_PROOF
from .session_lifecycle_codec import MAX_PAYLOAD, check, integer, sha256, strictly_load
from .session_lifecycle_fence import GENERATION, OPERATIONS, SCHEMA as FENCE_SCHEMA, _snapshot
from .session_lifecycle_storage import _decode_binding
from .session_lifecycle_version_selection import EDGES, SELECTION, _canonical_reads, _jobs, _message_evidence, _schemas
from .web_session_delete import DELETED_KIND, _chunks, _quote_identifier

PROOF = 'gm02l_group_deletions'
PROOF_SQL = ('CREATE TABLE gm02l_group_deletions (request_id TEXT PRIMARY KEY, root TEXT NOT NULL UNIQUE, '
             'evidence TEXT NOT NULL, seal TEXT NOT NULL)')
OWNED = {**_OWNED, CREATE_PROOF: 'target', EDGES: 'root_id', SELECTION: 'root_id'}
REFERENCES = {
    **_REFERENCES,
    **{table: (column,) for table, column in _UNSUPPORTED.items()},
    CREATE_PROOF: ('target',),
    'usage_ledger_continuations': ('source_id', 'target_id'),
    'usage_ledger_continuation_creations': ('source_id', 'target_id', 'version_id'),
}
POINTERS = {**_MESSAGE_POINTERS, 'kelivo_requests': ('user_message_id', 'assistant_message_id')}
# The fixture lane admits reviewed bookkeeping schemas and simple structural FKs.
# Tables with unreviewed ownership semantics are rejected even when empty.
KNOWN_TABLES = (set(REFERENCES) | set(POINTERS) | _MEMORY_REFS | set(CORE_V1_TABLE_DDL) |
                {PROOF, ADMISSION_RECEIPTS, ATTEMPTS, RESPONSES, GENERATION, OPERATIONS, 'messages', 'sqlite_sequence', 'schema_migrations',
                 'push_subscriptions', 'gm02c_head', 'gm02c_intent', 'gm02b_lifecycle_meta',
                 'codex_generation_schema', 'web_mcp_settings', 'web_mcp_credentials',
                 'web_mcp_oauth_flows', 'web_mcp_codex_threads', 'usage_ledger_meta',
                 'usage_ledger_settings', 'usage_ledger_sequence', 'usage_ledger_removed',
                 'usage_ledger_runs', 'usage_ledger_storage', 'kelivo_rate_limits'})


@dataclass(frozen=True)
class GroupCleanupPlan:
    member_messages: tuple[tuple[str, tuple[int, ...]], ...]
    deleted_ids: tuple[int, ...]
    redacted_ids: tuple[int, ...]
    content_digest: str
    redacted_digest: str
    references_digest: str
    owned_digest: str
    owned_counts: tuple[tuple[str, int], ...]
    external_branch_digest: str
    final_schema_digest: str
    cascade_tables: tuple[str, ...]

    @property
    def message_ids(self):
        return tuple(sorted((*self.deleted_ids, *self.redacted_ids)))


def _schema_state(conn):
    objects, tables = _schema_for_cleanup(conn, extra_owned=(*OWNED, PROOF), reviewed_triggers=FENCE_SCHEMA)
    _, absent, _ = _schemas(conn)
    for table in sorted(set(tables) - KNOWN_TABLES):
        name = tables[table]
        fks = conn.execute(f'PRAGMA main.foreign_key_list({_quote_identifier(name)})').fetchall()
        check(len(fks) == 1 and fks[0][2].lower() == 'messages'
              and _structural_message_reference(conn, name, fks[0][3]), 'unsupported canonical cleanup schema')
    for table, sql in ((PROOF, PROOF_SQL), (CREATE_PROOF, CREATE_PROOF_SQL),
                       ('web_session_forks', FORK_SQL), ('gm02h_forks', BRANCH_SQL),
                       (ADMISSION_RECEIPTS, ADMISSION_SQL), (ATTEMPTS, ATTEMPT_SQL), (RESPONSES, RESPONSE_SQL)):
        check(_schema(conn, table) in (None, sql), 'invalid group cleanup receipt schema')
    return objects, tables, absent


def _group_rows(conn, table, column, group):
    marks = ','.join('?' for _ in group)
    return _bounded(conn.execute(f'SELECT * FROM main."{table}" WHERE "{column}" COLLATE BINARY IN ({marks}) '
                                 'LIMIT ?', (*group, _MAX_ROWS + 1)))


def _stores(conn, group, ids, tables, *, after):
    marks = ','.join('?' for _ in group)
    group_set = set(group)
    for table, columns in REFERENCES.items():
        blob = 'binding' if table == 'gm02b_lifecycle_state' else None
        if _validate_table(conn, table, columns, blob=blob) is None:
            continue
        terms = ' OR '.join(f"""typeof("{col}")<>'text' OR length("{col}") NOT BETWEEN 1 AND 160
                               OR trim("{col}") COLLATE BINARY IN ({marks})""" for col in columns)
        params = group * len(columns)
        if (not after and table in OWNED) or (after and table == CLOSED):
            # Exact owned rows are separately validated, counted and removed or checked.
            terms = f'({terms}) AND "{columns[0]}" COLLATE BINARY NOT IN ({marks})'
            params += group
        check(conn.execute(f'SELECT 1 FROM main."{table}" WHERE {terms} LIMIT 1', params).fetchone() is None,
              f'unsupported group cleanup reference in {table}')
        if blob:
            for value in _bounded_payloads(conn, table, blob, 'blob', MAX_PAYLOAD):
                marker = _decode_binding(value)
                check(not group_set.intersection((marker.authority.root, marker.authority.selected))
                      and not ids.intersection(marker.message_refs), 'unsupported lifecycle reference')
    if _validate_table(conn, OPERATIONS, (), blob='snapshot') is not None:
        for value in _bounded_payloads(conn, OPERATIONS, 'snapshot', 'blob', MAX_PAYLOAD):
            marker = _snapshot(value)
            binding = marker.binding
            check(not group_set.intersection((marker.conversation_id, binding.authority.root,
                                               binding.authority.selected))
                  and not ids.intersection(binding.message_refs), 'unsupported lifecycle fence reference')
    for table, columns in POINTERS.items():
        if table not in tables:
            continue
        declared = {column[1].lower(): column[2].upper() for column in _columns(conn, table)}
        check(all(declared.get(column) == 'INTEGER' for column in columns), 'unsupported message pointer schema')
        owned_id = OWNED.get(table) if not after else None
        for column in columns:
            refs = _pointer_rows(conn, table, column, sorted(ids), select=owned_id or '1')
            check(not refs or (owned_id and all(row[0] in group_set for row in refs)),
                  f'unsupported group message pointer in {table}')


def _history_metadata(conn, group, ids, independent, bindings, *, after):
    group_ids = set(group)
    id_values = {str(mid) for mid in ids}
    origin_refs = {}

    def check_references(meta):
        pending = [(meta, False)]
        while pending:
            value, pointer = pending.pop()
            if type(value) is dict:
                for name, child in value.items():
                    token = name.lower().replace('_', '')
                    is_pointer = ('message' in token or token in ('mid', 'pointkey', 'promptkey', 'versionkey', 'replyto')
                                  or token.endswith(('ref', 'refs', 'pointer')))
                    pending.append((child, pointer or is_pointer))
            elif type(value) is list:
                pending.extend((child, pointer) for child in value)
            elif type(value) in (str, int):
                check(type(value) is not str or value.strip() not in group_ids,
                      'unsupported group message metadata reference')
                check(not pointer or str(value).strip() not in id_values, 'unsupported group message metadata pointer')

    for raw in _bounded_payloads(conn, 'messages', 'meta', 'text', 65536):
        meta = strictly_load(raw, 65536)
        check(type(meta) is dict, 'invalid canonical message metadata')
        sid, alias = meta.get('api_session'), meta.get('session_id')
        check(all(value is None or type(value) is str for value in (sid, alias))
              and (not sid or not alias or sid == alias), 'ambiguous group message ownership')
        owned = sid in group_ids
        if owned:
            check(not after, 'unintegrated group message ingress')
            _no_external_attachments(meta, raw.decode())
            check(meta.get('channel') in (None, 'web') and meta.get('provider') in (None, 'api')
                  and not any(key.lower().startswith(('native', 'mcp', 'g3', 'ledger', 'usage_ledger', 'external'))
                              for key in meta), 'unsupported group external message relationship')
            check(all(meta.get(key) in (None, *group) for key in ('root_id', 'version_id')),
                  'foreign group message metadata')
        origin = meta.get('branch_origin')
        if owned and sid == group[0]:
            check(origin is None and not {'version_key', 'version_copy'}.intersection(meta),
                  'unsupported independent root or version metadata')
        if origin is not None:
            check(type(origin) is dict and set(origin) == {'session_id', 'message_id'}
                  and type(origin['session_id']) is str, 'unsupported message origin shape')
            source, point = origin['session_id'], integer(origin['message_id'], 1)
            if not owned and source in group_ids:
                check(sid in independent and meta.get('source') == 'web_fork'
                      and not {'version_copy', 'version_key', 'version_id'}.intersection(meta),
                      'unproven independent branch reference')
                origin_refs.setdefault(sid, []).append((source, point))
                meta = dict(meta)
                del meta['branch_origin']
        if not owned:
            check_references(meta)

    for sid, origins in origin_refs.items():
        roots = {source for source, _ in origins}
        points = [point for _, point in origins]
        check(len(roots) == 1 and len(points) == len(set(points)), 'ambiguous independent branch provenance')
        source = next(iter(roots))
        h_row = conn.execute('SELECT evidence,seal FROM gm02h_forks WHERE target=?', (sid,)).fetchone() \
            if _schema(conn, 'gm02h_forks') else None
        if h_row:
            check(type(h_row[0]) is str and len(h_row[0]) <= 4096, 'invalid independent branch receipt')
            evidence = strictly_load(h_row[0].encode(), 4096)
            check(type(evidence) is dict and (evidence.get('source'), evidence.get('target'), evidence.get('mode'))
                  == (source, sid, 'branch') and sha256(h_row[1]) ==
                  bindings.context_digest(['gm02h-effect-v1', evidence]), 'unproven independent branch receipt')
        else:
            fingerprint = hashlib.sha256(json.dumps([source, max(points), 'branch']).encode()).hexdigest()
            check(_schema(conn, 'web_session_forks') == FORK_SQL and conn.execute(
                  'SELECT fingerprint FROM web_session_forks WHERE target=?', (sid,)
                  ).fetchone() == (fingerprint,), 'unproven independent branch fingerprint')
    return bindings.context_digest(['gm02l-independent-branches', sorted(
        (sid, sorted(origins)) for sid, origins in origin_refs.items())])


def _creation_evidence(owned, edges, bindings):
    fingerprints = {edge.version_id: hashlib.sha256(json.dumps(
        [edge.parent_id, edge.message_id, edge.mode]).encode()).hexdigest() for edge in edges}
    check(dict(owned['web_session_forks']) == fingerprints, 'group fork fingerprint evidence changed')
    by_target = {edge.version_id: edge for edge in edges}
    for rid, target, raw, seal in owned[CREATE_PROOF]:
        check(type(raw) is str and len(raw) <= 4096, 'invalid version creation proof')
        evidence = strictly_load(raw.encode(), 4096)
        edge = by_target.get(target)
        check(edge is not None and type(evidence) is dict
              and evidence.get('status') == 'canonical_committed' and evidence.get('request_id') == rid
              and evidence.get('edge') == vars(edge) and evidence.get('fork_fingerprint') == fingerprints[target]
              and sha256(seal) == bindings.context_digest(['gm02k-effect', evidence]),
              'invalid version creation proof')


def plan_group_cleanup(conn, group, edges, independent, bindings):
    with _canonical_reads(conn):
        objects, tables, absent = _schema_state(conn)
        edge_map = {edge.version_id: edge for edge in edges}
        _, owners = _message_evidence(conn, group, edge_map, bindings)
        _jobs(conn, group, absent, owners)
        content = {}
        count, size = 0, 0
        for sid in group:
            rows, used = _rows(conn, sid)
            count += len(rows)
            size += used
            check(count <= _MAX_ROWS and size <= _MAX_BYTES, 'group history exceeds cleanup bounds')
            content[sid] = rows
        ids = set(owners)
        check(ids == {row[0] for rows in content.values() for row in rows}, 'unsupported group content scope')
        branch_digest = _history_metadata(conn, group, ids, independent, bindings, after=False)
        _stores(conn, group, ids, tables, after=False)
        owned = {table: _group_rows(conn, table, column, group) if table in tables else []
                 for table, column in OWNED.items()}
        # Canonical SQL row order is not part of the authorization or cleanup contract.
        for rows in owned.values():
            rows.sort(key=json.dumps)
        _creation_evidence(owned, edges, bindings)
        retained, refs, cascade = _ref_evidence(conn, tables, sorted(ids), extra_owned=(*OWNED, PROOF), strict=True)
        redacted = sorted((mid, ts, direction, DELETED_KIND, '', _REDACTED)
                          for rows in content.values() for mid, ts, direction, *_ in rows if mid in retained)
        post = [*objects, *(('table', table, table, ddl) for table, ddl in ((CLOSED, CLOSED_SQL), (PROOF, PROOF_SQL))
                            if table not in tables)]
        return GroupCleanupPlan(
            tuple((sid, tuple(row[0] for row in content[sid])) for sid in group),
            tuple(sorted(ids - retained)), tuple(sorted(retained)),
            bindings.context_digest(['gm02l-content', content]),
            bindings.context_digest(['gm02l-redacted', redacted]),
            bindings.context_digest(['gm02l-references', refs]),
            bindings.context_digest(['gm02l-owned', owned]),
            tuple((table, len(rows)) for table, rows in owned.items()),
            branch_digest, _schema_digest(bindings, post), cascade,
        )


def verify_group_cleanup(conn, group, independent, plan, bindings):
    with _canonical_reads(conn):
        objects, tables, _ = _schema_state(conn)
        check(_schema_digest(bindings, objects) == plan.final_schema_digest, 'group cleanup schema drift')
        ids = plan.message_ids
        check(sorted(_group_rows(conn, CLOSED, 'session_id', group)) == [[sid] for sid in sorted(group)],
              'group API closed markers changed')
        _stores(conn, group, set(ids), tables, after=True)
        check(_history_metadata(conn, group, set(ids), independent, bindings, after=True) ==
              plan.external_branch_digest, 'independent branch provenance changed')
        kept, refs, _ = _ref_evidence(conn, tables, ids, extra_owned=(*OWNED, PROOF), strict=True)
        remaining = sorted(_pointer_rows(conn, tables['messages'], 'id', ids), key=lambda row: row[0])
        check(kept == set(plan.redacted_ids) and bindings.context_digest(['gm02l-references', refs]) ==
              plan.references_digest and bindings.context_digest(['gm02l-redacted', remaining]) ==
              plan.redacted_digest, 'group retained message evidence changed')
        check(conn.execute('PRAGMA main.foreign_key_check').fetchone() is None,
              'canonical group foreign key integrity failed')


def _authorize_sql(action, table, column, database, trigger, cascade=()):
    if trigger is not None and trigger not in FENCE_SCHEMA:
        return sqlite3.SQLITE_DENY
    if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ):
        return sqlite3.SQLITE_OK
    name = table.lower() if table else ''
    if database == 'main':
        if action == sqlite3.SQLITE_UPDATE and (name, column) == (GENERATION, 'value') and trigger is not None:
            return sqlite3.SQLITE_OK
        if trigger is None and (
            action == sqlite3.SQLITE_INSERT and name in (CLOSED, PROOF)
            or action == sqlite3.SQLITE_DELETE and name in {'messages', *OWNED, *cascade}
            or action == sqlite3.SQLITE_UPDATE and name == 'messages' and column in ('kind', 'text', 'meta')
        ):
            return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def apply_group_cleanup(conn, group, plan, proof, fault):
    check(conn.in_transaction and conn.execute('PRAGMA foreign_keys').fetchone() == (1,),
          'group cleanup transaction requires foreign keys')
    for table, sql in ((CLOSED, CLOSED_SQL), (PROOF, PROOF_SQL)):
        if _schema(conn, table) is None:
            conn.execute(sql)
    present = [(table, column) for table, column in OWNED.items() if _schema(conn, table) is not None]
    marks = ','.join('?' for _ in group)
    deleted_ids, redacted_ids = set(plan.deleted_ids), set(plan.redacted_ids)
    conn.set_authorizer(_authorize_sql)
    try:
        conn.executemany('INSERT INTO api_web_closed_sessions (session_id) VALUES (?)', ((sid,) for sid in group))
        fault('after_group_closed_markers')
        for table, column in present:
            conn.execute(f'DELETE FROM main."{table}" WHERE "{column}" COLLATE BINARY IN ({marks})', group)
        for _, member_ids in plan.member_messages:
            deleted = sorted(deleted_ids.intersection(member_ids))
            redacted = sorted(redacted_ids.intersection(member_ids))
            # Restrict cascade handlers to schemas inspected under the same write lock.
            conn.set_authorizer(lambda *args: _authorize_sql(*args, cascade=plan.cascade_tables))
            for chunk in _chunks(deleted):
                args = ','.join('?' for _ in chunk)
                conn.execute(f'DELETE FROM messages WHERE id IN ({args})', chunk)
            conn.set_authorizer(_authorize_sql)
            for chunk in _chunks(redacted):
                args = ','.join('?' for _ in chunk)
                conn.execute(f"UPDATE messages SET kind=?,text='',meta=? WHERE id IN ({args})",
                             (DELETED_KIND, _REDACTED, *chunk))
            fault('after_group_member_cleanup')
        conn.execute(f'INSERT INTO main.{PROOF} VALUES (?,?,?,?)', proof)
    finally:
        conn.set_authorizer(None)
