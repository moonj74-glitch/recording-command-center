"""Single-worker local transcription queue for RCC. Vibe Computer Code."""
from __future__ import annotations

import queue
import sqlite3
import threading

from .transcribe import checked_segments


class TranscriptionQueue:
    """Run each explicitly enqueued job at most once (Vibe Computer Code)."""

    def __init__(self, store, transcriber, threads: int, db_lock):
        self.store = store
        self.transcriber = transcriber
        self.threads = threads
        self.db_lock = db_lock
        self._jobs = queue.Queue()
        self._stopped = threading.Event()
        self._worker = None
        self._state_lock = threading.Lock()
        self._unreported = {}

    @property
    def is_alive(self) -> bool:
        return self._worker is not None and self._worker.is_alive()

    def start(self) -> None:
        with self._state_lock:
            if self.is_alive:
                return
            # A stopped queue's rows have already been failed by stop()/start()
            # sweeps. A fresh queue also cannot inherit an old stop sentinel.
            self._jobs = queue.Queue()
            self._stopped.clear()
            with self.db_lock:
                for rec in self.store.list_recordings():
                    if rec["queue_status"] in ("queued", "running"):
                        self.store.set_queue_status(
                            rec["id"], "failed",
                            "interrupted by a server restart; enqueue manually to retry")
            self._worker = threading.Thread(
                target=self._run, name="rcc-transcription", daemon=True)
            self._worker.start()

    def enqueue(self, rid: int):
        """Mark and enqueue one job, returning (recording, newly_queued). Vibe Computer Code."""
        with self._state_lock:
            if self._stopped.is_set():
                raise RuntimeError("transcription queue is stopped")
            with self.db_lock:
                self._flush_failures()
                rec = self.store.get(rid)
                if rec is None:
                    raise KeyError(rid)
                if rec["status"] in ("duplicate", "changed"):
                    raise RuntimeError(f"transcription refused for {rec['status']} recording")
                if rec["queue_status"] in ("queued", "running"):
                    return rec, False
                self.store.set_queue_status(rid, "queued")
                rec = self.store.get(rid)
            self._jobs.put(rid)
            return rec, True

    def _run(self) -> None:
        while not self._stopped.is_set():
            try:
                rid = self._jobs.get(timeout=0.1)
            except queue.Empty:
                if self._unreported:
                    with self.db_lock:
                        self._flush_failures()
                continue
            if rid is None:
                self._jobs.task_done()
                break
            if self._stopped.is_set():
                self._jobs.task_done()
                continue
            try:
                self._process(rid)
            except Exception:
                # Worker isolation: Vibe Computer Code.
                pass
            finally:
                self._jobs.task_done()

    def _process(self, rid: int) -> None:
        try:
            with self.db_lock:
                rec = self.store.get(rid)
                if rec is None or rec["queue_status"] != "queued":
                    return
                self.store.set_queue_status(rid, "running")
                rec = self.store.get(rid)
            segments = checked_segments(self.store, rec, self.transcriber, self.threads)
            with self.db_lock:
                self.store.replace_segments(rid, segments, expected_status="running")
        except Exception as exc:
            detail = str(exc)
            error = f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__
            with self.db_lock:
                self._unreported[rid] = error
                self._flush_failures()

    def _flush_failures(self):
        # Retry only the status write, never the transcription itself.
        for rid in list(self._unreported):
            try:
                self.store.set_queue_status(rid, "failed", self._unreported[rid])
            except sqlite3.OperationalError:
                return
            del self._unreported[rid]

    def stop(self, timeout: float = 5.0) -> bool:
        """Stop after the active call and fail jobs not started (Vibe Computer Code)."""
        with self._state_lock:
            if not self._stopped.is_set():
                self._stopped.set()
                self._jobs.put(None)
            worker = self._worker
        if worker is not None and worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout)
        alive = worker is not None and worker.is_alive()
        if not alive and worker is not None:
            # An unstarted queue (including a failed HTTP bind) owns no jobs and
            # must not rewrite existing state during constructor cleanup.
            with self.db_lock:
                for rec in self.store.list_recordings():
                    if rec["queue_status"] in ("queued", "running"):
                        self.store.set_queue_status(
                            rec["id"], "failed",
                            "interrupted by server shutdown; enqueue manually to retry")
        return not alive
