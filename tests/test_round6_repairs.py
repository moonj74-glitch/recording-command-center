"""Round 6 review repairs: private answers, large uploads, honest messages, a quiet watcher.

Claude, Opus 5.6 (claude-opus-5-6), 2026-12-23. Made-up audio only.
"""
import http.client
import json
import os
import struct
import threading
import tracemalloc

import pytest

import rcc.watcher as watcher_module
from audio_fixtures import wav_bytes
from rcc.server import make_server
from rcc.storage import Store
from rcc.watcher import scan_inbox, watch_inbox


def serve(tmp_path, token=None, transcriber=None):
    store = Store(tmp_path / "db.sqlite")
    srv = make_server(store, tmp_path / "up", host="127.0.0.1", port=0, token=token,
                      transcriber=transcriber or (lambda p, t: []))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return store, srv, srv.server_address[1]


@pytest.fixture
def portal(tmp_path):
    store, srv, port = serve(tmp_path)
    yield store, port, tmp_path / "up"
    srv.shutdown()
    srv.server_close()
    store.close()


def ask(port, method, path, body=None, **headers):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    c.request(method, path, body=body, headers={k.replace("_", "-"): v for k, v in headers.items()})
    r = c.getresponse()
    data = r.read()
    c.close()
    return r.status, data


@pytest.mark.parametrize("path", ["/", "/api/recordings", "/api/search?q=a", "/api/recordings/1/audio"])
@pytest.mark.parametrize("name", ["evil.example", "evil.example:8765", "localhost.evil.example:8765", "127.0.0.1.evil.example", "a:b:c"])
def test_without_a_token_another_site_name_gets_nothing(portal, path, name):
    store, port, _ = portal
    assert ask(port, "GET", path, Host=name)[0] == 403


def test_without_a_token_another_site_name_cannot_change_anything(portal):
    store, port, up = portal
    status, _ = ask(port, "POST", "/api/upload?name=a.wav", wav_bytes(1), Host="evil.example", Origin="http://evil.example")
    assert status == 403 and store.list_recordings() == [] and list(up.iterdir()) == []


def test_a_turned_away_upload_always_hears_why(portal):
    # Hanging up on unread bytes could lose the answer on Windows.
    store, port, up = portal
    for _ in range(20):
        for host, origin in (("evil.example", "http://evil.example"), ("localhost", "http://evil.example")):
            assert ask(port, "POST", "/api/upload?name=a.wav", bytes(900000), Host=host, Origin=origin)[0] == 403
    assert store.list_recordings() == [] and list(up.iterdir()) == []


@pytest.mark.parametrize("name", ["localhost", "LOCALHOST:8765", "127.0.0.1", "127.0.0.1:8765", "[::1]:8765", "[::1]"])
def test_this_computers_own_names_still_work(portal, name):
    assert ask(portal[1], "GET", "/api/recordings", Host=name) == (200, b"[]")


def test_with_a_token_a_phone_may_use_the_network_name(tmp_path):
    store, srv, port = serve(tmp_path, token="made-up")
    try:
        assert ask(port, "GET", "/api/recordings?token=made-up", Host="jasons-pc.tailnet:8765")[0] == 200
        assert ask(port, "GET", "/api/recordings", Host="jasons-pc.tailnet:8765")[0] == 401
    finally:
        srv.shutdown(); srv.server_close(); store.close()


def big_wav(size):
    data = size - 44
    return struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", size - 8, b"WAVE", b"fmt ", 16, 1, 1, 8000, 16000, 2, 16, b"data", data) + bytes(data)


def test_a_large_upload_is_not_held_in_memory(portal, tmp_path):
    store, port, up = portal
    size = 48 * 1024 * 1024
    source = tmp_path / "big.wav"
    source.write_bytes(big_wav(size))
    tracemalloc.start()
    try:
        with source.open("rb") as fh:
            status, data = ask(port, "POST", "/api/upload?name=big.wav", fh, Content_Length=str(size))
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert status == 200, data
    saved = store.get(json.loads(data)["recording"]["id"])
    assert os.path.getsize(saved["path"]) == size
    assert peak < 12 * 1024 * 1024, f"held {peak / 2**20:.0f} MB for a 48 MB upload"


@pytest.mark.parametrize("name,body", [("a.exe", b"x" * 3000000), ("a.wav", b"not audio" * 1000), ("a.wav", b"")])
def test_a_refused_upload_gives_its_reason_and_leaves_nothing(portal, name, body):
    store, port, up = portal
    status, data = ask(port, "POST", "/api/upload?name=" + name, body)
    assert status == 400 and json.loads(data)["error"]
    assert list(up.iterdir()) == [] and store.list_recordings() == []


