from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

from claude_memory_mcp.socket_server import MAX_FRAME_BYTES
from .security import redact_text


class MemoryClientError(RuntimeError):
    """The internal AGI memory socket could not complete a request."""


class MemoryClient:
    """One owned child service; requests are never retried after dispatch."""

    def __init__(self, socket_path: str | Path, database: str | Path):
        self.socket_path = Path(socket_path).expanduser()
        self.database = Path(database).expanduser()
        self._process: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()
        self._request_id = 0
        self._ready = False
        self._monitor: asyncio.Task | None = None
        self._health: dict[str, Any] = {"healthy": False, "state": "not_started"}
        self._closing = False

    @property
    def running(self) -> bool:
        return self._ready and self._process is not None and self._process.returncode is None

    def status(self) -> dict[str, Any]:
        return {"socket": str(self.socket_path), "database": str(self.database),
                "running": self.running, "transport": "internal-unix-socket", **self._health,
                "healthy": self.running and self._health.get("healthy", False)}

    async def start(self) -> None:
        self._closing = False
        await self.check_health()
        if self._monitor is None:
            self._monitor = asyncio.create_task(self._supervise())

    async def check_health(self) -> dict[str, Any]:
        try:
            result = await asyncio.wait_for(self.call("_health", {}), 8)
            self._health = {**result, "state": "ready" if result.get("healthy") else "unhealthy"}
        except Exception as error:
            self._health = {"healthy": False, "state": "unavailable", "error": redact_text(str(error))}
            # Safe to restart after an unsuccessful health request. Writes are
            # serialized by the same lock and are never replayed.
            async with self._lock:
                await self._stop_process()
        return self.status()

    async def _supervise(self) -> None:
        while not self._closing:
            await asyncio.sleep(15)
            await self.check_health()

    async def _stop_process(self) -> None:
        process, self._process = self._process, None
        self._ready = False
        if process is None:
            return
        if process.returncode is None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(process.wait(), timeout=5)
            except asyncio.TimeoutError:
                process.kill()
        await process.wait()

    async def _ensure_started(self) -> None:
        if self.running:
            return
        await self._stop_process()
        if self.database.with_suffix(self.database.suffix + ".identity").exists() and not self.database.exists():
            raise MemoryClientError("Memory database is missing; refusing to create an empty replacement. Restore the persistent database.")
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        self._process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "claude_memory_mcp.socket_server",
            "--socket", str(self.socket_path), "--db", str(self.database),
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, env=env,
        )
        try:
            assert self._process.stdout is not None
            line = await asyncio.wait_for(self._process.stdout.readline(), timeout=5)
            if not line or json.loads(line) != {"ready": True}:
                raise MemoryClientError("AGI memory child could not acquire/start its socket or open its database; check persistence and ownership (no automatic database reset)")
            self._ready = True
        except BaseException:
            await self._stop_process()
            raise

    async def call(self, method: str, params: dict[str, Any]) -> Any:
        async with self._lock:
            self._request_id += 1
            request_id = self._request_id
            payload = (json.dumps({"id": request_id, "method": method, "params": params},
                                  ensure_ascii=False) + "\n").encode()
            if len(payload) > MAX_FRAME_BYTES:
                raise MemoryClientError("Memory request exceeds the 64 MiB frame limit; no operation was sent")
            writer: asyncio.StreamWriter | None = None
            try:
                await self._ensure_started()
                reader, writer = await asyncio.open_unix_connection(
                    self.socket_path, limit=MAX_FRAME_BYTES
                )
                writer.write(payload)
                await writer.drain()
                line = await asyncio.wait_for(reader.readline(), timeout=30)
            except Exception as exc:
                raise MemoryClientError(f"AGI memory request failed (not retried): {exc}") from exc
            finally:
                if writer is not None:
                    writer.close()
                    try:
                        await writer.wait_closed()
                    except ConnectionError:
                        pass
            if not line:
                raise MemoryClientError("AGI memory closed the socket without a response; not retried")
            try:
                response = json.loads(line)
            except json.JSONDecodeError as exc:
                raise MemoryClientError("AGI memory returned invalid JSON") from exc
            if not isinstance(response, dict) or response.get("id") != request_id:
                raise MemoryClientError("AGI memory returned a mismatched response")
            if "error" in response:
                error = response["error"]
                raise MemoryClientError(f"{error.get('type', 'Error')}: {error.get('message', 'unknown error')}")
            return response.get("result")

    async def close(self) -> None:
        self._closing = True
        if self._monitor is not None:
            self._monitor.cancel()
            await asyncio.gather(self._monitor, return_exceptions=True)
            self._monitor = None
        async with self._lock:
            await self._stop_process()
