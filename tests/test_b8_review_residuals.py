"""Regressions for the B8 adversarial-review residual findings. Vibe Computer Code.

DO NOT KNOW items this Windows host cannot probe live:
- Cross-session Windows mutex contention (Global\\ vs Local\\ namespaces) —
  only same-session and simulated-namespace behavior is tested here.
- Live POSIX flock behavior — fcntl is unavailable on Windows; only the
  canonical lock-file path computation is tested.
- A real SQLite build without FTS5 — this host's SQLite has FTS5, so the
  FTS5-less paths are simulated by monkeypatching the capability probe and
  the connection's MATCH behavior.
"""
from __future__ import annotations

import os
import socket
import sqlite3
import threading
import time
from pathlib import Path

import pytest

import rcc.database_lock as dlock
import rcc.storage as storage
from rcc import cli
from rcc.database_lock import DatabaseLock, lock_file_path, mutex_base_name
from rcc.server import make_server
from rcc.storage import Store

LEGACY_SCHEMA = """
CREATE TABLE recordings (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  filename TEXT NOT NULL,
  path TEXT NOT NULL UNIQUE,
  sha256 TEXT,
  duration REAL,
  status TEXT NOT NULL DEFAULT 'new',
  created TEXT NOT NULL
);
CREATE TABLE segments (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  recording_id INTEGER NOT NULL REFERENCES recordings(id),
  start REAL NOT NULL,
  end REAL NOT NULL,
  text TEXT NOT NULL,
  speaker TEXT
);
INSERT INTO recordings (filename, path, status, created)
VALUES ('legacy.wav', 'legacy.wav', 'transcribed', '2026-01-01T00:00:00');
INSERT INTO segments (recording_id, start, end, text, speaker)
VALUES (1, 0.0, 1.0, 'legacy porch words', 'Jason');
"""


def make_legacy_db(path: Path) -> None:
    connection = sqlite3.connect(str(path))
    try:
        connection.executescript(LEGACY_SCHEMA)
        connection.commit()
    finally:
        connection.close()


def hold_write_lock(path: Path):
    """A second connection holding BEGIN IMMEDIATE, as a concurrent writer would."""
    blocker = sqlite3.connect(str(path), check_same_thread=False)
    blocker.execute("BEGIN IMMEDIATE")
    blocker.execute("UPDATE recordings SET filename='writer.wav' WHERE id=1")
    return blocker


# --- Finding 1: initialization busy tolerance -------------------------------


def test_legacy_db_with_held_write_lock_opens_degraded_without_30s_hang(tmp_path):
    path = tmp_path / "legacy.db"
    make_legacy_db(path)
    blocker = hold_write_lock(path)
    started = time.monotonic()
    try:
        store = Store(path, timeout=0.3)
        elapsed = time.monotonic() - started
        try:
            assert elapsed < 5, f"open took {elapsed:.1f}s; expected a short bounded wait"
            assert store.init_complete is False
            assert store.fts5_available is False
            with pytest.raises(RuntimeError, match="initialization is incomplete"):
                store.search("porch")
            with pytest.raises(RuntimeError, match="initialization is incomplete"):
                store.list_recordings()
        finally:
            store.close()  # close stays available on a degraded store
    finally:
        blocker.rollback()
        blocker.close()
    # Once the writer releases, a later open finishes schema + FTS setup.
    reopened = Store(path)
    try:
        assert reopened.init_complete is True
        assert reopened.get(1)["queue_status"] == "idle"
        assert reopened.search("porch")[0]["text"] == "legacy porch words"
    finally:
        reopened.close()


def test_init_retries_until_concurrent_writer_releases(tmp_path):
    path = tmp_path / "legacy.db"
    make_legacy_db(path)
    blocker = hold_write_lock(path)

    def release_soon():
        time.sleep(0.2)
        blocker.rollback()
        blocker.close()

    thread = threading.Thread(target=release_soon)
    thread.start()
    started = time.monotonic()
    try:
        store = Store(path, timeout=5.0)
        elapsed = time.monotonic() - started
    finally:
        thread.join(timeout=5)
    try:
        assert store.init_complete is True
        assert elapsed < 5
        assert store.get(1)["queue_status"] == "idle"
        assert store.search("porch")[0]["text"] == "legacy porch words"
    finally:
        store.close()


def test_fts_only_lock_keeps_store_usable_on_like_fallback(tmp_path):
    """Schema done but FTS blocked past the window: full store, LIKE search."""
    path = tmp_path / "db.sqlite"
    store = Store(path)
    rec = store.add_recording("a.wav", tmp_path / "a.wav")
    store.replace_segments(rec["id"], [{"start": 0, "end": 1, "text": "fts blocked needle"}])
    store.close()
    # Remove the ready marker so opening must rebuild FTS (a write).
    connection = sqlite3.connect(str(path))
    try:
        connection.execute("DELETE FROM rcc_meta WHERE key='fts_rebuilt'")
        connection.commit()
    finally:
        connection.close()
    blocker = hold_write_lock(path)
    try:
        opened = Store(path, timeout=0.3)
        try:
            assert opened.init_complete is True
            assert opened.fts5_available is False
            assert opened.search("needle")[0]["text"] == "fts blocked needle"
            assert opened.stats()["recordings"] == 1
        finally:
            opened.close()
    finally:
        blocker.rollback()
        blocker.close()


