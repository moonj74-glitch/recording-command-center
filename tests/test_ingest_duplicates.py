"""Cross-route duplicate ingestion regressions. Vibe Computer Code."""
from __future__ import annotations

from pathlib import Path

from rcc import cli
from rcc.storage import Store, sha256_file


def test_store_links_duplicates_and_keeps_same_name_distinct_bytes(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    try:
        first_path = tmp_path / "first.wav"
        second_path = tmp_path / "second.wav"
        distinct_path = tmp_path / "distinct.wav"
        first_path.write_bytes(b"same bytes")
        second_path.write_bytes(b"same bytes")
        distinct_path.write_bytes(b"different bytes")
        digest = sha256_file(first_path)

        original = store.add_recording("same.wav", first_path, digest)
        duplicate = store.add_recording("same.wav", second_path, sha256_file(second_path))
        distinct = store.add_recording("same.wav", distinct_path, sha256_file(distinct_path))
        assert original["status"] == "new" and original["duplicate_of"] is None
        assert duplicate["status"] == "duplicate" and duplicate["duplicate_of"] == original["id"]
        assert distinct["status"] == "new" and distinct["duplicate_of"] is None
        assert len({original["path"], duplicate["path"], distinct["path"]}) == 3
        assert first_path.read_bytes() == second_path.read_bytes() == b"same bytes"
        assert distinct_path.read_bytes() == b"different bytes"
    finally:
        store.close()


def test_cli_add_uses_hash_duplicate_detection(tmp_path, monkeypatch):
    store = Store(tmp_path / "db.sqlite")
    first = tmp_path / "one.wav"
    second = tmp_path / "two.wav"
    first.write_bytes(b"CLI identical bytes")
    second.write_bytes(b"CLI identical bytes")
    monkeypatch.setattr(cli, "_store", lambda args: store)
    monkeypatch.setattr(cli.t, "approved", lambda value, exists: Path(value))
    monkeypatch.setattr(cli.t, "probe", lambda path: 1.25)
    try:
        assert cli.main(["add", "--db", "ignored.db", "--audio", str(first)]) == 0
        assert cli.main(["add", "--db", "ignored.db", "--audio", str(second)]) == 0
        records = store.list_recordings()
        assert len(records) == 2
        original = store.get_recording_by_path(str(first))
        duplicate = store.get_recording_by_path(str(second))
        assert original["status"] == "new"
        assert duplicate["status"] == "duplicate"
        assert duplicate["duplicate_of"] == original["id"]
        assert duplicate["duration"] == 1.25
    finally:
        store.close()
