"""FTS5 search and fallback regressions. Vibe Computer Code."""
from __future__ import annotations

import sqlite3

import pytest

import rcc.storage as storage
from rcc.storage import Store


def test_fts5_keywords_phrases_injection_and_replace(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    if not store.fts5_available:
        store.close()
        pytest.skip("SQLite was built without FTS5; fallback is tested separately")
    rec = store.add_recording("a.wav", tmp_path / "a.wav")
    store.replace_segments(rec["id"], [
        {"start": 0.0, "end": 1.0, "text": "the porch light was on"},
        {"start": 1.0, "end": 2.0, "text": "we talked about the storm"},
        {"start": 2.0, "end": 3.0, "text": "light rain before the porch"},
    ])
    try:
        assert {r["text"] for r in store.search("porch")} == {
            "the porch light was on", "light rain before the porch"}
        assert {r["text"] for r in store.search("porch light")} == {
            "the porch light was on", "light rain before the porch"}
        assert [r["text"] for r in store.search('"porch light"')] == [
            "the porch light was on"]
        assert store.search('"light porch"') == []

        for query in ('" OR 1=1 --', "porch NEAR/0 light", "*", '"unterminated', "%_"):
            assert store.search(query) == []

        store.replace_segments(rec["id"], [
            {"start": 0.0, "end": 1.0, "text": "replacement needle"}])
        assert store.search("porch") == []
        assert store.search("storm") == []
        assert [r["text"] for r in store.search("needle")] == ["replacement needle"]
    finally:
        store.close()

    reopened = Store(tmp_path / "db.sqlite")
    try:
        assert reopened.fts5_available
        assert [r["text"] for r in reopened.search("needle")] == ["replacement needle"]
    finally:
        reopened.close()


def test_missing_fts5_uses_literal_fallback_and_allows_replacement(tmp_path, monkeypatch):
    def missing(db):
        raise sqlite3.OperationalError("no such module: fts5")

    monkeypatch.setattr(storage, "_create_fts", missing)
    store = Store(tmp_path / "db.sqlite")
    try:
        assert store.fts5_available is False
        rec = store.add_recording("a.wav", tmp_path / "a.wav")
        store.replace_segments(rec["id"], [
            {"start": 0.0, "end": 1.0, "text": "the porch light was on"},
            {"start": 1.0, "end": 2.0, "text": "storm words"},
        ])
        assert len(store.search("storm")) == 1
        assert len(store.search('"porch light"')) == 1
        assert store.search("%") == []
        store.replace_segments(rec["id"], [
            {"start": 0.0, "end": 1.0, "text": "new words"}])
        assert store.search("storm") == []
        assert len(store.search("new")) == 1
    finally:
        store.close()


@pytest.mark.parametrize("message", ["disk I/O error", "no such module: other"])
def test_unrelated_sqlite_errors_do_not_trigger_fallback(tmp_path, monkeypatch, message):
    def broken(db):
        raise sqlite3.OperationalError(message)

    monkeypatch.setattr(storage, "_create_fts", broken)
    with pytest.raises(sqlite3.OperationalError, match=message):
        Store(tmp_path / "db.sqlite")
