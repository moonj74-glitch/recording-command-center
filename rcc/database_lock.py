"""Prevent two RCC portals from owning one database at the same time.

The lock is released by the OS on process exit, so a crash does not leave a
stale userspace lock file. Lock identity uses the canonical resolved database
path, so path variants (relative parts, "..", symlinks, case) cannot bypass
the single-portal guarantee. On Windows the mutex is created in the
cross-session Global\\ namespace when the process may create global objects,
falling back to the session-local Local\\ namespace only when access is
denied. Author: Vibe Computer Code.
"""
from __future__ import annotations

import hashlib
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
    """Create a named Windows mutex; return (handle, last_error). Vibe Computer Code."""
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
        if os.name == "nt":
            self._acquire_windows()
        else:
            self._acquire_posix()
        return self

    def _acquire_windows(self):
        import ctypes

        # Global\ is visible across sessions, so portals in different sessions
        # still contend. Creating global objects requires the
        # SeCreateGlobalPrivilege right; only when access is denied do we fall
        # back to the session-local Local\ namespace, which still guarantees
        # one portal per session. Limitation (documented): a process that must
        # use Local\ and one that uses Global\ do not see each other; in
        # practice every RCC portal runs as the same user in one session.
        # Live cross-session behavior is DO NOT KNOW on a single-session host.
        handle = None
        error = 0
        namespace = None
        for prefix, may_fall_back in (("Global\\", True), ("Local\\", False)):
            handle, error = _create_mutex(prefix + self._base)
            if handle:
                namespace = prefix
                break
            if error != ERROR_ACCESS_DENIED or not may_fall_back:
                raise ctypes.WinError(error)
        if error == ERROR_ALREADY_EXISTS:
            _close_handle(handle)
            raise RuntimeError("this database is already open in another RCC server")
        self._name = namespace + self._base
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