def test_genuine_corruption_during_init_is_not_swallowed(tmp_path):
    path = tmp_path / "corrupt.db"
    path.write_bytes(b"this is not a sqlite database" * 10)
    # DatabaseError (parent of OperationalError) propagates; never degraded.
    with pytest.raises(sqlite3.DatabaseError):
        Store(path, timeout=0.3)


def test_non_lock_error_during_schema_is_not_swallowed(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "SCHEMA", "CREATE TABLE broken (")
    with pytest.raises(sqlite3.OperationalError):
        Store(tmp_path / "db.sqlite", timeout=0.3)


# --- Finding 2: FTS capability detection independent of the marker ----------


def test_fts_marker_cannot_bypass_capability_detection(tmp_path, monkeypatch):
    path = tmp_path / "db.sqlite"
    store = Store(path)
    rec = store.add_recording("a.wav", tmp_path / "a.wav")
    store.replace_segments(rec["id"], [{"start": 0, "end": 1, "text": "marker bypass needle"}])
    store.close()
    # Sanity: the ready marker and all four FTS objects exist.
    check = sqlite3.connect(str(path))
    try:
        assert check.execute(
            "SELECT value FROM rcc_meta WHERE key='fts_rebuilt'").fetchone() == ("1",)
        names = {r[0] for r in check.execute(
            "SELECT name FROM sqlite_master WHERE name LIKE 'segments_fts%'")}
        assert {"segments_fts", "segments_fts_insert",
                "segments_fts_delete", "segments_fts_update"} <= names
    finally:
        check.close()
    # Simulate an SQLite build without FTS5: the probe reports unavailable.
    # Detection must still run despite the marker, and search must fail closed
    # to LIKE instead of raising OperationalError on MATCH. A real FTS5-less
    # build cannot be produced on this host: DO NOT KNOW live behavior there.
    monkeypatch.setattr(storage, "_fts5_supported", lambda: False)
    reopened = Store(path)
    try:
        assert reopened.init_complete is True
        assert reopened.fts5_available is False
        assert [h["text"] for h in reopened.search("needle")] == ["marker bypass needle"]
        assert [h["text"] for h in reopened.search('"marker bypass"')] == ["marker bypass needle"]
    finally:
        reopened.close()


class _NoFts5Connection:
    """Delegate everything except MATCH, which fails like an FTS5-less build."""

    def __init__(self, real):
        self._real = real

    def execute(self, sql, parameters=()):
        if "MATCH" in sql.upper():
            raise sqlite3.OperationalError("no such module: fts5")
        return self._real.execute(sql, parameters)

    def __getattr__(self, name):
        return getattr(self._real, name)


