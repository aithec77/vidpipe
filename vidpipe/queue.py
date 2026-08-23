"""SQLite-backed job queue and runner.

The queue is durable on purpose: "the update path cannot break existing queue
 or UI state" is only true if the queue survives a process restart. WAL mode
plus a short busy timeout is enough for a single-user desktop app.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Set

from .config import Config
from .events import NULL_BUS, EventBus
from .pipeline import Pipeline
from .telemetry import Telemetry
from .ytdlp import YtdlpManager

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id       TEXT PRIMARY KEY,
    url      TEXT NOT NULL,
    status   TEXT NOT NULL,
    options  TEXT NOT NULL DEFAULT '{}',
    result   TEXT,
    error    TEXT,
    title    TEXT,
    path     TEXT,
    level    INTEGER,
    tries    INTEGER NOT NULL DEFAULT 0,
    created  REAL NOT NULL,
    started  REAL,
    finished REAL
);
CREATE INDEX IF NOT EXISTS jobs_status_created ON jobs(status, created);
"""
PENDING, RUNNING, DONE, FAILED, CANCELLED = "pending", "running", "done", "failed", "cancelled"
ACTIVE_STATES = (PENDING, RUNNING)


def deep_merge(base: Dict[str, Any], extra: Dict[str, Any]) -> Dict[str, Any]:
    merged = dict(base)
    for key, value in (extra or {}).items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


class JobStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._connect() as conn:
            conn.executescript(SCHEMA)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.path), timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=15000")
            conn.execute("PRAGMA synchronous=NORMAL")
            yield conn
        finally:
            conn.close()

    @staticmethod
    def _row(row: sqlite3.Row) -> Dict[str, Any]:
        item = dict(row)
        for key in ("options", "result", "error"):
            raw = item.get(key)
            if isinstance(raw, str) and raw:
                try:
                    item[key] = json.loads(raw)
                except json.JSONDecodeError:
                    item[key] = {"raw": raw}
        return item

    def add(self, url: str, options: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        job_id = uuid.uuid4().hex[:12]
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO jobs (id, url, status, options, created) VALUES (?,?,?,?,?)",
                (job_id, url, PENDING, json.dumps(options or {}), now),
            )
        return {"id": job_id, "url": url, "status": PENDING, "options": options or {}, "created": now}

    def get(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return self._row(row) if row else None

    def list_jobs(self, status: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        query = "SELECT * FROM jobs"
        params: List[Any] = []
        if status:
            query += " WHERE status=?"
            params.append(status)
        query += " ORDER BY created DESC LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._row(row) for row in rows]

    def claim(self) -> Optional[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT * FROM jobs WHERE status=? ORDER BY created LIMIT 1", (PENDING,)
                ).fetchone()
                if row is None:
                    conn.execute("COMMIT")
                    return None
                conn.execute(
                    "UPDATE jobs SET status=?, started=?, tries=tries+1 WHERE id=?",
                    (RUNNING, time.time(), row["id"]),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return self._row(row)

    def finish(self, job_id: str, status: str, result: Optional[Dict[str, Any]] = None) -> None:
        payload = result or {}
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE jobs SET status=?, result=?, error=?, title=?, path=?, level=?, finished=? WHERE id=?",
                (
                    status, json.dumps(payload), json.dumps(payload.get("error")) if payload.get("error") else None,
                    payload.get("title"), payload.get("path"), payload.get("level"),
                    time.time(), job_id,
                ),
            )

    def cancel(self, job_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                "UPDATE jobs SET status=?, finished=? WHERE id=? AND status=?",
                (CANCELLED, time.time(), job_id, PENDING),
            )
            return cursor.rowcount > 0

    def requeue(self, job_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                "UPDATE jobs SET status=?, error=NULL, result=NULL, started=NULL, finished=NULL"
                " WHERE id=? AND status IN (?,?,?)",
                (PENDING, job_id, FAILED, CANCELLED, DONE),
            )
            return cursor.rowcount > 0

    def reset_orphans(self) -> int:
        """Jobs left RUNNING by a crash go back to PENDING at startup."""
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                "UPDATE jobs SET status=?, started=NULL WHERE status=?", (PENDING, RUNNING)
            )
            return cursor.rowcount

    def counts(self) -> Dict[str, int]:
        with self._connect() as conn:
            rows = conn.execute("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status").fetchall()
        return {row["status"]: row["n"] for row in rows}

    def clear_finished(self) -> int:
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                "DELETE FROM jobs WHERE status IN (?,?,?)", (DONE, FAILED, CANCELLED)
            )
            return cursor.rowcount


@dataclass
class RunnerStats:
    running: int = 0
    pending: int = 0


