"""Inbox watcher: register (and optionally transcribe) stable audio files.

Designed for a PLAUD-cloud-synced export folder: files appear there by
themselves. A file must have unchanged size/mtime across two polls before it
is hashed. A path whose size or mtime changes is hashed again, and every path once
a day and at each start, so changed bytes are recorded instead of being treated as
the original recording. Nothing is uploaded or deleted.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from .storage import Store, sha256_file
from .database_lock import recording_lock
from .transcribe import AudioChanged, checked_segments
from .audio_validation import audio_length
from .server import AUDIO_EXTS


RECHECK_SECONDS = 24 * 60 * 60  # an unchanged-looking file is read in full again this often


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


def _transcribe_new(store: Store, existing: dict, p: Path, transcriber, transcribe: bool,
                    threads: int, errors, before_transcribe) -> None:
    if not transcribe or existing["status"] != "new":
        return
    # This state prevents blind retries after a crash or error.
    with recording_lock(store, existing["id"]) as owned:
        if owned and store.claim_transcription(existing["id"]):
            _finish(store, existing, p, transcriber, threads, errors, before_transcribe)


def _finish(store, existing, p, transcriber, threads, errors, before_transcribe):
    try:
        if before_transcribe:
            before_transcribe(p)
        segs = checked_segments(store, existing, transcriber, threads)
        store.replace_segments(existing["id"], segs, expected_status="transcribing")
    except AudioChanged:
        # Already flagged as changed. The next stable poll records history.
        return
    except Exception as exc:
        try:
            store.set_status(existing["id"], "error")
        except Exception as store_exc:
            _record_error(errors, p, "error_status", store_exc)
        _record_error(errors, p, "transcribe", exc)


def _name_interrupted(store: Store, inbox: Path, *, resume=False) -> None:
    """A watcher that died mid-transcription left "transcribing" behind for ever.

    Show it as an error, which the portal's transcribe button can retry. It is
    still never retried by itself. Claude, 2026-12-23."""
    for rec in store.list_recordings():
        if rec["status"] != "transcribing" or Path(rec["path"]).parent != inbox:
            continue
        with recording_lock(store, rec["id"]) as owned:
            if not owned or store.get(rec["id"])["status"] != "transcribing":
                continue
            store.set_status(rec["id"], "new" if resume else "error")
            if resume:
                continue
            print(json.dumps({"path": rec["path"], "stage": "transcribe",
                              "error": "interrupted before it finished; press transcribe to try again"}),
                  file=sys.stderr)


def scan_inbox(store: Store, inbox: Path, transcriber=None, transcribe: bool = False,
               threads: int = 2, pending=None, errors=None, before_transcribe=None) -> int:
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

            checked = previous.get("checked_at")
            if checked is not None and time.monotonic() - checked < RECHECK_SECONDS:
                # Already read in full with this size and date: reading a folder of
                # long recordings every 30 seconds kept the disk busy for good.
                existing = store.get_recording_by_path(str(p))
                if existing is not None and existing["status"] == "duplicate":
                    source = store.get(existing["duplicate_of"])
                    if source["status"] == "changed" or not Path(source["path"]).exists():
                        existing = None  # verify the surviving copy before promoting it
                if existing is not None:
                    _transcribe_new(store, existing, p, transcriber, transcribe, threads, errors, before_transcribe)
                    continue

            digest = sha256_file(p)
            after = p.stat()
            if after.st_size != signature["size"] or after.st_mtime_ns != signature["mtime_ns"]:
                # It changed while being hashed; require another stable poll.
                pending[key] = {"size": after.st_size, "mtime_ns": after.st_mtime_ns}
                continue

            existing = store.get_recording_by_path(str(p))
            if existing is None:
                rec = store.add_recording(p.name, p, sha256=digest, duration=audio_length(p))
                new += 1
                kind = "duplicate" if rec["status"] == "duplicate" else "imported"
                store.add_hash_observation(
                    rec["id"], p, digest, size=signature["size"],
                    mtime_ns=signature["mtime_ns"], kind=kind)
                existing = rec
            else:
                _observe_existing(store, existing, p, digest,
                                  signature["size"], signature["mtime_ns"])
                existing = store.prepare_import(store.get(existing["id"]), digest)

            previous["checked_at"] = time.monotonic()
            _transcribe_new(store, existing, p, transcriber, transcribe, threads, errors, before_transcribe)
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
        from .transcribe import model_ready
        if not model_ready():
            raise RuntimeError("local Whisper model not installed; run without --run or install the model")
    if transcribe:
        _name_interrupted(store, Path(inbox))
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
