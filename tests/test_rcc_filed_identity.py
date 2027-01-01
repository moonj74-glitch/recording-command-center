from contextlib import closing
from audio_fixtures import wav_bytes
from rcc.plaud import file_transcripts
from rcc.storage import Store,sha256_file

def test_distinct_recording_with_same_stem_does_not_inherit_filed_marker(tmp_path):
    out=tmp_path/"out"
    out.mkdir()
    first=tmp_path/"note [abc].wav"
    first.write_bytes(wav_bytes(1))
    target=out/"note [abc].txt"
    with closing(Store(tmp_path/"db")) as db:
        rid=db.add_recording(first.name,first,sha256_file(first))["id"]
        db.replace_segments(rid,[dict(start=0,end=.001,text="first invented words")])
        db.set_status(rid,"transcribed")
        listed,problems=file_transcripts(db,tmp_path,out)
        assert len(listed)==1 and not problems
        before=target.read_bytes()
        # The library can hold another distinct recording with another extension.
        second=tmp_path/"note [abc].m4a"
        second.write_bytes(wav_bytes(2))
        rid2=db.add_recording(second.name,second,sha256_file(second))["id"]
        assert rid2!=rid
        db.replace_segments(rid2,[dict(start=0,end=.001,text="second invented words")])
        db.set_status(rid2,"transcribed")
        listed,problems=file_transcripts(db,tmp_path,out)
        assert target.read_bytes()==before
        assert problems, (listed,problems)


def test_an_empty_note_from_before_belongs_to_the_first_recording_only(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    with closing(Store(tmp_path / "db")) as db:
        for n, ext in enumerate((".wav", ".m4a"), 1):
            sound = tmp_path / f"note [abc]{ext}"
            sound.write_bytes(wav_bytes(n))
            rid = db.add_recording(sound.name, sound, sha256_file(sound))["id"]
            db.replace_segments(rid, [dict(start=0, end=.001, text=f"words {n}")])
            db.set_status(rid, "transcribed")
        (out / "note [abc].txt").write_text("words 1, corrected by hand", encoding="utf-8")
        (tmp_path / "note [abc].filed").touch()
        for _ in range(2):
            listed, problems = file_transcripts(db, tmp_path, out)
            assert len(listed) == 1 and "words 1" in listed[0]
            assert len(problems) == 1 and "note [abc].m4a" in problems[0]
