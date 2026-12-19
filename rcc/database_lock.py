"""Prevent two RCC portals from owning one database at the same time.

The lock is released by the OS on process exit, so a crash does not leave a
stale userspace lock file. Author: Vibe Computer Code.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path


class DatabaseLock:
    def __init__(self, db_path):
        self.db_path = Path(db_path)
        identity = hashlib.sha256(str(self.db_path.resolve()).encode("utf-8")).hexdigest()
        self._name = f"Local\\RCC-Server-{identity}"
        self._handle = None
        self._file = None

    def acquire(self):
        if self._handle is not None or self._file is not None:
            return self
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes as w

            dll = ctypes.WinDLL("kernel32", use_last_error=True)
            create = dll.CreateMutexW
            create.argtypes = [w.LPVOID, w.BOOL, w.LPCWSTR]
            create.restype = w.HANDLE
            close = dll.CloseHandle
            close.argtypes = [w.HANDLE]
            close.restype = w.BOOL
            ctypes.set_last_error(0)
            handle = create(None, False, self._name)
            error = ctypes.get_last_error()
            if not handle:
                raise ctypes.WinError(error)
            if error == 183:
                close(handle)
                raise RuntimeError("this database is already open in another RCC server")
            self._handle = (handle, close)
            return self

        import fcntl

        lock_path = Path(str(self.db_path) + ".server.lock")
        self._file = open(lock_path, "a+b")
        try:
            fcntl.flock(self._file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self._file.close()
            self._file = None
            raise RuntimeError("this database is already open in another RCC server")
        return self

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
