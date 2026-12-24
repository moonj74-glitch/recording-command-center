"""Password from the environment, slow wrong tries, stalled connections, name length, measured length."""
import http.client
import os
import socket
import threading
import time

import pytest

from rcc import cli, server as server_module, watcher
from rcc.server import make_server
from rcc.storage import Store
from tests.audio_fixtures import wav_bytes


@pytest.fixture
def portal(tmp_path, monkeypatch):
    monkeypatch.setattr(server_module, "WRONG_TOKEN_DELAY", 0.3)
    store = Store(tmp_path / "db.sqlite")
    server = make_server(store, tmp_path / "uploads", host="127.0.0.1", port=0, token="made-up")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield store, server
    server.shutdown()
    server.server_close()
    store.close()


def ask(server, method, path, body=None):
    conn = http.client.HTTPConnection(*server.server_address, timeout=10)
    started = time.monotonic()
    conn.request(method, path, body)
    status = conn.getresponse().status
    conn.close()
    return status, time.monotonic() - started


def test_only_a_wrong_password_is_slowed_down(portal):
    _, server = portal
    status, seconds = ask(server, "GET", "/api/recordings?token=wrong")
    assert status == 401 and seconds >= 0.3
    assert ask(server, "GET", "/api/recordings?token=made-up")[0] == 200


def test_a_stalled_connection_is_closed(portal):
    _, server = portal
    assert server.RequestHandlerClass.timeout == 120
    server.RequestHandlerClass.timeout = 0.3
    with socket.create_connection(server.server_address, timeout=5) as stalled:
        stalled.sendall(b"GET / HT")
        assert stalled.recv(10) == b""


def test_an_uploaded_recording_has_its_length(portal, monkeypatch):
    store, server = portal
    monkeypatch.setattr(server_module, "audio_length", lambda path: 12.5)
    assert ask(server, "POST", "/api/upload?token=made-up&name=a.wav", wav_bytes())[0] == 200
    assert store.stats()["recordings"] == 1 and store.get(1)["duration"] == 12.5


def test_a_watched_recording_has_its_length_and_one_that_cannot_be_measured_still_comes_in(tmp_path, monkeypatch):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "a.wav").write_bytes(wav_bytes())
    (inbox / "b.wav").write_bytes(wav_bytes() + b"more")
    monkeypatch.setattr(watcher, "audio_length", lambda path: 3.0 if path.name == "a.wav" else None)
    store = Store(tmp_path / "db.sqlite")
    pending = {}
    watcher.scan_inbox(store, inbox, pending=pending)
    assert watcher.scan_inbox(store, inbox, pending=pending) == 2
    assert {store.get(i)["filename"]: store.get(i)["duration"] for i in (1, 2)} == {"a.wav": 3.0, "b.wav": None}
    store.close()


def test_a_speaker_name_has_a_limit(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    rec = store.add_recording("a.wav", tmp_path / "a.wav", "0" * 64)
    store.replace_segments(rec["id"], [{"start": 0, "end": 1, "text": "hello"}])
    store.set_speaker(rec["id"], 0, "x" * 200)
    with pytest.raises(ValueError, match="too long"):
        store.set_speaker(rec["id"], 0, "x" * 201)
    assert store.speakers(rec["id"]) == ["x" * 200]
    store.close()


def test_the_password_can_come_from_the_environment(monkeypatch):
    class Reached(Exception):
        pass

    def stop(args):
        assert args.token == "made-up"
        raise Reached
    monkeypatch.setitem(os.environ, "RCC_TOKEN", "made-up")
    monkeypatch.setattr(cli, "_store", stop)
    with pytest.raises(Reached):
        cli.main(["serve", "--db", "unused.db", "--host", "0.0.0.0"])
