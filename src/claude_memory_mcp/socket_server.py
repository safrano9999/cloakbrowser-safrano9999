from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import stat
from pathlib import Path
from typing import Any

from .protocol import dispatch
from .store import MemoryStore


class MemorySocketServer:
    def __init__(self, socket_path: str | Path, database: str | Path):
        self.socket_path = Path(socket_path).expanduser()
        self.store = MemoryStore(database)
        self._server: asyncio.AbstractServer | None = None
        self._closed = False

    async def start(self) -> None:
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(self.socket_path.parent, 0o700)
        if self.socket_path.exists():
            if not stat.S_ISSOCK(self.socket_path.stat().st_mode):
                raise RuntimeError(f"refusing to replace non-socket path: {self.socket_path}")
            self.socket_path.unlink()
        self._server = await asyncio.start_unix_server(self._handle, path=self.socket_path)
        os.chmod(self.socket_path, 0o600)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while line := await reader.readline():
                request_id: Any = None
                try:
                    request = json.loads(line)
                    request_id = request.get("id")
                    result = dispatch(
                        self.store,
                        str(request.get("method", "")),
                        dict(request.get("params") or {}),
                    )
                    response = {"id": request_id, "result": result}
                except Exception as exc:
                    response = {
                        "id": request_id,
                        "error": {"type": type(exc).__name__, "message": str(exc)},
                    }
                writer.write((json.dumps(response, ensure_ascii=False) + "\n").encode())
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def serve(self) -> None:
        await self.start()
        assert self._server is not None
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, stop.set)
            except NotImplementedError:
                pass
        async with self._server:
            serve_task = asyncio.create_task(self._server.serve_forever())
            stop_task = asyncio.create_task(stop.wait())
            done, pending = await asyncio.wait(
                {serve_task, stop_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            for task in done:
                task.result()

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
        self.store.close()
        if self.socket_path.exists() and stat.S_ISSOCK(self.socket_path.stat().st_mode):
            self.socket_path.unlink()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--socket", default=os.getenv("AGI_MEMORY_SOCKET", "/data/claude-memory/memory.sock")
    )
    parser.add_argument(
        "--db", default=os.getenv("AGI_MEMORY_DB", "/data/claude-memory/memory.sqlite3")
    )
    args = parser.parse_args()
    service = MemorySocketServer(args.socket, args.db)

    async def run_service() -> None:
        try:
            await service.serve()
        finally:
            await service.close()

    asyncio.run(run_service())


if __name__ == "__main__":
    main()