def test_search_match_failure_fails_closed_to_like(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    rec = store.add_recording("a.wav", tmp_path / "a.wav")
    store.replace_segments(rec["id"], [{"start": 0, "end": 1, "text": "fail closed needle"}])
    try:
        assert store.fts5_available is True  # this host's SQLite has FTS5
        store.db = _NoFts5Connection(store.db)
        assert [h["text"] for h in store.search("needle")] == ["fail closed needle"]
        assert store.fts5_available is False
        # It stays on the LIKE fallback afterwards.
        assert [h["text"] for h in store.search("needle")] == ["fail closed needle"]
    finally:
        store.close()


# --- Finding 3: DatabaseLock identity and mutex naming -----------------------


def test_lock_identity_is_canonical_across_path_variants(tmp_path, monkeypatch):
    db = tmp_path / "recordings.db"
    db.write_bytes(b"synthetic")
    (tmp_path / "sub").mkdir()
    base = mutex_base_name(db)
    variants = [
        str(db),
        str(db).replace("recordings.db", "." + os.sep + "recordings.db"),
        str(tmp_path / "sub" / ".." / "recordings.db"),
        str(db).replace(os.sep, "/"),
    ]
    if os.name == "nt":
        variants.append(str(db).upper())  # case-insensitive filesystem
    for variant in variants:
        assert mutex_base_name(variant) == base, variant
    monkeypatch.chdir(tmp_path)
    assert mutex_base_name(Path("recordings.db")) == base
    expected_lock_file = Path(str(db.resolve()) + ".server.lock")
    assert lock_file_path(db) == expected_lock_file
    assert lock_file_path(Path("recordings.db")) == expected_lock_file
    assert lock_file_path(Path("sub") / ".." / "recordings.db") == expected_lock_file
    # A different database gets a different identity.
    assert mutex_base_name(tmp_path / "other.db") != base


@pytest.mark.skipif(os.name != "nt", reason="Windows named-mutex behavior")
def test_second_lock_for_same_database_is_refused_even_via_path_variant(tmp_path):
    db = tmp_path / "recordings.db"
    db.write_bytes(b"synthetic")
    first = DatabaseLock(db).acquire()
    try:
        assert first._name is not None and first._name.endswith(first._base)
        # Which namespace is used depends on SeCreateGlobalPrivilege; live
        # cross-session contention is DO NOT KNOW on this single-session host.
        assert first._name.split("\\")[0] in ("Global", "Local")
        variant = str(db).upper() if os.name == "nt" else str(db)
        with pytest.raises(RuntimeError, match="already open"):
            DatabaseLock(variant).acquire()
        other = DatabaseLock(tmp_path / "other.db").acquire()
        other.release()
    finally:
        first.release()
    # After release the same database can be locked again.
    again = DatabaseLock(db).acquire()
    again.release()


def test_global_mutex_falls_back_to_local_only_on_access_denied(tmp_path, monkeypatch):
    calls = []

    def fake_create(name):
        calls.append(name)
        if name.startswith("Global\\"):
            return None, dlock.ERROR_ACCESS_DENIED
        return 12345, 0

    closed = []
    monkeypatch.setattr(dlock, "_create_mutex", fake_create)
    monkeypatch.setattr(dlock, "_close_handle", lambda h: closed.append(h))
    lock = DatabaseLock(tmp_path / "db.sqlite").acquire()
    try:
        assert calls[0].startswith("Global\\")
        assert calls[1].startswith("Local\\")
        assert lock._name == calls[1] and lock._name.startswith("Local\\")
    finally:
        lock.release()
    assert closed == [12345]


def test_global_mutex_success_uses_global_namespace(tmp_path, monkeypatch):
    calls = []

    def fake_create(name):
        calls.append(name)
        return 999, 0

    monkeypatch.setattr(dlock, "_create_mutex", fake_create)
    monkeypatch.setattr(dlock, "_close_handle", lambda h: None)
    lock = DatabaseLock(tmp_path / "db.sqlite").acquire()
    try:
        assert len(calls) == 1
        assert lock._name == "Global\\" + lock._base
    finally:
        lock.release()


def test_existing_mutex_is_refused_and_handle_closed(tmp_path, monkeypatch):
    def fake_create(name):
        return 777, dlock.ERROR_ALREADY_EXISTS

    closed = []
    monkeypatch.setattr(dlock, "_create_mutex", fake_create)
    monkeypatch.setattr(dlock, "_close_handle", lambda h: closed.append(h))
    with pytest.raises(RuntimeError, match="already open"):
        DatabaseLock(tmp_path / "db.sqlite").acquire()
    assert closed == [777]


def test_unexpected_mutex_error_is_raised_not_retried(tmp_path, monkeypatch):
    calls = []

    def fake_create(name):
        calls.append(name)
        return None, 123  # an error that is not access-denied

    monkeypatch.setattr(dlock, "_create_mutex", fake_create)
    with pytest.raises(OSError):
        DatabaseLock(tmp_path / "db.sqlite").acquire()
    assert len(calls) == 1  # no Local\\ retry for unexpected errors


# --- Finding 4: concise CLI refusal for serve lock/bind ----------------------


def test_serve_lock_refusal_is_concise_cli_error(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli.t, "approved",
                        lambda value, exists, folder=False: Path(value))
    db = tmp_path / "recordings.db"
    store = Store(db)
    holder = make_server(store, tmp_path / "up", port=0, transcriber=lambda p, t: [])
    try:
        rc = cli.main(["serve", "--db", str(db), "--port", "0"])
        captured = capsys.readouterr()
        assert rc != 0
        assert "already open" in captured.err
        assert "Traceback" not in captured.out + captured.err
    finally:
        holder.server_close()
        store.close()


def test_serve_bind_refusal_is_concise_cli_error(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli.t, "approved",
                        lambda value, exists, folder=False: Path(value))
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    try:
        rc = cli.main(["serve", "--db", str(tmp_path / "recordings.db"), "--port", str(port)])
        captured = capsys.readouterr()
        assert rc != 0
        assert captured.err.strip().startswith("rcc serve: cannot start:")
        assert "Traceback" not in captured.out + captured.err
    finally:
        listener.close()


def test_cli_refuses_degraded_store_concisely(tmp_path, monkeypatch, capsys):
    path = tmp_path / "legacy.db"
    make_legacy_db(path)
    blocker = hold_write_lock(path)
    monkeypatch.setattr(cli, "_store", lambda args: Store(path, timeout=0.3))
    try:
        rc = cli.main(["stats", "--db", "ignored.db"])
        captured = capsys.readouterr()
        assert rc != 0
        assert "write lock" in captured.err
        assert "Traceback" not in captured.out + captured.err
    finally:
        blocker.rollback()
        blocker.close()
