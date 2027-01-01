"""Prevent two RCC portals from owning one database at the same time.

The lock is released by the OS on process exit, so a crash does not leave a
stale userspace lock file. Lock identity uses the canonical resolved database
path, so path variants (relative parts, "..", symlinks, case) cannot bypass
the single-portal guarantee. On Windows every portal must use the cross-session
Global\\ namespace; if it cannot be created, startup fails closed rather than
mixing Global and session-local Local locks. Author: Vibe Computer Code.
"""
from __future__ import annotations

import hashlib
from contextlib import contextmanager
import os
from pathlib import Path

ERROR_ACCESS_DENIED = 5
ERROR_ALREADY_EXISTS = 183


def _canonical_path(db_path) -> Path:
    """Resolved absolute path; the single source of lock identity."""
    return Path(db_path).resolve()


def mutex_base_name(db_path) -> str:
    """Mutex name base shared by every path variant of one database file."""
    canonical = os.path.normcase(str(_canonical_path(db_path)))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"RCC-Server-{digest}"


def lock_file_path(db_path) -> Path:
    """POSIX lock-file path derived from the canonical resolved DB path."""
    return Path(str(_canonical_path(db_path)) + ".server.lock")


def _create_mutex(name: str):
    """Return (handle, last_error), or NotImplemented on non-Windows hosts."""
    if os.name != "nt":
        return NotImplemented
    import ctypes
    from ctypes import wintypes as w

    dll = ctypes.WinDLL("kernel32", use_last_error=True)
    create = dll.CreateMutexW
    create.argtypes = [w.LPVOID, w.BOOL, w.LPCWSTR]
    create.restype = w.HANDLE
    ctypes.set_last_error(0)
    handle = create(None, False, name)
    return handle, ctypes.get_last_error()


def _close_handle(handle) -> None:
    import ctypes
    from ctypes import wintypes as w

    dll = ctypes.WinDLL("kernel32", use_last_error=True)
    close = dll.CloseHandle
    close.argtypes = [w.HANDLE]
    close.restype = w.BOOL
    close(handle)


@contextmanager
def recording_lock(store, rid):
    """A live importer owns this row until completion or process exit."""
    lock = DatabaseLock(str(store.path.resolve()) + f".job-{rid}")
    try:
        lock.acquire()
    except RuntimeError:
        yield False
        return
    try:
        yield True
    finally:
        lock.release()


class DatabaseLock:
    def __init__(self, db_path):
        self.db_path = _canonical_path(db_path)
        self._base = mutex_base_name(db_path)
        self._name = None  # full namespaced mutex name once acquired (Windows)
        self._handle = None
        self._file = None

    def acquire(self):
        if self._handle is not None or self._file is not None:
            return self
        name = "Global\\" + self._base
        result = _create_mutex(name)
        if result is NotImplemented:
            self._acquire_posix()
        else:
            self._accept_mutex(name, *result)
        return self

    def _accept_mutex(self, name, handle, error):
        import ctypes

        # Every RCC portal uses one namespace. Falling back to Local\ could let
        # a Global\ portal and a Local\ portal own the same DB simultaneously,
        # so access denied is a startup refusal, not a weaker-lock fallback.
        # Vibe Computer Code, 2026-12-18. Live cross-session contention remains
        # DO NOT KNOW on this single-session host.
        if not handle:
            if hasattr(ctypes, "WinError"):
                raise ctypes.WinError(error)
            raise OSError(error, "cannot create global database mutex")
        if error == ERROR_ALREADY_EXISTS:
            _close_handle(handle)
            raise RuntimeError("this database is already open in another RCC server")
        self._name = name
        self._handle = (handle, _close_handle)

    def _acquire_posix(self):
        import fcntl

        # Canonical resolved path: every variant of one database shares one
        # lock file. Live POSIX flock behavior is DO NOT KNOW on Windows.
        self._file = open(lock_file_path(self.db_path), "a+b")
        try:
            fcntl.flock(self._file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self._file.close()
            self._file = None
            raise RuntimeError("this database is already open in another RCC server")

    def release(self):
        if self._handle is not None:
            handle, close = self._handle
            self._handle = None
            close(handle)
        if self._file is not None:
            import fcntl

            handle, self._file = self._file, None
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            finally:
                handle.close()
