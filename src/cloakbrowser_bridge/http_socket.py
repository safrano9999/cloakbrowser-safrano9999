"""An optional Unix listener for the same stateful HTTP MCP application."""
from __future__ import annotations

import errno
import fcntl
import os
import socket
import stat
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


@contextmanager
def unix_listener(path: str) -> Iterator[socket.socket]:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = os.open(str(target) + ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    listener = None
    identity = None
    try:
        # A second bridge must never unlink the first bridge's listener.
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            previous = target.lstat()
        except FileNotFoundError:
            previous = None
        if previous is not None:
            if not stat.S_ISSOCK(previous.st_mode):
                raise RuntimeError(f"Refusing to replace a non-socket: {target}")
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.settimeout(2)
                try:
                    probe.connect(str(target))
                except OSError as error:
                    if error.errno not in (errno.ECONNREFUSED, errno.ENOENT):
                        raise
                else:
                    raise RuntimeError(f"Unix socket already has an active listener: {target}")
            current = target.lstat()
            if (current.st_dev, current.st_ino) != (previous.st_dev, previous.st_ino):
                raise RuntimeError("Unix socket changed during startup")
            target.unlink()
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(target))
        created = target.lstat()
        identity = (created.st_dev, created.st_ino)
        os.chmod(target, 0o600)
        listener.listen(128)
        listener.setblocking(False)
        yield listener
    finally:
        if listener is not None:
            listener.close()
        if identity is not None:
            try:
                current = target.lstat()
            except FileNotFoundError:
                pass
            else:
                if (current.st_dev, current.st_ino) == identity:
                    target.unlink()
        os.close(lock)


@contextmanager
def http_listeners(host: str, port: int, path: str) -> Iterator[list[socket.socket]]:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.create_server((host, port), family=family) as tcp:
        tcp.setblocking(False)
        with unix_listener(path) as local:
            yield [tcp, local]
