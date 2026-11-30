"""Explicit fixture-only selection of a completed, published API version group."""

from contextlib import contextmanager
from dataclasses import astuple, dataclass, replace
import hmac
import math
import os
from pathlib import Path
import sqlite3
from _thread import RLock

from .api_web_generation import TERMINAL
from .session_lifecycle_api_namespace import _META_LIMIT, _META_TOTAL, _MESSAGE_LIMIT
from .session_lifecycle_codec import StorageError, check, integer, strictly_load
from .session_lifecycle_command_bindings import ConfigCommandBindings, check_lock_order
from .session_lifecycle_commands import ConfigMutationCommand, _id, canonical_parameters
from .session_lifecycle_config_writer import Authority, _json
from .session_lifecycle_coordination import inode, private_file
from .session_lifecycle_fence import SCHEMA as FENCE_SCHEMA, _schema as fence_generation
from .session_lifecycle_session_snapshot import SessionMetadataRow, inspect_metadata, require_access
from .web_session_provider_authority import WebSessionProviderAuthority, WebSessionProviderAuthorityError

ACTION = 'version.selection.api.v1'
POLICY = 'gm02j-api-version-selection-v1'
MAX_GROUP = 128
MAX_JOBS = 5000
EDGES = 'web_message_versions'
SELECTION = 'web_version_selections'
EDGE_FIELDS = ('version_id', 'root_id', 'parent_id', 'mode', 'message_id', 'point_key', 'prompt_key')
VERSION_DDL = {
    EDGES: ('CREATE TABLE web_message_versions (version_id TEXT PRIMARY KEY, root_id TEXT NOT NULL, '
            'parent_id TEXT NOT NULL, mode TEXT NOT NULL, message_id INTEGER NOT NULL, '
            'point_key INTEGER NOT NULL, prompt_key INTEGER NOT NULL)'),
    SELECTION: 'CREATE TABLE web_version_selections (root_id TEXT PRIMARY KEY, version_id TEXT NOT NULL)',
}
BLOCKING_NAMESPACES = {
    'api_web_closed_sessions': 'session_id',
    'web_mcp_actions': 'session_id',
    'web_mcp_codex_actions': 'session_id',
    'web_mcp_chat_settings': 'session_id',
    'generation_jobs': 'api_session',
    'codex_generation_jobs': 'api_session',
    'codex_sessions': 'api_session',
}
OBSERVED_COLUMNS = {
    'messages': {'id': 'INTEGER', 'direction': 'TEXT', 'kind': 'TEXT', 'meta': 'TEXT'},
    'api_web_generations': {'message_id': 'INTEGER', 'session_id': 'TEXT', 'status': 'TEXT',
                            'ended_at': 'REAL', 'upstream_unknown': 'INTEGER', 'reply_id': 'INTEGER'},
    **{table: {column: 'TEXT'} for table, column in BLOCKING_NAMESPACES.items()},
}


@dataclass(frozen=True)
class VersionEdge:
    version_id: str
    root_id: str
    parent_id: str
    mode: str
    message_id: int
    point_key: int
    prompt_key: int


@dataclass(frozen=True)
class ApiVersionSelectionSnapshot:
    version: int
    principal: str
    auth_context: str
    authority: Authority
    metadata_digest: str
    database: tuple[str, tuple[int, int]]
    root: str
    target: str
    stored_selection: str | None
    group: tuple[str, ...]
    edges: tuple[VersionEdge, ...]
    graph_digest: str
    selection_digest: str
    schema_digest: str
    absent_optional_tables: tuple[str, ...]
    canonical_evidence_digest: str
    seal: str = ''


@dataclass(frozen=True)
class ApiVersionSelection:
    snapshot: ApiVersionSelectionSnapshot
    command: ConfigMutationCommand
    bindings: ConfigCommandBindings
    guard: object
    canonical_path: Path
    session_lock: RLock
    recover: bool = False


@dataclass(frozen=True)
class ApiVersionSelectionReceipt:
    request_id: str
    state: str
    command_digest: str
    principal_digest: str
    root: str
    requested_selection: str
    previous_selection: str | None
    resulting_selection: str | None
    original_generation: int
    committed_generation: int | None
    graph_digest: str
    selection_digest: str
    runtime_selection_confirmed: bool = False


def _path(value):
    check(isinstance(value, (str, Path)), 'explicit absolute canonical path required')
    path = Path(value)
    check(path.is_absolute() and path == Path(os.path.abspath(path)), 'explicit absolute canonical path required')
    return path


