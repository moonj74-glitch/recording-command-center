"""SQLite store for recordings and transcript segments. Stdlib only, local only."""
from __future__ import annotations

import datetime as dt
import hashlib
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS recordings (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  filename TEXT NOT NULL,
  path TEXT NOT NULL UNIQUE,
  sha256 TEXT,
  duration REAL,
  status TEXT NOT NULL DEFAULT 'new',
  created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS segments (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  recording_id INTEGER NOT NULL REFERENCES recordings(id),
  start REAL NOT NULL,
  end REAL NOT NULL,
  text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_segments_rec ON segments(recording_id);
"""


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _like(q: str) -> str:
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


class Store:
    def __init__(self, db_path):
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(self.path), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def close(self):
        self.db.close()

    def add_recording(self, filename: str, path, sha256: str = None, duration: float = None) -> dict:
        p = str(Path(path))
        try:
            self.db.execute(
                "INSERT INTO recordings (filename, path, sha256, duration, status, created)"
                " VALUES (?,?,?,?, 'new', ?)",
                (filename, p, sha256, duration, dt.datetime.now().isoformat(timespec="seconds")))
            self.db.commit()
        except sqlite3.IntegrityError:
            raise ValueError(f"already registered: {p}")
        return self.get_recording_by_path(p)

    def get_recording_by_path(self, path: str) -> dict:
        row = self.db.execute("SELECT * FROM recordings WHERE path=?", (str(path),)).fetchone()
        return dict(row) if row else None

    def get(self, rid: int) -> dict:
        row = self.db.execute("SELECT * FROM recordings WHERE id=?", (rid,)).fetchone()
        return dict(row) if row else None

    def list_recordings(self) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM recordings ORDER BY created DESC, id DESC")]

    def set_status(self, rid: int, status: str):
        self.db.execute("UPDATE recordings SET status=? WHERE id=?", (status, rid))
        self.db.commit()

    def set_duration(self, rid: int, duration: float):
        self.db.execute("UPDATE recordings SET duration=? WHERE id=?", (duration, rid))
        self.db.commit()

    def replace_segments(self, rid: int, segments: list[dict]):
        self.db.execute("DELETE FROM segments WHERE recording_id=?", (rid,))
        self.db.executemany(
            "INSERT INTO segments (recording_id, start, end, text) VALUES (?,?,?,?)",
            [(rid, float(s["start"]), float(s["end"]), s["text"]) for s in segments])
        self.db.commit()

    def segments(self, rid: int) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            "SELECT start, end, text FROM segments WHERE recording_id=? ORDER BY start", (rid,))]

    def search(self, q: str, limit: int = 50) -> list[dict]:
        rows = self.db.execute(
            "SELECT s.start, s.end, s.text, r.id AS recording_id, r.filename"
            " FROM segments s JOIN recordings r ON r.id=s.recording_id"
            " WHERE s.text LIKE ? ESCAPE '\\' ORDER BY r.created DESC LIMIT ?",
            (_like(q), limit)).fetchall()
        return [dict(r) for r in rows]

    def stats(self) -> dict:
        recs = self.db.execute("SELECT COUNT(*) c, COALESCE(SUM(duration),0) d FROM recordings").fetchone()
        segs = self.db.execute("SELECT COUNT(*) c FROM segments").fetchone()
        by_status = {r["status"]: r["c"] for r in self.db.execute(
            "SELECT status, COUNT(*) c FROM recordings GROUP BY status")}
        return {"recordings": recs["c"], "total_seconds": round(recs["d"], 1),
                "segments": segs["c"], "by_status": by_status}
