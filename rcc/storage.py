"""SQLite store for recordings and transcript segments. Stdlib only, local only."""
from __future__ import annotations

import datetime as dt
import functools
import hashlib
import os
import re
import sqlite3
import threading
import time
import unicodedata
from bisect import bisect_left, bisect_right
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
        "ALTER TABLE recordings ADD COLUMN revision INTEGER NOT NULL DEFAULT 0",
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


def _is_lock_error(exc: sqlite3.OperationalError) -> bool:
    message = str(exc).lower()
    return "locked" in message or "busy" in message


def _fts5_supported() -> bool:
    """Probe FTS5 module availability on a scratch in-memory connection.

    Deliberately independent of the target database, its rcc_meta marker, and
    its lock state, so a ready-marker can never mask a build without FTS5.
    Uses its own connection so the probe never writes to or locks the real
    database. Vibe Computer Code.
    """
    probe = sqlite3.connect(":memory:")
    try:
        probe.execute("CREATE VIRTUAL TABLE rcc_fts5_probe USING fts5(x)")
    except sqlite3.OperationalError as exc:
        if _fts5_unavailable(exc):
            return False
        raise
    finally:
        probe.close()
    return True


def _fts_query(q: str):
    """Turn literal keywords or a quoted phrase into safe FTS syntax. Vibe Computer Code."""
    stripped = q.strip()
    phrase = len(stripped) >= 2 and stripped[0] == stripped[-1] == '"'
    value = stripped[1:-1] if phrase else stripped
    tokens = re.findall(r"\w+", unicodedata.normalize("NFC", value), flags=re.UNICODE)
    if not tokens:
        return None
    if phrase:
        return '"' + " ".join(tokens) + '"'
    return " AND ".join(f'"{token}"' for token in tokens)


# Methods that remain callable on a degraded (not fully initialized) store.
DEGRADED_METHODS = frozenset({"close"})


def _synchronized(method):
    """Serialize access to one Store connection (Vibe Computer Code)."""
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            if not self.init_complete and method.__name__ not in DEGRADED_METHODS:
                raise RuntimeError(
                    "database initialization is incomplete because another process "
                    "holds a write lock on this database; close it and retry shortly")
            return method(self, *args, **kwargs)
    return wrapper


