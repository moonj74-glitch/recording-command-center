"""The page says what happened: a failed transcription, a refused speaker name, a lost connection, an empty search.

Real browser, made-up recordings. Skips without one, as test_browser_boot does. Claude (claude-opus-5-6), 2026-12-25."""
from __future__ import annotations

import threading

import pytest

from audio_fixtures import wav_bytes
from rcc.server import make_server
from rcc.storage import Store, sha256_file
from test_browser_boot import _browser_executable

playwright = pytest.importorskip("playwright")
from playwright.sync_api import sync_playwright


@pytest.fixture
def portal(tmp_path):
    gate, answer = threading.Event(), {}

    def transcriber(path, threads):
        gate.wait(20)
        if "fault" in answer:
            raise RuntimeError(answer["fault"])
        return [{"start": 1.5, "end": 2.0, "text": "by the harbor"}, {"start": 7.0, "end": 8.0, "text": "the lantern swings"}]

    audio = tmp_path / "Lantern Road.wav"
    audio.write_bytes(wav_bytes(1))
    store = Store(tmp_path / "recordings.db")
    store.add_recording(audio.name, audio, sha256_file(audio))
    server = make_server(store, tmp_path / "uploads", port=0, transcriber=transcriber)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=_browser_executable(), headless=True, args=["--no-sandbox"])
        page = browser.new_page()
        page.goto(f"http://127.0.0.1:{server.server_address[1]}/")
        page.wait_for_selector("#list .rec")
        yield page, gate, answer, audio, server
        browser.close()
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)
    store.close()


def shows(page, where, text):
    page.wait_for_function("([w, t]) => document.querySelector(w).innerText.includes(t)", arg=[where, text], timeout=12_000)


def test_a_failed_transcription_is_named_without_a_reload(portal):
    page, gate, answer, _, _ = portal
    answer["fault"] = "the speech model is <missing>"
    page.get_by_role("button", name="transcribe").click()
    shows(page, "#list", "transcribed")                # waiting, or being transcribed now
    gate.set()
    shows(page, "#list", "transcription failed: RuntimeError: the speech model is <missing>")


def test_a_found_line_opens_at_its_time_and_nothing_found_says_so(portal):
    page, gate, _, _, _ = portal
    gate.set()
    page.get_by_role("button", name="transcribe").click()
    page.wait_for_function("!document.querySelector('#list').innerText.match(/waiting|being/)", timeout=12_000)
    page.fill("#q", "zeppelin")
    page.press("#q", "Enter")
    shows(page, "#segs", "Nothing found for")
    page.fill("#q", "lantern")
    page.press("#q", "Enter")
    page.locator("#segs a.ts").click()
    shows(page, "#segs", "by the harbor")
    assert page.evaluate("document.querySelector('#segs audio').currentTime") > 0


def test_a_missing_file_a_refused_name_and_a_lost_connection_are_said(portal):
    page, gate, _, audio, server = portal
    gate.set()
    page.get_by_role("button", name="transcribe").click()
    page.wait_for_function("!document.querySelector('#list').innerText.match(/waiting|being/)", timeout=12_000)
    audio.unlink()
    page.get_by_role("button", name="open").click()
    shows(page, "#msg", "The sound of Lantern Road.wav could not be opened")
    page.on("dialog", lambda d: d.accept("Ada"))
    page.route("**/speaker", lambda r: r.fulfill(status=400, json={"error": "made-up refusal"}))
    page.locator("#segs a.ts").first.dblclick()
    shows(page, "#msg", "made-up refusal")
    page.route("**/export*", lambda r: r.fulfill(status=500, json={"error": "export failed: made-up fault"}))
    page.get_by_role("button", name="DOCX").click()
    shows(page, "#msg", "export failed: made-up fault")
    page.route("**/api/**", lambda r: r.abort())
    page.get_by_role("button", name="open").click()
    shows(page, "#msg", "is not answering")
    assert page.locator("#list .rec").count() == 1     # still on the page
