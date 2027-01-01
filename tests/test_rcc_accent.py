from contextlib import closing

import pytest

from rcc.storage import Store


def test_exact_decomposed_accent_in_middle_of_word_is_searchable(tmp_path):
    with closing(Store(tmp_path / "db")) as db:
        if not db.fts5_available:
            pytest.skip("requires SQLite FTS5")
        rid = db.add_recording("note.wav", tmp_path / "note.wav")["id"]
        word = "man\u0303ana"
        db.replace_segments(rid, [dict(start=0, end=1, text=word)])
        assert db.segments(rid)[0]["text"] == word
        assert db.search(word)
