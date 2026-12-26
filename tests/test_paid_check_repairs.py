"""The eleven repairs from the code check of December 26. Made-up recordings only. Claude (claude-opus-5-6), 2026-12-26."""
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

import rcc.keeper as keeper
import rcc.plaud as plaud
import rcc.watcher as watcher
from audio_fixtures import wav_bytes
from rcc.server import make_server
from rcc.storage import Store, sha256_file
from test_page_tells import portal, shows  # noqa: F401  (portal is a fixture)
from test_plaud import SINCE, Fake, go, place, words  # noqa: F401  (place is a fixture)

ROOT = Path(__file__).resolve().parent.parent
LINES = [{"start": 0.0, "end": 1.0, "text": "the same river"}]


@pytest.mark.skipif(os.name != "nt", reason="Windows only")
def test_a_stalled_plaud_tool_is_stopped_with_everything_it_started(tmp_path, monkeypatch):
    (tmp_path / "plaud.cmd").write_text(f'@"{sys.executable}" -c "import time; time.sleep(30)"\n')
    monkeypatch.setenv("PATH", f"{tmp_path};{os.environ['PATH']}")
    monkeypatch.setattr(plaud, "LIST_LIMIT", 1, raising=False)
    began = time.monotonic()
    with pytest.raises(RuntimeError, match="took too long"):
        plaud.run_plaud("recordings", "list")
    assert time.monotonic() - began < 15


def test_a_program_that_plaud_left_behind_does_not_stop_the_loop(monkeypatch):
    class Stuck:
        pid, returncode = 0, None

        def communicate(self, timeout=None):
            assert timeout, "this would wait for ever"
            raise subprocess.TimeoutExpired("plaud", timeout)

        def kill(self):
            pass
    monkeypatch.setattr(plaud.shutil, "which", lambda name: "plaud")
    monkeypatch.setattr(plaud.subprocess, "Popen", lambda *a, **k: Stuck())
    monkeypatch.setattr(plaud.subprocess, "run", lambda *a, **k: None)
    with pytest.raises(RuntimeError, match="took too long"):
        plaud.run_plaud("recordings", "list")


