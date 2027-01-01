"""Private web portal for Recording Command Center. Stdlib only.

Binds localhost by default; use --host 0.0.0.0 with a token for phone access over
LAN or Tailscale. If a token is set, every request needs ?token=...,
Authorization: Bearer <token>, or the HTTP-only authentication cookie. No cloud
API is used; LAN clients are served only when explicitly bound. Vibe Computer Code.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import ssl
import tempfile
import threading
import time
import uuid
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

from .storage import Store
from .audio_validation import audio_length, validate_audio_file
from .transcription_queue import TranscriptionQueue
from .database_lock import DatabaseLock
from . import __version__

AUDIO_EXTS = {".wav": "audio/wav", ".mp3": "audio/mpeg", ".m4a": "audio/mp4",
              ".ogg": "audio/ogg", ".flac": "audio/flac", ".webm": "audio/webm"}

MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024  # 2 GB per upload
MAX_JSON_BYTES = 1024 * 1024  # every other request is a few words
UPLOAD_CHUNK = 1024 * 1024
AUTH_COOKIE = "rcc_token"
LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def is_localhost(host) -> bool:
    """Return true only for explicitly supported loopback names (Vibe Computer Code)."""
    return isinstance(host, str) and host.lower() in LOCAL_HOSTS


def validate_bind_token(host, token) -> None:
    """Refuse a non-loopback bind without a nonblank token (Vibe Computer Code)."""
    if not is_localhost(host) and (not isinstance(token, str) or not token.strip()):
        raise ValueError("a nonempty token is required when binding to a non-localhost host")


def host_name(value) -> str:
    """The name in a Host header, without the port: 'localhost', '127.0.0.1' or '::1'."""
    value = (value or "").strip().lower()
    if value.startswith("["):
        return value[1:].partition("]")[0]
    return value.rpartition(":")[0] if value.count(":") == 1 else value


def auth_cookie(token: str, *, secure: bool = False) -> str:
    """Build the authentication Set-Cookie value without logging it (Vibe Computer Code)."""
    cookie = SimpleCookie()
    cookie[AUTH_COOKIE] = token
    morsel = cookie[AUTH_COOKIE]
    morsel["path"] = "/"
    morsel["httponly"] = True
    morsel["samesite"] = "Strict"
    morsel["secure"] = bool(secure)
    return morsel.OutputString()


def _same_token(supplied: str, expected: str) -> bool:
    return hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))


def download_filename(filename: str, extension: str) -> str:
    """Return a header-safe ASCII download name; stored display text is unchanged."""
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", str(filename)).strip(" ._")
    stem = stem[:120].strip(" ._") or "recording"
    return f"{stem}.{extension}"


def parse_byte_range(header, size: int):
    """Parse one HTTP bytes range or raise ValueError (Vibe Computer Code)."""
    if header is None:
        return None
    value = header.strip()
    if not value.lower().startswith("bytes="):
        raise ValueError("unsupported range unit")
    spec = value[6:].strip()
    if not spec or "," in spec:
        raise ValueError("exactly one range is required")
    first, separator, last = spec.partition("-")
    first, last = first.strip(), last.strip()
    if not separator:
        raise ValueError("invalid range")
    if not first:
        if not last.isdigit():
            raise ValueError("invalid suffix range")
        suffix = int(last)
        if suffix <= 0 or size <= 0:
            raise ValueError("unsatisfiable suffix range")
        return max(0, size - suffix), size - 1
    if not first.isdigit() or (last and not last.isdigit()):
        raise ValueError("invalid range bounds")
    start = int(first)
    if start >= size:
        raise ValueError("unsatisfiable range")
    if last:
        end = int(last)
        if end < start:
            raise ValueError("invalid range bounds")
        end = min(end, size - 1)
    else:
        end = size - 1
    return start, end


PAGE = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>Recording Command Center</title>
<style>body{font:16px/1.4 system-ui;max-width:760px;margin:1em auto;padding:0 .5em}
header{display:flex;gap:.5em;flex-wrap:wrap;align-items:center}
input,button{font:inherit} .rec{border:1px solid #ccc;border-radius:8px;padding:.5em;margin:.4em 0}
#segs{white-space:pre-wrap;font-size:.9em} .ts{cursor:pointer;color:#06c;background:none;border:0;padding:0}</style>
<h1>Recording Command Center <small>v__VER__</small></h1>
<header><input id=q placeholder="search transcripts..." onkeydown="if(event.key==='Enter')search()"> <button onclick=search()>Search</button>
<input type=file id=f> <button onclick=upload()>Upload</button> <span id=msg role=status></span></header>
<div id=list></div><div id=segs></div>
<script>
if (new URLSearchParams(location.search).has('token')) history.replaceState({}, '', location.pathname);
const $ = (id) => document.getElementById(id), say = (t) => { $('msg').textContent = t; };
const esc = (s) => String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
// Every request either answers or says why not: nothing here fails without a word.
async function get(path, options) { let r;
 try { r = await fetch(path, options); } catch (e) { throw Error('Recording Command Center is not answering. Is its window still open?'); }
 if (!r.ok) { let why = ''; try { why = (await r.json()).error; } catch (e) { } throw Error(why || 'error ' + r.status); }
 return r; }
const j = async (path, options) => (await get(path, options)).json();
const told = (work) => async (...a) => { try { return await work(...a); } catch (e) { say(e.message); } };
const STATE = {queued: 'waiting to be transcribed', running: 'being transcribed now'};
const state = (r) => STATE[r.queue_status] || (r.queue_status === 'failed' ? 'transcription failed: ' + (r.queue_error || 'no reason given') : r.status);
let timer, open_, drawn = '', busy = false, lost = false;
const list = async () => { clearTimeout(timer); const rs = await j('/api/recordings');
 const html = rs.map(r =>
 `<div class=rec><b>${esc(r.filename)}</b> — ${esc(state(r))}${r.duration?' · '+r.duration.toFixed(0)+'s':''}
  <button onclick=play(${r.id})>open</button>
  <button onclick=tr(${r.id})>transcribe</button>
  <span>export:</span>
  <button onclick="save(${r.id},'srt')">SRT</button>
  <button onclick="save(${r.id},'txt')">TXT</button>
  <button onclick="save(${r.id},'docx')">DOCX</button></div>`).join('');
 if (html !== drawn) $('list').innerHTML = drawn = html;
 busy = rs.some(r => STATE[r.queue_status]); if (lost) { lost = false; say(''); }
 if (busy) timer = setTimeout(load, 5000); };     // until the transcription is done or has failed
const load = async () => { try { await list(); } catch (e) { say(e.message); lost = true; if (busy) timer = setTimeout(load, 5000); } };
const save = told(async (id, fmt) => { const r = await get('/api/recordings/'+id+'/export?fmt='+fmt), a = document.createElement('a');
 a.download = (/filename="([^"]+)"/.exec(r.headers.get('Content-Disposition')) || [])[1] || 'recording.' + fmt;
 a.href = URL.createObjectURL(await r.blob()); document.body.append(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(a.href), 60000); });
const play = told(async (id, at) => { const d = await j('/api/recordings/'+id);
 if (open_ !== id || !$('sound')) { open_ = id;
  $('segs').innerHTML = '<audio id=sound controls></audio><div id=lines></div>';
  $('sound').onerror = () => say('The sound of ' + d.filename + ' could not be opened. The file may have been moved or removed.');
  $('sound').src = '/api/recordings/'+id+'/audio'; }
 if (at !== undefined) $('sound').currentTime = at;
 $('lines').innerHTML = d.segments.map(s => `<button class="ts at" data-t=${s.start} title="play from here">[${s.start.toFixed(1)}]</button> <button class="ts who" title="name the speaker of this line">speaker</button> ${(s.speaker?esc(s.speaker)+': ':'')}${esc(s.text)}`).join('\\n') || 'No transcript yet.';
 const who = document.querySelectorAll('#lines .who');
 document.querySelectorAll('#lines .at').forEach((a, i) => { a.onclick = () => {
   const au = $('sound'); au.currentTime = +a.dataset.t; au.play().catch(() => {}); };
   a.ondblclick = who[i].onclick = told(async () => { const name = prompt('Speaker for this line:', d.segments[i].speaker || '');
     if (name === null) return;
     await j('/api/recordings/'+id+'/speaker', {method:'POST',
       headers:{'Content-Type':'application/json'}, body: JSON.stringify({index: i, speaker: name, revision: d.revision})});
     play(id); }); }); });
const tr = told(async (id) => { say('queueing local transcription...');
 const d = await j('/api/recordings/'+id+'/transcribe?run=1', {method:'POST'});
 say('transcription ' + d.state); busy = true; await load(); });     // so a lost first answer is asked for again
const search = told(async () => { const q = $('q').value.trim(); if (!q) return load();
 const rs = await j('/api/search?q='+encodeURIComponent(q)); open_ = 0;
 $('segs').innerHTML = rs.map(s => `<div><b>${esc(s.filename)}</b> <button class=ts data-id=${s.recording_id} data-t=${s.start}>[${s.start.toFixed(1)}]</button> ${esc(s.text)}</div>`).join('')
  || 'Nothing found for “' + esc(q) + '”.';
 if (rs.length >= 50) $('segs').insertAdjacentHTML('beforeend', '<div>Only the first 50 are shown. Add a word to narrow it.</div>');
 document.querySelectorAll('#segs .ts').forEach(a => a.onclick = () => play(+a.dataset.id, +a.dataset.t)); });
async function upload(){ const f = $('f').files[0]; if (!f) return say('Choose a recording first.');
 if (f.size > __MAX__) return say('NOT uploaded: the file is over 2 GB, the most this program takes.');
 say('uploading...');
 try { const d = await j('/api/upload?name='+encodeURIComponent(f.name), {method:'POST', body:f});
  say(d.duplicate ? 'uploaded (a copy of one already here)' : 'uploaded'); $('f').value = '';
 } catch (e) { return say('NOT uploaded: ' + e.message); }
 load(); }
load();
</script>"""


