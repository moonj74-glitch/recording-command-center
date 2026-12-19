"""Previous-schema migration regressions. Vibe Computer Code."""
from __future__ import annotations

import sqlite3

from rcc.storage import Store


def test_legacy_speaker_labels_become_manual_and_survive_retranscription(tmp_path):
    path = tmp_path / "legacy.db"
    connection = sqlite3.connect(str(path))
    connection.executescript("""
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
        VALUES (1, 0.0, 1.0, 'legacy words', 'Jason');
    """)
    connection.close()

    store = Store(path)
    try:
        rec = store.get(1)
        assert rec["queue_status"] == "idle" and rec["duplicate_of"] is None
        legacy = store.segments(1)[0]
        assert legacy["speaker"] == "Jason" and legacy["speaker_manual"] == 1
        store.replace_segments(1, [
            {"start": 0.1, "end": 1.1, "text": "new words", "speaker": "Machine"}])
        migrated = store.segments(1)[0]
        assert migrated["text"] == "new words" and migrated["speaker"] == "Jason"
        assert migrated["speaker_manual"] == 1
    finally:
        store.close()
