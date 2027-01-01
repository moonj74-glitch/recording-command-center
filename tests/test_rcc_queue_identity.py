from contextlib import closing
from threading import Lock

from audio_fixtures import wav_bytes
from rcc.storage import Store, sha256_file
from rcc.transcription_queue import TranscriptionQueue


def test_queued_job_cannot_replace_words_with_another_recording(tmp_path):
    path = tmp_path / "note.wav"
    path.write_bytes(wav_bytes(1))
    with closing(Store(tmp_path / "db")) as db:
        rid = db.add_recording(path.name, path, sha256_file(path))["id"]
        db.replace_segments(rid, [dict(start=0, end=.001, text="cedar")])
        db.set_status(rid, "transcribed")

        def model(audio, threads):
            word = "birch" if audio.read_bytes() == wav_bytes(2) else "cedar"
            return [dict(start=0, end=.001, text=word)]

        queue = TranscriptionQueue(db, model, 1, Lock())
        queue.enqueue(rid)
        path.write_bytes(wav_bytes(2))  # inbox sync before worker starts
        queue._process(rid)
        assert db.segments(rid)[0]["text"] == "cedar", db.get(rid)
