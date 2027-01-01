from contextlib import closing

from audio_fixtures import wav_bytes
from rcc.plaud import file_transcripts
from rcc.storage import Store, sha256_file


def test_unrelated_existing_text_is_not_claimed_as_successfully_filed(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    audio = tmp_path / "note [abc].wav"
    audio.write_bytes(wav_bytes())
    target = out / "note [abc].txt"
    target.write_text("birch", encoding="utf-8")
    with closing(Store(tmp_path / "db")) as db:
        rid = db.add_recording(audio.name, audio, sha256_file(audio))["id"]
        db.replace_segments(rid, [dict(start=0, end=.001, text="cedar")])
        db.set_status(rid, "transcribed")
        listed, problems = file_transcripts(db, tmp_path, out)
        assert target.read_text(encoding="utf-8") == "birch"
        assert problems or any("cedar" in p.read_text(encoding="utf-8")
                               for p in out.glob("*.txt")), listed
