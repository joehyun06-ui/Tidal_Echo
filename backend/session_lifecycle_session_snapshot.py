"""Authorized, complete metadata snapshots of an explicitly installed config fixture."""

from dataclasses import astuple, dataclass, replace
from pathlib import Path
import sqlite3

from .session_lifecycle_codec import StorageError, check
from .session_lifecycle_command_bindings import ConfigAuthorizationError, ConfigCommandBindings, check_lock_order
from .session_lifecycle_commands import _id
from .session_lifecycle_config_writer import Authority
from .session_lifecycle_coordination import inode
from .session_lifecycle_runtime_store_observation import _store
from .web_session_provider_authority import DELETED_SESSIONS_KEY, WebSessionProviderAuthority, _safe_session_id

MAX_SESSIONS = 512  # The writer also bounds the entire raw JSON to 1 MiB.
SCOPES = frozenset({'api-sessions', 'web-sessions', 'canary-sessions'})


@dataclass(frozen=True)
class SessionMetadataRow:
    id: str
    title: str
    pinned: bool
    provider: str


@dataclass(frozen=True)
class SessionMetadataSnapshot:
    version: int
    scope: str
    principal: str
    auth_context: str
    authority: Authority
    digest: str
    immutable_digest: str
    rows: tuple[SessionMetadataRow, ...]
    stored_active_present: bool
    stored_active: str | None
    derived_active: str
    seal: str

    @property
    def ordered_ids(self):
        return tuple(row.id for row in self.rows)


@dataclass(frozen=True)
class SessionMetadataAccess:
    scope: str
    principal: str
    auth_context: str
    permission: str
    session_id: str | None
    provider: str | None
    command_digest: str | None


def require_access(guard, scope, principal, auth_context, permission, row=None, command_digest=None):
    access = SessionMetadataAccess(scope, principal, auth_context, permission, row.id if row else None,
                                   row.provider if row else None, command_digest)
    if guard(access) is not True:
        raise ConfigAuthorizationError('session metadata authorization denied')


def _history(path, session_ids):
    if path is None:
        return None, {}
    path = Path(path).absolute()
    try:
        source = inode(path.lstat())
        with _store(path) as conn:
            check(conn is not None, 'native provider evidence unavailable')
            conn.execute('SELECT api_session,provider FROM main.codex_sessions LIMIT 0')
            result = {}
            for session_id in session_ids:
                rows = conn.execute('SELECT provider FROM main.codex_sessions WHERE api_session=? LIMIT 2',
                                    (session_id,)).fetchall()
                check(not rows or (len(rows) == 1 and rows[0][0] == 'codex'), 'invalid native provider evidence')
                if rows:
                    result[session_id] = 'codex'
            check(inode(path.lstat()) == source, 'native provider store identity changed')
            return (str(path), source), result
    except (OSError, sqlite3.Error) as exc:
        raise StorageError('native provider evidence unavailable') from exc


def inspect_metadata(config, bindings, native_path, *, active=None, fresh_id=None):
    """Validate current raw rows with the existing authority rules and read-only history."""
    authority = WebSessionProviderAuthority(None)
    raw, tombstones = authority._raw_rows(config), authority._raw_tombstones(config)
    check(len(raw) <= MAX_SESSIONS and len(tombstones) <= MAX_SESSIONS, 'session metadata limit exceeded')
    ids = [_safe_session_id(row.get('id')) for row in raw + tombstones]
    queried = ids if fresh_id is None else [*ids, fresh_id]
    history_source, history = _history(native_path, queried)
    check(fresh_id not in history, 'native session ID conflict')
    check(all('provider' in row or row['id'] in history for row in raw), 'session provider evidence unavailable')
    authority = WebSessionProviderAuthority(None, historical_provider=history.get)
    normalized = authority._prepare_session_rows(raw, active, config)
    rows = tuple(SessionMetadataRow(row['id'], row['title'], row['pinned'], row['provider']) for row in normalized)
    present, stored = 'active_session' in config, config.get('active_session')
    check(stored is None or (type(stored) is str and len(stored) <= 160), 'invalid stored active session')
    if stored and stored.strip():
        _safe_session_id(stored.strip())
    unchanged = [{key: value for key, value in row.items() if key not in ('title', 'pinned')} for row in raw]
    immutable = bindings.context_digest(['gm02f-immutable-v1', unchanged, config.get(DELETED_SESSIONS_KEY),
                                         history_source, history])
    digest = bindings.context_digest(['gm02f-metadata-v1', raw, immutable, present, stored])
    return rows, present, stored, digest, immutable


def snapshot_seal(bindings, snapshot):
    return bindings.context_digest(['gm02f-snapshot-v1', astuple(snapshot)[:-1]])


def read_session_metadata_snapshot(path, *, bindings, metadata_guard, principal, auth_context,
                                   scope='api-sessions', native_path=None):
    check(type(bindings) is ConfigCommandBindings and bindings.enabled is True and callable(metadata_guard),
          'session metadata snapshot disabled')
    check(scope in SCOPES and Path(path).absolute() == bindings.writer.path, 'session metadata scope mismatch')
    _id(principal)
    _id(auth_context)
    check_lock_order()

    def authorize():
        require_access(metadata_guard, scope, principal, auth_context, 'list')

    def authorize_rows(rows):
        for row in rows:
            require_access(metadata_guard, scope, principal, auth_context, 'read', row)

    def inspect(head, config):
        rows, present, stored, digest, immutable = inspect_metadata(config, bindings, native_path)
        authorize_rows(rows)
        selected = (stored or '').strip()
        if selected not in {row.id for row in rows}:
            selected = rows[-1].id if rows else ''
        snapshot = SessionMetadataSnapshot(1, scope, principal, auth_context, head, digest, immutable, rows,
                                           present, stored, selected, '')
        authorize()
        authorize_rows(rows)
        return replace(snapshot, seal=snapshot_seal(bindings, snapshot))

    authorize()  # Do not touch the gate or either store before list authorization.
    return bindings.writer.read_clean(authorize, inspect)
