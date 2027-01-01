"""Interleavings at the new persistence boundaries. Synthetic audio only."""
from contextlib import closing

import pytest

from audio_fixtures import wav_bytes
from rcc import plaud, watcher
from rcc.storage import Store, sha256_file


def test_correction_arrives_at_publication(tmp_path, monkeypatch):
    audio = tmp_path / "take.wav"
    audio.write_bytes(wav_bytes())
    out = tmp_path / "out"
    out.mkdir()
    target = out / "take.txt"
    link = plaud.os.link

    def other_window(src, dst):
        target.write_bytes(b"human correction")
        link(src, dst)

    with closing(Store(tmp_path / "db")) as db:
        rid = db.add_recording(audio.name, audio, sha256_file(audio))["id"]
        db.replace_segments(rid, [dict(start=0, end=.001, text="draft")])
        db.set_status(rid, "transcribed")
        monkeypatch.setattr(plaud.os, "link", other_window)
        listed, problems = plaud.file_transcripts(db, tmp_path, out)
        assert target.read_bytes() == b"human correction"
        assert not listed and problems and not audio.with_suffix(".filed").exists()


def test_same_folder_recovery_respects_live_job(tmp_path):
    (tmp_path / "a.wav").write_bytes(wav_bytes())
    with closing(Store(tmp_path / "db")) as owner, closing(Store(tmp_path / "db")) as other:
        def decode(*_):
            watcher._name_interrupted(other, tmp_path)
            plaud.resume_interrupted(other, tmp_path)
            return [dict(start=0, end=.001, text="kept")]

        watcher.scan_inbox(owner, tmp_path)
        watcher.scan_inbox(owner, tmp_path, decode, True)
        assert other.segments(1)[0]["text"] == "kept"


def test_saved_speaker_wins_over_stale_window_after_reopen(tmp_path):
    with closing(Store(tmp_path / "db")) as db:
        rid = db.add_recording("a.wav", tmp_path / "a.wav")["id"]
        db.replace_segments(rid, [dict(start=0, end=.001, text="kept")])
        revision = db.get(rid)["revision"]
        db.set_speaker(rid, 0, "First", revision=revision)
    with closing(Store(tmp_path / "db")) as reopened:
        with pytest.raises(ValueError, match="changed"):
            reopened.set_speaker(rid, 0, "Second", revision=revision)
        assert reopened.segments(rid)[0]["speaker"] == "First"
