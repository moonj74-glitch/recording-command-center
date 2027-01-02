"""Local transcription via the shared Faster Whisper model (installed
local-tape-transcriber package, same install as lyric-timer). No API, no
network, local files only. The heavy import happens inside the function so
tests can run without the model.
"""
from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

import transcriber as t  # installed shared package: approved paths, audio, model

from .storage import sha256_file


PIECE = 600  # seconds read at once: reading a whole day needs over 4 GB of memory


class AudioChanged(ValueError):
    """Do not publish results for a different recording."""


def checked_segments(store, rec, transcriber=None, threads=2):
    path = Path(rec["path"])
    if not rec["sha256"]:
        raise ValueError("recording has no verified audio hash")

    def verify(source):
        if sha256_file(source) != rec["sha256"]:
            store.set_status(rec["id"], "changed")
            raise AudioChanged("audio changed; original transcript left unchanged")

    if transcriber is None:
        # Probe and decode the same verified bytes even if sync swaps the
        # original twice while the model runs. Never hold a DB lock here.
        with tempfile.TemporaryDirectory(prefix="rcc-") as folder:
            snapshot = Path(folder) / ("audio" + path.suffix)
            shutil.copyfile(path, snapshot)
            verify(snapshot)
            segments = transcribe_file(snapshot, threads)
    else:
        # Injected callbacks use the inbox path (including its display name).
        verify(path)
        segments = transcriber(path, threads)
    verify(path)
    return segments


def model_ready() -> bool:
    return t.MODEL.is_dir() and all(
        (t.MODEL / n).is_file() for n in ("model.bin", "config.json", "tokenizer.json", "vocabulary.txt"))


def transcribe_file(audio: Path, threads: int = 2) -> list[dict]:
    """Return [{'start','end','text'}] segments. Local CPU only."""
    from faster_whisper import WhisperModel

    model = WhisperModel(str(t.MODEL), device="cpu", compute_type="int8",
                         cpu_threads=threads, num_workers=1, local_files_only=True)
    # shortcut: a long recording starts over if the PC stops halfway; save each piece when that happens in real use
    length, at, found = t.probe(audio), 0.0, []
    while at < length:
        size = min(PIECE, length - at)
        parts, _ = model.transcribe(t.read_audio(audio, at, size), language="en", beam_size=5,
                                    vad_filter=False, condition_on_previous_text=False)
        piece = [{"start": at + float(s.start), "end": at + float(s.end), "text": s.text.strip()}
                 for s in parts if s.text.strip()]
        following = at + size
        # The last words of a piece may be cut in half, so the next piece hears them again from their start.
        # The model writes lines of at most 30 seconds: one that began earlier is whole, with silence after it.
        if following < length and piece and piece[-1]["start"] > max(at, following - 30):
            following = min(following, piece.pop()["start"])
        found += piece
        at = following
    return found
