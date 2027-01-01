from contextlib import closing

from audio_fixtures import wav_bytes
from rcc.storage import Store
from rcc.watcher import scan_inbox


def test_finishing_worker_does_not_clear_second_importers_change_warning(tmp_path):
    path = tmp_path / "note.wav"
    path.write_bytes(wav_bytes(1))
    with closing(Store(tmp_path / "db")) as first, closing(Store(tmp_path / "db")) as second:
        scan_inbox(first, tmp_path)

        def model(audio, threads):
            # Deterministic interleaving: another importer observes a new take.
            audio.write_bytes(wav_bytes(2))
            scan_inbox(second, tmp_path)
            scan_inbox(second, tmp_path)
            return [dict(start=0, end=.001, text="cedar")]

        errors = []
        scan_inbox(first, tmp_path, model, True, errors=errors)
        assert not errors
        rec = second.get_recording_by_path(path)
        assert second.hash_history(rec["id"])[-1]["kind"] == "changed"
        assert rec["status"] == "changed"