def _dependencies(bindings, guard, relay_db, session_lock):
    check(type(bindings) is ConfigCommandBindings and bindings.enabled is True and callable(guard)
          and isinstance(session_lock, RLock), 'explicit version-selection dependencies required')
    path = _path(relay_db)
    check(path == bindings.writer.canonical, 'canonical selection path mismatch')
    check_lock_order()
    return path


def _authorize(guard, principal, context, root, target, group=(), command_digest=None):
    def require(permission, sid=None):
        row = None if sid is None else SessionMetadataRow(sid, '', False, 'api')
        require_access(guard, 'api-version-selection', principal, context, permission, row, command_digest)

    require('select')
    require('root-read', root)
    require('root-selection-write', root)
    require('target-read', target)
    require('target-use', target)
    for sid in group:
        require('group-read', sid)
        require('group-metadata-read', sid)


def _seal(bindings, snapshot):
    return bindings.context_digest([POLICY, astuple(snapshot)[:-1]])


def selection_command_body(snapshot):
    return dict(root=snapshot.root, version_id=snapshot.target, group=list(snapshot.group),
                graph_digest=snapshot.graph_digest, stored_selection=snapshot.stored_selection,
                selection_digest=snapshot.selection_digest, metadata_digest=snapshot.metadata_digest,
                database=[snapshot.database[0], list(snapshot.database[1])], snapshot=snapshot.seal)


def _placeholders(values):
    return ','.join('?' for _ in values)


def _schemas(conn, *, allow_missing_versions=False):
    schemas = []
    absent = []
    for table in (*VERSION_DDL, *OBSERVED_COLUMNS):
        objects = conn.execute('SELECT type,name,sql FROM main.sqlite_schema WHERE tbl_name=? COLLATE NOCASE '
                               'ORDER BY type,name LIMIT 33', (table,)).fetchall()
        definition = next((sql for kind, _, sql in objects if kind == 'table'), None)
        if definition is None:
            check(not objects and table != 'messages' and (allow_missing_versions or table not in VERSION_DDL),
                  'required canonical version table unavailable or invalid')
            absent.append(table)
            continue
        check(len(objects) <= 32 and type(definition) is str and
              definition.lstrip().upper().startswith('CREATE TABLE '), 'invalid version evidence schema')
        if table in VERSION_DDL:
            compact = ''.join(definition.casefold().split())
            check(compact == ''.join(VERSION_DDL[table].casefold().split()), 'invalid version table schema')
        else:
            columns = {col[1].lower(): (col[2].upper(), col[6]) for col in
                       conn.execute(f'PRAGMA main.table_xinfo("{table}")')}
            check(all(columns.get(name) == (affinity, 0) for name, affinity in OBSERVED_COLUMNS[table].items()),
                  'invalid version evidence schema')
        for kind, name, sql in objects:
            if table == SELECTION and kind == 'trigger':
                check(FENCE_SCHEMA.get(name) == sql and name.startswith('gm02b2_fence_web_version_selections_'),
                      'unexpected selection trigger')
        schemas.append((table, objects))
    check(len(set(absent).intersection(VERSION_DDL)) != 1, 'partial version schema')
    # If a B-2 fixture is installed, validate all of its tables and triggers, and
    # bind its generation alongside the shared config coordinator generation.
    return schemas, tuple(absent), fence_generation(conn, allow_absent=True)


def _graph(conn, root, target, *, allow_empty=False):
    columns = ','.join(EDGE_FIELDS)
    raw = conn.execute(f'SELECT {columns} FROM main.{EDGES} WHERE trim(root_id)=? '
                       'ORDER BY version_id LIMIT ?', (root, MAX_GROUP)).fetchall()
    check(len(raw) < MAX_GROUP and (raw or allow_empty), 'published version group unavailable or too large')
    edges = {}
    for sid, owner, parent, mode, mid, point, prompt in raw:
        check(_id(owner) == root and _id(sid) != root and sid not in edges and
              mode in ('edit', 'regenerate'), 'invalid version edge')
        edges[sid] = VersionEdge(sid, owner, _id(parent), mode, integer(mid, 1), integer(point, 1),
                                 integer(prompt, 1))
    group = (root, *edges)
    check(target in group, 'selection target is outside the version group')
    markers = _placeholders(group)
    conflict = conn.execute(f"""SELECT 1 FROM main.{EDGES} WHERE
        trim(version_id)=? OR ((trim(parent_id) IN ({markers}) OR trim(version_id) IN ({markers}))
                               AND root_id<>?) LIMIT 1""", (root, *group, *group, root)).fetchone()
    check(conflict is None, 'cross-root or root-as-version edge')
    for edge in edges.values():
        visited = {edge.version_id}
        parent = edge.parent_id
        while parent != root:
            check(parent in edges and parent not in visited, 'missing version parent or cycle')
            visited.add(parent)
            parent = edges[parent].parent_id
    selections = conn.execute(f"""SELECT root_id,version_id FROM main.{SELECTION}
        WHERE trim(root_id)=? OR trim(root_id) IN ({markers})
                             OR trim(version_id) IN ({markers}) LIMIT 2""", (root, *group, *group)).fetchall()
    check(not selections or (len(selections) == 1 and selections[0][0] == root and selections[0][1] in group),
          'invalid stored version selection')
    return group, edges, selections[0][1] if selections else None


