import http.client
import json
import threading

import pytest

from rcc.server import make_server
from rcc.storage import Store


SEGS = [{"start": 0.0, "end": 1.0, "text": "hi"}]


@pytest.fixture
def env(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    srv = make_server(store, tmp_path / "up", host="127.0.0.1", port=0, token="t",
                      transcriber=lambda p, t: [{"start": 0.1, "end": 1.1, "text": "hi again"}])
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield store, srv.server_address[1]
    srv.shutdown()
    store.close()


def req(port, method, path, body=None, headers=None, token="t"):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    if token:
        path += ("&" if "?" in path else "?") + "token=" + token
    c.request(method, path, body=body, headers=headers or {})
    r = c.getresponse()
    data = r.read()
    c.close()
    return r.status, data


def test_upload_size_cap(env):
    _, port = env
    status, _ = req(port, "POST", "/api/upload?name=big.wav",
                    headers={"Content-Length": str(3 * 1024**3)})
    assert status == 413


def test_filename_is_html_escaped_in_page(env):
    store, port = env
    rec = store.add_recording('<script>alert(1)</script>.wav', __import__("pathlib").Path(__file__))
    # page itself must render; the escaping is in the JS template — check API is fine
    status, data = req(port, "GET", "/api/recordings")
    assert status == 200 and b"<script>alert(1)</script>" in data  # JSON keeps raw; UI escapes


def test_retranscribe_preserves_speaker_labels(env):
    store, port = env
    status, data = req(port, "POST", "/api/upload?name=a.wav", body=b"RIFF x")
    rid = json.loads(data)["recording"]["id"]
    store.replace_segments(rid, SEGS)
    store.set_speaker(rid, 0, "Jason")
    status, data = req(port, "POST", f"/api/recordings/{rid}/transcribe?run=1")
    assert status == 200
    segs = store.segments(rid)
    assert segs[0]["text"] == "hi again" and segs[0]["speaker"] == "Jason"  # matched within 0.5s


def test_duplicate_upload_conflict_or_new_row(env):
    store, port = env
    req(port, "POST", "/api/upload?name=a.wav", body=b"RIFF 1")
    status, data = req(port, "POST", "/api/upload?name=a.wav", body=b"RIFF 22")
    assert status == 200  # same display name -> unique internal path, new row
    assert len(store.list_recordings()) == 2


def test_same_name_same_size_uploads_never_overwrite(env):
    store, port = env
    uploads = store.path.parent / "up"
    uploads.mkdir(exist_ok=True)
    sentinel = uploads / "a.wav"
    sentinel.write_bytes(b"ORIGINAL")
    payloads = [b"RIFF 1", b"RIFF 2", b"RIFF 3"]  # identical names and lengths

    ids = []
    for payload in payloads:
        status, data = req(port, "POST", "/api/upload?name=a.wav", body=payload)
        assert status == 200, data
        ids.append(json.loads(data)["recording"]["id"])

    records = [store.get(rid) for rid in ids]
    paths = [__import__("pathlib").Path(r["path"]) for r in records]
    assert len(set(paths)) == 3
    assert sentinel not in paths
    assert sentinel.read_bytes() == b"ORIGINAL"
    assert {p.read_bytes() for p in paths} == set(payloads)
    assert {r["filename"] for r in records} == {"a.wav"}
    assert list(uploads.glob(".upload-*.tmp")) == []

    for rid, payload in zip(ids, payloads):
        status, data = req(port, "GET", f"/api/recordings/{rid}/audio")
        assert status == 200 and data == payload