def test_a_recording_added_again_is_new_when_the_first_copy_is_gone(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    rows = {}
    for name in ("first", "second", "third"):
        file = tmp_path / f"{name}.wav"
        file.write_bytes(wav_bytes(1))
        rows[name] = store.add_recording(file.name, file, sha256_file(file))
        if name == "first":
            file.unlink()
    assert [rows[n]["status"] for n in rows] == ["new", "new", "duplicate"]
    assert rows["third"]["duplicate_of"] == rows["second"]["id"]
    store.replace_segments(rows["second"]["id"], LINES)
    (tmp_path / "second.wav").unlink()
    (tmp_path / "fourth.wav").write_bytes(wav_bytes(1))
    assert store.add_recording("fourth.wav", tmp_path / "fourth.wav", rows["third"]["sha256"])["status"] == "duplicate"
    store.close()


def test_a_plaud_recording_already_in_the_portal_gets_its_text_too(place, tmp_path):
    store, inbox, out = place
    for file in (tmp_path / "x.wav", inbox / "y.wav"):
        file.write_bytes(wav_bytes(1))
        store.add_recording(file.name, file, sha256_file(file))
    listed, waiting = plaud.file_transcripts(store, inbox, out)
    assert "not transcribed there yet" in waiting[0] and not (out / "y.txt").exists()
    plaud.write_status(out, listed, waiting, plaud.dt.datetime(2026, 12, 26, 9))
    assert "Everything found so far" not in (out / plaud.STATUS).read_text(encoding="utf-8")
    store.replace_segments(1, LINES)
    store.set_status(1, "transcribed")
    listed, _ = plaud.file_transcripts(store, inbox, out)
    assert "the same river" in (out / "y.txt").read_text(encoding="utf-8") and listed[0].startswith("y.txt")


def test_a_failed_retry_still_needs_attention(place):
    store, inbox, out = place
    (inbox / "z.wav").write_bytes(wav_bytes(1))
    store.set_status(store.add_recording("z.wav", inbox / "z.wav", "0" * 64)["id"], "failed")
    assert plaud.file_transcripts(store, inbox, out)[1][0].startswith("z: could not be transcribed")


def test_two_portals_cannot_share_a_port(tmp_path):
    a, b = Store(tmp_path / "a.db"), Store(tmp_path / "b.db")
    first = make_server(a, tmp_path / "ua", port=0, transcriber=words)
    try:
        with pytest.raises((OSError, RuntimeError, ValueError)):
            make_server(b, tmp_path / "ub", port=first.server_address[1], transcriber=words).server_close()
    finally:
        first.server_close()
        a.close(), b.close()


def test_a_file_is_not_read_in_full_again_at_every_pass(place, monkeypatch):
    read = []
    real = watcher.sha256_file
    monkeypatch.setattr(watcher, "sha256_file", lambda p: read.append(p) or real(p))
    pending, run = {}, Fake()
    for _ in range(3):
        go(place, run, pending=pending)
    assert len(read) == len(set(read)) == 2


def test_on_waits_out_the_pause_before_plaud_is_started_again(tmp_path, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(keeper.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    monkeypatch.setattr(keeper, "held", lambda p: p.name == "keeper" or clock[0] > 45)
    assert keeper.on(tmp_path, tmp_path / "none") == "Plaud is ON."


def test_watch_without_the_speech_model_says_so_in_one_line(tmp_path):
    code = ("import pathlib, runpy, sys, types; sys.modules['transcriber'] = types.ModuleType('transcriber'); "
            "sys.modules['transcriber'].approved = lambda p, **k: pathlib.Path(p); "
            "import rcc.transcribe as t; t.model_ready = lambda: False; "
            f"sys.argv = ['rcc', 'watch', '--db', r'{tmp_path / 'x.db'}', '--inbox', r'{tmp_path}', '--run']; runpy.run_module('rcc', run_name='__main__')")
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert (done.returncode, done.stderr[:8]) == (2, "STOPPED:"), done.stderr
    assert "Traceback" not in done.stderr


def test_a_line_can_be_played_and_named_with_the_keyboard(portal):  # noqa: F811
    page, gate, _, _, _ = portal
    gate.set()
    page.get_by_role("button", name="transcribe").click()
    shows(page, "#list", " transcribed")
    page.get_by_role("button", name="open").click()
    shows(page, "#segs", "by the harbor")
    page.locator("#sound").focus()
    focused = lambda: page.evaluate("document.activeElement.className")
    for _ in range(20):
        page.keyboard.press("Tab")
        if focused() == "ts at":
            break
    assert focused() == "ts at"
    page.keyboard.press("Tab")
    page.once("dialog", lambda d: d.accept("Agnes"))
    page.keyboard.press("Enter")
    shows(page, "#lines", "Agnes: by the harbor")


def test_the_page_keeps_looking_after_one_lost_answer(portal):  # noqa: F811
    page, gate, _, _, _ = portal
    page.get_by_role("button", name="transcribe").click()
    shows(page, "#list", "being transcribed now")
    page.route("**/api/recordings", lambda route: route.abort())
    shows(page, "#msg", "not answering")
    page.unroute("**/api/recordings")
    gate.set()
    shows(page, "#list", " transcribed")
    page.wait_for_function("document.getElementById('msg').textContent === ''")


def test_the_page_keeps_looking_when_the_first_answer_is_lost(portal):  # noqa: F811
    page, gate, _, _, _ = portal
    page.route("**/api/recordings", lambda route: route.abort())
    page.get_by_role("button", name="transcribe").click()
    shows(page, "#msg", "not answering")
    page.unroute("**/api/recordings")
    gate.set()
    shows(page, "#list", " transcribed")


def test_a_file_over_the_limit_is_refused_before_it_is_sent(portal):  # noqa: F811
    page, *_ = portal
    sent = []
    page.on("request", lambda r: sent.append(r.url) if "/api/upload" in r.url else None)
    page.evaluate("Object.defineProperty(document.getElementById('f'), 'files', {value: [{name: 'long.wav', size: 3e9}]})")
    page.get_by_role("button", name="Upload").click()
    shows(page, "#msg", "over 2 GB")
    assert not sent