def _version_keys(histories, edges):
    """Resolve UI version keys from already observed canonical metadata."""
    first = {}
    for sid, rows in histories.items():
        for mid, (direction, meta) in rows.items():
            if not meta.get('version_copy'):
                first.setdefault((sid, direction), mid)

    def key(sid, mid):
        direction, meta = histories[sid][mid]
        if 'version_key' in meta:
            return integer(meta['version_key'], 1)
        edge = edges.get(sid)
        if edge is not None and first.get((sid, direction)) == mid:
            if direction == 'in':
                return edge.prompt_key if edge.mode == 'regenerate' else edge.point_key
            if edge.mode == 'regenerate':
                return edge.point_key
        return mid

    return key


def historical_version_usage(meta):
    api = meta.get('api')
    return (meta.get('version_usage') or (api.get('usage') if type(api) is dict else None)
            or meta.get('usage'))


def _message_evidence(conn, group, edges, bindings):
    # Scan bounded metadata only, without reading message text. Ambiguous aliases
    # or unreadable metadata could hide relevant state and fail closed.
    histories = {sid: {} for sid in group}
    total = 0
    sql = """SELECT id,direction,kind,CASE WHEN typeof(meta)='text'
             AND length(CAST(meta AS BLOB)) BETWEEN 1 AND ? THEN CAST(meta AS BLOB) END
             FROM main.messages ORDER BY id LIMIT ?"""
    for count, (mid, direction, kind, raw) in enumerate(conn.execute(sql, (_META_LIMIT, _MESSAGE_LIMIT + 1)), 1):
        check(raw is not None and count <= _MESSAGE_LIMIT, 'version message metadata outside inspection bounds')
        total += len(raw)
        check(total <= _META_TOTAL, 'version message metadata outside inspection bounds')
        meta = strictly_load(raw, _META_LIMIT)
        check(type(meta) is dict, 'invalid version message metadata')
        sid, alias = meta.get('api_session'), meta.get('session_id')
        check(all(value is None or type(value) is str for value in (sid, alias)),
              'invalid version message session evidence')
        if sid in histories or alias in histories:
            check(sid in histories and alias in (None, '', sid), 'ambiguous version message session')
            if kind in ('user', 'voice', 'reply'):
                check(direction in ('in', 'out'), 'invalid version message direction')
                histories[sid][integer(mid, 1)] = (direction, meta)
    key = _version_keys(histories, edges)
    for sid, edge in edges.items():
        parent = histories[edge.parent_id]
        point = parent.get(edge.message_id)
        check(point is not None and point[0] == ('in' if edge.mode == 'edit' else 'out'),
              'version point message unavailable')
        prompt = next((mid for mid in reversed(parent) if mid <= edge.message_id and parent[mid][0] == 'in'), None)
        check(prompt is not None and key(edge.parent_id, edge.message_id) == edge.point_key
              and key(edge.parent_id, prompt) == edge.prompt_key, 'version point or prompt key mismatch')
        actual = []
        for _, meta in histories[sid].values():
            origin = meta.get('branch_origin')
            if origin is None and 'version_copy' not in meta:
                continue
            check(type(origin) is dict and origin.get('session_id') == edge.parent_id,
                  'invalid version copy provenance')
            original = integer(origin.get('message_id'), 1)
            check(original in parent and meta.get('version_copy') is True
                  and integer(meta.get('version_key'), 1) == key(edge.parent_id, original),
                  'version copy requires annotation or repair')
            usage = historical_version_usage(parent[original][1])
            if type(usage) is dict:
                check(meta.get('version_usage') == usage, 'version copy usage evidence missing')
            actual.append(original)
        boundary = edge.message_id if edge.mode == 'edit' else prompt
        check(actual == [mid for mid in parent if mid < boundary], 'version copy prefix unavailable')
    # Nested dictionaries can contain arbitrary JSON. Use ordered rows so numeric
    # message IDs stay JSON values, with no text or metadata in the public result.
    evidence = bindings.context_digest([(sid, list(rows.items())) for sid, rows in histories.items()])
    owners = {mid: sid for sid, rows in histories.items() for mid in rows}
    return evidence, owners


