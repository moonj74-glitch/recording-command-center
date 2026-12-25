"""Bind and cookie authentication regressions. Vibe Computer Code."""
from __future__ import annotations

import http.client
import threading
from http.cookies import SimpleCookie

import pytest

from rcc import cli
from rcc.server import auth_cookie, is_localhost, make_server, validate_bind_token
from rcc.storage import Store


def test_non_localhost_bind_requires_a_nonblank_token(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    try:
        for host in ("0.0.0.0", "192.168.1.20", "::", "127.0.0.2", "example.test"):
            for token in (None, "", "   "):
                with pytest.raises(ValueError, match="nonempty token"):
                    make_server(store, tmp_path / "uploads", host=host, port=0, token=token)
        for host in ("127.0.0.1", "localhost", "::1", "LOCALHOST"):
            assert is_localhost(host)
            validate_bind_token(host, None)
        assert not is_localhost("[::1]")
    finally:
        store.close()


def test_localhost_server_runs_without_a_token(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    server = make_server(store, tmp_path / "uploads", host="127.0.0.1", port=0)
    try:
        assert server.server_address[0] == "127.0.0.1"
    finally:
        server.server_close()
        store.close()


def test_cli_refuses_unsafe_bind_before_opening_the_store(monkeypatch):
    def unexpected_store(args):
        raise AssertionError("the database must not be opened for an unsafe bind")

    monkeypatch.setattr(cli, "_store", unexpected_store)
    with pytest.raises(SystemExit) as exc:
        cli.main(["serve", "--db", "unused.db", "--host", "0.0.0.0", "--token", " "])
    assert exc.value.code == 2


def test_secure_cookie_attribute_is_explicit():
    assert "Secure" in auth_cookie("secret", secure=True)
    assert "Secure" not in auth_cookie("secret", secure=False)


def test_query_and_bearer_bootstrap_cookie_then_cookie_authenticates(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    server = make_server(store, tmp_path / "uploads", host="127.0.0.1", port=0, token="sekret")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]

    def request(path, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        connection.request("GET", path, headers=headers or {})
        response = connection.getresponse()
        body = response.read()
        result = response.status, response.getheader("Set-Cookie"), body
        connection.close()
        return result

    try:
        status, set_cookie, _ = request("/api/recordings?token=sekret")
        assert status == 200 and set_cookie
        assert "HttpOnly" in set_cookie and "SameSite=Strict" in set_cookie
        assert "Path=/" in set_cookie and "Secure" not in set_cookie
        parsed = SimpleCookie()
        parsed.load(set_cookie)
        cookie = f"rcc_token={parsed['rcc_token'].value}"

        status, _, _ = request("/api/recordings", {"Cookie": cookie})
        assert status == 200
        status, _, _ = request("/api/recordings", {"Cookie": "rcc_token=wrong"})
        assert status == 401

        status, bearer_cookie, _ = request(
            "/api/recordings?token=wrong", {"Authorization": "Bearer sekret"})
        assert status == 200 and bearer_cookie

        status, page_cookie, page = request("/?token=sekret")
        assert status == 200 and page_cookie
        assert b"history.replaceState" in page and b"const T" not in page
        assert b"src = '/api/recordings/'+id+'/audio'" in page and b"token=" not in page
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        store.close()
