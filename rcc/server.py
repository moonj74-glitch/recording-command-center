"""Private web portal for Recording Command Center. Stdlib only.

Binds localhost by default; use --host 0.0.0.0 with a token for phone access over
LAN or Tailscale. If a token is set, every request needs ?token=... or
Authorization: Bearer <token>. Audio and transcripts never leave this machine.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

from .storage import Store, sha256_file
from . import __version__

AUDIO_EXTS = {".wav": "audio/wav", ".mp3": "audio/mpeg", ".m4a": "audio/mp4",
              ".ogg": "audio/ogg", ".flac": "audio/flac", ".webm": "audio/webm"}

MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024  # 2 GB per upload

PAGE = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>Recording Command Center</title>
<style>body{font:16px/1.4 system-ui;max-width:760px;margin:1em auto;padding:0 .5em}
header{display:flex;gap:.5em;flex-wrap:wrap;align-items:center}
input,button{font:inherit} .rec{border:1px solid #ccc;border-radius:8px;padding:.5em;margin:.4em 0}
#segs{white-space:pre-wrap;font-size:.9em} a.ts{cursor:pointer;color:#06c;text-decoration:none}</style>
<h1>Recording Command Center <small>v__VER__</small></h1>
<header><input id=q placeholder="search transcripts..."> <button onclick=search()>Search</button>
<input type=file id=f> <button onclick=upload()>Upload</button> <span id=msg></span></header>
<div id=list></div><div id=segs></div>
<script>
const T = new URLSearchParams(location.search).get('token') || '';
const j = (p) => fetch(p + (T ? (p.includes('?')?'&':'?') + 'token=' + T : '')).then(r => r.json());
const esc = (s) => String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
async function load(){ const rs = await j('/api/recordings'); list.innerHTML = rs.map(r =>
 `<div class=rec><b>${esc(r.filename)}</b> — ${esc(r.status)}${r.duration?' · '+r.duration.toFixed(0)+'s':''}
  <button onclick=play(${r.id})>open</button>
  <button onclick=tr(${r.id})>transcribe</button></div>`).join(''); }
async function play(id){ const d = await j('/api/recordings/'+id);
 segs.innerHTML = '<audio controls src="/api/recordings/'+id+'/audio'+(T?'?token='+T:'')+'"></audio>\\n' +
  d.segments.map(s => `<a class=ts data-t=${s.start} title="double-click to label speaker">[${s.start.toFixed(1)}]</a> ${(s.speaker?esc(s.speaker)+': ':'')}${esc(s.text)}`).join('\\n');
 document.querySelectorAll('a.ts').forEach((a, i) => { a.onclick = () => {
   const au = document.querySelector('audio'); au.currentTime = +a.dataset.t; au.play(); };
   a.ondblclick = async () => { const name = prompt('Speaker for this line:', a.dataset.sp || '');
     if (name === null) return;
     await fetch('/api/recordings/'+id+'/speaker'+(T?'?token='+T:''), {method:'POST',
       headers:{'Content-Type':'application/json'}, body: JSON.stringify({index: i, speaker: name})});
     play(id); }; a.dataset.sp = d.segments[i].speaker || ''; }); }
async function tr(id){ msg.textContent = 'transcribing (local, may take a while)...';
 const r = await fetch('/api/recordings/'+id+'/transcribe?run=1'+(T?'&token='+T:''), {method:'POST'});
 msg.textContent = (await r.json()).note || 'done'; load(); }
async function search(){ const q = document.getElementById('q').value; if(!q) return load();
 const rs = await j('/api/search?q='+encodeURIComponent(q));
 segs.innerHTML = rs.map(s => `<div><b>${esc(s.filename)}</b> <a class=ts data-id=${s.recording_id} data-t=${s.start}>[${s.start.toFixed(1)}]</a> ${esc(s.text)}</div>`).join('');
 document.querySelectorAll('#segs a.ts').forEach(a => a.onclick = () => play(+a.dataset.id)); }
async function upload(){ const f = document.getElementById('f').files[0]; if(!f) return;
 msg.textContent = 'uploading...';
 await fetch('/api/upload?name='+encodeURIComponent(f.name)+(T?'&token='+T:''), {method:'POST', body:f});
 msg.textContent = 'uploaded'; load(); }
load();
</script>"""


def publish_upload(uploads: Path, body: bytes, extension: str):
    """Write and fsync a temporary file, then exclusively publish a complete file.

    The returned path always has a unique internal name. A hard link publishes
    the already-complete temporary inode without replacing any existing path.
    The caller owns the returned file after publication; this function only
    removes its own temporary name.
    """
    uploads = Path(uploads)
    uploads.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".upload-", suffix=".tmp", dir=uploads)
    temp = Path(temp_name)
    published = None
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(body)
            fh.flush()
            os.fsync(fh.fileno())
        digest = sha256_file(temp)
        for _ in range(100):
            dest = uploads / f"{uuid.uuid4().hex}{extension}"
            try:
                os.link(temp, dest)
            except FileExistsError:
                continue
            published = dest
            break
        if published is None:
            raise RuntimeError("could not allocate a unique upload path")
        return published, digest
    finally:
        # Never remove `published`: after a database error it is recovery evidence.
        temp.unlink(missing_ok=True)


