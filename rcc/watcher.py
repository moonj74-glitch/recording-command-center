"""Inbox watcher: register (and optionally transcribe) new audio files in a folder.

Designed for a PLAUD-cloud-synced export folder: files appear there by
themselves, the watcher imports them by hash (duplicates skipped), and with
transcribe=True runs the local Whisper model. Polls until Ctrl+C unless once=True.
Never uploads anything; reads only the inbox folder.
"""
from __future__ import annotations

import time
from pathlib import Path

from .storage import Store, sha256_file
from .server import AUDIO_EXTS


def scan_inbox(store: Store, inbox: Path, transcriber=None, transcribe: bool = False,
               threads: int = 2) -> int:
    """One pass. Returns how many new recordings were registered."""
    new = 0
    for p in sorted(Path(inbox).iterdir()):
        if not p.is_file() or p.suffix.lower() not in AUDIO_EXTS:
            continue
        digest = sha256_file(p)
        existing = store.get_recording_by_path(str(p))
        if existing is None:
            # same bytes already imported from another path -> mark duplicate
            dup = store.find_by_sha(digest)
            if dup:
                store.add_recording(p.name, p, sha256=digest)
                store.set_status(store.get_recording_by_path(str(p))["id"], "duplicate")
                new += 1
                continue
            rec = store.add_recording(p.name, p, sha256=digest)
            new += 1
            existing = rec
        if transcribe and existing["status"] in ("new", "duplicate") and transcriber is not None:
            if existing["status"] == "duplicate":
                continue
            segs = transcriber(p, threads)
            store.replace_segments(existing["id"], segs)
            store.set_status(existing["id"], "transcribed")
    return new


def watch_inbox(store: Store, inbox: Path, *, transcribe: bool = False, once: bool = False,
                interval: float = 30.0, transcriber=None, threads: int = 2) -> int:
    if transcriber is None and transcribe:
        from .transcribe import model_ready, transcribe_file
        if not model_ready():
            raise RuntimeError("local Whisper model not installed; run without --run or install the model")
        transcriber = transcribe_file
    total = 0
    while True:
        total += scan_inbox(store, inbox, transcriber=transcriber if transcribe else None,
                            transcribe=transcribe, threads=threads)
        if once:
            return total
        time.sleep(max(5.0, interval))
