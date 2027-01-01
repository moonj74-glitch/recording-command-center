"""Synthetic library checks: python -m unittest discover -s tests -p test_rcc_attack2.py

All decoding callbacks are deterministic stand-ins. The empty import shim only
allows the RCC modules to load when the optional local model checkout is absent.
"""
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
import wave
from http.client import HTTPConnection
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

try:
    import transcriber
except ModuleNotFoundError as exc:
    if exc.name != "transcriber":
        raise
    transcriber = ModuleType("transcriber")

from rcc.storage import Store, sha256_file
with patch.dict(sys.modules, {"transcriber": transcriber}):
    from rcc import plaud, watcher
    from rcc.server import make_server
    from rcc.transcription_queue import TranscriptionQueue


def words(text, start=0):
    return {"start": start, "end": start + 0.2, "text": text}


def sound(path, period=40):
    with wave.open(str(path), "wb") as f:
        f.setparams((1, 2, 16000, 0, "NONE", ""))
        f.writeframes((b"\x00\x04" * period + b"\x00\xfc" * period) * (24000 // period))


class LibraryAttack(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.inbox = self.root / "inbox"
        self.inbox.mkdir()
        self.take = self.inbox / "take.wav"
        self.db = self.connect()

    def connect(self, name="library.db"):
        db = Store(self.root / name, timeout=0.05)
        self.addCleanup(db.close)
        return db

    def register(self, name="take.wav"):
        path = self.inbox / name
        sound(path)
        return self.db.add_recording(name, path, sha256_file(path))["id"]

    def finished(self):
        rid = self.register()
        self.db.replace_segments(rid, [words("answer", 2)])
        self.db.set_status(rid, "transcribed")
        return rid

    def scan(self, callback, db=None):
        pending = {}
        for _ in range(2):
            watcher.scan_inbox(db or self.db, self.inbox, transcriber=callback,
                               transcribe=True, pending=pending)

    def portal(self):
        server = make_server(self.db, self.root / "uploads", port=0)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)

        def request(route, payload=None):
            conn = HTTPConnection(*server.server_address, timeout=3)
            try:
                conn.request("GET" if payload is None else "POST", "/api/recordings/" + route,
                             None if payload is None else json.dumps(payload))
                response = conn.getresponse()
                return response.status, response.read()
            finally:
                conn.close()
        return request

    def test_playback_swap(self):
        rid = self.finished()
        get = self.portal()
        self.assertEqual(get(f"{rid}/audio"), (200, self.take.read_bytes()))
        sound(self.take, 20)  # same size, different frequency; no watcher tick yet
        status, body = get(f"{rid}/audio")
        self.assertFalse(status == 200 and body == self.take.read_bytes(),
                         "player returned take B under take A's words")

    def test_filing_race(self):
        self.finished()
        target = self.root / "take.txt"
        publish = plaud.os.link  # the repair writes a new transcript with link, which never replaces a file

        def other_window(src, dst):
            if Path(dst) == target:
                target.write_bytes(b"human correction")
            publish(src, dst)

        with patch.object(plaud.os, "link", other_window):
            plaud.file_transcripts(self.db, self.inbox, self.root)
        self.assertEqual(target.read_bytes(), b"human correction")

    def test_stale_window(self):
        rid = self.finished()
        request = self.portal()
        status, data = request(str(rid))
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["segments"][0]["text"], "answer")
        self.connect().replace_segments(rid, [words("question"), words("answer", 2)])
        request(f"{rid}/speaker", {"index": 0, "speaker": "Respondent"})
        self.assertIsNone(self.db.segments(rid)[0]["speaker"], "answer edit applied to question")

    def test_exact_label(self):
        rid = self.finished()
        self.db.set_speaker(rid, 0, "Respondent")
        self.db.replace_segments(rid, [words("question", 1.6), words("answer", 2)])
        self.assertEqual([s["speaker"] for s in self.db.segments(rid)], [None, "Respondent"])

    def test_surviving_copy(self):
        original, spare = self.register(), self.register("spare.wav")
        self.assertEqual(self.db.get(spare)["duplicate_of"], original)
        sound(self.take, 20)
        self.scan(lambda *_: [words("intact")])
        self.assertEqual(self.db.get(original)["status"], "changed")
        self.scan(lambda *_: [words("intact")])
        self.assertNotEqual(self.db.get(spare)["status"], "duplicate",
                            "sole intact copy still points at a changed original")

    def test_busy_queue(self):
        rid, writer = self.register(), self.connect()
        entered = threading.Event()

        def decode(*_):
            writer.db.execute("BEGIN IMMEDIATE")
            entered.set()
            return [words("done")]

        q = TranscriptionQueue(self.db, decode, 1, threading.Lock())
        q.start()
        self.addCleanup(q.stop)
        try:
            q.enqueue(rid)
            self.assertTrue(entered.wait(2))
            with q._jobs.all_tasks_done:
                self.assertTrue(q._jobs.all_tasks_done.wait_for(
                    lambda: q._jobs.unfinished_tasks == 0, timeout=3))
        finally:
            writer.db.rollback()
        state = self.db.get(rid)["queue_status"]
        if state in ("running", "queued"):
            self.assertTrue(q.enqueue(rid)[1], f"worker idle but {state} prevents retry")

    def test_two_watchers(self):
        rid, second = self.register(), self.connect()
        unrelated = self.root / "empty"
        unrelated.mkdir()

        def decode(*_):
            watcher.watch_inbox(second, unrelated, once=True, transcribe=True, transcriber=lambda *_: [])
            return [words("completed")]

        self.scan(decode)
        self.assertEqual([s["text"] for s in self.db.segments(rid)], ["completed"])

    def test_portal_steals_claim(self):
        rid = self.register()
        started = threading.Event()
        q = TranscriptionQueue(self.connect(), lambda *_: started.set() or [words("second")],
                               1, threading.Lock())
        q.start()
        self.addCleanup(q.stop)
        overlaps = []

        def decode(*_):
            try:
                overlaps.append(q.enqueue(rid)[1] and started.wait(2))
            except RuntimeError:
                overlaps.append(False)
            return [words("first")]

        self.scan(decode)
        self.assertEqual(overlaps, [False], "two workers decoded the same recording concurrently")

    def test_legacy_hash(self):
        sound(self.take)
        conn = sqlite3.connect(self.root / "old.db")
        conn.execute("""CREATE TABLE recordings (id INTEGER PRIMARY KEY, filename TEXT,
            path TEXT UNIQUE, sha256 TEXT, duration REAL, status TEXT, created TEXT)""")
        conn.execute("INSERT INTO recordings VALUES(1,?,?,NULL,NULL,'new','2026-01-01')",
                     (self.take.name, str(self.take)))
        conn.commit()
        conn.close()
        old = self.connect("old.db")
        self.assertTrue(old.init_complete)
        self.scan(lambda *_: [words("first transcript")], old)
        self.assertEqual(old.latest_hash_observation(self.take)["sha256"], sha256_file(self.take))
        self.assertEqual(old.get(1)["status"], "transcribed", "stable baseline never reaches legacy row")

    def test_unfiled_duplicate(self):
        rid = self.register()
        self.register("spare.wav")
        self.take.rename(self.root / "offline.wav")
        self.assertFalse(self.db.segments(rid))
        listed, problems = plaud.file_transcripts(self.db, self.inbox, self.root)
        self.assertTrue(problems, f"missing original, no transcript, no warning: {listed}")