def _jobs(conn, group, absent, owners):
    args = _placeholders(group)
    for table, column in BLOCKING_NAMESPACES.items():
        if table not in absent:
            check(conn.execute(f'SELECT 1 FROM main."{table}" WHERE trim("{column}") IN ({args}) LIMIT 1',
                               group).fetchone() is None, 'closed member or unsupported group task/tool state')
    if 'api_web_generations' in absent:
        return []
    jobs = conn.execute(f"""SELECT message_id,session_id,status,ended_at,upstream_unknown,reply_id
        FROM main.api_web_generations WHERE trim(session_id) IN ({args}) ORDER BY message_id LIMIT ?""",
                        (*group, MAX_JOBS + 1)).fetchall()
    check(len(jobs) <= MAX_JOBS, 'too many group jobs')
    for mid, sid, status, ended, unknown, reply in jobs:
        check(sid in group and status in TERMINAL and type(unknown) is int and unknown == 0
              and type(ended) in (int, float) and math.isfinite(ended) and ended > 0, 'group API job is unsettled')
        check(owners.get(integer(mid, 1)) == sid and (reply is None or owners.get(integer(reply, 1)) == sid),
              'ambiguous group API job message binding')
    # A wrong session label must not hide a job whose message belongs to this group.
    mismatch = conn.execute(f"""SELECT 1 FROM main.api_web_generations j
        JOIN main.messages m ON m.id=j.message_id OR m.id=j.reply_id
        WHERE json_extract(m.meta,'$.api_session') IN ({args})
        AND j.session_id NOT IN ({args}) LIMIT 1""", (*group, *group)).fetchone()
    check(mismatch is None, 'ambiguous group API job message binding')
    return jobs


@contextmanager
def _canonical_reads(conn):
    remaining = 5000

    def budget():
        nonlocal remaining
        remaining -= 1
        return remaining <= 0

    conn.set_progress_handler(budget, 1000)
    try:
        yield
    except (sqlite3.Error, OSError, WebSessionProviderAuthorityError) as exc:
        raise StorageError('version selection evidence unavailable') from exc
    finally:
        conn.set_progress_handler(None, 0)


def _observe(conn, head, config, bindings, guard, path, principal, context, root, target, command_digest=None):
    with _canonical_reads(conn):
        info = path.lstat()
        private_file(info)
        database = (str(path), inode(info))
        schemas, absent, writer_generation = _schemas(conn)
        group, edges, stored = _graph(conn, root, target)
        _authorize(guard, principal, context, root, target, group, command_digest)
        rows, _, _, metadata, _ = inspect_metadata(config, bindings, None)
        published = {row.id: row.provider for row in rows}
        check(all(published.get(sid) == 'api' for sid in group), 'version group requires published API sessions')
        messages, owners = _message_evidence(conn, group, edges, bindings)
        jobs = _jobs(conn, group, absent, owners)
        graph = bindings.context_digest([root, group, [astuple(edge) for edge in edges.values()]])
        snapshot = ApiVersionSelectionSnapshot(
            1, principal, context, head, metadata, database, root, target, stored, group, tuple(edges.values()),
            graph, bindings.context_digest([root, stored]), bindings.context_digest([schemas, absent]), absent,
            bindings.context_digest([jobs, messages, writer_generation]),
        )
        _authorize(guard, principal, context, root, target, group, command_digest)
        return replace(snapshot, seal=_seal(bindings, snapshot))


def read_api_version_selection_snapshot(root, target, *, relay_db, bindings, guard, principal,
                                        auth_context, session_lock):
    path = _dependencies(bindings, guard, relay_db, session_lock)
    for value in (root, target, principal, auth_context):
        _id(value)

    def authorize():
        _authorize(guard, principal, auth_context, root, target)

    authorize()
    with session_lock:
        return bindings.writer.read_clean(
            authorize, lambda head, cfg, conn: _observe(conn, head, cfg, bindings, guard, path,
                                                       principal, auth_context, root, target), with_connection=True)


