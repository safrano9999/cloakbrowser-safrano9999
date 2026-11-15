from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class MemoryStore:
    """Small SQLite store whose contents remain inspectable and user-owned."""

    def __init__(self, database: str | Path):
        self.database = Path(database).expanduser()
        self.database.parent.mkdir(parents=True, exist_ok=True)
        identity_file = self.database.with_suffix(self.database.suffix + ".identity")
        if identity_file.exists() and not self.database.exists():
            raise RuntimeError("Memory database is missing but its identity record exists; refusing to create an empty replacement")
        self._lock = threading.RLock()
        self._connection = sqlite3.connect(self.database, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        with self._lock:
            if self._connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                self._connection.close()
                raise RuntimeError("Memory database integrity check failed; no automatic reset was performed")
            self._connection.execute(
                """
                CREATE TABLE IF NOT EXISTS notes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT,
                    content TEXT NOT NULL,
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            self._connection.execute("CREATE TABLE IF NOT EXISTS memory_identity (id TEXT NOT NULL)")
            row = self._connection.execute("SELECT id FROM memory_identity LIMIT 1").fetchone()
            self.identity = row[0] if row else str(uuid.uuid4())
            if row is None:
                self._connection.execute("INSERT INTO memory_identity(id) VALUES (?)", (self.identity,))
            self._connection.commit()
            if identity_file.exists():
                if identity_file.read_text().strip() != self.identity:
                    self._connection.close()
                    raise RuntimeError("Memory database identity changed; restore the matching database before continuing")
            else:
                with identity_file.open("x") as marker:
                    marker.write(self.identity + "\n")
            stat = self.database.stat()
            self._file_identity = (stat.st_dev, stat.st_ino)

    def health(self) -> dict[str, Any]:
        with self._lock:
            if not self.database.exists():
                raise RuntimeError("Memory database file is missing; stored notes may be unavailable")
            stat = self.database.stat()
            if self._file_identity != (stat.st_dev, stat.st_ino):
                raise RuntimeError("Memory database file was replaced while running; refusing silent data replacement")
            healthy = self._connection.execute("PRAGMA quick_check").fetchone()[0] == "ok"
            count = self._connection.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
            return {"healthy": healthy, "database_identity": self.identity, "note_count": count}

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    @staticmethod
    def _note(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "title": row["title"],
            "content": row["content"],
            "tags": json.loads(row["tags_json"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def add_note(
        self,
        content: str,
        title: str | None = None,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        content = content.strip()
        if not content:
            raise ValueError("content must not be empty")
        normalized_tags = [str(tag).strip() for tag in (tags or []) if str(tag).strip()]
        timestamp = _now()
        with self._lock:
            cursor = self._connection.execute(
                "INSERT INTO notes(title, content, tags_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (
                    title.strip() if isinstance(title, str) and title.strip() else None,
                    content,
                    json.dumps(normalized_tags),
                    timestamp,
                    timestamp,
                ),
            )
            self._connection.commit()
            row = self._connection.execute(
                "SELECT * FROM notes WHERE id = ?", (cursor.lastrowid,)
            ).fetchone()
        assert row is not None
        return self._note(row)

    def read_notes(self, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 500))
        offset = max(0, int(offset))
        with self._lock:
            rows = self._connection.execute(
                "SELECT * FROM notes ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
        return [self._note(row) for row in rows]

    def search_notes(self, query: str, limit: int = 50) -> list[dict[str, Any]]:
        query = query.strip()
        if not query:
            return self.read_notes(limit=limit)
        limit = max(1, min(int(limit), 500))
        pattern = f"%{query}%"
        with self._lock:
            rows = self._connection.execute(
                """
                SELECT * FROM notes
                WHERE title LIKE ? COLLATE NOCASE
                   OR content LIKE ? COLLATE NOCASE
                   OR tags_json LIKE ? COLLATE NOCASE
                ORDER BY updated_at DESC, id DESC
                LIMIT ?
                """,
                (pattern, pattern, pattern, limit),
            ).fetchall()
        return [self._note(row) for row in rows]

    def delete_note(self, note_id: int) -> dict[str, Any]:
        with self._lock:
            cursor = self._connection.execute(
                "DELETE FROM notes WHERE id = ?", (int(note_id),)
            )
            self._connection.commit()
        if cursor.rowcount == 0:
            raise KeyError(f"note {note_id} does not exist")
        return {"deleted": True, "id": int(note_id)}
