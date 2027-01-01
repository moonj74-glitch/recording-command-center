"""Installation review: local SQLite, synthetic audio and a canned Plaud listing."""
import datetime as dt
import json
import sqlite3
import unittest
from contextlib import closing

import pytest

from rcc import plaud
from rcc.storage import Store, sha256_file
import test_rcc_attack2 as fixtures
from test_rcc_attack2 import sound, words


def test_swapped_take_not_published(tmp_path):
    path = tmp_path / "take.wav"
    out = tmp_path / "Dropbox"
    out.mkdir()
    with closing(Store(tmp_path / "db")) as db:
        sound(path)
        rid = db.add_recording(path.name, path, sha256_file(path))["id"]
        db.replace_segments(rid, [words("tin rocket")])
        db.set_status(rid, "transcribed")
        sound(path, 20)  # replaced after the last stable poll, before filing
        listed, problems = plaud.file_transcripts(db, tmp_path, out)
        assert not (out / "take.txt").exists(), (listed, problems)


def test_retimed_reply_keeps_its_speaker(tmp_path):
    with closing(Store(tmp_path / "db")) as db:
        rid = db.add_recording("take.wav", tmp_path / "take.wav")["id"]
        db.replace_segments(rid, [words("green", 2)])
        db.set_speaker(rid, 0, "Guest")
        try:
            db.replace_segments(rid, [words("which color", 1.6), words("green", 2.02)])
        except ValueError:
            pass  # refusing an ambiguous transfer and keeping the prior edit is safe
        assert [(s["text"], s["speaker"]) for s in db.segments(rid) if s["speaker"]] == [
            ("green", "Guest")]


def test_repeated_cursor_cannot_stall_every_pass():
    calls = []

    def stuck(*args):
        calls.append(args)
        if len(calls) > 5:
            pytest.fail("still fetching the identical page; no recording can reach filing")
        return json.dumps({"recordings": [{"file_id": "abc", "name": "Tin",
                                           "created_at_ms": 1800000000000}],
                           "next_cursor": "same-page"})

    with pytest.raises(RuntimeError):
        plaud.list_recordings(dt.datetime(2026, 1, 1), stuck)


class UpgradeWindow(unittest.TestCase):
    setUp = fixtures.LibraryAttack.setUp
    connect = fixtures.LibraryAttack.connect
    portal = fixtures.LibraryAttack.portal

    def test_pre_upgrade_tab_cannot_erase_new_edit(self):
        # main's schema had no revision; its open tabs send only index and speaker.
        path = self.root / "old.db"
        with closing(sqlite3.connect(path)) as old:
            old.executescript("""
                CREATE TABLE recordings (id INTEGER PRIMARY KEY, filename TEXT,
                    path TEXT UNIQUE, sha256 TEXT, duration REAL, status TEXT, created TEXT);
                INSERT INTO recordings VALUES (1,'take.wav','take.wav',NULL,3,'transcribed','2026');
                CREATE TABLE segments (id INTEGER PRIMARY KEY, recording_id INTEGER,
                    start REAL, end REAL, text TEXT, speaker TEXT, speaker_manual INTEGER);
                INSERT INTO segments VALUES (1,1,0,1,'tin rocket',NULL,0);
            """)
        self.db = self.connect("old.db")
        request = self.portal()
        self.db.set_speaker(1, 0, "Corrected", revision=self.db.get(1)["revision"])
        request("1/speaker", {"index": 0, "speaker": "Stale"})
        self.assertEqual(self.db.segments(1)[0]["speaker"], "Corrected")
