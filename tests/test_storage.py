import pytest

from rcc.storage import Store


def test_add_list_get_and_duplicate_path(tmp_path):
    s = Store(tmp_path / "db.sqlite")
    wav = tmp_path / "a.wav"
    wav.write_bytes(b"RIFF fake")
    rec = s.add_recording("a.wav", wav, sha256="x", duration=3.5)
    assert rec["status"] == "new" and rec["duration"] == 3.5
    assert s.get(rec["id"])["filename"] == "a.wav"
    with pytest.raises(ValueError):
        s.add_recording("a.wav", wav)
    assert len(s.list_recordings()) == 1
    s.close()


def test_segments_and_search(tmp_path):
    s = Store(tmp_path / "db.sqlite")
    rec = s.add_recording("b.wav", tmp_path / "b.wav")
    s.replace_segments(rec["id"], [
        {"start": 0.0, "end": 1.5, "text": "the porch light was on"},
        {"start": 1.5, "end": 3.0, "text": "we talked about the storm"},
    ])
    assert len(s.segments(rec["id"])) == 2
    hits = s.search("storm")
    assert len(hits) == 1 and hits[0]["recording_id"] == rec["id"] and hits[0]["start"] == 1.5
    # LIKE wildcards in the query must not match everything
    assert s.search("%") == []
    s.set_status(rec["id"], "transcribed")
    stats = s.stats()
    assert stats["recordings"] == 1 and stats["segments"] == 2
    assert stats["by_status"] == {"transcribed": 1}
    s.close()
