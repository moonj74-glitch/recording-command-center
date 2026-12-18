import json

import pytest

from rcc.export import render, to_srt
from rcc.storage import Store


SEGS = [{"start": 0.0, "end": 2.5, "text": "hello there"},
        {"start": 65.25, "end": 67.0, "text": "second line"}]
REC = {"id": 1, "filename": "porch.wav", "status": "transcribed", "duration": 67.0}


def test_srt_format():
    text = to_srt(SEGS)
    assert "00:00:00,000 --> 00:00:02,500" in text
    assert "00:01:05,250 --> 00:01:07,000" in text
    assert "hello there" in text and "2\n" in text


def test_txt_and_docx():
    data, ctype = render("txt", REC, SEGS)
    assert b"[00:00.00] hello there" in data and b"porch.wav" in data
    data, ctype = render("docx", REC, SEGS)
    assert ctype.endswith("wordprocessingml.document") and data[:2] == b"PK"
    with pytest.raises(ValueError):
        render("pdf", REC, SEGS)


def test_export_endpoint_serves_attachment(tmp_path):
    import http.client
    import threading
    from rcc.server import make_server

    store = Store(tmp_path / "db.sqlite")
    store.add_recording("porch.wav", tmp_path / "porch.wav")
    store.replace_segments(1, SEGS)
    srv = make_server(store, tmp_path / "up", port=0, transcriber=lambda p, t: [])
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.request("GET", "/api/recordings/1/export?fmt=srt")
    r = c.getresponse()
    body = r.read()
    assert r.status == 200 and b"hello there" in body
    assert "porch.wav.srt" in r.getheader("Content-Disposition")
    c.close()
    srv.shutdown()
    store.close()
