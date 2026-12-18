"""Local transcription via the shared Faster Whisper model (same install as
local-tape-transcriber / lyric-timer). No API, no network, local files only.
The heavy import happens inside the function so tests can run without the model.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "local-tape-transcriber"))

import transcriber as t  # approved-path rules, audio reading, model location


def model_ready() -> bool:
    return t.MODEL.is_dir() and all(
        (t.MODEL / n).is_file() for n in ("model.bin", "config.json", "tokenizer.json", "vocabulary.txt"))


def transcribe_file(audio: Path, threads: int = 2) -> list[dict]:
    """Return [{'start','end','text'}] segments. Local CPU only."""
    from faster_whisper import WhisperModel

    model = WhisperModel(str(t.MODEL), device="cpu", compute_type="int8",
                         cpu_threads=threads, num_workers=1, local_files_only=True)
    signal = t.read_audio(Path(audio), 0, t.probe(Path(audio)))
    parts, _ = model.transcribe(signal, language="en", beam_size=5,
                                vad_filter=False, condition_on_previous_text=False)
    return [{"start": float(s.start), "end": float(s.end), "text": s.text.strip()}
            for s in parts if s.text.strip()]
