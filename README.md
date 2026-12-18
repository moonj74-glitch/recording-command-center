# Recording Command Center (rcc)

Private, local-only replacement for paid recorder transcription services
(e.g. PLAUD's $299/yr plan). Record on the PLAUD (or iPhone), export the raw
audio, and everything else happens on your own computer: local Whisper
transcription, a searchable database, and a small web portal you can open
from your phone (over LAN or Tailscale) or your computer.

**Nothing leaves your machine.** No API calls, no cloud, no accounts.
Transcription uses the same Faster Whisper model already installed for
`local-tape-transcriber`.

## Use

```
py -m rcc serve --db C:\...\recordings.db --token SOMETHcret   # add --host 0.0.0.0 for phone access
py -m rcc add   --db C:\...\recordings.db --audio C:\...\rec.wav --run
py -m rcc watch --db C:\...\recordings.db --inbox C:\...\PLAUD-exports [--run] [--once]
py -m rcc search --db C:\...\recordings.db --q "keyword"
py -m rcc stats --db C:\...\recordings.db
```

`watch` polls an inbox folder (e.g. a PLAUD-cloud-synced export folder) and
registers every new audio file by hash; with `--run` it also transcribes them
locally. `--once` does a single pass (cron-friendly). Nothing is ever uploaded.

- `serve` starts the portal: list recordings, upload audio from the phone
  browser, search transcripts, play audio with clickable timestamps, and
  transcribe on local CPU (preview first; `run=1` spends nothing but CPU).
- If `--token` is set, every request must carry it (`?token=` or
  `Authorization: Bearer`). Omit it only on localhost.
- Uploaded files land in `<db dir>/uploads`; the SQLite DB holds metadata,
  hashes and transcript segments.

## Status

v0.1: storage, upload, search, playback, local transcription endpoint.
Planned: speaker labels, diarization, DOCX/PDF/SRT export, Tailscale
quick-connect, sync to memoir-archive (with authorization).

## Tests

```
py -m pytest tests/ -q
```

Synthetic only — no paid APIs, no real recordings, no device claims.