def make_server(store: Store, uploads: Path, *, host="127.0.0.1", port=8765,
                token: str = None, transcriber=None, threads: int = 2):
    uploads = Path(uploads)
    uploads.mkdir(parents=True, exist_ok=True)
    transcriber = transcriber or (lambda p, t: __import__("rcc.transcribe", fromlist=["transcribe_file"]).transcribe_file(p, t))
    db_lock = threading.Lock()  # serialize SQLite writes across request threads

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _authorized(self, q):
            return token is None or q.get("token", [None])[0] == token or \
                self.headers.get("Authorization") == f"Bearer {token}"

        def _json(self, obj, status=200):
            body = json.dumps(obj).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _text(self, body, ctype="text/html; charset=utf-8", status=200):
            self._bytes(body.encode(), ctype, status)

        def _bytes(self, data: bytes, ctype="application/octet-stream", status=200):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if not self._authorized(q):
                return self._json({"error": "unauthorized"}, 401)
            if u.path == "/":
                return self._text(PAGE.replace("__VER__", __version__))
            if u.path == "/api/recordings":
                return self._json(store.list_recordings())
            if u.path == "/api/search":
                return self._json(store.search(q.get("q", [""])[0]))
            m = re.fullmatch(r"/api/recordings/(\d+)", u.path)
            if m:
                rec = store.get(int(m.group(1)))
                if not rec:
                    return self._json({"error": "not found"}, 404)
                rec["segments"] = store.segments(rec["id"])
                return self._json(rec)
            m = re.fullmatch(r"/api/recordings/(\d+)/export", u.path)
            if m:
                from .export import render, FORMATS
                rec = store.get(int(m.group(1)))
                if not rec:
                    return self._json({"error": "not found"}, 404)
                fmt = q.get("fmt", ["srt"])[0]
                if fmt not in FORMATS:
                    return self._json({"error": "choose srt, txt or docx"}, 400)
                data, ctype = render(fmt, rec, store.segments(rec["id"]))
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Disposition",
                                  f'attachment; filename="{rec["filename"]}.{fmt}"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            m = re.fullmatch(r"/api/recordings/(\d+)/audio", u.path)
            if m:
                rec = store.get(int(m.group(1)))
                if not rec or not Path(rec["path"]).exists():
                    return self._json({"error": "not found"}, 404)
                data = Path(rec["path"]).read_bytes()
                ctype = AUDIO_EXTS.get(Path(rec["path"]).suffix.lower(), "application/octet-stream")
                return self._bytes(data, ctype)
            return self._json({"error": "unknown route"}, 404)

        def do_POST(self):
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if not self._authorized(q):
                return self._json({"error": "unauthorized"}, 401)
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_UPLOAD_BYTES:
                return self._json({"error": f"upload too large (max {MAX_UPLOAD_BYTES // 2**30} GB)"}, 413)
            body = self.rfile.read(length) if length else b""
            if u.path == "/api/upload":
                name = (q.get("name", ["recording.bin"])[0]).replace("/", "_").replace("\\", "_")
                ext = Path(name).suffix.lower()
                if ext not in AUDIO_EXTS:
                    return self._json({"error": "unsupported audio extension"}, 400)
                with db_lock:
                    dest, digest = publish_upload(uploads, body, ext)
                    try:
                        # Keep the sanitized user name for display/export; only
                        # the internal path is unique and collision-resistant.
                        rec = store.add_recording(name, dest, digest)
                    except ValueError as e:
                        # Do not delete the published file: a concurrent owner
                        # may have registered it. Leave manual-recovery evidence.
                        return self._json({"error": str(e), "unregistered_file": str(dest)}, 409)
                return self._json({"ok": True, "recording": rec})
            m = re.fullmatch(r"/api/recordings/(\d+)/speaker", u.path)
            if m:
                rec = store.get(int(m.group(1)))
                if not rec:
                    return self._json({"error": "not found"}, 404)
                try:
                    payload = json.loads(body.decode("utf-8") or "{}")
                    with db_lock:
                        store.set_speaker(rec["id"], int(payload["index"]), str(payload.get("speaker") or "") or None)
                        speakers = store.speakers(rec["id"])
                except (ValueError, KeyError, json.JSONDecodeError) as e:
                    return self._json({"error": str(e)}, 400)
                return self._json({"ok": True, "speakers": speakers})
            m = re.fullmatch(r"/api/recordings/(\d+)/transcribe", u.path)
            if m:
                rec = store.get(int(m.group(1)))
                if not rec:
                    return self._json({"error": "not found"}, 404)
                if q.get("run", ["0"])[0] != "1":
                    return self._json({"mode": "preview", "recording": rec["filename"],
                                       "api_calls": 0, "local_only": True,
                                       "note": "Preview only. POST with run=1 to transcribe on local CPU."})
                from .transcribe import model_ready
                if not model_ready():
                    return self._json({"error": "local Whisper model not installed"}, 503)
                with db_lock:
                    old = store.segments(rec["id"])
                segs = transcriber(Path(rec["path"]), threads)
                # Keep speaker labels across a re-transcription: match by start
                # time within half a second.
                labels = {round(s["start"], 1): s.get("speaker") for s in old if s.get("speaker")}
                for s in segs:
                    near = min(labels, key=lambda t: abs(t - s["start"]), default=None)
                    if near is not None and abs(near - s["start"]) <= 0.5:
                        s["speaker"] = labels[near]
                with db_lock:
                    store.replace_segments(rec["id"], segs)
                    store.set_status(rec["id"], "transcribed")
                return self._json({"ok": True, "segments": len(segs), "api_calls": 0,
                                   "local_only": True,
                                   "note": f"Transcribed locally: {len(segs)} segments. Unverified machine transcript."})
            return self._json({"error": "unknown route"}, 404)

    return ThreadingHTTPServer((host, port), H)
