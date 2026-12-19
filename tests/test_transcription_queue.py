"""Background transcription queue regressions. Vibe Computer Code."""
from __future__ import annotations

import http.client
import json
import threading
import time

from rcc.server import make_server
from rcc.storage import Store, sha256_file


def request(port, method, path):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    connection.request(method, path)
    response = connection.getresponse()
    body = json.loads(response.read())
    status = response.status
    connection.close()
    return status, body


def wait_for_state(port, rid, expected):
    deadline = time.monotonic() + 5
    body = None
    while time.monotonic() < deadline:
        status, body = request(port, "GET", f"/api/recordings/{rid}/transcribe")
        assert status == 200
        if body["state"] == expected:
            return body
        time.sleep(0.01)
    raise AssertionError(f"state did not become {expected}: {body}")


def add_audio(store, tmp_path, name):
    path = tmp_path / name
    path.write_bytes(b"RIFF synthetic " + name.encode())
    return store.add_recording(name, path, sha256_file(path))


def test_run_returns_while_fake_transcriber_is_blocked_then_succeeds(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    rec = add_audio(store, tmp_path, "blocked.wav")
    started = threading.Event()
    release = threading.Event()
    calls = []

    def fake(path, threads):
        calls.append(threading.get_ident())
        started.set()
        assert release.wait(5)
        return [{"start": 0.0, "end": 1.0, "text": "finished off thread"}]

    server = make_server(store, tmp_path / "uploads", port=0, transcriber=fake)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    try:
        status, body = request(port, "POST", f"/api/recordings/{rec['id']}/transcribe?run=1")
        assert status == 202 and body["queued"] is True
        assert body["state"] in ("queued", "running")
        assert started.wait(1) and not release.is_set()
        assert calls != [threading.get_ident()]

        status, duplicate = request(port, "POST", f"/api/recordings/{rec['id']}/transcribe?run=1")
        assert status == 202 and duplicate["already_queued"] is True
        assert len(calls) == 1

        release.set()
        final = wait_for_state(port, rec["id"], "transcribed")
        assert final["error"] is None and final["status"] == "transcribed"
        assert store.segments(rec["id"])[0]["text"] == "finished off thread"
        listed = request(port, "GET", "/api/recordings")[1]
        assert listed[0]["queue_status"] == "transcribed"
    finally:
        release.set()
        server.shutdown()
        assert not server.transcription_queue.is_alive
        server.server_close()
        thread.join(timeout=5)
        store.close()


def test_failure_has_error_text_is_not_retried_and_worker_survives(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    bad = add_audio(store, tmp_path, "bad.wav")
    good = add_audio(store, tmp_path, "good.wav")
    calls = []

    def fake(path, threads):
        calls.append(path.name)
        if path.name == "bad.wav":
            raise RuntimeError("synthetic queue failure")
        return [{"start": 0.0, "end": 1.0, "text": "good result"}]

    server = make_server(store, tmp_path / "uploads", port=0, transcriber=fake)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    try:
        assert request(port, "POST", f"/api/recordings/{bad['id']}/transcribe?run=1")[0] == 202
        failed = wait_for_state(port, bad["id"], "failed")
        assert "synthetic queue failure" in failed["error"]
        assert failed["queue_error"] == failed["error"] and failed["status"] == "failed"
        time.sleep(0.15)
        assert calls.count("bad.wav") == 1

        assert request(port, "POST", f"/api/recordings/{good['id']}/transcribe?run=1")[0] == 202
        wait_for_state(port, good["id"], "transcribed")
        assert calls.count("bad.wav") == 1 and calls.count("good.wav") == 1
        assert store.segments(good["id"])[0]["text"] == "good result"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        store.close()


def test_retranscription_never_overrides_manual_or_cleared_labels(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    rec = add_audio(store, tmp_path, "labels.wav")
    store.replace_segments(rec["id"], [{"start": 0.0, "end": 1.0, "text": "old"}])
    store.set_speaker(rec["id"], 0, "Jason")

    def fake(path, threads):
        return [{"start": 0.1, "end": 1.1, "text": "new", "speaker": "Machine"}]

    server = make_server(store, tmp_path / "uploads", port=0, transcriber=fake)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    try:
        assert request(port, "POST", f"/api/recordings/{rec['id']}/transcribe?run=1")[0] == 202
        wait_for_state(port, rec["id"], "transcribed")
        segment = store.segments(rec["id"])[0]
        assert segment["text"] == "new" and segment["speaker"] == "Jason"
        assert segment["speaker_manual"] == 1

        store.set_speaker(rec["id"], 0, "")
        assert request(port, "POST", f"/api/recordings/{rec['id']}/transcribe?run=1")[0] == 202
        wait_for_state(port, rec["id"], "transcribed")
        segment = store.segments(rec["id"])[0]
        assert segment["speaker"] is None and segment["speaker_manual"] == 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        store.close()


def test_unpreservable_segmentation_fails_without_touching_manual_transcript(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    rec = add_audio(store, tmp_path, "shifted.wav")
    store.replace_segments(rec["id"], [{"start": 0.0, "end": 1.0, "text": "original"}])
    store.set_speaker(rec["id"], 0, "Jason")

    def fake(path, threads):
        return [{"start": 10.0, "end": 11.0, "text": "shifted", "speaker": "Machine"}]

    server = make_server(store, tmp_path / "uploads", port=0, transcriber=fake)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    try:
        assert request(port, "POST", f"/api/recordings/{rec['id']}/transcribe?run=1")[0] == 202
        failed = wait_for_state(port, rec["id"], "failed")
        assert "manual speaker labels cannot be preserved" in failed["error"]
        segment = store.segments(rec["id"])[0]
        assert segment["text"] == "original" and segment["speaker"] == "Jason"
        assert segment["speaker_manual"] == 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        store.close()


def test_duplicate_and_changed_recordings_never_enter_web_queue(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    original = add_audio(store, tmp_path, "original.wav")
    duplicate_path = tmp_path / "duplicate.wav"
    duplicate_path.write_bytes((tmp_path / "original.wav").read_bytes())
    duplicate = store.add_recording("duplicate.wav", duplicate_path, sha256_file(duplicate_path))
    changed = add_audio(store, tmp_path, "changed.wav")
    store.set_status(changed["id"], "changed")
    calls = []

    server = make_server(store, tmp_path / "uploads", port=0,
                         transcriber=lambda p, t: calls.append(p.name) or [])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    try:
        assert duplicate["status"] == "duplicate" and duplicate["duplicate_of"] == original["id"]
        for rec in (duplicate, changed):
            status, body = request(port, "POST", f"/api/recordings/{rec['id']}/transcribe?run=1")
            assert status == 409 and "refused" in body["error"]
            assert store.get(rec["id"])["queue_status"] == "idle"
            try:
                server.transcription_queue.enqueue(rec["id"])
            except RuntimeError as exc:
                assert "refused" in str(exc)
            else:
                raise AssertionError("direct queue enqueue bypassed the duplicate/changed guard")
        assert calls == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        store.close()
