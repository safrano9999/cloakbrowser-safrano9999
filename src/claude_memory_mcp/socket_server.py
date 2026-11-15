from __future__ import annotations

import argparse
import asyncio
import errno
import fcntl
import json
import os
import signal
import stat
from pathlib import Path
from typing import Any

from .protocol import dispatch
from .store import MemoryStore

# Same framing limit on both sides; large pages no longer hit asyncio's 64 KiB default.
MAX_FRAME_BYTES = 64 * 1024 * 1024


class MemorySocketServer:
    def __init__(self, socket_path: str | Path, database: str | Path):
        self.socket_path = Path(socket_path).expanduser()
        self.database = database
        self.store: MemoryStore | None = None
        self._server: asyncio.AbstractServer | None = None
        self._lock_fd: int | None = None
        self._socket_identity: tuple[int, int] | None = None
        self._handlers: set[asyncio.Task[Any]] = set()
        self._closed = False

    async def start(self) -> None:
        self.socket_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = str(self.socket_path) + ".lock"
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            os.close(fd)
            raise RuntimeError(f"memory socket is owned by another process: {self.socket_path}")
        self._lock_fd = fd
        try:
            try:
                old = self.socket_path.lstat()
            except FileNotFoundError:
                old = None
            if old is not None:
                if not stat.S_ISSOCK(old.st_mode):
                    raise RuntimeError(f"refusing to replace non-socket path: {self.socket_path}")
                try:
                    _, writer = await asyncio.wait_for(
                        asyncio.open_unix_connection(self.socket_path), timeout=2
                    )
                except OSError as exc:
                    if exc.errno not in (errno.ECONNREFUSED, errno.ENOENT):
                        raise
                else:
                    writer.close()
                    await writer.wait_closed()
                    raise RuntimeError(f"memory socket already has an active listener: {self.socket_path}")
                # Only remove a stale socket, and only if it has not changed during the probe.
                try:
                    current = self.socket_path.lstat()
                except FileNotFoundError:
                    pass
                else:
                    if (current.st_dev, current.st_ino) != (old.st_dev, old.st_ino):
                        raise RuntimeError("memory socket changed during startup")
                    self.socket_path.unlink()
            self.store = MemoryStore(self.database)
            self._server = await asyncio.start_unix_server(
                self._handle, path=self.socket_path, limit=MAX_FRAME_BYTES
            )
            bound = self.socket_path.lstat()
            self._socket_identity = (bound.st_dev, bound.st_ino)
            os.chmod(self.socket_path, 0o600)
        except BaseException:
            await self.close()
            raise

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._handlers.add(task)
        try:
            while True:
                request_id: Any = None
                too_large = False
                try:
                    line = await reader.readline()
                    if not line:
                        break
                    request = json.loads(line)
                    if not isinstance(request, dict) or not isinstance(request.get("params", {}), dict):
                        raise ValueError("request and params must be JSON objects")
                    request_id = request.get("id")
                    assert self.store is not None
                    result = dispatch(self.store, str(request.get("method", "")), request.get("params", {}))
                    response = {"id": request_id, "result": result}
                except ValueError as exc:
                    too_large = "limit" in str(exc).lower()
                    response = {"id": request_id, "error": {"type": type(exc).__name__, "message": str(exc)}}
                except Exception as exc:
                    response = {"id": request_id, "error": {"type": type(exc).__name__, "message": str(exc)}}
                payload = (json.dumps(response, ensure_ascii=False) + "\n").encode()
                if len(payload) > MAX_FRAME_BYTES:
                    payload = (json.dumps({"id": request_id, "error": {
                        "type": "ResponseTooLarge",
                        "message": "Memory response exceeds 64 MiB; use a smaller limit or a narrower search."
                    }}) + "\n").encode()
                writer.write(payload)
                await writer.drain()
                if too_large:
                    break
        except (ConnectionError, BrokenPipeError):
            pass
        finally:
            self._handlers.discard(task)
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionError:
                pass

    async def serve(self) -> None:
        await self.start()
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        signals = (signal.SIGTERM, signal.SIGINT)
        for sig in signals:
            loop.add_signal_handler(sig, stop.set)
        # The parent waits for THIS child's ready message, never an unrelated socket.
        print(json.dumps({"ready": True}), flush=True)
        try:
            await stop.wait()
        finally:
            for sig in signals:
                loop.remove_signal_handler(sig)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
        handlers = list(self._handlers)
        for task in handlers:
            task.cancel()
        await asyncio.gather(*handlers, return_exceptions=True)
        if self.store is not None:
            self.store.close()
        try:
            if self._socket_identity is not None:
                try:
                    current = self.socket_path.lstat()
                except FileNotFoundError:
                    pass
                else:
                    if (current.st_dev, current.st_ino) == self._socket_identity:
                        self.socket_path.unlink()
        finally:
            if self._lock_fd is not None:
                os.close(self._lock_fd)
                self._lock_fd = None
            # Keep the lock file: unlinking it would allow competing lock inodes.


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--socket", default=os.getenv("AGI_MEMORY_SOCKET", "/data/claude-memory/memory.sock"))
    parser.add_argument("--db", default=os.getenv("AGI_MEMORY_DB", "/data/claude-memory/memory.sqlite3"))
    args = parser.parse_args()

    async def run_service() -> None:
        service = MemorySocketServer(args.socket, args.db)
        try:
            await service.serve()
        finally:
            await service.close()

    asyncio.run(run_service())


if __name__ == "__main__":
    main()
