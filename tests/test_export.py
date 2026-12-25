import json

import pytest

from rcc.export import render, to_srt, to_txt
from rcc.storage import Store


SEGS = [{"start": 0.0, "end": 2.5, "text": "hello there"},
        {"start": 65.25, "end": 67.0, "text": "second line"}]
REC = {"id": 1, "filename": "porch.wav", "status": "transcribed", "duration": 67.0}


def test_srt_format():
    text = to_srt(SEGS)
    assert "00:00:00,000 --> 00:00:02,500" in text
    assert "00:01:05,250 --> 00:01:07,000" in text
    assert "hello there" in text and "2\n" in text


def test_export_timestamps_carry_into_the_next_minute_and_hour():
    segments = [
        {"start": 59.9994, "end": 59.9996, "text": "minute"},
        {"start": 3599.9996, "end": 3600.125, "text": "hour"},
    ]
    srt = to_srt(segments)
    assert "00:00:59,999 --> 00:01:00,000" in srt
    assert "01:00:00,000 --> 01:00:00,125" in srt
    text = to_txt(REC, segments)
    assert "[01:00.00] minute" in text
    assert "[60:00.00] hour" in text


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


def test_portal_export_buttons_use_cookie_auth(tmp_path):
    import http.client
    import threading
    from http.cookies import SimpleCookie
    from rcc.server import make_server

    store = Store(tmp_path / "db.sqlite")
    store.add_recording("porch.wav", tmp_path / "porch.wav")
    store.replace_segments(1, SEGS)
    srv = make_server(store, tmp_path / "up", port=0, token="cookie-secret",
                      transcriber=lambda p, t: [])
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    port = srv.server_address[1]

    def get(path, cookie=None):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        c.request("GET", path, headers={"Cookie": cookie} if cookie else {})
        r = c.getresponse()
        body = r.read()
        result = r.status, r.getheader("Set-Cookie"), body
        c.close()
        return result

    try:
        status, set_cookie, page = get("/?token=cookie-secret")
        assert status == 200 and set_cookie
        parsed = SimpleCookie()
        parsed.load(set_cookie)
        cookie = f"rcc_token={parsed['rcc_token'].value}"
        for fmt in ("srt", "txt", "docx"):
            assert f"save(${{r.id}},'{fmt}')".encode() in page
        assert b"'/api/recordings/'+id+'/export?fmt='+fmt" in page
        assert b"token=" not in page

        for fmt in ("srt", "txt", "docx"):
            status, _, body = get(f"/api/recordings/1/export?fmt={fmt}", cookie)
            assert status == 200
            if fmt == "docx":
                assert body[:2] == b"PK"
            else:
                assert b"hello there" in body
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)
        store.close()


def test_export_download_filename_cannot_inject_headers(tmp_path):
    import http.client
    import threading
    from rcc.server import make_server

    malicious = 'bad"\r\nX-Injected: yes\\.wav'
    store = Store(tmp_path / "db.sqlite")
    store.add_recording(malicious, tmp_path / "porch.wav")
    store.replace_segments(1, SEGS)
    srv = make_server(store, tmp_path / "up", port=0, transcriber=lambda p, t: [])
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    try:
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        c.request("GET", "/api/recordings/1/export?fmt=srt")
        r = c.getresponse()
        r.read()
        disposition = r.getheader("Content-Disposition")
        assert r.status == 200
        assert disposition.startswith('attachment; filename="')
        assert "\r" not in disposition and "\n" not in disposition
        assert disposition.count('"') == 2  # harmless words may remain; no second header or quoted value
        assert disposition.endswith('.wav.srt"')
        assert all(32 <= ord(ch) < 127 for ch in disposition)
        assert store.get(1)["filename"] == malicious  # only the download name is sanitized
        c.close()
    finally:
        srv.shutdown()
        srv.server_close()
        store.close()
