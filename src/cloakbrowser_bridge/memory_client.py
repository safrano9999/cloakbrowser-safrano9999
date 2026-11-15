from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Any


class MemoryClientError(RuntimeError):
    """The internal AGI memory socket could not complete a request."""


class MemoryClient:
    """Lazy client for the private AGI memory service inside this container.

    The service is deliberately a child process on a Unix socket rather than a
    second public MCP listener.  Every request uses a short-lived connection;
    the SQLite store remains shared and durable under ``/data``.
    """

    def __init__(self, socket_path: str | Path, database: str | Path):
        self.socket_path = Path(socket_path).expanduser()
        self.database = Path(database).expanduser()
        self._process: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()
        self._request_id = 0

    @property
    def running(self) -> bool:
        return self._process is not None and self._process.returncode is None

    def status(self) -> dict[str, Any]:
        return {
            "socket": str(self.socket_path),
            "database": str(self.database),
            "running": self.running,
            "transport": "internal-unix-socket",
        }

    async def _ensure_started(self) -> None:
        if self.running:
            return
        if self._process is not None:
            await self._process.wait()
            self._process = None
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env["AGI_MEMORY_SOCKET"] = str(self.socket_path)
        env["AGI_MEMORY_DB"] = str(self.database)
        env["PYTHONUNBUFFERED"] = "1"
        self._process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "claude_memory_mcp.socket_server",
            "--socket",
            str(self.socket_path),
            "--db",
            str(self.database),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
        )
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if self._process.returncode is not None:
                raise MemoryClientError(
                    f"AGI memory service exited with code {self._process.returncode}"
                )
            if self.socket_path.exists():
                try:
                    reader, writer = await asyncio.open_unix_connection(self.socket_path)
                    writer.close()
                    await writer.wait_closed()
                    return
                except OSError:
                    # A stale socket can exist for a few milliseconds while the
                    # child replaces it. Keep waiting for the live listener.
                    pass
            await asyncio.sleep(0.05)
        raise MemoryClientError(
            f"AGI memory service did not create its socket at {self.socket_path}"
        )

    async def call(self, method: str, params: dict[str, Any]) -> Any:
        async with self._lock:
            await self._ensure_started()
            self._request_id += 1
            request_id = self._request_id
            try:
                reader, writer = await asyncio.open_unix_connection(self.socket_path)
                request = {
                    "id": request_id,
                    "method": method,
                    "params": params,
                }
                writer.write((json.dumps(request, ensure_ascii=False) + "\n").encode())
                await writer.drain()
                line = await asyncio.wait_for(reader.readline(), timeout=30.0)
                writer.close()
                await writer.wait_closed()
            except Exception as exc:
                raise MemoryClientError(f"AGI memory socket request failed: {exc}") from exc
            if not line:
                raise MemoryClientError("AGI memory service closed the socket without a response")
            try:
                response = json.loads(line)
            except json.JSONDecodeError as exc:
                raise MemoryClientError("AGI memory service returned invalid JSON") from exc
            if response.get("id") != request_id:
                raise MemoryClientError("AGI memory service returned a mismatched request id")
            if "error" in response:
                error = response["error"] or {}
                raise MemoryClientError(
                    f"{error.get('type', 'Error')}: {error.get('message', 'unknown error')}"
                )
            return response.get("result")

    async def close(self) -> None:
        async with self._lock:
            process, self._process = self._process, None
            if process is None:
                return
            if process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    process.kill()
                    await process.wait()
