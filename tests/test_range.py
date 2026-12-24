"""HTTP Range audio regressions. Vibe Computer Code."""
from __future__ import annotations

import http.client
import threading
from pathlib import Path

import pytest

from rcc.server import make_server
from rcc.storage import Store, sha256_file


DATA = b"0123456789abcdef"


@pytest.fixture
def audio_env(tmp_path):
    audio = tmp_path / "range.wav"
    audio.write_bytes(DATA)
    store = Store(tmp_path / "db.sqlite")
    rec = store.add_recording(audio.name, audio, sha256_file(audio))
    server = make_server(store, tmp_path / "uploads", port=0, transcriber=lambda p, t: [])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield store, server, thread, audio, rec["id"]
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)
    store.close()


def request(port, rid, range_header=None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    headers = {"Range": range_header} if range_header is not None else {}
    connection.request("GET", f"/api/recordings/{rid}/audio", headers=headers)
    response = connection.getresponse()
    body = response.read()
    result = response.status, {k.lower(): v for k, v in response.getheaders()}, body
    connection.close()
    return result


@pytest.mark.parametrize("header,expected,content_range", [
    ("bytes=0-3", b"0123", "bytes 0-3/16"),
    ("bytes=4-7", b"4567", "bytes 4-7/16"),
    ("bytes=12-", b"cdef", "bytes 12-15/16"),
    ("bytes=-4", b"cdef", "bytes 12-15/16"),
    ("bytes=-99", DATA, "bytes 0-15/16"),
    ("bytes=14-99", b"ef", "bytes 14-15/16"),
])
def test_single_range_responses(audio_env, header, expected, content_range):
    _, server, _, _, rid = audio_env
    status, headers, body = request(server.server_address[1], rid, header)
    assert status == 206 and body == expected
    assert headers["content-range"] == content_range
    assert headers["accept-ranges"] == "bytes"
    assert headers["content-length"] == str(len(expected))


def test_full_response_is_200_with_accept_ranges(audio_env):
    _, server, _, _, rid = audio_env
    status, headers, body = request(server.server_address[1], rid)
    assert status == 200 and body == DATA
    assert headers["accept-ranges"] == "bytes"
    assert headers["content-length"] == str(len(DATA))
    assert "content-range" not in headers


@pytest.mark.parametrize("header", [
    "bytes=99-100", "bytes=7-3", "bytes=0-1,3-4", "items=0-1",
    "bytes=abc", "bytes=-0", "bytes=-", "bytes=0-1-2",
])
def test_invalid_and_unsatisfiable_ranges_are_416(audio_env, header):
    _, server, _, _, rid = audio_env
    status, headers, _ = request(server.server_address[1], rid, header)
    assert status == 416
    assert headers["content-range"] == "bytes */16"
    assert headers["accept-ranges"] == "bytes"


def test_empty_file_full_and_range_behavior(audio_env):
    store, server, _, audio, rid = audio_env
    audio.write_bytes(b"")
    status, headers, body = request(server.server_address[1], rid)
    assert status == 200 and body == b"" and headers["content-length"] == "0"
    status, headers, _ = request(server.server_address[1], rid, "bytes=0-0")
    assert status == 416 and headers["content-range"] == "bytes */0"


def test_range_reads_are_bounded(audio_env, monkeypatch):
    _, server, _, audio, rid = audio_env
    real_open = Path.open
    read_sizes = []

    class GuardedFile:
        def __init__(self, fh):
            self.fh = fh

        def __enter__(self):
            self.fh.__enter__()
            return self

        def __exit__(self, *args):
            return self.fh.__exit__(*args)

        def __getattr__(self, name):
            return getattr(self.fh, name)

        def read(self, size=-1):
            assert 0 <= size <= 64 * 1024
            read_sizes.append(size)
            return self.fh.read(size)

    def controlled_open(path, *args, **kwargs):
        fh = real_open(path, *args, **kwargs)
        return GuardedFile(fh) if path == audio else fh

    monkeypatch.setattr(Path, "open", controlled_open)
    status, _, body = request(server.server_address[1], rid, "bytes=2-5")
    assert status == 206 and body == b"2345"
    assert read_sizes == [4]


@pytest.mark.parametrize("range_header", [None, "bytes=0-3"])
def test_recording_that_goes_away_after_the_look_is_answered(audio_env, monkeypatch, range_header):
    """The file was there when looked for and gone when opened (moved, or held by another program). The request
    was dropped without any answer (Z.ai, Round 6 rerun). Claude (claude-opus-5-6), 2026-12-24."""
    _, server, _, audio, rid = audio_env
    real = Path.open

    def gone(self, *args, **kwargs):
        if self == audio:
            raise FileNotFoundError(2, "No such file or directory", str(self))
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", gone)
    status, headers, body = request(server.server_address[1], rid, range_header)
    assert status == 404 and b"not found" in body and str(audio).encode() not in body


def test_recording_path_that_cannot_be_opened_is_answered(audio_env):
    """A real one, without a stand-in: a folder now sits where the recording was."""
    _, server, _, audio, rid = audio_env
    audio.unlink()
    audio.mkdir()
    status, _, body = request(server.server_address[1], rid)
    assert status == 404 and b"not found" in body
    audio.rmdir()
    audio.write_bytes(DATA)
    assert request(server.server_address[1], rid)[2] == DATA  # and it plays again once it is back
