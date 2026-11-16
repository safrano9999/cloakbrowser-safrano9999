"""Run with MediaTranscript's Python, without importing the browser bridge."""
from __future__ import annotations

import json
import os
import sys


def main() -> None:
    from mediatranscript.config import Settings
    from mediatranscript.db import JobStore
    from mediatranscript.main import _worker_lock
    from mediatranscript.pipeline import JobManager

    settings = Settings.from_environment()
    lock = _worker_lock(settings)
    if lock is None:
        raise RuntimeError("Another worker owns this MediaTranscript data directory")
    try:
        store = JobStore(settings.db_path, settings.data_dir)
        store.migrate()
        store.recover_interrupted()
        if settings.retention_days:
            store.prune(settings.retention_days)
        manager = JobManager(store, settings)
        print(json.dumps({"ready": True}), flush=True)
        # Keep library/progress output out of the handshake pipe and logs.
        with open(os.devnull, "w") as sink:
            os.dup2(sink.fileno(), sys.stdout.fileno())
        manager.run_forever()
    finally:
        lock.close()


if __name__ == "__main__":
    main()