@dataclass(frozen=True)
class CanonicalSelectionEffect:
    """Closed SQL effect consumed by the existing coordinator, never a generic plugin."""

    path: Path
    selection: ApiVersionSelection

    @property
    def bindings(self):
        return self.selection.bindings

    @property
    def command(self):
        return self.selection.command

    @property
    def snapshot(self):
        return self.selection.snapshot

    @property
    def recover(self):
        return self.selection.recover

    @property
    def principal_digest(self):
        return self.bindings.context_digest(['gm02j-principal', self.command.principal])

    @property
    def committed_generation(self):
        return self.snapshot.authority.generation + int(self.snapshot.stored_selection != self.snapshot.target)

    @property
    def attestation(self):
        snap = self.snapshot
        return _json(dict(version=1, principal_digest=self.principal_digest, snapshot=snap.seal, root=snap.root,
                          requested=snap.target, previous=snap.stored_selection, resulting=snap.target,
                          graph_digest=snap.graph_digest, selection_digest=snap.selection_digest))

    def receipt_seal(self, encoded, generation):
        return _json({'sql_receipt_seal': self.bindings.context_digest([POLICY, encoded, generation, 'committed'])})

    def authorize(self):
        cmd, snap = self.command, self.snapshot
        self.bindings.authorize(cmd)
        _authorize(self.selection.guard, cmd.principal, cmd.auth_context, snap.root, snap.target,
                   snap.group, cmd.command_digest)

    def apply(self, conn, head, config):
        snap, cmd = self.snapshot, self.command
        check(_observe(conn, head, config, self.bindings, self.selection.guard, self.path, cmd.principal,
                       cmd.auth_context, snap.root, snap.target, cmd.command_digest) == snap,
              'stale version selection snapshot')
        if snap.stored_selection is None:
            conn.execute('INSERT INTO main.web_version_selections (root_id,version_id) VALUES (?,?)',
                         (snap.root, snap.target))
        elif snap.stored_selection != snap.target:
            changed = conn.execute('UPDATE main.web_version_selections SET version_id=? '
                                   'WHERE root_id=? AND version_id=?',
                                   (snap.target, snap.root, snap.stored_selection)).rowcount
            check(changed == 1, 'stale stored version selection')

    def checked_request(self):
        """Validate the sealed command even if called directly through the coordinator."""
        snap, cmd = self.snapshot, self.command
        check(type(self.recover) is bool and type(snap) is ApiVersionSelectionSnapshot and
              type(cmd) is ConfigMutationCommand, 'explicit version-selection dependencies required')
        check(snap.version == 1 and hmac.compare_digest(snap.seal, _seal(self.bindings, snap)),
              'invalid version selection snapshot seal')
        check((cmd.action, cmd.target, cmd.provider, cmd.validation_policy, cmd.principal, cmd.auth_context,
               cmd.expected, cmd.fallback_digest) ==
              (ACTION, snap.root, 'api', POLICY, snap.principal, snap.auth_context, snap.authority,
               self.bindings.context_digest(None)) and
              cmd.parameters == canonical_parameters(selection_command_body(snap)),
              'version selection command mismatch')
        return replace(cmd.write_request(), attestation=self.attestation)


def select_api_version(authority, root, body, relay_db, selection):
    check(type(selection) is ApiVersionSelection and type(authority) is WebSessionProviderAuthority
          and type(selection.snapshot) is ApiVersionSelectionSnapshot, 'explicit version-selection dependencies required')
    path = _dependencies(selection.bindings, selection.guard, relay_db, selection.session_lock)
    snap = selection.snapshot
    check(path == _path(selection.canonical_path) and (str(path) == snap.database[0])
          and type(body) is dict and set(body) == {'version_id'} and body['version_id'] == snap.target
          and root == snap.root, 'version selection scope mismatch')
    configured = getattr(authority.legacy, 'RELAY_DB', None)
    config = getattr(authority.legacy, 'LOOP_CONFIG', None)
    check(authority._historical_provider is None and
          (configured is None or path == _path(configured)) and
          isinstance(config, (str, Path)) and Path(config).absolute() == selection.bindings.writer.path,
          'version authority binding unavailable')
    effect = CanonicalSelectionEffect(path, selection)
    effect.checked_request()
    effect.authorize()
    with selection.session_lock:
        receipt = selection.bindings.writer.mutate_canonical(effect, fault=selection.bindings._fault)
    cmd = selection.command
    return ApiVersionSelectionReceipt(receipt.request_id, receipt.state, cmd.command_digest, effect.principal_digest,
                                      root, snap.target, snap.stored_selection,
                                      snap.target if receipt.generation is not None else None,
                                      snap.authority.generation, receipt.generation, snap.graph_digest,
                                      snap.selection_digest)
