"""Inbox watcher: register (and optionally transcribe) stable audio files.

Designed for a PLAUD-cloud-synced export folder: files appear there by
themselves. A file must have unchanged size/mtime across two polls before it
is hashed. Existing paths are re-hashed so changed bytes are recorded instead
of being treated as the original recording. Nothing is uploaded or deleted.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from .storage import Store, sha256_file
from .server import AUDIO_EXTS


def _pending_state(store: Store, pending):
    if pending is not None:
        return pending
    # Keep the original call signature useful for direct callers while making
    # repeated scans share stability state. watch_inbox passes an explicit dict.
    state = getattr(store, "_rcc_watch_pending", None)
    if state is None:
        state = {}
        setattr(store, "_rcc_watch_pending", state)
    return state


def _record_error(errors, path, stage, exc):
    errors.append({"path": str(path), "stage": stage,
                   "error": f"{type(exc).__name__}: {exc}"})


def _observe_existing(store: Store, existing: dict, path: Path, digest: str,
                      size: int, mtime_ns: int) -> bool:
    """Record a baseline or changed bytes; return True when bytes changed."""
    latest = store.latest_hash_observation(path)
    if latest is None:
        previous = existing.get("sha256")
        if previous and previous != digest:
            # Mark first: if history insertion fails, changed audio must not
            # continue to look transcribed/current on the next poll.
            store.set_status(existing["id"], "changed")
            store.add_hash_observation(
                existing["id"], path, digest, previous_sha256=previous,
                size=size, mtime_ns=mtime_ns, kind="changed")
            return True
        store.add_hash_observation(
            existing["id"], path, digest, size=size, mtime_ns=mtime_ns,
            kind="baseline")
        return False
    if latest["sha256"] == digest:
        return False
    # Keep the original recordings.row/hash and all labels/segments intact.
    # `changed` blocks automatic transcription and tells the user that the
    # audio at this path no longer matches the last observed bytes. Mark first
    # so a failed history insert cannot leave the row looking current.
    store.set_status(existing["id"], "changed")
    store.add_hash_observation(
        existing["id"], path, digest, previous_sha256=latest["sha256"],
        size=size, mtime_ns=mtime_ns, kind="changed")
    return True


def scan_inbox(store: Store, inbox: Path, transcriber=None, transcribe: bool = False,
               threads: int = 2, pending=None, errors=None) -> int:
    """One poll. Returns how many new recording rows were registered.

    `pending` carries size/mtime state between polls. `errors` optionally
    receives one entry per failed file; an exception in one file never stops
    the remaining files. New files are not hashed on their first sight.
    """
    pending = _pending_state(store, pending)
    if errors is None:
        errors = []
    inbox = Path(inbox)
    new = 0
    seen = set()
    try:
        children = sorted(inbox.iterdir())
    except Exception as exc:
        _record_error(errors, inbox, "list", exc)
        return 0

    for p in children:
        try:
            if not p.is_file() or p.suffix.lower() not in AUDIO_EXTS:
                continue
            key = str(p)
            seen.add(key)
            stat = p.stat()
            signature = {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns}
            previous = pending.get(key)
            if (previous is None or previous.get("size") != signature["size"]
                    or previous.get("mtime_ns") != signature["mtime_ns"]):
                pending[key] = signature
                continue

            digest = sha256_file(p)
            after = p.stat()
            if after.st_size != signature["size"] or after.st_mtime_ns != signature["mtime_ns"]:
                # It changed while being hashed; require another stable poll.
                pending[key] = {"size": after.st_size, "mtime_ns": after.st_mtime_ns}
                continue

            existing = store.get_recording_by_path(str(p))
            if existing is None:
                dup = store.find_by_sha(digest)
                rec = store.add_recording(p.name, p, sha256=digest)
                new += 1
                kind = "imported"
                if dup:
                    store.set_status(rec["id"], "duplicate")
                    rec = store.get(rec["id"])
                    kind = "duplicate"
                store.add_hash_observation(
                    rec["id"], p, digest, size=signature["size"],
                    mtime_ns=signature["mtime_ns"], kind=kind)
                existing = rec
            else:
                _observe_existing(store, existing, p, digest,
                                  signature["size"], signature["mtime_ns"])
                existing = store.get(existing["id"])

            if (transcribe and transcriber is not None
                    and existing["status"] == "new"):
                # This state prevents blind retries after a crash or error.
                store.set_status(existing["id"], "transcribing")
                try:
                    segs = transcriber(p, threads)
                    store.replace_segments(existing["id"], segs)
                    store.set_status(existing["id"], "transcribed")
                except Exception as exc:
                    try:
                        store.set_status(existing["id"], "error")
                    except Exception as store_exc:
                        _record_error(errors, p, "error_status", store_exc)
                    _record_error(errors, p, "transcribe", exc)
        except Exception as exc:
            _record_error(errors, p, "scan", exc)

    for key in list(pending):
        if key not in seen:
            del pending[key]
    return new


def _emit_errors(errors):
    for error in errors:
        print(json.dumps(error), file=sys.stderr)


def watch_inbox(store: Store, inbox: Path, *, transcribe: bool = False, once: bool = False,
                interval: float = 30.0, transcriber=None, threads: int = 2) -> int:
    if transcriber is None and transcribe:
        from .transcribe import model_ready, transcribe_file
        if not model_ready():
            raise RuntimeError("local Whisper model not installed; run without --run or install the model")
        transcriber = transcribe_file
    total = 0
    pending = {}
    while True:
        errors = []
        total += scan_inbox(store, inbox, transcriber=transcriber if transcribe else None,
                            transcribe=transcribe, threads=threads,
                            pending=pending, errors=errors)
        _emit_errors(errors)
        if once:
            if pending:
                # A single-pass CLI invocation still needs two observations.
                time.sleep(max(5.0, interval))
                errors = []
                total += scan_inbox(
                    store, inbox, transcriber=transcriber if transcribe else None,
                    transcribe=transcribe, threads=threads,
                    pending=pending, errors=errors)
                _emit_errors(errors)
            return total
        time.sleep(max(5.0, interval))
