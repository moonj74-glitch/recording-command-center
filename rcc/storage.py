"""SQLite store for recordings and transcript segments. Stdlib only, local only."""
from __future__ import annotations

import datetime as dt
import functools
import hashlib
import os
import re
import sqlite3
import threading
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS recordings (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  filename TEXT NOT NULL,
  path TEXT NOT NULL UNIQUE,
  sha256 TEXT,
  duration REAL,
  status TEXT NOT NULL DEFAULT 'new',
  queue_status TEXT NOT NULL DEFAULT 'idle',
  queue_error TEXT,
  duplicate_of INTEGER REFERENCES recordings(id),
  created TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_recordings_sha ON recordings(sha256);
CREATE TABLE IF NOT EXISTS segments (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  recording_id INTEGER NOT NULL REFERENCES recordings(id),
  start REAL NOT NULL,
  end REAL NOT NULL,
  text TEXT NOT NULL,
  speaker TEXT,
  speaker_manual INTEGER NOT NULL DEFAULT 0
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
CREATE TABLE IF NOT EXISTS rcc_meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
"""

FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS segments_fts USING fts5(
  text,
  content='segments',
  content_rowid='id'
);
CREATE TRIGGER IF NOT EXISTS segments_fts_insert AFTER INSERT ON segments BEGIN
  INSERT INTO segments_fts(rowid, text) VALUES (new.id, new.text);
END;
CREATE TRIGGER IF NOT EXISTS segments_fts_delete AFTER DELETE ON segments BEGIN
  INSERT INTO segments_fts(segments_fts, rowid, text)
  VALUES ('delete', old.id, old.text);
END;
CREATE TRIGGER IF NOT EXISTS segments_fts_update AFTER UPDATE OF text ON segments BEGIN
  INSERT INTO segments_fts(segments_fts, rowid, text)
  VALUES ('delete', old.id, old.text);
  INSERT INTO segments_fts(rowid, text) VALUES (new.id, new.text);
END;
"""

FTS_TRIGGER_CLEANUP = """
DROP TRIGGER IF EXISTS segments_fts_insert;
DROP TRIGGER IF EXISTS segments_fts_delete;
DROP TRIGGER IF EXISTS segments_fts_update;
"""

MIGRATIONS = {
    "segments": [
        "ALTER TABLE segments ADD COLUMN speaker TEXT",
        "ALTER TABLE segments ADD COLUMN speaker_manual INTEGER NOT NULL DEFAULT 0",
    ],
    "recordings": [
        "ALTER TABLE recordings ADD COLUMN queue_status TEXT NOT NULL DEFAULT 'idle'",
        "ALTER TABLE recordings ADD COLUMN queue_error TEXT",
        "ALTER TABLE recordings ADD COLUMN duplicate_of INTEGER",
    ],
}

QUEUE_STATES = frozenset({"idle", "queued", "running", "transcribed", "failed"})


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _like(q: str) -> str:
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _create_fts(db) -> None:
    """Initialize FTS once; an already-ready index causes no write on open."""
    objects = {row["name"] for row in db.execute(
        "SELECT name FROM sqlite_master WHERE name IN "
        "('segments_fts','segments_fts_insert','segments_fts_delete','segments_fts_update')")}
    ready = db.execute(
        "SELECT 1 FROM rcc_meta WHERE key='fts_rebuilt' AND value='1'").fetchone()
    if ready and len(objects) == 4:
        return
    db.executescript(FTS_SCHEMA)
    db.execute("INSERT INTO segments_fts(segments_fts) VALUES ('rebuild')")
    db.execute("INSERT OR REPLACE INTO rcc_meta (key,value) VALUES ('fts_rebuilt','1')")


def _fts5_unavailable(exc: sqlite3.OperationalError) -> bool:
    message = str(exc).lower()
    return "fts5" in message and "no such module" in message


def _fts_query(q: str):
    """Turn literal keywords or a quoted phrase into safe FTS syntax. Vibe Computer Code."""
    stripped = q.strip()
    phrase = len(stripped) >= 2 and stripped[0] == stripped[-1] == '"'
    value = stripped[1:-1] if phrase else stripped
    tokens = re.findall(r"\w+", value, flags=re.UNICODE)
    if not tokens:
        return None
    if phrase:
        return '"' + " ".join(tokens) + '"'
    return " AND ".join(f'"{token}"' for token in tokens)


def _synchronized(method):
    """Serialize access to one Store connection (Vibe Computer Code)."""
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return wrapper


class Store:
    def __init__(self, db_path):
        self._lock = threading.RLock()
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(self.path), check_same_thread=False, timeout=30.0)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        for table, migrations in MIGRATIONS.items():
            cols = {r["name"] for r in self.db.execute(f"PRAGMA table_info({table})")}
            for migration in migrations:
                col = migration.split("ADD COLUMN")[1].strip().split()[0]
                if col not in cols:
                    self.db.execute(migration)
                    if table == "segments" and col == "speaker_manual":
                        self.db.execute(
                            "UPDATE segments SET speaker_manual=1 WHERE speaker IS NOT NULL")
        try:
            _create_fts(self.db)
        except sqlite3.OperationalError as exc:
            message = str(exc).lower()
            if "locked" in message or "busy" in message:
                # A concurrent writer must not crash search/stats/export. Literal
                # LIKE remains available; the next open can finish FTS setup.
                self.db.rollback()
                self.fts5_available = False
            elif _fts5_unavailable(exc):
                self.fts5_available = False
                self.db.executescript(FTS_TRIGGER_CLEANUP)
            else:
                raise
        else:
            self.fts5_available = True
        self.db.commit()

    @_synchronized
    def close(self):
        self.db.close()

    @_synchronized
    def backup(self, destination) -> Path:
        """Create a consistent new SQLite snapshot without overwriting (Vibe Computer Code)."""
        destination = Path(destination)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        fd = os.open(str(destination), flags, 0o600)
        try:
            os.close(fd)
            fd = None
            target = sqlite3.connect(str(destination))
            try:
                self.db.backup(target)
            finally:
                target.close()
        except Exception:
            if fd is not None:
                os.close(fd)
            destination.unlink(missing_ok=True)
            raise
        return destination

    @_synchronized
    def add_recording(self, filename: str, path, sha256: str = None, duration: float = None) -> dict:
        """Register distinct bytes or a linked duplicate without replacing paths. Vibe Computer Code."""
        p = str(Path(path))
        try:
            self.db.execute("BEGIN IMMEDIATE")
            original = self.find_by_sha(sha256) if sha256 else None
            status = "duplicate" if original else "new"
            self.db.execute(
                "INSERT INTO recordings "
                "(filename, path, sha256, duration, status, duplicate_of, created)"
                " VALUES (?,?,?,?,?,?,?)",
                (filename, p, sha256, duration, status,
                 original["id"] if original else None,
                 dt.datetime.now().isoformat(timespec="seconds")))
            self.db.commit()
        except sqlite3.IntegrityError:
            self.db.rollback()
            raise ValueError(f"already registered: {p}")
        except Exception:
            self.db.rollback()
            raise
        return self.get_recording_by_path(p)

    @_synchronized
    def get_recording_by_path(self, path: str) -> dict:
        row = self.db.execute("SELECT * FROM recordings WHERE path=?", (str(path),)).fetchone()
        return dict(row) if row else None

    @_synchronized
    def latest_hash_observation(self, path) -> dict:
        row = self.db.execute(
            "SELECT * FROM recording_hash_history WHERE path=? ORDER BY id DESC LIMIT 1",
            (str(path),)).fetchone()
        return dict(row) if row else None

    @_synchronized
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

    @_synchronized
    def hash_history(self, recording_id: int) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM recording_hash_history WHERE recording_id=? ORDER BY id",
            (recording_id,))]

    @_synchronized
    def find_by_sha(self, sha256: str) -> dict:
        row = self.db.execute(
            "SELECT * FROM recordings WHERE sha256=? AND status!='duplicate'"
            " ORDER BY id LIMIT 1", (sha256,)).fetchone()
        return dict(row) if row else None

    @_synchronized
    def get(self, rid: int) -> dict:
        row = self.db.execute("SELECT * FROM recordings WHERE id=?", (rid,)).fetchone()
        return dict(row) if row else None

    @_synchronized
    def list_recordings(self) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM recordings ORDER BY created DESC, id DESC")]

    @_synchronized
    def set_status(self, rid: int, status: str):
        self.db.execute("UPDATE recordings SET status=? WHERE id=?", (status, rid))
        self.db.commit()

    @_synchronized
    def set_queue_status(self, rid: int, state: str, error: str = None):
        """Set web-queue state and its user-visible error (Vibe Computer Code)."""
        if state not in QUEUE_STATES:
            raise ValueError(f"unknown transcription queue state: {state}")
        if state != "failed":
            error = None
        elif not error:
            error = "transcription failed"
        self.db.execute(
            "UPDATE recordings SET "
            "status=CASE WHEN status IN ('duplicate','changed') THEN status ELSE ? END, "
            "queue_status=?, queue_error=? WHERE id=?",
            (state, state, error, rid))
        self.db.commit()

    @_synchronized
    def set_duration(self, rid: int, duration: float):
        self.db.execute("UPDATE recordings SET duration=? WHERE id=?", (duration, rid))
        self.db.commit()

    @_synchronized
    def replace_segments(self, rid: int, segments: list[dict]):
        """Preserve every manual label or fail before deletion (Vibe Computer Code)."""
        old_manual = self.db.execute(
            "SELECT start, speaker FROM segments WHERE recording_id=? AND speaker_manual=1"
            " ORDER BY start", (rid,)).fetchall()
        available = list(old_manual)
        rows = []
        for segment in sorted(segments, key=lambda item: float(item["start"])):
            start = float(segment["start"])
            speaker = segment.get("speaker")
            manual = False
            near = min(available, key=lambda row: abs(row["start"] - start), default=None)
            if near is not None and abs(near["start"] - start) <= 0.5:
                speaker = near["speaker"]
                manual = True
                available.remove(near)
            rows.append((rid, start, float(segment["end"]), segment["text"],
                         speaker, int(manual)))
        if available:
            raise ValueError(
                "manual speaker labels cannot be preserved with the new segmentation; "
                "the existing transcript was left unchanged")
        try:
            self.db.execute("DELETE FROM segments WHERE recording_id=?", (rid,))
            self.db.executemany(
                "INSERT INTO segments "
                "(recording_id, start, end, text, speaker, speaker_manual) VALUES (?,?,?,?,?,?)",
                rows)
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

    @_synchronized
    def segments(self, rid: int) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            "SELECT start, end, text, speaker, speaker_manual FROM segments "
            "WHERE recording_id=? ORDER BY start", (rid,))]

    @_synchronized
    def set_speaker(self, rid: int, index: int, speaker: str):
        """Label segment `index` (0-based, in time order) of recording rid."""
        speaker = speaker or None
        rows = self.db.execute(
            "SELECT id FROM segments WHERE recording_id=? ORDER BY start", (rid,)).fetchall()
        if not 0 <= index < len(rows):
            raise ValueError(f"segment index {index} out of range (0..{len(rows) - 1})")
        self.db.execute(
            "UPDATE segments SET speaker=?, speaker_manual=1 WHERE id=?",
            (speaker, rows[index]["id"]))
        self.db.commit()

    @_synchronized
    def speakers(self, rid: int) -> list[str]:
        return [r["speaker"] for r in self.db.execute(
            "SELECT DISTINCT speaker FROM segments WHERE recording_id=? AND speaker IS NOT NULL"
            " ORDER BY speaker", (rid,))]

    @_synchronized
    def search(self, q: str, limit: int = 50) -> list[dict]:
        """Search literal keywords/phrases through FTS5 or literal LIKE fallback. Vibe Computer Code."""
        limit = int(limit)
        if limit <= 0 or not q.strip():
            return []
        if self.fts5_available:
            expression = _fts_query(q)
            if expression is None:
                return []
            rows = self.db.execute(
                "SELECT s.start, s.end, s.text, s.speaker, r.id AS recording_id, r.filename"
                " FROM segments_fts JOIN segments s ON s.id=segments_fts.rowid"
                " JOIN recordings r ON r.id=s.recording_id"
                " WHERE segments_fts MATCH ?"
                " ORDER BY r.created DESC, s.start LIMIT ?",
                (expression, limit)).fetchall()
        else:
            stripped = q.strip()
            if len(stripped) >= 2 and stripped[0] == stripped[-1] == '"':
                stripped = stripped[1:-1]
            rows = self.db.execute(
                "SELECT s.start, s.end, s.text, s.speaker, r.id AS recording_id, r.filename"
                " FROM segments s JOIN recordings r ON r.id=s.recording_id"
                " WHERE s.text LIKE ? ESCAPE '\\' ORDER BY r.created DESC, s.start LIMIT ?",
                (_like(stripped), limit)).fetchall()
        return [dict(r) for r in rows]

    @_synchronized
    def stats(self) -> dict:
        recs = self.db.execute("SELECT COUNT(*) c, COALESCE(SUM(duration),0) d FROM recordings").fetchone()
        segs = self.db.execute("SELECT COUNT(*) c FROM segments").fetchone()
        by_status = {r["status"]: r["c"] for r in self.db.execute(
            "SELECT status, COUNT(*) c FROM recordings GROUP BY status")}
        return {"recordings": recs["c"], "total_seconds": round(recs["d"], 1),
                "segments": segs["c"], "by_status": by_status}
