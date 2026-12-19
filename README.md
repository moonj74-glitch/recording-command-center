# Recording Command Center (rcc)

Private recorder transcription and playback on your own computer. RCC uses local
Faster Whisper transcription, SQLite/FTS5 search, and a small web portal; it does
not call a cloud transcription API and does not require an account. Audio and
transcripts stay on this computer unless you explicitly expose the portal to
authenticated LAN/Tailscale clients.

Transcription uses the shared `local-tape-transcriber` checkout and its local
model files. No model download is performed by RCC.

## Use

```
py -m rcc serve --db C:\...\recordings.db
py -m rcc serve --db C:\...\recordings.db --host 0.0.0.0 --token SOMETHING_SECRET
py -m rcc add   --db C:\...\recordings.db --audio C:\...\rec.wav [--run]
py -m rcc watch --db C:\...\recordings.db --inbox C:\...\PLAUD-exports [--run] [--once]
py -m rcc search --db C:\...\recordings.db --q "keyword"
py -m rcc stats --db C:\...\recordings.db
py -m rcc backup --db C:\...\recordings.db --out C:\...\recordings-backup.db
```

`127.0.0.1`, `localhost`, and `::1` may run without a token. Every other bind
address requires a nonblank token; RCC rejects an unsafe bind before opening the
database. Query (`?token=`) and `Authorization: Bearer` authentication remain
supported. A valid query/Bearer token bootstraps an HttpOnly, SameSite=Strict
cookie. RCC's built-in server is HTTP-only and does not set the cookie's Secure
attribute; use loopback or a correctly secured TLS proxy rather than exposing
plain HTTP to untrusted networks. The portal removes the bootstrap token from
its visible URL and uses that cookie for API, audio, and export requests. RCC
does not log the token. Browser-origin POSTs and every cookie-authenticated POST
must be same-origin; cross-origin POSTs are refused.

## Implemented behavior

- **Ingest:** CLI add, stable-folder watcher, and web upload all hash bytes.
  Identical bytes create a `duplicate` row linked by `duplicate_of` to the
  original; the same display name with different bytes remains a new recording.
  Internal upload paths are unique and files are never overwritten.
- **Watcher:** files must have unchanged size/mtime across two polls before hashing.
  Per-file errors are isolated. Changed bytes at an existing path are marked
  `changed` and appended to hash history without replacing the original hash,
  transcript, or labels. Automatic transcription is not blindly retried.
- **Web transcription:** `POST /api/recordings/<id>/transcribe?run=1` returns 202
  after enqueueing work to one background worker. Queue states are `idle`,
  `queued`, `running`, `transcribed`, and `failed`; error text is stored in
  `queue_error`. Poll `GET /api/recordings/<id>/transcribe`, or inspect the queue
  fields in recording GET/list responses. Jobs are not automatically retried.
  One active portal may own a database: an OS-released lock refuses a second
  portal, and a failed bind never rewrites job state. Shutdown is cooperative;
  an active Python transcriber cannot be killed and may outlive the wait.
- **Speakers:** manual labels are authoritative and are preserved one-to-one
  across nearby re-transcribed segments (within 0.5 seconds). If new segmentation
  cannot preserve every manual label, replacement fails and leaves the existing
  transcript unchanged. Machine output never overrides a manual or intentionally
  cleared manual label.
- **Search:** FTS5 supports ANDed keywords and double-quoted phrases. The index
  is rebuilt only when missing or not marked ready, not on every open. Literal
  LIKE fallback is used when SQLite lacks FTS5 or a concurrent writer temporarily
  locks initialization. Transcript replacement keeps the index synchronized.
- **Portal:** recording list, upload, clickable transcript timestamps, streamed
  full/range audio playback, and SRT/TXT/DOCX export buttons. Single byte ranges
  return 206; invalid, multiple, or unsatisfiable ranges return 416. POST
  Content-Length must be one non-negative integer and is capped at 2 GB.
- **Backup:** `Store.backup()` and the CLI command use SQLite's consistent online
  backup API and exclusive new-file creation. An existing destination is never
  overwritten; the destination parent directory must already exist.

## Dependencies

`requirements.txt` lists direct runtime imports. The Faster Whisper package and
model are only needed for actual transcription; tests use controllable fakes and
synthetic audio. `requirements-dev.txt` adds pytest and the optional real-browser
boot test dependency. DOCX export uses `python-docx`; SRT and TXT use the standard
library.

## Status and limits

Version 0.1 includes speaker labels, SRT/TXT/DOCX export, FTS5 search, range
playback, background web transcription, duplicate detection, and SQLite backup;
these are not planned features. PDF export, Tailscale quick-connect, and
memoir-archive sync are not implemented. Automatic diarization is **UNIMPLEMENTED /
DO NOT KNOW**: RCC has no real local diarization engine integrated and does not
guess speakers. Speaker labels are manual only.

## Tests

```
py -m pytest tests -q
```

The suite uses synthetic files and fake transcribers only. The real Chromium
boot test skips when Playwright or a browser is unavailable; it makes no external
network requests and does not play real recordings.

<!-- Documentation refresh: Vibe Computer Code. -->
