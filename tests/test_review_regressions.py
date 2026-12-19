"""Regressions from the independent B8 adversarial review. Vibe Computer Code."""
from __future__ import annotations

import http.client
import json
import socket
import sqlite3
import threading
from http.cookies import SimpleCookie

import pytest

from rcc.server import make_server
from rcc.storage import Store, sha256_file


def add_recording(store, tmp_path, name="job.wav"):
    path = tmp_path / name
    path.write_bytes(b"RIFF synthetic " + name.encode())
    return store.add_recording(name, path, sha256_file(path))


def stop_server(server, store):
    server.shutdown()
    server.server_close()
    store.close()


def test_second_portal_cannot_touch_active_jobs(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    rec = add_recording(store, tmp_path)
    first = make_server(store, tmp_path / "up1", port=0, transcriber=lambda p, t: [])
    thread = threading.Thread(target=first.serve_forever, daemon=True)
    thread.start()
    try:
        store.set_queue_status(rec["id"], "running")
        with pytest.raises(RuntimeError, match="already open"):
            make_server(store, tmp_path / "up2", port=0, transcriber=lambda p, t: [])
        current = store.get(rec["id"])
        assert current["queue_status"] == "running" and current["queue_error"] is None
    finally:
        stop_server(first, store)
        thread.join(timeout=5)


def test_failed_bind_does_not_rewrite_existing_job_state(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    rec = add_recording(store, tmp_path)
    store.set_queue_status(rec["id"], "queued")
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    try:
        with pytest.raises(OSError):
            make_server(store, tmp_path / "up", port=port, transcriber=lambda p, t: [])
        current = store.get(rec["id"])
        assert current["queue_status"] == "queued" and current["queue_error"] is None
    finally:
        listener.close()
        store.close()


def test_ready_fts_open_does_no_rebuild_or_write(tmp_path):
    path = tmp_path / "db.sqlite"
    store = Store(path)
    rec = add_recording(store, tmp_path)
    store.replace_segments(rec["id"], [{"start": 0, "end": 1, "text": "ready index"}])
    store.close()

    reopened = Store(path)
    try:
        assert reopened.fts5_available is True
        assert reopened.db.total_changes == 0
        assert reopened.search("ready")[0]["text"] == "ready index"
    finally:
        reopened.close()


def test_existing_fts_open_survives_concurrent_writer(tmp_path):
    path = tmp_path / "db.sqlite"
    store = Store(path)
    rec = add_recording(store, tmp_path)
    store.replace_segments(rec["id"], [{"start": 0, "end": 1, "text": "shared reader"}])
    store.close()

    blocker = sqlite3.connect(str(path))
    blocker.execute("BEGIN IMMEDIATE")
    blocker.execute("UPDATE recordings SET filename='writer.wav' WHERE id=?", (rec["id"],))
    try:
        opened = Store(path)
        try:
            assert opened.search("shared")[0]["text"] == "shared reader"
        finally:
            opened.close()
    finally:
        blocker.rollback()
        blocker.close()


def raw_upload(port, length_headers):
    client = socket.create_connection(("127.0.0.1", port), timeout=5)
    try:
        headers = "".join(f"Content-Length: {value}\r\n" for value in length_headers)
        client.sendall((f"POST /api/upload?name=a.wav HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                        f"{headers}Connection: close\r\n\r\n").encode())
        client.shutdown(socket.SHUT_WR)
        data = b""
        while True:
            chunk = client.recv(65536)
            if not chunk:
                break
            data += chunk
        return data
    finally:
        client.close()


@pytest.mark.parametrize("headers", [["-1"], ["abc"], ["1", "2"]])
def test_malformed_content_length_gets_400_not_unbounded_read_or_crash(tmp_path, headers):
    store = Store(tmp_path / "db.sqlite")
    server = make_server(store, tmp_path / "up", port=0, transcriber=lambda p, t: [])
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        response = raw_upload(server.server_address[1], headers)
        assert response.startswith(b"HTTP/1.0 400") or response.startswith(b"HTTP/1.1 400")
        assert b"invalid Content-Length" in response
        assert store.list_recordings() == []
    finally:
        stop_server(server, store)


def cookie_for(port):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    connection.request("GET", "/?token=secret")
    response = connection.getresponse()
    response.read()
    parsed = SimpleCookie()
    parsed.load(response.getheader("Set-Cookie"))
    connection.close()
    return f"rcc_token={parsed['rcc_token'].value}"


def post_with_origin(port, rid, cookie, origin):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    connection.request("POST", f"/api/recordings/{rid}/transcribe?run=1", body=b"", headers={
        "Cookie": cookie, "Origin": origin, "Content-Length": "0"})
    response = connection.getresponse()
    body = json.loads(response.read())
    status = response.status
    connection.close()
    return status, body


def test_cookie_post_requires_same_origin(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    rec = add_recording(store, tmp_path)
    calls = []
    server = make_server(store, tmp_path / "up", port=0, token="secret",
                         transcriber=lambda p, t: calls.append(p.name) or [])
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    try:
        cookie = cookie_for(port)
        status, _ = post_with_origin(port, rec["id"], cookie, "http://other-local-port:9999")
        assert status == 403 and store.get(rec["id"])["queue_status"] == "idle" and calls == []
        status, body = post_with_origin(port, rec["id"], cookie, f"http://127.0.0.1:{port}")
        assert status == 202 and body["queued"] is True
    finally:
        stop_server(server, store)


def test_tokenless_browser_post_also_rejects_cross_origin(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    rec = add_recording(store, tmp_path)
    server = make_server(store, tmp_path / "up", port=0, transcriber=lambda p, t: [])
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    try:
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        connection.request("POST", f"/api/recordings/{rec['id']}/transcribe?run=1", body=b"", headers={
            "Origin": "http://attacker.example", "Content-Length": "0"})
        response = connection.getresponse()
        response.read()
        assert response.status == 403
        connection.close()
        assert store.get(rec["id"])["queue_status"] == "idle"
    finally:
        stop_server(server, store)
