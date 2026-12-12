"""Opt-in SQLite snapshot on a borrowed, committed ledger connection."""
from contextlib import closing
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
from tempfile import mkdtemp
import time

from .usage_ledger import LedgerError
from .usage_ledger_backup import _schema
from .usage_ledger_preflight import unique_pairs

LOG = logging.getLogger(__name__)
REQUEST_BYTES = 512


def _encode(value):
    # Match the frozen schema/count digest serialization.
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(',', ':')).encode('ascii')


def _digest(value):
    return hashlib.sha256(_encode(value)).hexdigest()


def _trusted_directory(info, uid):
    return (stat.S_ISDIR(info.st_mode) and info.st_uid in {0, uid}
            and (not info.st_mode & 0o022 or info.st_mode & stat.S_ISVTX))


def _private_root(path):
    uid = os.geteuid()
    for directory in (path, *path.parents):
        info = directory.lstat()
        if not _trusted_directory(info, uid):
            raise LedgerError('snapshot_control_directory_invalid')
        if directory == path and (info.st_uid != uid or stat.S_IMODE(info.st_mode) != 0o700):
            raise LedgerError('snapshot_control_directory_invalid')


def _bootstrap_root(path):
    # Pin each verified ancestor so mkdir cannot write through a swapped symlink.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    uid = os.geteuid()
    try:
        parent = os.open(path.anchor, flags)
        try:
            for component in path.parent.parts[1:]:
                if not _trusted_directory(os.fstat(parent), uid):
                    raise LedgerError('snapshot_control_directory_invalid')
                child = os.open(component, flags, dir_fd=parent)
                os.close(parent)
                parent = child
            if not _trusted_directory(os.fstat(parent), uid):
                raise LedgerError('snapshot_control_directory_invalid')
            try:
                os.mkdir(path.name, 0o700, dir_fd=parent)
            except FileExistsError:
                pass
            _private_root(path)
        finally:
            os.close(parent)
    except OSError as exc:
        raise LedgerError('snapshot_control_directory_invalid') from exc


def _request(root):
    try:
        fd = os.open(root / 'request.json', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_uid != os.geteuid() or info.st_nlink != 1):
            raise LedgerError('snapshot_request_permission_invalid')
        data = stream.read(REQUEST_BYTES + 1)
    if len(data) > REQUEST_BYTES:
        raise LedgerError('snapshot_request_invalid')
    value = json.loads(data, object_pairs_hook=unique_pairs)
    if (not isinstance(value, dict) or value.keys() != {'request_id', 'schema_digest', 'user_version'}
            or not isinstance(value['request_id'], str) or not re.fullmatch('[a-f0-9]{32}', value['request_id'])
            or not isinstance(value['schema_digest'], str) or not re.fullmatch('[a-f0-9]{64}', value['schema_digest'])
            or type(value['user_version']) is not int or not 0 <= value['user_version'] <= 2**31 - 1):
        raise LedgerError('snapshot_request_invalid')
    return value


def _sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _check_deadline(deadline):
    if time.monotonic() >= deadline:
        raise LedgerError('snapshot_timeout')


def _validate_destination(conn, request):
    _schema(conn)
    if conn.execute('PRAGMA main.integrity_check').fetchall() != [('ok',)]:
        raise LedgerError('snapshot_integrity_failed')
    if conn.execute('PRAGMA main.foreign_key_check').fetchone() is not None:
        raise LedgerError('snapshot_foreign_key_failed')
    schema = conn.execute(
        'SELECT type,name,tbl_name,sql FROM main.sqlite_schema '
        'ORDER BY type COLLATE BINARY,name COLLATE BINARY,tbl_name COLLATE BINARY'
    ).fetchall()
    schema_digest = _digest(schema)
    if schema_digest != request['schema_digest']:
        raise LedgerError('snapshot_schema_mismatch')
    version = conn.execute('PRAGMA main.user_version').fetchone()[0]
    if version != request['user_version']:
        raise LedgerError('snapshot_user_version_mismatch')
    counts = {}
    for namespace, table, kind, *_ in conn.execute('PRAGMA table_list'):
        if namespace == 'main' and kind == 'table' and not table.startswith('sqlite_'):
            quoted = '"' + table.replace('"', '""') + '"'
            counts[table] = conn.execute(f'SELECT count(*) FROM main.{quoted}').fetchone()[0]
    return {'schema_digest': schema_digest, 'user_version': version, 'integrity': 'ok',
            'foreign_key_violations': 0, 'table_counts_digest': _digest(counts)}


