from contextlib import closing
from pathlib import Path

import pytest

from audio_fixtures import wav_bytes
from rcc import cli, transcribe
from rcc.storage import Store


def test_interrupted_add_run_is_not_indistinguishable_from_plain_add(tmp_path, monkeypatch):
    audio = tmp_path / "note.wav"
    audio.write_bytes(wav_bytes())
    db = tmp_path / "db"

    def stop(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli.t, "approved", lambda raw, **kw: Path(raw))
    monkeypatch.setattr(cli.t, "probe", lambda path: .0015)
    monkeypatch.setattr(transcribe, "model_ready", lambda: True)
    monkeypatch.setattr(transcribe, "transcribe_file", stop)
    with pytest.raises(KeyboardInterrupt):
        cli.main(["add", "--db", str(db), "--audio", str(audio), "--run"])
    with closing(Store(db)) as reopened:
        rec = reopened.get_recording_by_path(audio)
        assert (rec["status"], rec["queue_status"]) != ("new", "idle")