class Runner:
    """Bounded pool of job workers. Segment-level concurrency lives elsewhere."""

    def __init__(
        self,
        cfg: Config,
        store: JobStore,
        *,
        events: Optional[EventBus] = None,
        telemetry: Optional[Telemetry] = None,
        manager: Optional[YtdlpManager] = None,
        pipeline_factory: Optional[Callable[[Config], Pipeline]] = None,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.events = events or NULL_BUS
        self.telemetry = telemetry or Telemetry(None, enabled=False)
        self.manager = manager
        self.pipeline_factory = pipeline_factory or (
            lambda cfg: Pipeline(cfg, events=self.events, telemetry=self.telemetry,
                                 manager=self.manager)
        )
        self._stop = threading.Event()
        self._threads: List[threading.Thread] = []
        self._cancels: Dict[str, threading.Event] = {}
        self._running: Dict[str, Dict[str, Any]] = {}
        # Cancels that arrived after a job was claimed but before the worker
        # registered its event. Without this the request was dropped and the
        # job downloaded to completion after the user pressed Cancel.
        self._cancel_requests: Set[str] = set()
        self._lock = threading.Lock()

    # ---- lifecycle -----------------------------------------------------
    def start(self) -> None:
        if self._threads:
            return
        self.store.reset_orphans()
        self._stop.clear()
        for index in range(max(1, self.cfg.pipeline.max_job_concurrency)):
            thread = threading.Thread(target=self._loop, name=f"vidpipe-job-{index}", daemon=True)
            thread.start()
            self._threads.append(thread)

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        with self._lock:
            for event in self._cancels.values():
                event.set()
        for thread in self._threads:
            thread.join(timeout=timeout)
        self._threads.clear()

    # ---- work ----------------------------------------------------------
    def submit(self, url: str, options: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        job = self.store.add(url, options)
        self.events.publish("job_queued", job=job["id"], url=url, options=options or {})
        return job

    def cancel(self, job_id: str) -> bool:
        if self.store.cancel(job_id):
            self.events.publish("job_cancelled", job=job_id)
            return True
        with self._lock:
            event = self._cancels.get(job_id)
        if event is not None:
            event.set()
            self.events.publish("job_cancelling", job=job_id)
            return True
        job = self.store.get(job_id)
        if job and job.get("status") == RUNNING:
            # Claimed microseconds ago; _execute has not registered its event
            # yet. Record the request so the worker honours it on entry.
            with self._lock:
                if len(self._cancel_requests) > 64:
                    self._cancel_requests.clear()
                self._cancel_requests.add(job_id)
            self.events.publish("job_cancelling", job=job_id)
            return True
        return False

    def retry(self, job_id: str) -> bool:
        if self.store.requeue(job_id):
            self.events.publish("job_requeued", job=job_id)
            return True
        return False

    def active_count(self) -> int:
        with self._lock:
            return len(self._running)

    def config_for(self, options: Dict[str, Any]) -> Config:
        overrides = (options or {}).get("config") or {}
        if not overrides:
            return self.cfg
        merged = deep_merge(self.cfg.to_dict(), overrides)
        job_cfg = Config.from_dict(merged)
        job_cfg.clamp()
        return job_cfg

    def _loop(self) -> None:
        while not self._stop.is_set():
            # A locked, corrupted or unreadable queue.db used to raise straight
            # out of this loop, killing the worker thread for good: start()
            # sees a non-empty _threads list and never replaces it, so the
            # queue stopped processing jobs with no error surfaced anywhere.
            try:
                job = self.store.claim()
            except Exception as exc:  # noqa: BLE001 - a bad DB must not end the worker
                self.telemetry.event(
                    "crash", where="claim", detail=f"{type(exc).__name__}: {exc}"
                )
                self._stop.wait(1.0)
                continue
            if job is None:
                self._stop.wait(0.4)
                continue
            try:
                self._execute(job)
            except Exception as exc:  # noqa: BLE001 - _execute reports; keep the worker alive
                self.telemetry.event(
                    "crash", where="loop", detail=f"{type(exc).__name__}: {exc}"
                )
                self._stop.wait(0.2)

    def _execute(self, job: Dict[str, Any]) -> None:
        job_id = job["id"]
        options = job.get("options") or {}
        cancel = threading.Event()
        with self._lock:
            self._cancels[job_id] = cancel
            self._running[job_id] = job
            if job_id in self._cancel_requests:
                self._cancel_requests.discard(job_id)
                cancel.set()
        self.events.publish("job_started", job=job_id, url=job["url"])
        try:
            cfg = self.config_for(options)
            pipeline = self.pipeline_factory(cfg)
            run_kwargs = {
                "only_level": options.get("only_level"),
                "job_id": job_id,
                "cancel": cancel,
            }
            # Keep the existing Pipeline-like test/plugin contract unchanged
            # for ordinary jobs; only extension-created jobs receive capture.
            if options.get("capture") is not None:
                run_kwargs["capture"] = options["capture"]
            result = pipeline.run(job["url"], **run_kwargs)
            payload = result.to_dict()
            status = {"ok": DONE, "cancelled": CANCELLED}.get(result.status, FAILED)
            self.store.finish(job_id, status, payload)
        except Exception as exc:  # noqa: BLE001 - a bad job must not kill the worker
            self.telemetry.event("crash", where="runner", detail=f"{type(exc).__name__}: {exc}")
            self.store.finish(
                job_id, FAILED,
                {"error": {"code": "internal", "user_message": "Vidpipe hit an internal error.",
                           "detail": f"{type(exc).__name__}: {exc}"}},
            )
            self.events.publish("job_done", job=job_id, status=FAILED,
                                error={"code": "internal", "detail": str(exc)[:300]})
        finally:
            with self._lock:
                self._cancels.pop(job_id, None)
                self._running.pop(job_id, None)
                self._cancel_requests.discard(job_id)
            self.events.publish("queue_state", **self.snapshot())

    def snapshot(self) -> Dict[str, Any]:
        counts = self.store.counts()
        with self._lock:
            running = list(self._running.keys())
        return {
            "counts": counts,
            "running": running,
            "workers": self.cfg.network.workers,
            "job_concurrency": self.cfg.pipeline.max_job_concurrency,
            "preset": self.cfg.preset,
        }