class Store:
    def __init__(self, db_path, timeout: float = 30.0):
        self._lock = threading.RLock()
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(self.path), check_same_thread=False, timeout=timeout)
        self.db.row_factory = sqlite3.Row
        self.fts5_available = False
        self.init_complete = False
        self._schema_ready = False
        self._initialize_with_busy_tolerance(float(timeout))
        self.db.commit()

    def _initialize_with_busy_tolerance(self, window: float) -> None:
        """Run schema, migration, and FTS setup with locked/busy tolerance.

        A concurrent writer must not hang or crash the open: locked/busy errors
        are retried until the configurable busy window (seconds) elapses. If the
        schema stage is still blocked then, the store opens degraded
        (init_complete False) so a later open can finish setup; if only FTS
        setup is blocked, the store stays fully usable with the literal LIKE
        fallback. Any other OperationalError — genuine corruption or I/O
        failure — is raised unchanged, never swallowed. Vibe Computer Code.
        """
        deadline = time.monotonic() + max(window, 0.0)
        # Short per-attempt busy timeout keeps each retry responsive while the
        # window above bounds the total wait. Verified on CPython 3.15 that
        # PRAGMA busy_timeout overrides the connect() timeout; on builds where
        # it does not, each attempt simply waits the full connect timeout.
        attempt_ms = int(min(max(window, 0.05), 0.25) * 1000)
        try:
            while True:
                try:
                    self.db.execute(f"PRAGMA busy_timeout={attempt_ms}")
                    self._initialize()
                    self.init_complete = True
                    return
                except sqlite3.OperationalError as exc:
                    self.db.rollback()
                    if not _is_lock_error(exc):
                        raise
                    if time.monotonic() >= deadline:
                        self.fts5_available = False
                        # Schema done but FTS blocked: keep every method usable
                        # on the LIKE fallback; the next open finishes FTS.
                        # Schema itself blocked: open degraded instead of
                        # hanging 30s and crashing with a raw OperationalError.
                        self.init_complete = self._schema_ready
                        return
                    time.sleep(min(0.05, max(deadline - time.monotonic(), 0.0)))
        finally:
            self.db.execute(f"PRAGMA busy_timeout={int(max(window, 0.0) * 1000)}")

    def _initialize(self) -> None:
        """Create/migrate the schema, then set up FTS when the build supports it."""
        self.fts5_available = False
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
        # Revision 1 is accepted from old tabs with no revision. A migrated
        # transcript already existed before this server began tracking edits.
        legacy = ("revision=0 AND EXISTS "
                  "(SELECT 1 FROM segments WHERE recording_id=recordings.id)")
        if self.db.execute(f"SELECT 1 FROM recordings WHERE {legacy} LIMIT 1").fetchone():
            self.db.execute(f"UPDATE recordings SET revision=2 WHERE {legacy}")
        self._schema_ready = True
        # FTS capability is probed directly, never inferred from the rcc_meta
        # marker, so an FTS5-less build always fails closed to LIKE search.
        if not _fts5_supported():
            try:
                self.db.executescript(FTS_TRIGGER_CLEANUP)
            except sqlite3.OperationalError as exc:
                if not _is_lock_error(exc):
                    raise
            return
        try:
            _create_fts(self.db)
        except sqlite3.OperationalError as exc:
            if _fts5_unavailable(exc) and not _is_lock_error(exc):
                # Defensive: the probe passed but the module vanished.
                self.fts5_available = False
                self.db.executescript(FTS_TRIGGER_CLEANUP)
                return
            raise
        self.fts5_available = True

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
        """The first recording with these bytes that is transcribed, or still can be: one whose file is gone can't."""
        for row in self.db.execute("SELECT * FROM recordings WHERE sha256=? AND status NOT IN ('duplicate', 'changed')"
                                   " ORDER BY id", (sha256,)).fetchall():
            try:
                if sha256_file(Path(row["path"])) == sha256:
                    return dict(row)
            except FileNotFoundError:
                # An archived transcript remains usable even after removal.
                if self.segments(row["id"]):
                    return dict(row)
            except OSError:
                continue  # an unreadable original cannot stand in for this copy
        return None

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
        self.db.execute("UPDATE recordings SET status=? WHERE id=? AND status!='changed'", (status, rid))
        self.db.commit()

    @_synchronized
    def claim_transcription(self, rid: int) -> bool:
        claim = self.db.execute("UPDATE recordings SET status='transcribing' WHERE id=? AND status='new'", (rid,))
        self.db.commit()
        return claim.rowcount == 1

    @_synchronized
    def prepare_import(self, rec, digest):
        """Only adopt a stable baseline for a never-transcribed legacy row."""
        rid = rec["id"]
        if not rec["sha256"] and rec["status"] == "new":
            with self.db:
                self.db.execute("UPDATE recordings SET sha256=? WHERE id=? AND sha256 IS NULL "
                                "AND status='new' AND NOT EXISTS "
                                "(SELECT 1 FROM segments WHERE recording_id=?)", (digest, rid, rid))
        elif rec["status"] == "duplicate" and rec["sha256"] == digest:
            # Recheck under the writer lock so only one surviving copy becomes primary.
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                owner = self.find_by_sha(digest)
                self.db.execute("UPDATE recordings SET status=?, duplicate_of=? "
                                "WHERE id=? AND status='duplicate'",
                                ("duplicate" if owner else "new", owner["id"] if owner else None, rid))
        return self.get(rid)

    @_synchronized
    def set_queue_status(self, rid: int, state: str, error: str = None):
        """Set web-queue state and its user-visible error (Vibe Computer Code)."""
        if state not in QUEUE_STATES:
            raise ValueError(f"unknown transcription queue state: {state}")
        if state != "failed":
            error = None
        elif not error:
            error = "transcription failed"
        with self.db:
            if state == "queued":
                self.db.execute("BEGIN IMMEDIATE")
                if self.get(rid)["status"] in ("transcribing", "duplicate", "changed"):
                    raise RuntimeError("recording unavailable or already being transcribed")
            self.db.execute(
                "UPDATE recordings SET "
                "status=CASE WHEN status IN ('duplicate','changed') THEN status ELSE ? END, "
                "queue_status=?, queue_error=? WHERE id=?",
                (state, state, error, rid))

    @_synchronized
    def set_duration(self, rid: int, duration: float):
        self.db.execute("UPDATE recordings SET duration=? WHERE id=?", (duration, rid))
        self.db.commit()

    @_synchronized
    def replace_segments(self, rid: int, segments: list[dict], *, expected_status=None):
        """Preserve every manual label or fail before deletion (Vibe Computer Code)."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if expected_status and self.get(rid)["status"] != expected_status:
                raise ValueError("recording changed during transcription; transcript left unchanged")
            self._replace_segments(rid, segments)
            self.db.execute("UPDATE recordings SET revision=revision+1 WHERE id=?", (rid,))
            if expected_status == "running":
                self.db.execute("UPDATE recordings SET status='transcribed', queue_status='transcribed', "
                                "queue_error=NULL WHERE id=?", (rid,))
            elif expected_status:
                self.db.execute("UPDATE recordings SET status='transcribed' WHERE id=?", (rid,))

    def _replace_segments(self, rid, segments):
        old_manual = self.db.execute(
            "SELECT start, speaker FROM segments WHERE recording_id=? AND speaker_manual=1"
            " ORDER BY start", (rid,)).fetchall()
        # Match from each human label to its closest line, not the first
        # line within half a second. Never guess on a tie or a collision.
        ordered = sorted(segments, key=lambda item: float(item["start"]))
        starts = [float(s["start"]) for s in ordered]
        labels = {}
        for old in old_manual:
            start = old["start"]
            left = bisect_left(starts, start - 0.5)
            right = bisect_right(starts, start + 0.5)
            nearby = sorted((abs(starts[i] - start), i)
                            for i in range(left, right))
            if (not nearby or nearby[0][1] in labels
                    or (len(nearby) > 1 and nearby[1][0] - nearby[0][0] < 1e-9)):
                raise ValueError(
                    "manual speaker labels cannot be preserved with the new segmentation; "
                    "the existing transcript was left unchanged")
            labels[nearby[0][1]] = old["speaker"]
        rows = []
        for i, segment in enumerate(ordered):
            start = float(segment["start"])
            speaker = labels.get(i, segment.get("speaker"))
            manual = i in labels
            rows.append((rid, start, float(segment["end"]), segment["text"],
                         speaker, int(manual)))
        self.db.execute("DELETE FROM segments WHERE recording_id=?", (rid,))
        self.db.executemany(
            "INSERT INTO segments "
            "(recording_id, start, end, text, speaker, speaker_manual) VALUES (?,?,?,?,?,?)",
            rows)

    @_synchronized
    def has_words(self, rid):
        return self.db.execute("SELECT 1 FROM segments WHERE recording_id=? LIMIT 1", (rid,)).fetchone() is not None

    @_synchronized
    def segments(self, rid: int) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            "SELECT start, end, text, speaker, speaker_manual FROM segments "
            "WHERE recording_id=? ORDER BY start, id", (rid,))]

    @_synchronized
    def set_speaker(self, rid: int, index: int, speaker: str, *, revision=None):
        """Label segment `index` (0-based, in time order) of recording rid."""
        speaker = speaker or None
        if speaker and len(speaker) > 200:
            raise ValueError("speaker name is too long (200 letters at most)")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if revision is not None and self.get(rid)["revision"] != revision:
                raise ValueError("Transcript changed; reopen it before naming the speaker.")
            rows = self.db.execute(
                "SELECT id FROM segments WHERE recording_id=? ORDER BY start, id", (rid,)).fetchall()
            if not 0 <= index < len(rows):
                raise ValueError(f"segment index {index} out of range (0..{len(rows) - 1})")
            self.db.execute(
                "UPDATE segments SET speaker=?, speaker_manual=1 WHERE id=?",
                (speaker, rows[index]["id"]))
            self.db.execute("UPDATE recordings SET revision=revision+1 WHERE id=?", (rid,))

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
            try:
                rows = self.db.execute(
                    "SELECT s.start, s.end, s.text, s.speaker, r.id AS recording_id, r.filename"
                    " FROM segments_fts JOIN segments s ON s.id=segments_fts.rowid"
                    " JOIN recordings r ON r.id=s.recording_id"
                    " WHERE segments_fts MATCH ?"
                    " ORDER BY r.created DESC, s.start LIMIT ?",
                    (expression, limit)).fetchall()
            except sqlite3.OperationalError as exc:
                if not _fts5_unavailable(exc):
                    raise
                # Fail closed: an SQLite build without FTS5 must never crash
                # search, even if capability detection was wrong or stale.
                self.fts5_available = False
                return self._like_search(q, limit)
            return [dict(r) for r in rows]
        return self._like_search(q, limit)

    @_synchronized
    def _like_search(self, q: str, limit: int) -> list[dict]:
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
