import os
from pathlib import Path

from rcc.storage import Store, sha256_file
from rcc.watcher import scan_inbox, watch_inbox
import rcc.watcher as watcher_module


def test_watch_once_registers_and_transcribes_after_stable_poll(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "rec1.wav").write_bytes(b"RIFF one")
    (inbox / "rec2.mp3").write_bytes(b"ID3 two")
    (inbox / "notes.txt").write_bytes(b"not audio")  # ignored
    pending = {}

    fake = lambda p, t: [{"start": 0.0, "end": 1.0, "text": "words"}]
    assert scan_inbox(store, inbox, transcriber=fake, transcribe=True, pending=pending) == 0
    assert store.list_recordings() == []  # first sight is never hashed/imported
    assert scan_inbox(store, inbox, transcriber=fake, transcribe=True, pending=pending) == 2
    recs = {r["filename"]: r for r in store.list_recordings()}
    assert recs["rec1.wav"]["status"] == "transcribed"
    assert recs["rec2.mp3"]["status"] == "transcribed"
    assert len(store.segments(recs["rec1.wav"]["id"])) == 1

    assert scan_inbox(store, inbox, transcriber=fake, transcribe=True, pending=pending) == 0

    # Same bytes under a new name -> duplicate after its own stable poll.
    (inbox / "rec1-copy.wav").write_bytes(b"RIFF one")
    assert scan_inbox(store, inbox, transcriber=fake, transcribe=True, pending=pending) == 0
    assert scan_inbox(store, inbox, transcriber=fake, transcribe=True, pending=pending) == 1
    recs = {r["filename"]: r for r in store.list_recordings()}
    assert recs["rec1-copy.wav"]["status"] == "duplicate"
    assert recs["rec1-copy.wav"]["duplicate_of"] == recs["rec1.wav"]["id"]
    store.close()


def test_watch_without_transcribe_marks_new_only_after_two_polls(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "a.wav").write_bytes(b"RIFF")
    pending = {}
    assert scan_inbox(store, inbox, pending=pending) == 0
    assert scan_inbox(store, inbox, pending=pending) == 1
    rec = store.list_recordings()[0]
    assert rec["status"] == "new" and store.segments(rec["id"]) == []
    store.close()


def test_one_bad_file_does_not_stop_other_files(tmp_path, monkeypatch):
    store = Store(tmp_path / "db.sqlite")
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    bad = inbox / "bad.wav"
    good = inbox / "good.wav"
    bad.write_bytes(b"RIFF bad")
    good.write_bytes(b"RIFF good")
    pending = {}
    errors = []
    assert scan_inbox(store, inbox, pending=pending, errors=errors) == 0

    real_hash = watcher_module.sha256_file
    def flaky_hash(path):
        if Path(path) == bad:
            raise OSError("simulated locked/corrupt file")
        return real_hash(path)

    monkeypatch.setattr(watcher_module, "sha256_file", flaky_hash)
    assert scan_inbox(store, inbox, pending=pending, errors=errors) == 1
    assert [r["filename"] for r in store.list_recordings()] == ["good.wav"]
    assert len(errors) == 1 and errors[0]["path"] == str(bad)

    # The next poll still processes the good file and isolates the bad one.
    assert scan_inbox(store, inbox, pending=pending, errors=errors) == 0
    assert len(errors) == 2
    assert len(store.list_recordings()) == 1
    store.close()


