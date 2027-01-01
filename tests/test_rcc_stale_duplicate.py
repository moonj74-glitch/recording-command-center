from contextlib import closing

from audio_fixtures import wav_bytes
from rcc.storage import Store, sha256_file
from rcc.watcher import scan_inbox


def test_only_remaining_copy_is_not_skipped_as_duplicate(tmp_path):
    old = tmp_path / "note.wav"
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    copy = inbox / old.name
    old.write_bytes(wav_bytes(1))
    with closing(Store(tmp_path / "db")) as db:
        db.add_recording(old.name, old, sha256_file(old))
        old.write_bytes(wav_bytes(2))  # outside the watched folder
        copy.write_bytes(wav_bytes(1))

        def model(audio, threads):
            return [dict(start=0, end=.001, text="cedar")]

        scan_inbox(db, inbox)
        errors = []
        assert scan_inbox(db, inbox, model, True, errors=errors) == 1
        rec = db.get_recording_by_path(copy)
        assert errors or rec["status"] != "duplicate", rec
