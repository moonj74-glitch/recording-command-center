import datetime as dt
from contextlib import closing

from audio_fixtures import wav_bytes
from rcc import plaud, watcher
from rcc.storage import Store


def test_unreadable_sound_is_not_reported_as_everything_transcribed(tmp_path, monkeypatch):
    out = tmp_path / "out"
    out.mkdir()
    (tmp_path / "note.wav").write_bytes(wav_bytes())

    def busy(path):
        raise PermissionError("synthetic sharing violation")

    monkeypatch.setattr(watcher, "sha256_file", busy)
    monkeypatch.setattr(plaud, "SETTLE", 0)
    with closing(Store(tmp_path / "db")) as db:
        problems = plaud.one_pass(db, tmp_path, out, dt.datetime(2026, 1, 1),
                                  lambda *_: [], run=lambda *_: '{"recordings":[]}')
        assert not db.list_recordings()
        report = (out / plaud.STATUS).read_text(encoding="utf-8")
        assert "Everything found so far is transcribed." not in report, problems