def test_transcribe_failure_is_isolated_and_not_blindly_retried(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "a.wav").write_bytes(b"RIFF a")
    (inbox / "b.wav").write_bytes(b"RIFF b")
    pending = {}
    errors = []
    calls = []

    def fake(path, threads):
        calls.append(Path(path).name)
        if Path(path).name == "a.wav":
            raise RuntimeError("synthetic transcription failure")
        return [{"start": 0.0, "end": 1.0, "text": "ok"}]

    scan_inbox(store, inbox, pending=pending, errors=errors)
    assert scan_inbox(store, inbox, transcriber=fake, transcribe=True,
                      pending=pending, errors=errors) == 2
    recs = {r["filename"]: r for r in store.list_recordings()}
    assert recs["a.wav"]["status"] == "error"
    assert recs["b.wav"]["status"] == "transcribed"
    assert len(errors) == 1 and errors[0]["stage"] == "transcribe"

    scan_inbox(store, inbox, transcriber=fake, transcribe=True,
               pending=pending, errors=errors)
    assert calls.count("a.wav") == 1  # no automatic retry
    assert calls.count("b.wav") == 1
    store.close()


def test_changed_bytes_preserve_original_hash_segments_and_history(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    audio = inbox / "a.wav"
    audio.write_bytes(b"RIFF original")
    pending = {}
    scan_inbox(store, inbox, pending=pending)
    scan_inbox(store, inbox, pending=pending)
    rec = store.list_recordings()[0]
    original_hash = rec["sha256"]
    store.replace_segments(rec["id"], [{"start": 0, "end": 1, "text": "original words"}])
    store.set_speaker(rec["id"], 0, "Jason")
    store.set_status(rec["id"], "transcribed")

    audio.write_bytes(b"RIFF changed bytes")
    stat = audio.stat()
    os.utime(audio, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    scan_inbox(store, inbox, pending=pending)  # observe new size/mtime
    scan_inbox(store, inbox, pending=pending)  # stable, then hash and compare

    changed = store.get(rec["id"])
    assert changed["status"] == "changed"
    assert changed["sha256"] == original_hash
    assert store.segments(rec["id"])[0]["text"] == "original words"
    assert store.segments(rec["id"])[0]["speaker"] == "Jason"
    history = store.hash_history(rec["id"])
    assert [h["kind"] for h in history] == ["imported", "changed"]
    assert history[-1]["previous_sha256"] == original_hash
    assert history[-1]["sha256"] == sha256_file(audio)

    scan_inbox(store, inbox, pending=pending)
    assert len(store.hash_history(rec["id"])) == 2  # no duplicate event every poll
    store.close()


def test_changed_status_survives_history_write_failure(tmp_path, monkeypatch):
    store = Store(tmp_path / "db.sqlite")
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    audio = inbox / "a.wav"
    audio.write_bytes(b"RIFF original")
    pending = {}
    errors = []
    scan_inbox(store, inbox, pending=pending, errors=errors)
    scan_inbox(store, inbox, pending=pending, errors=errors)
    rec = store.list_recordings()[0]
    store.set_status(rec["id"], "transcribed")

    real_observe = store.add_hash_observation
    def fail_changed(*args, **kwargs):
        if kwargs.get("kind") == "changed":
            raise OSError("synthetic history write failure")
        return real_observe(*args, **kwargs)

    audio.write_bytes(b"RIFF changed")
    stat = audio.stat()
    os.utime(audio, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    monkeypatch.setattr(store, "add_hash_observation", fail_changed)
    scan_inbox(store, inbox, pending=pending, errors=errors)
    scan_inbox(store, inbox, pending=pending, errors=errors)
    assert store.get(rec["id"])["status"] == "changed"
    assert store.get(rec["id"])["sha256"] == rec["sha256"]

    monkeypatch.setattr(store, "add_hash_observation", real_observe)
    scan_inbox(store, inbox, pending=pending, errors=errors)
    history = store.hash_history(rec["id"])
    assert [h["kind"] for h in history] == ["imported", "changed"]
    store.close()


def test_once_takes_second_stability_pass(tmp_path, monkeypatch):
    store = Store(tmp_path / "db.sqlite")
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "a.wav").write_bytes(b"RIFF")
    sleeps = []
    monkeypatch.setattr(watcher_module.time, "sleep", sleeps.append)
    assert watch_inbox(store, inbox, once=True, interval=30) == 1
    assert sleeps == [30.0]
    assert len(store.list_recordings()) == 1
    store.close()
