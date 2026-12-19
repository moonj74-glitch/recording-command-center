"""Consistent exclusive-create SQLite backup regressions. Vibe Computer Code."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from rcc import cli
from rcc.storage import Store, sha256_file


def test_backup_opens_with_data_and_leaves_original_unchanged(tmp_path):
    source = Store(tmp_path / "original.db")
    audio = tmp_path / "a.wav"
    audio.write_bytes(b"synthetic audio")
    original = source.add_recording(audio.name, audio, sha256_file(audio))
    source.replace_segments(original["id"], [
        {"start": 0.0, "end": 1.0, "text": "backup needle"}])
    source.set_speaker(original["id"], 0, "Jason")
    duplicate_path = tmp_path / "copy.wav"
    duplicate_path.write_bytes(audio.read_bytes())
    duplicate = source.add_recording("copy.wav", duplicate_path, sha256_file(duplicate_path))
    before = source.path.read_bytes()
    destination = tmp_path / "backup.db"
    try:
        assert source.backup(destination) == destination
        assert source.path.read_bytes() == before

        backup = sqlite3.connect(str(destination))
        backup.row_factory = sqlite3.Row
        try:
            assert backup.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert backup.execute("SELECT COUNT(*) FROM recordings").fetchone()[0] == 2
            segment = backup.execute(
                "SELECT text, speaker, speaker_manual FROM segments").fetchone()
            assert tuple(segment) == ("backup needle", "Jason", 1)
            linked = backup.execute(
                "SELECT duplicate_of FROM recordings WHERE id=?", (duplicate["id"],)).fetchone()[0]
            assert linked == original["id"]
            fts = backup.execute(
                "SELECT rowid FROM segments_fts WHERE segments_fts MATCH ?", ('"needle"',)).fetchall()
            assert len(fts) == 1
        finally:
            backup.close()

        extra_path = tmp_path / "later.wav"
        extra_path.write_bytes(b"later source-only recording")
        source.add_recording(extra_path.name, extra_path, sha256_file(extra_path))
        check = sqlite3.connect(str(destination))
        try:
            assert check.execute("SELECT COUNT(*) FROM recordings").fetchone()[0] == 2
        finally:
            check.close()
        assert source.stats()["recordings"] == 3
    finally:
        source.close()


def test_backup_refuses_to_overwrite_any_existing_file(tmp_path):
    source = Store(tmp_path / "original.db")
    destination = tmp_path / "existing.db"
    destination.write_bytes(b"do not overwrite")
    try:
        with pytest.raises(FileExistsError):
            source.backup(destination)
        assert destination.read_bytes() == b"do not overwrite"
        before = source.path.read_bytes()
        with pytest.raises(FileExistsError):
            source.backup(source.path)
        assert source.path.read_bytes() == before
    finally:
        source.close()


def test_backup_cli_creates_snapshot_and_preserves_exclusive_creation(tmp_path, monkeypatch):
    source = Store(tmp_path / "original.db")
    source.add_recording("a.wav", tmp_path / "a.wav", sha256="cli-backup")
    destination = tmp_path / "cli-backup.db"
    monkeypatch.setattr(cli, "_store", lambda args: source)
    monkeypatch.setattr(cli.t, "approved", lambda value, exists: Path(value))
    try:
        assert cli.main(["backup", "--db", "ignored.db", "--out", str(destination)]) == 0
        connection = sqlite3.connect(str(destination))
        try:
            assert connection.execute("SELECT filename FROM recordings").fetchone()[0] == "a.wav"
        finally:
            connection.close()
        before = destination.read_bytes()
        with pytest.raises(FileExistsError):
            cli.main(["backup", "--db", "ignored.db", "--out", str(destination)])
        assert destination.read_bytes() == before
    finally:
        source.close()
