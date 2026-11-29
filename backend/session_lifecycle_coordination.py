"""Explicit, local POSIX fixture coordination for opted-in writers."""

from contextlib import contextmanager
from contextvars import ContextVar
import math
import os
from pathlib import Path
import stat
from time import monotonic, sleep

from .session_lifecycle_codec import StorageError, check

try:
    import fcntl
except ImportError:
    fcntl = None

_GATE = ContextVar('gm02c_gate', default=None)
_SQLITE = ContextVar('gm02c_repository_sqlite', default=False)


def private_file(info):
    check(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
          and info.st_mode & 0o077 == 0 and info.st_nlink == 1, 'private regular file required')


def inode(info):
    return info.st_dev, info.st_ino


@contextmanager
def repository_transaction(*, reject_nested=False):
    """Order marker for repository-owned transactions, including ungated repositories."""
    check(not reject_nested or not _SQLITE.get(), 'nested lifecycle transaction')
    token = _SQLITE.set(True)
    try:
        yield
    finally:
        _SQLITE.reset(token)


class CommonConfigGate:
    """One never-replaced lock inode per explicitly supplied private fixture directory."""

    all_writers_integrated = False
    production_supported = False
    namespace = '.gm02c-config.lock'

    def __init__(self, directory, *, enabled=False, timeout=2.0):
        check(type(timeout) in (int, float) and math.isfinite(timeout) and 0 <= timeout <= 30,
              'invalid gate timeout')
        self.directory = Path(directory).absolute()
        self.path = self.directory / self.namespace
        self.enabled = enabled
        self.timeout = timeout

    def _check(self):
        check(self.enabled is True, 'common config gate disabled')
        check(fcntl is not None and os.name == 'posix', 'common config gate unavailable')
        check(not _SQLITE.get() and _GATE.get() is None, 'reverse or nested config gate acquisition')
        try:
            info = self.directory.lstat()
            check(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
                  and info.st_mode & 0o077 == 0, 'private fixture directory required')
        except OSError as exc:
            raise StorageError('fixture directory unavailable') from exc

    def install_fixture(self):
        self._check()
        try:
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            # Validate the existing lock without replacing it.
            with self.hold():
                return
        with os.fdopen(fd, 'wb') as handle:
            os.fsync(handle.fileno())
        self.sync_directory()

    def sync_directory(self):
        fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    @contextmanager
    def hold(self):
        self._check()
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError as exc:
            raise StorageError('gate lock unavailable') from exc
        try:
            locked = os.fstat(fd)
            private_file(locked)
            end = monotonic() + self.timeout
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    remaining = end - monotonic()
                    check(remaining > 0, 'config gate acquisition timed out')
                    sleep(min(remaining, 0.01))
            current = self.path.lstat()
            private_file(current)
            check(inode(current) == inode(locked), 'gate lock identity changed')
            token = _GATE.set(self)
            try:
                yield inode(locked)
            finally:
                _GATE.reset(token)
        finally:
            os.close(fd)
