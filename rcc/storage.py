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
  text TEXT NOT NULL,
  speaker TEXT
);
CREATE INDEX IF NOT EXISTS idx_segments_rec ON segments(recording_id);
CREATE TABLE IF NOT EXISTS recording_hash_history (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  recording_id INTEGER NOT NULL REFERENCES recordings(id),
  path TEXT NOT NULL,
  previous_sha256 TEXT,
  sha256 TEXT NOT NULL,
  size INTEGER,
  mtime_ns INTEGER,
  kind TEXT NOT NULL,
  detected TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_hash_history_path ON recording_hash_history(path, id);
"""

MIGRATIONS = ["ALTER TABLE segments ADD COLUMN speaker TEXT"]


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
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(segments)")}
        for m in MIGRATIONS:
            col = m.split("ADD COLUMN")[1].strip().split()[0]
            if col not in cols:
                self.db.execute(m)
        self.db.commit()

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

    def latest_hash_observation(self, path) -> dict:
        row = self.db.execute(
            "SELECT * FROM recording_hash_history WHERE path=? ORDER BY id DESC LIMIT 1",
            (str(path),)).fetchone()
        return dict(row) if row else None

    def add_hash_observation(self, recording_id: int, path, sha256: str, *,
                             previous_sha256: str = None, size: int = None,
                             mtime_ns: int = None, kind: str = "observed") -> dict:
        p = str(path)
        cur = self.db.execute(
            "INSERT INTO recording_hash_history "
            "(recording_id, path, previous_sha256, sha256, size, mtime_ns, kind, detected) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (recording_id, p, previous_sha256, sha256, size, mtime_ns, kind,
             dt.datetime.now().isoformat(timespec="seconds")))
        self.db.commit()
        row = self.db.execute("SELECT * FROM recording_hash_history WHERE id=?",
                              (cur.lastrowid,)).fetchone()
        return dict(row)

    def hash_history(self, recording_id: int) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM recording_hash_history WHERE recording_id=? ORDER BY id",
            (recording_id,))]

    def find_by_sha(self, sha256: str) -> dict:
        row = self.db.execute(
            "SELECT * FROM recordings WHERE sha256=? AND status!='duplicate'", (sha256,)).fetchone()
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
            "INSERT INTO segments (recording_id, start, end, text, speaker) VALUES (?,?,?,?,?)",
            [(rid, float(s["start"]), float(s["end"]), s["text"], s.get("speaker")) for s in segments])
        self.db.commit()

    def segments(self, rid: int) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            "SELECT start, end, text, speaker FROM segments WHERE recording_id=? ORDER BY start", (rid,))]

    def set_speaker(self, rid: int, index: int, speaker: str):
        """Label segment `index` (0-based, in time order) of recording rid."""
        rows = self.db.execute(
            "SELECT id FROM segments WHERE recording_id=? ORDER BY start", (rid,)).fetchall()
        if not 0 <= index < len(rows):
            raise ValueError(f"segment index {index} out of range (0..{len(rows) - 1})")
        self.db.execute("UPDATE segments SET speaker=? WHERE id=?", (speaker, rows[index]["id"]))
        self.db.commit()

    def speakers(self, rid: int) -> list[str]:
        return [r["speaker"] for r in self.db.execute(
            "SELECT DISTINCT speaker FROM segments WHERE recording_id=? AND speaker IS NOT NULL"
            " ORDER BY speaker", (rid,))]

    def search(self, q: str, limit: int = 50) -> list[dict]:
        rows = self.db.execute(
            "SELECT s.start, s.end, s.text, s.speaker, r.id AS recording_id, r.filename"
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
