import http.client
import json
import threading
import time

import pytest

from audio_fixtures import wav_bytes
from rcc.server import make_server
from rcc.storage import Store


@pytest.fixture
def env(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    calls = []

    def fake_transcriber(path, threads):
        calls.append(str(path))
        return [{"start": 0.0, "end": 1.0, "text": "hello from the porch"}]

    srv = make_server(store, tmp_path / "uploads", host="127.0.0.1", port=0,
                      token="sekret", transcriber=fake_transcriber)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    yield store, calls, port
    srv.shutdown()
    store.close()


def req(port, method, path, body=None, token="sekret"):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    if token:
        path += ("&" if "?" in path else "?") + "token=" + token
    c.request(method, path, body=body)
    r = c.getresponse()
    data = r.read()
    c.close()
    return r.status, data


def wait_for_state(port, rid, expected, token="sekret"):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        status, data = req(port, "GET", f"/api/recordings/{rid}/transcribe", token=token)
        assert status == 200
        body = json.loads(data)
        if body["state"] == expected:
            return body
        assert body["state"] != "failed", body
        time.sleep(0.02)
    raise AssertionError(f"transcription did not reach {expected}")


def test_token_required(env):
    _, _, port = env
    status, _ = req(port, "GET", "/api/recordings", token=None)
    assert status == 401
    status, _ = req(port, "GET", "/api/recordings", token="wrong")
    assert status == 401
    status, _ = req(port, "GET", "/api/recordings")
    assert status == 200


def test_upload_list_search_audio_transcribe(env):
    store, calls, port = env
    status, data = req(port, "POST", "/api/upload?name=porch.wav", body=wav_bytes(7))
    assert status == 200
    rec = json.loads(data)["recording"]
    assert rec["filename"] == "porch.wav"

    status, data = req(port, "GET", "/api/recordings")
    assert any(r["id"] == rec["id"] for r in json.loads(data))

    # preview must not call the model
    status, data = req(port, "POST", f"/api/recordings/{rec['id']}/transcribe")
    assert status == 200 and json.loads(data)["mode"] == "preview" and calls == []

    # Run enqueues via the fake local engine and stores segments off-thread. Vibe Computer Code.
    status, data = req(port, "POST", f"/api/recordings/{rec['id']}/transcribe?run=1")
    assert status == 202 and json.loads(data)["queued"] is True
    assert wait_for_state(port, rec["id"], "transcribed")["error"] is None
    assert calls and store.get(rec["id"])["status"] == "transcribed"

    status, data = req(port, "GET", f"/api/recordings/{rec['id']}")
    assert json.loads(data)["segments"][0]["text"] == "hello from the porch"

    status, data = req(port, "GET", "/api/search?q=porch")
    assert len(json.loads(data)) == 1

    status, data = req(port, "GET", f"/api/recordings/{rec['id']}/audio")
    assert status == 200 and data == wav_bytes(7)

    status, data = req(port, "GET", "/")
    assert status == 200 and b"Recording Command Center" in data


def test_upload_rejects_non_audio(env):
    _, _, port = env
    status, _ = req(port, "POST", "/api/upload?name=notes.txt", body=b"hello")
    assert status == 400


@pytest.mark.parametrize("name,payload", [
    ("empty.wav", b""),
    ("text.wav", b"plain text renamed"),
    ("truncated.wav", wav_bytes()[:-2]),
    ("spoof.wav", b"RIFF fake audio"),
    ("not-mp3.mp3", wav_bytes()),
    ("not-m4a.m4a", b"\x00\x00\x00\x10ftypM4A \x00\x00\x00\x00"),
    ("not-ogg.ogg", b"OggS\x00"),
    ("not-flac.flac", b"fLaC"),
    ("not-webm.webm", b"\x1a\x45\xdf\xa3"),
])
def test_invalid_audio_does_not_publish_or_register(env, name, payload):
    store, _, port = env
    status, data = req(port, "POST", "/api/upload?name=" + name, body=payload)
    assert status == 400 and "error" in json.loads(data)
    assert store.list_recordings() == []
    uploads = store.path.parent / "uploads"
    assert not uploads.exists() or list(uploads.iterdir()) == []