def receive_upload(uploads: Path, source, length: int):
    """Copy `length` bytes from `source` to a temporary file, a piece at a time.

    A 2 GB recording used to be held in memory whole. Returns the temporary path
    and its SHA-256. The caller publishes or removes the file. Claude, 2026-12-23.
    """
    uploads = Path(uploads)
    uploads.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".upload-", suffix=".tmp", dir=uploads)
    temp = Path(temp_name)
    digest = hashlib.sha256()
    try:
        with os.fdopen(fd, "wb") as fh:
            remaining = length
            while remaining:
                chunk = source.read(min(UPLOAD_CHUNK, remaining))
                if not chunk:
                    raise ValueError("incomplete upload")
                fh.write(chunk)
                digest.update(chunk)
                remaining -= len(chunk)
            fh.flush()
            os.fsync(fh.fileno())
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    return temp, digest.hexdigest()


def publish_upload(uploads: Path, temp: Path, extension: str) -> Path:
    """Exclusively publish a complete, synced temporary file.

    The returned path always has a unique internal name. A hard link publishes
    the already-complete temporary inode without replacing any existing path.
    The caller owns the returned file after publication; this function only
    removes the temporary name.
    """
    uploads = Path(uploads)
    temp = Path(temp)
    try:
        for _ in range(100):
            dest = uploads / f"{uuid.uuid4().hex}{extension}"
            try:
                os.link(temp, dest)
            except FileExistsError:
                continue
            return dest
        raise RuntimeError("could not allocate a unique upload path")
    finally:
        # Never remove the published file: after a database error it is recovery evidence.
        temp.unlink(missing_ok=True)


