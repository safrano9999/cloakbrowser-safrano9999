from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


class JobStore:
    def __init__(self, path: Path, data_dir: Path):
        self.path = path
        self.data_dir = data_dir
        self._lock = threading.RLock()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    def migrate(self) -> None:
        with self._lock, self._connect() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    url TEXT NOT NULL,
                    state TEXT NOT NULL,
                    progress REAL NOT NULL DEFAULT 0,
                    model TEXT NOT NULL,
                    language_requested TEXT NOT NULL,
                    use_subtitles_first INTEGER NOT NULL,
                    force_whisper INTEGER NOT NULL,
                    source TEXT,
                    language_detected TEXT,
                    title TEXT,
                    duration_seconds REAL,
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    transcript_path TEXT,
                    error TEXT,
                    cancel_requested INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    started_at TEXT,
                    finished_at TEXT
                );
                CREATE INDEX IF NOT EXISTS jobs_updated_idx ON jobs(updated_at DESC);
                """
            )

            db.execute("BEGIN IMMEDIATE")
            if "backend" not in {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}:
                db.execute("ALTER TABLE jobs ADD COLUMN backend TEXT NOT NULL DEFAULT 'auto'")

            if "fallback_backend" not in {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}:
                db.execute("ALTER TABLE jobs ADD COLUMN fallback_backend TEXT NOT NULL DEFAULT ''")

    def recover_interrupted(self) -> None:
        with self._lock, self._connect() as db:
            stamp = now()
            # Azure may already have accepted the upload when the worker stopped.
            db.execute(
                "UPDATE jobs SET state='failed', error='Azure submission interrupted; remote outcome unknown', "
                "updated_at=?, finished_at=? WHERE backend='azure' AND state='transcribing' AND cancel_requested=0",
                (stamp, stamp),
            )
            db.execute(
                "UPDATE jobs SET state=CASE WHEN cancel_requested=1 THEN 'cancelled' ELSE 'queued' END, "
                "progress=CASE WHEN cancel_requested=1 THEN progress ELSE 0 END, "
                "error=CASE WHEN cancel_requested=1 THEN 'Job cancelled while the worker restarted' ELSE 'Worker restarted; job requeued' END, "
                "updated_at=?, finished_at=CASE WHEN cancel_requested=1 THEN ? ELSE NULL END, started_at=NULL "
                "WHERE state IN ('downloading','extracting','transcribing')",
                (stamp, stamp),
            )

    def claim_next(self) -> dict[str, Any] | None:
        """Atomically claim one queued job for the persistent worker."""
        stamp = now()
        with self._lock, self._connect() as db:
            row = db.execute("SELECT id FROM jobs WHERE state='queued' ORDER BY created_at LIMIT 1").fetchone()
            if not row:
                return None
            cursor = db.execute(
                "UPDATE jobs SET state='downloading', progress=0.08, error=NULL, started_at=?, updated_at=? "
                "WHERE id=? AND state='queued'",
                (stamp, stamp, row[0]),
            )
            if cursor.rowcount != 1:
                return None
            claimed = db.execute("SELECT * FROM jobs WHERE id=?", (row[0],)).fetchone()
        return self._row(claimed) if claimed else None

    def create(self, url: str, model: str, language: str, subtitles: bool, force_whisper: bool, backend: str = "auto", fallback_backend: str = "") -> str:
        job_id = uuid.uuid4().hex
        stamp = now()
        with self._lock, self._connect() as db:
            db.execute(
                "INSERT INTO jobs (id,url,state,progress,model,language_requested,use_subtitles_first,force_whisper,created_at,updated_at,backend,fallback_backend) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (job_id, url, "queued", 0, model, language, int(subtitles), int(force_whisper), stamp, stamp, backend, fallback_backend),
            )
        return job_id

    def update(self, job_id: str, **changes: Any) -> None:
        allowed = {
            "state", "progress", "source", "language_detected", "title", "duration_seconds",
            "backend", "fallback_backend", "model", "metadata_json", "transcript_path", "error", "cancel_requested", "started_at", "finished_at",
        }
        changes = {key: value for key, value in changes.items() if key in allowed}
        if not changes:
            return
        changes["updated_at"] = now()
        query = ", ".join(f"{key}=?" for key in changes)
        with self._lock, self._connect() as db:
            db.execute(f"UPDATE jobs SET {query} WHERE id=?", (*changes.values(), job_id))

    def get(self, job_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as db:
            row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return self._row(row) if row else None

    def list(self, limit: int = 50) -> list[dict[str, Any]]:
        limit = min(max(int(limit), 1), 200)
        with self._lock, self._connect() as db:
            rows = db.execute("SELECT * FROM jobs ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
        return [self._row(row) for row in rows]

    def request_cancel(self, job_id: str) -> bool:
        with self._lock, self._connect() as db:
            cursor = db.execute("UPDATE jobs SET cancel_requested=1, updated_at=? WHERE id=? AND state NOT IN ('done','failed','cancelled')", (now(), job_id))
        return cursor.rowcount == 1

    def is_cancelled(self, job_id: str) -> bool:
        with self._lock, self._connect() as db:
            row = db.execute("SELECT cancel_requested FROM jobs WHERE id=?", (job_id,)).fetchone()
        return bool(row and row[0])

    def delete(self, job_id: str) -> bool:
        with self._lock, self._connect() as db:
            row = db.execute("SELECT transcript_path, state FROM jobs WHERE id=?", (job_id,)).fetchone()
            if not row:
                return False
            if row[1] in {"queued", "downloading", "extracting", "transcribing"}:
                return False
            path = Path(row[0]) if row[0] else None
            db.execute("DELETE FROM jobs WHERE id=?", (job_id,))
        if path and path.is_file() and self._inside_data(path):
            path.unlink()
        return True

    def prune(self, retention_days: int) -> int:
        cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
        with self._lock, self._connect() as db:
            rows = db.execute("SELECT id FROM jobs WHERE state IN ('done','failed','cancelled') AND updated_at < ?", (cutoff.isoformat(),)).fetchall()
        count = 0
        for row in rows:
            count += int(self.delete(row[0]))
        return count

    def _inside_data(self, path: Path) -> bool:
        try:
            path.resolve().relative_to(self.data_dir.resolve())
            return True
        except ValueError:
            return False

    @staticmethod
    def _row(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["use_subtitles_first"] = bool(item["use_subtitles_first"])
        item["force_whisper"] = bool(item["force_whisper"])
        item["cancel_requested"] = bool(item["cancel_requested"])
        try:
            item["metadata"] = json.loads(item.pop("metadata_json"))
        except (TypeError, json.JSONDecodeError):
            item["metadata"] = {}
        return item
