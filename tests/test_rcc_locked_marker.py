from contextlib import closing
from pathlib import Path
from audio_fixtures import wav_bytes
from rcc.plaud import file_transcripts
from rcc.storage import Store,sha256_file

def test_locked_marker_reports_problem_without_stopping_other_recordings(tmp_path,monkeypatch):
    out=tmp_path/"out";out.mkdir()
    first=tmp_path/"one.wav";first.write_bytes(wav_bytes(1))
    other=tmp_path/"two.wav";other.write_bytes(wav_bytes(2))
    with closing(Store(tmp_path/"db")) as db:
        for p,label in [(first,"first made up"),(other,"second made up")]:
            rid=db.add_recording(p.name,p,sha256_file(p))["id"]
            db.replace_segments(rid,[dict(start=0,end=.001,text=label)])
            db.set_status(rid,"transcribed")
        marker=first.with_suffix(".filed")
        marker.write_text(sha256_file(first),encoding="utf-8")
        (out/"one.txt").write_text("manual correction",encoding="utf-8")
        normal=Path.read_text
        def read(path,*a,**k):
            if path==marker: raise PermissionError("synthetic sharing violation")
            return normal(path,*a,**k)
        monkeypatch.setattr(Path,"read_text",read)
        listed,problems=file_transcripts(db,tmp_path,out)
        assert problems
        assert (out/"two.txt").exists()
        assert (out/"one.txt").read_bytes()==b"manual correction"
