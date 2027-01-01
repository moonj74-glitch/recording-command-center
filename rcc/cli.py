"""Recording Command Center CLI.

    py -m rcc serve --db recordings.db [--host 127.0.0.1] [--port 8765] [--token SECRET]
    py -m rcc add --db recordings.db --audio C:\\...\\rec.wav [--run]
    py -m rcc search --db recordings.db --q "keyword"
    py -m rcc stats --db recordings.db
    py -m rcc plaud --db recordings.db --inbox C:\\...\\sound --out C:\\...\\transcripts --since 2026-12-24
    py -m rcc backup --db recordings.db --out C:\\...\\recordings-backup.db

No cloud API is used. Phone access goes over LAN/Tailscale only when explicitly
bound with a token. Transcription uses the local Whisper model from the
installed local-tape-transcriber package. Vibe Computer Code.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
from pathlib import Path

import transcriber as t  # installed shared package (local-tape-transcriber)

from . import __version__
from .storage import Store, sha256_file
from .database_lock import recording_lock


def _store(args):
    p = Path(args.db)
    db = t.approved(args.db, exists=p.exists())  # create new, or open an existing DB
    return Store(db)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="rcc", description=__doc__)
    p.add_argument("--version", action="version", version=f"rcc {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    for name in ("serve", "add", "search", "stats", "export", "label", "watch", "backup", "plaud"):
        sp = sub.add_parser(name)
        sp.add_argument("--db", required=True, help="path to the SQLite database file")
    sub.choices["watch"].add_argument("--inbox", required=True, help="folder to poll for new audio exports")
    sub.choices["watch"].add_argument("--run", action="store_true", help="also transcribe new files on local CPU")
    sub.choices["watch"].add_argument("--once", action="store_true", help="single pass instead of polling")
    sub.choices["watch"].add_argument("--interval", type=float, default=30.0, help="poll seconds (default 30)")
    sub.choices["plaud"].add_argument("--inbox", required=True, help="folder on this PC for the sound files")
    sub.choices["plaud"].add_argument("--out", required=True, help="folder for the finished transcripts")
    sub.choices["plaud"].add_argument("--since", required=True, type=dt.datetime.fromisoformat,
                                      help="leave recordings from before this alone (YYYY-MM-DD, or YYYY-MM-DDTHH:MM)")
    sub.choices["plaud"].add_argument("--once", action="store_true", help="single pass instead of polling")
    sub.choices["plaud"].add_argument("--interval", type=float, default=300.0, help="poll seconds (default 300)")
    sub.choices["label"].add_argument("--id", type=int, required=True, help="recording id")
    sub.choices["label"].add_argument("--seg", type=int, required=True,
                                      help="segment index (0-based, in time order)")
    sub.choices["label"].add_argument("--speaker", required=True, help="speaker name (empty to clear)")
    sub.choices["export"].add_argument("--id", type=int, required=True, help="recording id")
    sub.choices["export"].add_argument("--fmt", choices=["srt", "txt", "docx"], default="srt")
    sub.choices["export"].add_argument("--out", required=True, help="new output file path")
    sub.choices["backup"].add_argument("--out", required=True,
                                      help="new SQLite backup path (must not exist)")
    sub.choices["serve"].add_argument("--host", default="127.0.0.1")
    sub.choices["serve"].add_argument("--port", type=int, default=8765)
    sub.choices["serve"].add_argument("--token", default=os.environ.get("RCC_TOKEN"),
                                      help="required for phone access; omit for localhost-only. Setting RCC_TOKEN "
                                           "instead keeps it out of the list of running programs")
    sub.choices["serve"].add_argument("--uploads", default=None, help="upload folder (default <db dir>/uploads)")
    sub.choices["serve"].add_argument("--threads", type=int, default=2, choices=[1, 2, 3, 4])
    sub.choices["add"].add_argument("--audio", required=True)
    sub.choices["add"].add_argument("--run", action="store_true", help="transcribe now on local CPU")
    sub.choices["search"].add_argument("--q", required=True)

    a = p.parse_args(argv)
    if a.cmd == "serve":
        from .server import validate_bind_token
        try:
            validate_bind_token(a.host, a.token)
        except ValueError as exc:
            p.error(str(exc))
    store = _store(a)
    if not getattr(store, "init_complete", True):
        # Another process holds a write lock past the busy window; the store
        # opened degraded. Refuse concisely instead of failing per command.
        print(f"rcc: {store.path}: database initialization incomplete because another "
              "process holds a write lock; retry shortly", file=sys.stderr)
        store.close()
        return 1

    if a.cmd == "stats":
        print(json.dumps(store.stats(), indent=2))
        return 0
    if a.cmd == "search":
        print(json.dumps(store.search(a.q), indent=2))
        return 0
    if a.cmd == "backup":
        out = t.approved(a.out, exists=False)
        destination = store.backup(out)
        print(f"Wrote consistent SQLite backup: {destination}")
        return 0
    if a.cmd == "watch":
        from .watcher import watch_inbox
        inbox = t.approved(a.inbox, exists=True, folder=True)
        n = watch_inbox(store, inbox, transcribe=a.run, once=a.once, interval=a.interval)
        print(json.dumps({"new_recordings": n}))
        return 0
    if a.cmd == "plaud":
        from .plaud import follow
        inbox = t.approved(a.inbox, exists=True, folder=True)
        out = t.approved(a.out, exists=True, folder=True)
        try:
            return 1 if follow(store, inbox, out, a.since, once=a.once, interval=a.interval) else 0
        except KeyboardInterrupt:
            return 0
        except RuntimeError as exc:
            print(f"rcc plaud: {exc}", file=sys.stderr)
            return 1
        finally:
            store.close()
    if a.cmd == "label":
        store.set_speaker(a.id, a.seg, a.speaker)
        print(json.dumps({"ok": True, "speakers": store.speakers(a.id)}))
        return 0
    if a.cmd == "export":
        from .export import render
        rec = store.get(a.id)
        if not rec:
            t.fail(f"no recording with id {a.id}")
        data, _ = render(a.fmt, rec, store.segments(rec["id"]))
        out = t.approved(a.out, exists=False)
        out.write_bytes(data)
        print(f"Wrote {out} ({a.fmt}, {len(store.segments(rec['id']))} segments)")
        return 0
    if a.cmd == "add":
        audio = t.approved(a.audio, exists=True)
        rec = store.add_recording(audio.name, audio, sha256_file(audio), t.probe(audio))
        print(json.dumps(rec, indent=2))
        if a.run and rec["status"] == "duplicate":
            print(f"Duplicate of recording {rec['duplicate_of']}; transcription skipped.")
            return 0
        if a.run:
            from .transcribe import checked_segments, model_ready
            if not model_ready():
                t.fail(f"Local Whisper model is missing (expected at {t.MODEL}; set "
                       "LOCAL_TAPE_TRANSCRIBER_MODEL to point at a model directory).")
            with recording_lock(store, rec["id"]) as owned:
                if not owned or not store.claim_transcription(rec["id"]):
                    raise RuntimeError("recording changed or already being transcribed")
                try:
                    segs = checked_segments(store, rec)
                    store.replace_segments(rec["id"], segs, expected_status="transcribing")
                except (Exception, KeyboardInterrupt):
                    store.set_status(rec["id"], "error")
                    raise
            print(f"Transcribed locally: {len(segs)} segments. api_calls=0")
        return 0
    if a.cmd == "serve":
        from .server import make_server
        uploads = Path(a.uploads) if a.uploads else store.path.parent / "uploads"
        token = None if a.token is not None and not a.token.strip() else a.token
        try:
            srv = make_server(store, uploads, host=a.host, port=a.port, token=token, threads=a.threads)
        except (RuntimeError, OSError) as exc:
            # Expected refusals — a second portal on one database, or a port
            # already bound — are concise CLI errors, never tracebacks.
            print(f"rcc serve: cannot start: {exc}", file=sys.stderr)
            store.close()
            return 1
        print(f"Recording Command Center v{__version__} on http://{a.host}:{a.port} "
              f"(db {store.path}, uploads {uploads}, token {'set' if token else 'OFF — localhost only'})")
        print("No cloud API is used. Ctrl+C to stop.")
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            srv.server_close()
            store.close()
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
