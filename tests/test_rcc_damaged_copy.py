from pathlib import Path

from audio_fixtures import wav_bytes
from rcc.plaud import fetch


def test_truncated_local_copy_does_not_silently_block_complete_download(tmp_path):
    rec = dict(id="abc", made="2026-12-25 10-00-00", name="note")
    path = tmp_path / "note [abc].wav"
    path.write_bytes(wav_bytes()[:12])

    def download(*args):
        Path(args[-1]).write_bytes(wav_bytes())

    try:
        fetched = fetch(rec, tmp_path, run=download)
    except (RuntimeError, ValueError):
        return  # explicit warning is also acceptable
    assert fetched is not None and fetched.read_bytes() == wav_bytes()
