"""A recording of many hours is read in pieces, and no word is lost or said twice where two pieces meet."""
import sys
from types import ModuleType, SimpleNamespace as Words

from rcc import keeper, transcribe


def test_a_long_recording_is_read_in_pieces(tmp_path, monkeypatch):
    # The third piece has one early word and then silence: nothing there needs hearing twice.
    spoken = [(2, 5, "one"), (98, 103, "two"), (140, 144, "three"), (198, 201, "four"), (310, 313, "five"), (420, 423, "six")]
    asked = []

    class Model:
        def __init__(self, *a, **k):
            pass

        def transcribe(self, signal, **k):
            at, size = signal
            return [Words(start=max(a, at) - at, end=min(b, at + size) - at,
                          text=w if a >= at and b <= at + size else w[:2] + "-")
                    for a, b, w in spoken if b > at and a < at + size], None

    def read(audio, at, size):
        asked.append(size)
        return at, size

    fake = ModuleType("faster_whisper")
    fake.WhisperModel = Model
    monkeypatch.setitem(sys.modules, "faster_whisper", fake)
    monkeypatch.setattr(transcribe, "PIECE", 100, raising=False)
    monkeypatch.setattr(transcribe.t, "probe", lambda audio: 450.0)
    monkeypatch.setattr(transcribe.t, "read_audio", read)
    found = transcribe.transcribe_file(tmp_path / "day.ogg")
    assert [(s["start"], s["end"], s["text"]) for s in found] == spoken
    assert max(asked) <= 100
    assert sum(asked) < 450 + 2 * 30


def test_windows_starts_the_keeper_not_the_app_that_asked(tmp_path, monkeypatch):
    started = []
    monkeypatch.setattr(keeper, "held", lambda path: bool(started) and path.name == "Sound")
    monkeypatch.setattr(keeper.os, "startfile", lambda path: None, raising=False)
    monkeypatch.setattr(keeper.subprocess, "Popen", lambda args, **k: started.append(args))
    assert keeper.on(tmp_path, tmp_path / "Plaud Recordings.lnk") == "Plaud is ON."
    assert started == [["explorer.exe", str(tmp_path / "Plaud Recordings.lnk")]]
