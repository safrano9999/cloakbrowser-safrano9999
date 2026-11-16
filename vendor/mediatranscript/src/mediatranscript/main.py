from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path

from .config import Settings, load_config
from .db import JobStore
from .pipeline import JobManager


def _worker_lock(settings: Settings):
    """Keep one SQLite worker per data directory across MCP sessions."""
    try:
        import fcntl
    except ImportError:  # pragma: no cover - the deployment target is Linux
        return None
    lock_path = settings.data_dir / ".worker.lock"
    handle = lock_path.open("a+", encoding="utf-8")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    return handle


def _spawn_worker() -> subprocess.Popen:
    worker_env = os.environ.copy()
    worker_env.pop("MEDIATRANSCRIPT_WORKER_SUPERVISED", None)
    return subprocess.Popen(
        [sys.executable, "-m", "mediatranscript", "worker"],
        cwd=Path.cwd(),
        env=worker_env,
        stdin=subprocess.DEVNULL,
    )


def main() -> None:
    load_config()
    mode = sys.argv[1] if len(sys.argv) > 1 else "serve"
    if mode not in {"serve", "stdio", "worker", "migrate"}:
        raise SystemExit("Usage: mediatranscript [serve|stdio|worker|migrate]")
    settings = Settings.from_environment()
    logging.basicConfig(level=getattr(logging, settings.log_level, logging.INFO), format="%(asctime)s %(levelname)s %(message)s")
    store = JobStore(settings.db_path, settings.data_dir)
    store.migrate()
    if mode == "migrate":
        return
    manager = JobManager(store, settings)
    if mode == "worker":
        lock = _worker_lock(settings)
        if lock is None:
            return
        store.recover_interrupted()
        store.prune(settings.retention_days)
        manager.run_forever()
        return
    if mode == "stdio":
        if os.environ.get("MEDIATRANSCRIPT_WORKER_SUPERVISED") != "1":
            _spawn_worker()
        from .server import create_server
        create_server(manager).run(transport="stdio", show_banner=False)
        return
    settings.validate_bearer()
    store.prune(settings.retention_days)
    worker = _spawn_worker()
    gateway = Path.cwd() / "node_modules" / "supergateway" / "dist" / "index.js"
    if not gateway.is_file():
        worker.terminate()
        raise SystemExit("Run npm ci to install the pinned Supergateway runtime")
    os.environ["SUPERGATEWAY_API_KEY"] = settings.bearer
    node = shutil.which("node")
    if not node:
        worker.terminate()
        raise SystemExit("Node.js is required for HTTP mode")
    stdio_wrapper = Path.cwd() / "scripts" / "stdio"
    if not stdio_wrapper.is_file():
        worker.terminate()
        raise SystemExit("scripts/stdio is missing")
    os.environ["MEDIATRANSCRIPT_WORKER_SUPERVISED"] = "1"
    os.execv(node, [
        node, str(gateway), "--stdio", str(stdio_wrapper),
        "--outputTransport", "streamableHttp", "--stateful", "--sessionTimeout", "300000",
        "--host", settings.host, "--port", str(settings.port),
        "--streamableHttpPath", "/mcp", "--healthEndpoint", "/health", "--logLevel", "none",
    ])


if __name__ == "__main__":
    main()
