"""Read-only directory listings and file access for the live-view listener."""
import errno
import json
import secrets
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


def viewer(fd, name):
    with os.fdopen(os.dup(fd), "rb") as stream:
        raw = stream.read(16 * 1024 * 1024 + 1)
    if len(raw) > 16 * 1024 * 1024:
        raise HTTPException(413, "Preview exceeds 16 MiB. Use the original file or Download.")
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        raise HTTPException(422, "Invalid JSON. Use the original file or Download.")
    segments = data.get("segments") if isinstance(data, dict) else None
    transcript = isinstance(segments, list) and all(
        isinstance(s, dict) and isinstance(s.get("text"), str)
        and isinstance(s.get("start"), (int, float)) and 0 <= s["start"] < 10**12
        for s in segments
    )
    controls = ""
    if transcript:
        lines = []
        for segment in segments:
            minutes, seconds = divmod(int(segment["start"]), 60)
            stamp = f"[{minutes:02}:{seconds:02}] "
            lines.append(f'<span class="time">{stamp}</span>{escape(segment["text"])}')
        content = "\n".join(lines)
        controls = '<label><input id="timestamps" type="checkbox" checked> Timestamps</label>'
    else:
        content = escape(json.dumps(data, ensure_ascii=False, indent=2))
    nonce = secrets.token_urlsafe(24)
    headers = dict(HEADERS)
    headers["Content-Security-Policy"] = (
        f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"
    )
    title = escape(name)
    return HTMLResponse(f"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{title} | Text viewer</title>
<style>body{{margin:2rem auto;padding:0 1rem;max-width:80ch;background:#15191f;color:#ddd;font:16px system-ui}}
a,.time{{color:#93caff}} h1{{overflow-wrap:anywhere;font-size:1.35rem}}pre{{white-space:pre-wrap;overflow-wrap:anywhere;line-height:1.6}}
button,label{{margin-right:1rem}} .no-times .time{{display:none}}</style>
<nav><a href="./">Files</a> · <a href="?download=1">Download JSON</a></nav>
<h1>{title}</h1>{controls}<button id="copy">Copy text</button><span id="status" role="status"></span>
<pre id="text">{content}</pre>
<script nonce="{nonce}">
const output = document.getElementById('text');
const toggle = document.getElementById('timestamps');
const status = document.getElementById('status');
toggle?.addEventListener('change', () => {{
  output.classList.toggle('no-times', !toggle.checked);
  status.textContent = '';
}});
document.getElementById('copy').addEventListener('click', async () => {{
  const visible = output.innerText;
  try {{
    await navigator.clipboard.writeText(visible);
    status.textContent = 'Copied.';
  }} catch {{
    const selection = window.getSelection();
    selection.selectAllChildren(output);
    status.textContent = document.execCommand('copy') ? 'Copied.' : 'Text selected. Use your copy shortcut.';
  }}
}});
</script></html>""", headers=headers)


def listing(fd, parts, query):
    path = "/data/" + "/".join(quote(part, safe="") for part in parts)
    base = path.rstrip("/") + "/"
    rows = []
    sort = "modified" if query.get("sort") == "modified" else "name"
    descending = query.get("order") == "desc"
    def heading(key, label):
        order = "asc" if sort == key and descending else "desc" if sort == key or key == "modified" else "asc"
        arrow = (" ↓" if descending else " ↑") if sort == key else ""
        return f'<a href="?sort={key}&amp;order={order}">{label}{arrow}</a>'
    entries = []
    for name in os.listdir(fd):
        try:
            item = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        entries.append((name, item))
    entries.sort(key=lambda e: (e[0].casefold(), e[0]))
    if sort == "modified":
        entries.sort(key=lambda e: e[1].st_mtime_ns, reverse=descending)
    elif descending:
        entries.reverse()
    for name, item in entries:
        label = escape(name)
        link = base + quote(name, safe="")
        action = ""
        if stat.S_ISDIR(item.st_mode):
            label = f'<a href="{link}/">{label}/</a>'
        elif stat.S_ISREG(item.st_mode):
            label = f'<a href="{link}">{label}</a>'
            action = f'<a href="{link}?download=1">Download</a>'
            if name.lower().endswith(".json"):
                action = f'<a href="{link}?view=text">Text viewer</a> · ' + action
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
<h1>{title}</h1><table><thead><tr><th>{heading("name", "Name")}</th><th>Mode</th><th>Bytes</th><th>{heading("modified", "Modified (UTC)")}</th><th></th></tr></thead>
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
            return listing(fd, parts, request.query_params)
        if not stat.S_ISREG(item.st_mode):
            raise HTTPException(404)
        if request.query_params.get("view") == "text" and parts[-1].lower().endswith(".json") and request.query_params.get("download") != "1":
            return viewer(fd, parts[-1])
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