WRONG_TOKEN_DELAY = 1.0


class RCCServer(ThreadingHTTPServer):
    """HTTP server that owns and stops its transcription worker (Vibe Computer Code)."""

    daemon_threads = True
    allow_reuse_address = os.name != "nt"  # on Windows, reuse lets a second portal share a port already in use

    def __init__(self, address, handler, transcription_queue, database_lock):
        self.transcription_queue = transcription_queue
        self.database_lock = database_lock
        super().__init__(address, handler)

    def shutdown(self):
        try:
            super().shutdown()
        finally:
            try:
                self.transcription_queue.stop()
            finally:
                self.database_lock.release()

    def server_close(self):
        try:
            self.transcription_queue.stop()
        finally:
            try:
                self.database_lock.release()
            finally:
                super().server_close()


def make_server(store: Store, uploads: Path, *, host="127.0.0.1", port=8765,
                token: str = None, transcriber=None, threads: int = 2):
    validate_bind_token(host, token)
    if token is not None and not token.strip():
        token = None
    uploads = Path(uploads)
    uploads.mkdir(parents=True, exist_ok=True)
    db_lock = threading.Lock()  # serialize SQLite writes across request threads
    transcription_queue = TranscriptionQueue(store, transcriber, threads, db_lock)

    class H(BaseHTTPRequestHandler):
        timeout = 120  # seconds without a single byte either way, then the connection is closed

        def log_message(self, *a):
            pass

        def _authorized(self, q):
            self._cookie_auth = False
            if token is None:
                return True  # only this computer, by its own name: see _known_host
            query_token = q.get("token", [None])[0]
            authorization = self.headers.get("Authorization", "")
            bearer = authorization[7:] if authorization.startswith("Bearer ") else None
            if any(value is not None and _same_token(value, token)
                   for value in (query_token, bearer)):
                self._set_auth_cookie = True
                return True
            if query_token is not None or bearer is not None:
                time.sleep(WRONG_TOKEN_DELAY)  # guessing the password takes too long to be worth it
            raw_cookie = self.headers.get("Cookie")
            if raw_cookie:
                cookie = SimpleCookie()
                try:
                    cookie.load(raw_cookie)
                except CookieError:
                    return False
                morsel = cookie.get(AUTH_COOKIE)
                if morsel is not None and _same_token(morsel.value, token):
                    self._cookie_auth = True
                    return True
            return False

        def _known_host(self):
            """Without a token, answer only requests addressed to this computer by its own name.

            A web page can point a name it owns at 127.0.0.1 and then read the answers.
            The browser still sends that name here, so refusing it keeps recordings
            private. With a token set, the token already does this. Claude, 2026-12-23.
            """
            return token is not None or is_localhost(host_name(self.headers.get("Host")))

        def _refuse_host(self):
            return self._json({"error": "open this page as localhost or 127.0.0.1, "
                                        "or start the portal with a token"}, 403)

        def _drop_body(self, length):
            """Read a refused upload to its end, so the browser can receive the reason."""
            while length:
                chunk = self.rfile.read(min(UPLOAD_CHUNK, length))
                if not chunk:
                    return
                length -= len(chunk)

        def _drop_small_body(self):
            """Before an early refusal: hanging up on unread bytes can lose the answer on Windows."""
            length = (self.headers.get("Content-Length") or "").strip()
            # shortcut: over 1 MB the sender may see a dropped connection; a stranger gets no more time than that
            if length.isascii() and length.isdigit() and len(length) < 8 and int(length) <= 2**20:
                self._drop_body(int(length))

        def _same_origin(self, value):
            if not value:
                return False
            try:
                origin = urlparse(value)
                return origin.scheme in ("http", "https") and \
                    origin.netloc.lower() == self.headers.get("Host", "").lower()
            except (TypeError, ValueError):
                return False

        def end_headers(self):
            if getattr(self, "_set_auth_cookie", False):
                secure = isinstance(self.connection, ssl.SSLSocket)
                self.send_header("Set-Cookie", auth_cookie(token, secure=secure))
                self._set_auth_cookie = False
            super().end_headers()

        def _json(self, obj, status=200, headers=None):
            body = json.dumps(obj).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            for name, value in (headers or {}).items():
                self.send_header(name, value)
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

        def _audio(self, path: Path, ctype: str, expected):
            """Stream a full file or one bounded range (Vibe Computer Code)."""
            try:
                fh = path.open("rb")
            except OSError:  # it was there a moment ago: moved, removed or held by another program
                return self._json({"error": "not found"}, 404)
            with fh:
                if expected:
                    digest = hashlib.sha256()
                    for block in iter(lambda: fh.read(64 * 1024), b""):
                        digest.update(block)
                    if digest.hexdigest() != expected:
                        return self._json({"error": "audio no longer matches this recording"}, 409)
                size = os.fstat(fh.fileno()).st_size
                try:
                    byte_range = parse_byte_range(self.headers.get("Range"), size)
                except ValueError as exc:
                    return self._json({"error": str(exc)}, 416, {
                        "Content-Range": f"bytes */{size}", "Accept-Ranges": "bytes"})
                status = 206 if byte_range is not None else 200
                start, end = byte_range if byte_range is not None else (0, size - 1)
                length = max(0, end - start + 1) if size else 0
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(length))
                if status == 206:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.end_headers()
                fh.seek(start)
                remaining = length
                while remaining:
                    chunk = fh.read(min(64 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)

        def do_GET(self):
            if not self._known_host():
                return self._refuse_host()
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if not self._authorized(q):
                return self._json({"error": "unauthorized"}, 401)
            if u.path == "/":
                return self._text(PAGE.replace("__VER__", __version__).replace("__MAX__", str(MAX_UPLOAD_BYTES)))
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
            m = re.fullmatch(r"/api/recordings/(\d+)/transcribe", u.path)
            if m:
                rec = store.get(int(m.group(1)))
                if not rec:
                    return self._json({"error": "not found"}, 404)
                return self._json({
                    "recording_id": rec["id"], "state": rec["queue_status"],
                    "status": rec["status"], "error": rec["queue_error"],
                    "queue_status": rec["queue_status"], "queue_error": rec["queue_error"]})
            m = re.fullmatch(r"/api/recordings/(\d+)/export", u.path)
            if m:
                from .export import render, FORMATS
                rec = store.get(int(m.group(1)))
                if not rec:
                    return self._json({"error": "not found"}, 404)
                fmt = q.get("fmt", ["srt"])[0]
                if fmt not in FORMATS:
                    return self._json({"error": "choose srt, txt or docx"}, 400)
                try:
                    data, ctype = render(fmt, rec, store.segments(rec["id"]))
                except Exception as exc:  # say so instead of dropping the connection
                    return self._json({"error": f"export failed: {type(exc).__name__}: {exc}"}, 500)
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Disposition",
                                  f'attachment; filename="{download_filename(rec["filename"], fmt)}"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            m = re.fullmatch(r"/api/recordings/(\d+)/audio", u.path)
            if m:
                rec = store.get(int(m.group(1)))
                if not rec or not Path(rec["path"]).exists():
                    return self._json({"error": "not found"}, 404)
                if rec["status"] == "changed":
                    return self._json({"error": "audio changed; it no longer matches this recording"}, 409)
                path = Path(rec["path"])
                ctype = AUDIO_EXTS.get(path.suffix.lower(), "application/octet-stream")
                # A raw recording with no transcript still supports cheap range reads.
                paired = rec["status"] == "transcribed" or store.has_words(rec["id"])
                if paired and not rec["sha256"]:
                    return self._json({"error": "cannot verify this audio against the saved words"}, 409)
                return self._audio(path, ctype, rec["sha256"] if paired else None)
            return self._json({"error": "unknown route"}, 404)

        def do_POST(self):
            if not self._known_host():
                self._drop_small_body()
                return self._refuse_host()
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if not self._authorized(q):
                self._drop_small_body()
                return self._json({"error": "unauthorized"}, 401)
            origin = self.headers.get("Origin") or self.headers.get("Referer")
            if (origin or self._cookie_auth) and not self._same_origin(origin):
                self._drop_small_body()
                return self._json({"error": "cross-origin POST refused"}, 403)
            raw_lengths = self.headers.get_all("Content-Length") or []
            raw_length = raw_lengths[0].strip() if raw_lengths else "0"
            if len(raw_lengths) > 1 or not raw_length.isdigit():
                return self._json({"error": "invalid Content-Length"}, 400)
            try:
                length = int(raw_length)
            except ValueError:
                return self._json({"error": "invalid Content-Length"}, 400)
            if length > MAX_UPLOAD_BYTES:
                return self._json({"error": f"upload too large (max {MAX_UPLOAD_BYTES // 2**30} GB)"}, 413)
            if u.path == "/api/upload":
                name = (q.get("name", ["recording.bin"])[0]).replace("/", "_").replace("\\", "_")
                ext = Path(name).suffix.lower()
                if ext not in AUDIO_EXTS:
                    self._drop_body(length)
                    return self._json({"error": "unsupported audio extension"}, 400)
                temp = None
                try:
                    temp, digest = receive_upload(uploads, self.rfile, length)
                    validate_audio_file(temp, ext, length)
                    # Hashing/fsync can be slow; never hold the database/queue lock for it.
                    dest = publish_upload(uploads, temp, ext)
                    seconds = audio_length(dest)
                except ValueError as exc:
                    if temp is not None:
                        temp.unlink(missing_ok=True)
                    return self._json({"error": str(exc)}, 400)
                except OSError as exc:
                    if temp is not None:
                        temp.unlink(missing_ok=True)
                    return self._json({"error": "the recording could not be saved on this computer "
                                                f"({exc.strerror or type(exc).__name__})"}, 507)
                with db_lock:
                    try:
                        # Keep the sanitized user name for display/export; only
                        # the internal path is unique and collision-resistant.
                        rec = store.add_recording(name, dest, digest, seconds)
                    except ValueError as e:
                        # Do not delete the published file: a concurrent owner
                        # may have registered it. Leave manual-recovery evidence.
                        return self._json({"error": str(e), "unregistered_file": str(dest)}, 409)
                return self._json({
                    "ok": True, "recording": rec,
                    "duplicate": rec["status"] == "duplicate",
                    "duplicate_of": rec["duplicate_of"]})
            if length > MAX_JSON_BYTES:
                return self._json({"error": "request too large"}, 413)
            body = self.rfile.read(length) if length else b""
            m = re.fullmatch(r"/api/recordings/(\d+)/speaker", u.path)
            if m:
                rec = store.get(int(m.group(1)))
                if not rec:
                    return self._json({"error": "not found"}, 404)
                try:
                    payload = json.loads(body.decode("utf-8") or "{}")
                    # Reject malformed JSON shapes with a 400 instead of letting
                    # a TypeError drop the connection. Claude Duet, 2026-12-23.
                    if not isinstance(payload, dict):
                        raise ValueError("request body must be a JSON object")
                    index = payload.get("index")
                    if isinstance(index, bool) or not isinstance(index, (int, str)):
                        raise ValueError("index must be a whole number")
                    with db_lock:
                        # Index-only clients are safe only on the first transcript.
                        revision = payload.get("revision", 1)
                        if type(revision) is not int:
                            raise ValueError("invalid transcript revision")
                        store.set_speaker(rec["id"], int(index), str(payload.get("speaker") or "") or None,
                                          revision=revision)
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
                if rec["status"] in ("duplicate", "changed"):
                    return self._json({"error": f"transcription refused for {rec['status']} recording"}, 409)
                try:
                    queued, created = transcription_queue.enqueue(rec["id"])
                except RuntimeError as exc:
                    return self._json({"error": str(exc)}, 503)
                return self._json({
                    "ok": True, "queued": True, "already_queued": not created,
                    "state": queued["queue_status"], "recording": queued,
                    "api_calls": 0, "local_only": True}, 202)
            return self._json({"error": "unknown route"}, 404)

    database_lock = DatabaseLock(store.path).acquire()
    try:
        server = RCCServer((host, port), H, transcription_queue, database_lock)
    except Exception:
        # The worker was never started: a failed bind must not rewrite job state.
        database_lock.release()
        raise
    try:
        transcription_queue.start()
    except Exception:
        server.server_close()
        raise
    return server
