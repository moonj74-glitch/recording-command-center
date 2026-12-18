import pytest

from rcc.storage import Store
from rcc.watcher import scan_inbox


def test_watch_once_registers_and_transcribes(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "rec1.wav").write_bytes(b"RIFF one")
    (inbox / "rec2.mp3").write_bytes(b"ID3 two")
    (inbox / "notes.txt").write_bytes(b"not audio")  # ignored

    fake = lambda p, t: [{"start": 0.0, "end": 1.0, "text": "words"}]
    n = scan_inbox(store, inbox, transcriber=fake, transcribe=True)
    assert n == 2
    recs = {r["filename"]: r for r in store.list_recordings()}
    assert recs["rec1.wav"]["status"] == "transcribed"
    assert recs["rec2.mp3"]["status"] == "transcribed"
    assert len(store.segments(recs["rec1.wav"]["id"])) == 1

    # second pass: nothing new
    assert scan_inbox(store, inbox, transcriber=fake, transcribe=True) == 0

    # same bytes under a new name -> duplicate, not re-transcribed
    (inbox / "rec1-copy.wav").write_bytes(b"RIFF one")
    n = scan_inbox(store, inbox, transcriber=fake, transcribe=True)
    assert n == 1
    recs = {r["filename"]: r for r in store.list_recordings()}
    assert recs["rec1-copy.wav"]["status"] == "duplicate"
    store.close()


def test_watch_without_transcribe_marks_new_only(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "a.wav").write_bytes(b"RIFF")
    assert scan_inbox(store, inbox) == 1
    rec = store.list_recordings()[0]
    assert rec["status"] == "new" and store.segments(rec["id"]) == []
    store.close()