def test_a_cut_off_upload_is_refused_and_leaves_nothing(portal):
    store, port, up = portal
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    c.putrequest("POST", "/api/upload?name=a.wav"); c.putheader("Content-Length", "90000"); c.endheaders()
    c.send(wav_bytes(1)); c.sock.shutdown(1)
    assert c.getresponse().status == 400
    c.close()
    assert list(up.iterdir()) == [] and store.list_recordings() == []


def test_a_full_disk_is_said_and_leaves_nothing(portal, monkeypatch):
    store, port, up = portal

    def full(fd):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr("rcc.server.os.fsync", full)
    status, data = ask(port, "POST", "/api/upload?name=a.wav", wav_bytes(1))
    assert status == 507 and "No space left" in json.loads(data)["error"]
    assert list(up.iterdir()) == [] and store.list_recordings() == []


def test_the_page_checks_the_answer_before_saying_uploaded(portal):
    page = ask(portal[1], "GET", "/")[1].decode()
    assert "NOT uploaded" in page and "!r.ok" in page


def test_a_failed_export_answers_instead_of_hanging_up(portal, monkeypatch):
    store, port, _ = portal
    rid = json.loads(ask(port, "POST", "/api/upload?name=a.wav", wav_bytes(1))[1])["recording"]["id"]

    def broken(*a):
        raise RuntimeError("made-up fault")
    monkeypatch.setattr("rcc.export.render", broken)
    status, data = ask(port, "GET", f"/api/recordings/{rid}/export?fmt=docx")
    assert status == 500 and "made-up fault" in json.loads(data)["error"]


@pytest.fixture
def inbox(tmp_path, monkeypatch):
    reads = []
    real = watcher_module.sha256_file
    monkeypatch.setattr(watcher_module, "sha256_file", lambda p: reads.append(p.name) or real(p))
    box = tmp_path / "inbox"
    box.mkdir()
    store = Store(tmp_path / "db.sqlite")
    yield store, box, reads
    store.close()


def test_unchanged_recordings_are_read_once(inbox):
    store, box, reads = inbox
    for n in "abc":
        (box / f"{n}.wav").write_bytes(b"RIFF " + n.encode())
    pending = {}
    for _ in range(6):
        scan_inbox(store, box, pending=pending)
    assert sorted(reads) == ["a.wav", "b.wav", "c.wav"] and len(store.list_recordings()) == 3


def test_a_changed_recording_is_still_noticed(inbox):
    store, box, reads = inbox
    f = box / "a.wav"
    f.write_bytes(b"RIFF one")
    pending = {}
    for _ in range(3):
        scan_inbox(store, box, pending=pending)
    f.write_bytes(b"RIFF other")
    for _ in range(3):
        scan_inbox(store, box, pending=pending)
    assert store.list_recordings()[0]["status"] == "changed" and len(reads) == 2


def test_a_hidden_change_is_noticed_at_the_daily_reading(inbox, monkeypatch):
    store, box, reads = inbox
    f = box / "a.wav"
    f.write_bytes(b"RIFF one")
    kept = f.stat()
    pending = {}
    for _ in range(3):
        scan_inbox(store, box, pending=pending)
    f.write_bytes(b"RIFF two")  # same size, and the old date put back
    os.utime(f, ns=(kept.st_atime_ns, kept.st_mtime_ns))
    scan_inbox(store, box, pending=pending)
    assert store.list_recordings()[0]["status"] == "new"
    monkeypatch.setattr(watcher_module, "RECHECK_SECONDS", 0)
    scan_inbox(store, box, pending=pending)
    assert store.list_recordings()[0]["status"] == "changed"


def test_transcribing_can_be_turned_on_after_the_files_were_read(inbox):
    store, box, reads = inbox
    (box / "a.wav").write_bytes(b"RIFF one")
    pending = {}
    for _ in range(3):
        scan_inbox(store, box, pending=pending)
    scan_inbox(store, box, pending=pending, transcribe=True, transcriber=lambda p, t: [{"start": 0.0, "end": 1.0, "text": "hi"}])
    assert store.list_recordings()[0]["status"] == "transcribed" and len(reads) == 1


def test_a_transcription_cut_off_by_a_crash_is_shown_and_can_be_retried(inbox, monkeypatch, capsys):
    store, box, reads = inbox
    (box / "a.wav").write_bytes(b"RIFF one")
    rec = store.add_recording("a.wav", box / "a.wav", "0" * 64)
    store.set_status(rec["id"], "transcribing")
    monkeypatch.setattr(watcher_module.time, "sleep", lambda s: None)
    calls = []
    watch_inbox(store, box, transcribe=True, once=True, transcriber=lambda p, t: calls.append(p) or [])
    assert calls == [], "it must not be retried by itself"
    assert store.get(rec["id"])["status"] in ("error", "changed") and "interrupted" in capsys.readouterr().err
