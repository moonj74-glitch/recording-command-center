import http.client
import json
import threading

import pytest

from rcc.export import render, to_srt
from rcc.server import make_server
from rcc.storage import Store


SEGS = [{"start": 0.0, "end": 2.5, "text": "hi"}, {"start": 2.5, "end": 4.0, "text": "hello"}]


def test_label_and_export_include_speaker(tmp_path):
    s = Store(tmp_path / "db.sqlite")
    rec = s.add_recording("a.wav", tmp_path / "a.wav")
    s.replace_segments(rec["id"], SEGS)
    s.set_speaker(rec["id"], 0, "Jason")
    assert s.speakers(rec["id"]) == ["Jason"]
    segs = s.segments(rec["id"])
    assert segs[0]["speaker"] == "Jason" and segs[1]["speaker"] is None
    with pytest.raises(ValueError):
        s.set_speaker(rec["id"], 5, "X")
    assert "Jason: hi" in to_srt(segs)
    data, _ = render("txt", {**rec, "filename": "a.wav"}, segs)
    assert b"Jason: hi" in data
    s.close()


def test_speaker_endpoint(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    store.add_recording("a.wav", tmp_path / "a.wav")
    store.replace_segments(1, SEGS)
    srv = make_server(store, tmp_path / "up", port=0, transcriber=lambda p, t: [])
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]

    def post(path, obj):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        c.request("POST", path, body=json.dumps(obj), headers={"Content-Type": "application/json"})
        r = c.getresponse()
        out = (r.status, json.loads(r.read()))
        c.close()
        return out

    status, body = post("/api/recordings/1/speaker", {"index": 1, "speaker": "Sam"})
    assert status == 200 and body["speakers"] == ["Sam"]
    assert store.segments(1)[1]["speaker"] == "Sam"
    status, _ = post("/api/recordings/1/speaker", {"index": 9, "speaker": "X"})
    assert status == 400
    srv.shutdown()
    store.close()


def test_speaker_endpoint_rejects_malformed_payloads_with_400(tmp_path):
    # A null, list or non-object payload used to raise TypeError inside the
    # request handler, so the client got a dropped connection and no answer.
    store = Store(tmp_path / "db.sqlite")
    store.add_recording("a.wav", tmp_path / "a.wav")
    store.replace_segments(1, SEGS)
    srv = make_server(store, tmp_path / "up", port=0, transcriber=lambda p, t: [])
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    try:
        for raw in ('{"index": null}', '{"index": [0]}', '[1]', '"text"', '{"index": true}'):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            c.request("POST", "/api/recordings/1/speaker", body=raw,
                      headers={"Content-Type": "application/json"})
            r = c.getresponse()
            status, body = r.status, json.loads(r.read())
            c.close()
            assert status == 400, (raw, status, body)
            assert "error" in body
        assert all(seg["speaker"] is None for seg in store.segments(1))
    finally:
        srv.shutdown()
        store.close()
