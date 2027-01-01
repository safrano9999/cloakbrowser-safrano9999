"""Read-only directory listings and file access for the live-view listener."""
import errno
import os
import stat
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from urllib.parse import quote

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import HTMLResponse, Response


DATA_ROOT = Path("/data")
DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
           "Content-Security-Policy": "sandbox allow-downloads allow-same-origin; default-src 'none'; style-src 'unsafe-inline'"}
TEXT_TYPES = {".txt", ".log", ".md", ".json", ".yml", ".yaml", ".csv", ".vtt", ".srt", ".toml", ".conf"}


class OpenFileResponse(Response):
    """Stream from the same open descriptor that was checked by the handler."""

    def __init__(self, fd, name, size, download):
        self.fd = fd
        inline = not download and Path(name).suffix.lower() in TEXT_TYPES
        headers = dict(HEADERS, **{"Content-Length": str(size)})
        if not inline:
            headers["Content-Disposition"] = "attachment; filename*=UTF-8''" + quote(name, safe="")
        super().__init__(headers=headers, media_type="text/plain" if inline else "application/octet-stream")

    async def __call__(self, scope, receive, send):
        from starlette.concurrency import run_in_threadpool
        with os.fdopen(self.fd, "rb") as stream:
            await send({"type": "http.response.start", "status": 200, "headers": self.raw_headers})
            remaining = int(self.headers["content-length"])
            while remaining and scope["method"] != "HEAD":
                chunk = await run_in_threadpool(stream.read, min(65536, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                await send({"type": "http.response.body", "body": chunk, "more_body": True})
            await send({"type": "http.response.body", "body": b""})


def listing(fd, parts):
    path = "/data/" + "/".join(quote(part, safe="") for part in parts)
    base = path.rstrip("/") + "/"
    rows = []
    for name in sorted(os.listdir(fd), key=str.casefold):
        try:
            item = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        label = escape(name)
        link = base + quote(name, safe="")
        action = ""
        if stat.S_ISDIR(item.st_mode):
            label = f'<a href="{link}/">{label}/</a>'
        elif stat.S_ISREG(item.st_mode):
            label = f'<a href="{link}">{label}</a>'
            action = f'<a href="{link}?download=1">Download</a>'
        elif stat.S_ISLNK(item.st_mode):
            label += " (symlink)"
        modified = datetime.fromtimestamp(item.st_mtime, timezone.utc).strftime("%Y-%m-%d %H:%M")
        rows.append(f"<tr><td>{label}</td><td>{stat.filemode(item.st_mode)}</td><td>{item.st_size:,}</td><td>{modified}</td><td>{action}</td></tr>")
    title = escape("/data/" + "/".join(parts))
    parent = f' · <a href="{base.rstrip("/").rsplit("/", 1)[0]}/">Parent directory</a>' if parts else ""
    return HTMLResponse(f"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{title} | Files</title>
<style>body{{font:16px system-ui;margin:2rem;color:#ddd;background:#15191f}}a{{color:#93caff}}
table{{border-collapse:collapse}}td,th{{text-align:left;padding:.45rem 1rem;border-bottom:1px solid #444}}
td:nth-child(2){{font-family:monospace}}</style><nav><a href="/">Live Sessions</a>{parent}</nav>
<h1>{title}</h1><table><thead><tr><th>Name</th><th>Mode</th><th>Bytes</th><th>Modified (UTC)</th><th></th></tr></thead>
<tbody>{''.join(rows)}</tbody></table></html>""", headers=HEADERS)


def browse_data(request: Request):
    parts = request.path_params.get("path", "").rstrip("/").split("/")
    if parts == [""]:
        parts = []
    if any(part in {"", ".", ".."} or "\x00" in part for part in parts):
        raise HTTPException(404)
    fd = None
    try:
        fd = os.open(DATA_ROOT, DIRECTORY)
        for index, part in enumerate(parts):
            flags = DIRECTORY if index < len(parts) - 1 else os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        item = os.fstat(fd)
        if stat.S_ISDIR(item.st_mode):
            return listing(fd, parts)
        if not stat.S_ISREG(item.st_mode):
            raise HTTPException(404)
        response = OpenFileResponse(fd, parts[-1], item.st_size, request.query_params.get("download") == "1")
        fd = None
        return response
    except PermissionError:
        raise HTTPException(403)
    except OSError as exc:
        if exc.errno in {errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.ENXIO, errno.ENAMETOOLONG}:
            raise HTTPException(404)
        raise
    finally:
        if fd is not None:
            os.close(fd)
