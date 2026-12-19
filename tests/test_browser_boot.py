"""Real headless-browser boot test for the RCC portal. Signed: Vibe Computer Code.

Loads the actual HTTP page in Chromium, waits for the recording list, opens a
recording, and checks cookie-authenticated audio. No external network or audio
playback is required. Skips only when Playwright or a browser is unavailable.
"""
from __future__ import annotations

import os
import threading
from pathlib import Path

import pytest

from rcc.server import make_server
from rcc.storage import Store, sha256_file

playwright = pytest.importorskip("playwright")
from playwright.sync_api import sync_playwright


def _browser_executable() -> str:
    configured = os.environ.get("RCC_BROWSER_EXECUTABLE")
    candidates = [configured] if configured else [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return candidate
    pytest.skip("Set RCC_BROWSER_EXECUTABLE to an installed Chromium browser")


def test_portal_boots_and_opens_cookie_authenticated_audio_in_real_browser(tmp_path):
    token = "boot-test-token"
    audio = tmp_path / "boot.wav"
    audio.write_bytes(b"synthetic browser fixture; not played")
    store = Store(tmp_path / "recordings.db")
    store.add_recording(audio.name, audio, sha256_file(audio))
    server = make_server(store, tmp_path / "uploads", host="127.0.0.1", port=0, token=token)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                executable_path=_browser_executable(), headless=True,
                args=["--no-sandbox", "--disable-background-networking", "--no-first-run"],
            )
            try:
                page = browser.new_page()
                errors = []
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                base = f"http://127.0.0.1:{server.server_address[1]}"
                page.goto(base + "/?token=" + token, wait_until="networkidle")
                try:
                    page.wait_for_selector("#list .rec", timeout=10_000)
                except Exception as exc:
                    raise AssertionError(f"portal did not boot; browser page errors: {errors}") from exc
                assert page.locator("#list .rec").count() == 1
                assert "boot.wav" in page.locator("#list").inner_text()
                assert "token=" not in page.url
                cookies = page.context.cookies(base)
                auth = next(c for c in cookies if c["name"] == "rcc_token")
                assert auth["httpOnly"] is True and auth["sameSite"] == "Strict"
                page.locator("#list button", has_text="open").click()
                page.wait_for_selector("#segs audio", timeout=10_000)
                src = page.locator("#segs audio").get_attribute("src")
                assert src == "/api/recordings/1/audio"
                for fmt in ("SRT", "TXT", "DOCX"):
                    button = page.locator("#list button", has_text=fmt)
                    assert button.count() == 1
                    assert "token=" not in button.get_attribute("onclick")
                with page.expect_download() as download_info:
                    page.locator("#list button", has_text="SRT").click()
                assert download_info.value.suggested_filename == "boot.wav.srt"
                assert errors == [], f"browser page errors: {errors}"
            finally:
                browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        store.close()