def snapshot_from_connection(source_conn, destination, *, request, deadline):
    """Borrow the source only for backup. The caller owns the private staging directory."""
    if source_conn.in_transaction:
        raise LedgerError('snapshot_source_transaction_active')
    _private_root(destination.parent)
    _check_deadline(deadline)
    sidecars = [str(destination) + suffix for suffix in ('-wal', '-shm', '-journal')]
    if any(map(os.path.lexists, sidecars)):
        raise LedgerError('snapshot_destination_sidecars')
    fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_RDWR, 0o600)
    with os.fdopen(fd, 'rb') as artifact:
        os.fchmod(artifact.fileno(), 0o600)
        def progress(status, _remaining, _total):
            _check_deadline(deadline)
            if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise LedgerError('snapshot_backup_busy')

        with closing(sqlite3.connect(destination, timeout=.1)) as target:
            source_conn.backup(target, pages=64, progress=progress, sleep=0)
            _check_deadline(deadline)
            target.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            evidence = _validate_destination(target, request)
        _check_deadline(deadline)
        if any(map(os.path.lexists, sidecars)):
            raise LedgerError('snapshot_destination_sidecars')
        os.fsync(artifact.fileno())
        digest = hashlib.sha256()
        while block := artifact.read(128 * 1024):
            _check_deadline(deadline)
            digest.update(block)
        return {**evidence, 'sha256': digest.hexdigest(), 'size_bytes': os.fstat(artifact.fileno()).st_size}


class SnapshotHook:
    """A private OS-owner mailbox. Claim directories survive process exit and fence replay."""

    def __init__(self, root):
        self.root = Path(root)
        if not self.root.is_absolute() or '..' in self.root.parts or not self.root.name:
            raise LedgerError('snapshot_control_directory_invalid')
        _bootstrap_root(self.root)

    def after_commit(self, source_conn):
        _private_root(self.root)
        request = _request(self.root)
        if request is None:
            return
        if source_conn.in_transaction:
            raise LedgerError('snapshot_source_transaction_active')
        claim = self.root / request['request_id']
        try:
            claim.mkdir(mode=0o700)
        except FileExistsError:
            return
        _sync_directory(self.root)
        deadline = time.monotonic() + 2
        try:
            pending = Path(mkdtemp(prefix='.staging-', dir=claim))
            try:
                evidence = snapshot_from_connection(source_conn, pending / 'snapshot.sqlite',
                                                    request=request, deadline=deadline)
                fd = os.open(pending / 'evidence.json', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, 'wb') as stream:
                    stream.write(_encode({'request_id': request['request_id'], **evidence}) + b'\n')
                    stream.flush()
                    os.fsync(stream.fileno())
                _sync_directory(pending)
                _check_deadline(deadline)
                pending.rename(claim / 'complete')
            except BaseException:
                shutil.rmtree(pending, ignore_errors=True)
                raise
        except sqlite3.Error as exc:
            LOG.warning('ledger_snapshot_sqlite_failure request=%s code=%s', request['request_id'],
                        getattr(exc, 'sqlite_errorcode', None))
        except LedgerError as exc:
            # LedgerError here is from fixed internal codes only.
            LOG.warning('ledger_snapshot_failed request=%s code=%s', request['request_id'], exc)
        except OSError as exc:
            LOG.warning('ledger_snapshot_filesystem_failure request=%s errno=%s', request['request_id'], exc.errno)
