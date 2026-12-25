# Recording Command Center (rcc)

Private recorder transcription and playback on your own computer. RCC uses local
Faster Whisper transcription, SQLite/FTS5 search, and a small web portal; it does
not call a cloud transcription API and does not require an account. Audio and
transcripts stay on this computer unless you explicitly expose the portal to
authenticated LAN/Tailscale clients.

Transcription uses the shared `local-tape-transcriber` package (installed from
its local checkout) and its local model files. No model download is performed by
RCC.

## Install

From this folder with the two checkouts side by side
(`.../api-programs/recording-command-center` and
`.../api-programs/local-tape-transcriber`), install RCC and the shared package:

```
py -m pip install -r requirements.txt
```

The requirements install both private local packages in editable mode; neither
is published to a package index. RCC also has `pyproject.toml` metadata and an
`rcc` console command. Its shared dependency is declared as
`local-tape-transcriber==0.1.0`, so an offline wheel install must provide that
wheel alongside RCC rather than expecting a package index. The base wheel keeps
real Whisper and DOCX support in the `runtime` extra; install `.[runtime]` (or
the requirements file above) for full runtime use. Synthetic tests need no real
model and no faster-whisper install; the DOCX export tests do import python-docx,
which `requirements.txt` provides — without it those tests fail loudly rather
than skip.

The shared package reads three optional environment variables:

- `LOCAL_TAPE_TRANSCRIBER_ROOT` — root that approved paths must stay under
  (default `C:\Users\jason`);
- `LOCAL_TAPE_TRANSCRIBER_MODEL` — Faster Whisper model directory
  (default `C:\Users\jason\api-programs\local-tape-transcriber\models\small.en`,
  independent of the installed package's `site-packages` location);
- `LOCAL_TAPE_TRANSCRIBER_FFMPEG_BIN` — directory containing `ffmpeg.exe` /
  `ffprobe.exe` used for probing and audio decoding.

## Use

```
rcc serve --db C:\...\recordings.db
rcc serve --db C:\...\recordings.db --host 0.0.0.0 --token SOMETHING_SECRET
# or set RCC_TOKEN first and leave --token out, so other programs on the PC can't see the password
rcc add   --db C:\...\recordings.db --audio C:\...\rec.wav [--run]
rcc watch --db C:\...\recordings.db --inbox C:\...\PLAUD-exports [--run] [--once]
rcc plaud --db C:\...\recordings.db --inbox C:\...\sound --out C:\...\transcripts --since 2026-12-24 [--once]
rcc search --db C:\...\recordings.db --q "keyword"
rcc stats --db C:\...\recordings.db
rcc backup --db C:\...\recordings.db --out C:\...\recordings-backup.db
```

Without a token the portal answers only pages opened as `localhost`, `127.0.0.1` or `::1`,
so another web site cannot point its own name at this computer and read the recordings.
`127.0.0.1`, `localhost`, and `::1` may run without a token. Every other bind
address requires a nonblank token; RCC rejects an unsafe bind before opening the
database. Query (`?token=`) and `Authorization: Bearer` authentication remain
supported. A valid query/Bearer token bootstraps an HttpOnly, SameSite=Strict
cookie. RCC's built-in server is HTTP-only and does not set the cookie's Secure
attribute; use loopback or a correctly secured TLS proxy rather than exposing
plain HTTP to untrusted networks. The portal removes the bootstrap token from
its visible URL and uses that cookie for API, audio, and export requests. RCC
does not log the token. Browser-origin POSTs and every cookie-authenticated POST
must be same-origin; cross-origin POSTs are refused. Expected startup refusals
(a second portal on one database, a port already bound, a database whose
initialization is blocked by another writer) are reported as concise CLI errors
with a nonzero exit code, never as tracebacks.

## New Plaud recordings, by themselves

`rcc plaud` looks every five minutes for recordings made on or after `--since`, fetches
their sound with Plaud's own tool, transcribes them on this PC and writes one text file
each into `--out`. It never asks Plaud to transcribe, so it uses no Plaud minutes, and it
changes nothing in Plaud. `_START HERE - Plaud recordings.txt` in the same folder lists every
transcript with its opening words, and says when it last looked and what needs attention.

`pythonw -m rcc.keeper run` keeps it going with no window and starts it again if it stops;
`py -m rcc.keeper status` (or `on`, `off`) tells whether it is on and why it last stopped.

It needs Plaud's tool once: `npm install -g @plaud-ai/cli@0.3.21`, then `plaud login`. The transcripts are as private as the
recordings, so choose `--out` with care: everyone who can read that folder can read them.
To take one out, delete its text file: it stays out, and leaves the list. The small `.filed`
file beside the sound in `--inbox` remembers that; delete it too if you want the text back.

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
  portal, and a failed bind never rewrites job state. Lock identity uses the
  canonical resolved database path (path variants cannot bypass it); on Windows
  every portal must use the cross-session `Global\` namespace. If that mutex
  cannot be created, startup fails closed; RCC never falls back to a mixed
  Global/Local namespace lock. Shutdown is
  cooperative; an active Python transcriber cannot be killed and may outlive the
  wait.
- **Speakers:** manual labels are authoritative and are preserved one-to-one
  across nearby re-transcribed segments (within 0.5 seconds). If new segmentation
  cannot preserve every manual label, replacement fails and leaves the existing
  transcript unchanged. Machine output never overrides a manual or intentionally
  cleared manual label.
- **The page says what happened:** a transcription shows as waiting, being transcribed now, or failed with
  its reason, and the list keeps itself up to date until it is done. A refused export or speaker name, a
  sound file that is gone, an empty search and a lost connection are said beside the buttons. A found line
  opens at its own time.
- **Search:** FTS5 supports ANDed keywords and double-quoted phrases. The index
  is rebuilt only when missing or not marked ready, not on every open. FTS5
  capability is probed directly on a scratch connection — never inferred from
  the index marker — and any MATCH failure fails closed to the literal LIKE
  fallback. If a concurrent writer locks initialization, opening retries within
  a configurable busy window (`Store(path, timeout=seconds)`): when only FTS
  setup is blocked the store stays fully usable on LIKE; when schema setup is
  still blocked the store opens degraded and refuses operations with a clear
  error until reopened. Genuine corruption is never swallowed.
- **Portal:** recording list, upload, clickable transcript timestamps, streamed
  full/range audio playback, and SRT/TXT/DOCX export buttons. Single byte ranges
  return 206; invalid, multiple, or unsatisfiable ranges return 416. POST
  Content-Length must be one non-negative integer and is capped at 2 GB.
- **Backup:** `Store.backup()` and the CLI command use SQLite's consistent online
  backup API and exclusive new-file creation. An existing destination is never
  overwritten; the destination parent directory must already exist.

## Dependencies

`requirements.txt` lists direct runtime imports, including the shared
`local-tape-transcriber` package as a direct local requirement (install it
first; see Install). The Faster Whisper package and model are only needed for
actual transcription; tests use controllable fakes and synthetic audio.
`requirements-dev.txt` adds pytest and the optional real-browser boot test
dependency. DOCX export uses `python-docx`; SRT and TXT use the standard
library. The test suite imports the installed shared package (`import
transcriber`), so install it before running tests.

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
