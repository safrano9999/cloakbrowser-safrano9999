"""Optional noVNC listener and a private display for each engine runtime."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import secrets
import socket
import tempfile
import time
from datetime import datetime, timezone
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Mount, Route, WebSocketRoute
from starlette.staticfiles import StaticFiles
from starlette.websockets import WebSocket, WebSocketDisconnect
from .security import redact_text
from .branding import logo
from .data_browser import browse_data

if TYPE_CHECKING:
    from .bridge import BridgeState


@dataclass(frozen=True)
class LiveViewConfig:
    enabled: bool = False
    host: str = "0.0.0.0"
    port: int = 8080
    resolution: str = "1440x900"
    assets: Path = Path("/usr/share/novnc")

    files_enabled: bool = True

    @classmethod
    def from_env(cls) -> "LiveViewConfig":
        enabled = os.getenv("CLOAK_NOVNC_ENABLED", "false").lower().strip()
        if enabled not in {"true", "false", "1", "0", "yes", "no", "on", "off"}:
            raise ValueError("CLOAK_NOVNC_ENABLED must be true or false")
        if enabled in {"false", "0", "no", "off"}:
            return cls()
        port = int(os.getenv("CLOAK_NOVNC_PORT", "8080"))
        resolution = os.getenv("CLOAK_NOVNC_RESOLUTION", "1440x900")
        if not 1 <= port <= 65535:
            raise ValueError("CLOAK_NOVNC_PORT must be between 1 and 65535")
        if not re.fullmatch(r"[1-9][0-9]{2,3}x[1-9][0-9]{2,3}", resolution):
            raise ValueError("CLOAK_NOVNC_RESOLUTION must be WIDTHxHEIGHT")
        width, height = map(int, resolution.split("x"))
        if width > 4096 or height > 2160:
            raise ValueError("Live-view resolution must not exceed 4096x2160")
        files = os.getenv("CLOAK_NOVNC_FILES_ENABLED", "1").strip()
        if files not in {"0", "1"}:
            raise ValueError("CLOAK_NOVNC_FILES_ENABLED must be 0 or 1")
        return cls(True, os.getenv("CLOAK_NOVNC_HOST", "0.0.0.0"), port, resolution, files_enabled=files == "1")


async def stop_process(process: asyncio.subprocess.Process) -> None:
    if process.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            process.terminate()
        try:
            await asyncio.wait_for(process.wait(), 5)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()


@dataclass
class Desktop:
    session_id: str
    engine: str
    id: str = field(default_factory=lambda: secrets.token_hex(16))
    display: str = ""
    port: int = 0
    processes: list[asyncio.subprocess.Process] = field(default_factory=list)
    failed: asyncio.Event = field(default_factory=asyncio.Event)
    closed: bool = False
    created_at: float = field(default_factory=time.time)
    last_used_at: float | None = None
    viewers: int = 0
    ever_viewed: bool = False
    _inspection: dict = field(default_factory=dict)
    _inspected_at: float = 0
    _inspect_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    directory: tempfile.TemporaryDirectory | None = None
    monitor: asyncio.Task | None = None
    _close_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def healthy(self) -> bool:
        return bool(self.port) and not self.closed and all(p.returncode is None for p in self.processes)

    @property
    def environment(self) -> dict[str, str]:
        assert self.directory is not None
        return {"DISPLAY": self.display, "XAUTHORITY": str(Path(self.directory.name) / "Xauthority"),
                "PLAYWRIGHT_MCP_HEADLESS": "false"}

    def summary(self) -> dict:
        return {"id": self.id, "session_id": self.session_id, "engine": self.engine,
                "label": "⭐ latest" if self.engine == "latest" else "146",
                "created_at": datetime.fromtimestamp(self.created_at, timezone.utc).isoformat(),
                "last_used_at": datetime.fromtimestamp(self.last_used_at, timezone.utc).isoformat() if self.last_used_at else None,
                "viewers": self.viewers,
                "ready": self.healthy, "url": f"/view/{self.id}"}

    async def inspect_browser(self) -> dict:
        """Read X11 window properties; never call MCP or launch a browser here."""
        if not self.healthy:
            return {"browser_status": "display_unavailable", "title": None}
        async with self._inspect_lock:
            if time.monotonic() - self._inspected_at < 2:
                return self._inspection
            async def xprop(*args: str) -> str:
                process = await asyncio.create_subprocess_exec(
                    "xprop", *args, env={**os.environ, **self.environment},
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
                try:
                    output, _ = await asyncio.wait_for(process.communicate(), 2)
                    if process.returncode:
                        raise OSError("Window inspection failed")
                    return output.decode(errors="replace")
                finally:
                    await stop_process(process)
            try:
                windows = re.findall(r"0x[0-9a-fA-F]+", await xprop("-root", "_NET_CLIENT_LIST"))
                browser_windows = []
                for window in windows[:32]:
                    properties = await xprop("-id", window, "WM_CLASS", "_NET_WM_NAME", "WM_STATE")
                    wm_class = next((line for line in properties.splitlines() if line.startswith("WM_CLASS")), "")
                    if not any(name in wm_class.lower() for name in ("chromium", "chrome", "cloakbrowser")):
                        continue
                    title = re.search(r'_NET_WM_NAME\([^)]*\) = "(.*)"', properties)
                    browser_windows.append({"title": title.group(1) if title else None,
                                            "browser_status": "minimized" if "Iconic" in properties else "open"})
                self._inspection = next((w for w in browser_windows if w["browser_status"] == "open"),
                                        browser_windows[0] if browser_windows else {"browser_status": "no_window", "title": None})
            except (OSError, TimeoutError, AssertionError):
                self._inspection = {"browser_status": "unknown", "title": None}
            self._inspected_at = time.monotonic()
            return self._inspection

    async def start(self, resolution: str) -> None:
        self.directory = tempfile.TemporaryDirectory(prefix="cloak-display-")
        authority = Path(self.directory.name) / "Xauthority"
        authority.touch(mode=0o600)
        cookie = secrets.token_hex(16)

        async def authorize(display: str) -> None:
            process = await asyncio.create_subprocess_exec(
                "xauth", "-f", str(authority), "add", display, "MIT-MAGIC-COOKIE-1", cookie,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            try:
                if await asyncio.wait_for(process.wait(), 5):
                    raise RuntimeError("Could not configure the private X display")
            finally:
                await stop_process(process)

        try:
            # Xvfb reads the cookie independent of the display number; once its
            # atomic display allocation completes, add the matching client entry.
            await authorize(":0")
            xvfb = await asyncio.create_subprocess_exec(
                "Xvfb", "-displayfd", "1", "-screen", "0", f"{resolution}x24",
                "-nolisten", "tcp", "-auth", str(authority), "-noreset", "-s", "0",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            self.processes.append(xvfb)
            number = (await asyncio.wait_for(xvfb.stdout.readline(), 15)).strip()
            if not number.isdigit():
                raise RuntimeError("Virtual display did not become ready")
            self.display = ":" + number.decode()
            await authorize(self.display)
            env = {**os.environ, **self.environment}
            wm = await asyncio.create_subprocess_exec(
                "openbox", "--sm-disable", env=env,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            self.processes.append(wm)
            vnc = await asyncio.create_subprocess_exec(
                "x11vnc", "-display", self.display, "-auth", str(authority),
                "-listen", "127.0.0.1", "-no6", "-autoport", "5900", "-forever",
                "-shared", "-nopw", "-noxdamage", "-noremote", "-quiet",
                env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            self.processes.append(vnc)
            async with asyncio.timeout(15):
                while True:
                    line = await vnc.stdout.readline()
                    if not line:
                        raise RuntimeError("VNC server exited before becoming ready")
                    if line.startswith(b"PORT="):
                        self.port = int(line[5:].strip())
                        break
                reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
                try:
                    if not (await reader.readexactly(12)).startswith(b"RFB "):
                        raise RuntimeError("Invalid VNC readiness handshake")
                finally:
                    writer.close()
                    await writer.wait_closed()
            if not self.healthy:
                raise RuntimeError("A live-view process exited during startup")
            self.monitor = asyncio.create_task(self._watch())
        except BaseException:
            await self.close()
            raise

    async def _watch(self) -> None:
        waits = [asyncio.create_task(process.wait()) for process in self.processes]
        try:
            await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
            self.failed.set()
        finally:
            for task in waits:
                task.cancel()
            await asyncio.gather(*waits, return_exceptions=True)

    async def close(self) -> None:
        async with self._close_lock:
            if self.closed:
                return
            if self.monitor is not None:
                self.monitor.cancel()
                await asyncio.gather(self.monitor, return_exceptions=True)
            for process in reversed(self.processes):
                await stop_process(process)
            if self.directory is not None:
                self.directory.cleanup()
            self.closed = True


class _Listener(uvicorn.Server):
    # The MCP listener owns process signals. This listener shares its event loop.
    @contextlib.contextmanager
    def capture_signals(self):
        yield


class LiveViewManager:
    def __init__(self, bridge: "BridgeState", config: LiveViewConfig | None = None):
        self.bridge = bridge
        self.config = config or LiveViewConfig.from_env()
        self.desktops: dict[str, Desktop] = {}
        self._start_lock = asyncio.Lock()
        self._server: _Listener | None = None
        self._task: asyncio.Task | None = None
        self._socket: socket.socket | None = None
        self._closing = False

    @property
    def ready(self) -> bool:
        return not self.config.enabled or bool(self._server and self._server.started and self._task and not self._task.done())

    async def start(self) -> None:
        if not self.config.enabled or self._task is not None:
            return
        self._closing = False
        if not (self.config.assets / "vnc.html").is_file():
            raise RuntimeError("noVNC assets are missing from this image")
        # Bind before starting uvicorn so a port conflict is a normal startup
        # exception, not SystemExit inside a background task.
        self._socket = socket.create_server((self.config.host, self.config.port))
        self._socket.setblocking(False)
        self._server = _Listener(uvicorn.Config(self.app(), access_log=False, log_level="warning",
                                              lifespan="off", ws_max_size=4 * 1024 * 1024,
                                              timeout_graceful_shutdown=5))
        self._task = asyncio.create_task(self._server.serve(sockets=[self._socket]))
        try:
            async with asyncio.timeout(10):
                while not self._server.started:
                    if self._task.done():
                        await self._task
                        raise RuntimeError("noVNC listener stopped during startup")
                    await asyncio.sleep(0.02)
        except BaseException:
            await self.close()
            raise

    async def open(self, session_id: str, engine: str) -> Desktop:
        async with self._start_lock:
            if self._closing or not self.config.enabled:
                raise RuntimeError("Live view is disabled or shutting down")
            desktop = Desktop(session_id, engine)
            await desktop.start(self.config.resolution)
            self.desktops[desktop.id] = desktop
            return desktop

    async def discard(self, desktop: Desktop) -> None:
        await desktop.close()
        self.desktops.pop(desktop.id, None)

    async def close(self) -> None:
        self._closing = True
        async with self._start_lock:
            for desktop in list(self.desktops.values()):
                await self.discard(desktop)
        if self._server is not None:
            self._server.should_exit = True
        if self._task is not None:
            await self._task
            self._task = None
        if self._socket is not None:
            self._socket.close()
            self._socket = None

    @staticmethod
    def same_origin(connection: Request | WebSocket) -> bool:
        origin = connection.headers.get("origin")
        return bool(origin and urlsplit(origin).netloc == connection.headers.get("host")
                    and urlsplit(origin).scheme in {"http", "https"})

    def app(self) -> Starlette:
        ui = Path(__file__).with_name("live_view.html")

        file_link = '<a href="/data/">Files</a>' if self.config.files_enabled else ""
        html = ui.read_text().replace("<!-- files-menu -->", file_link)
        file_routes = [Route("/data/{path:path}", browse_data)] if self.config.files_enabled else []

        async def page(request: Request):
            return HTMLResponse(html, headers={"Cache-Control": "no-store", "Referrer-Policy": "same-origin"})

        async def sessions(request: Request):
            active = []
            for desktop in list(self.desktops.values()):
                state = self.bridge.sessions.get(desktop.session_id)
                runtime = state.runtimes.get(desktop.engine) if state else None
                if getattr(runtime, "live_view", None) is desktop:
                    inspection = await desktop.inspect_browser()
                    # Inspection yields; a close may have finished meanwhile.
                    if state.runtimes.get(desktop.engine) is not runtime or desktop.closed:
                        continue
                    active.append({**desktop.summary(), **inspection,
                                   **self.bridge.control.operator_requests(runtime),
                                   "title": redact_text(inspection.get("title") or "") or None,
                                   "write_protected": desktop.ever_viewed,
                                   "pinned": self.bridge.pinned_sessions.get(desktop.engine) == (state.key, runtime)})
            return JSONResponse({"sessions": active},
                                headers={"Cache-Control": "no-store"})

        async def operator_action(request: Request):
            if request.path_params["action"] not in {"write", "wait"}:
                return JSONResponse({"error": "Unknown operation"}, status_code=404)
            if not self.same_origin(request) or request.headers.get("x-cloak-live-view") != "1":
                return JSONResponse({"error": "Same-origin operator confirmation required"}, status_code=403)
            try:
                body = await request.json()
                if body.get("confirm") is not True or not isinstance(body.get("approved", True), bool):
                    raise ValueError()
            except (ValueError, AttributeError):
                return JSONResponse({"error": "Explicit operator confirmation required"}, status_code=400)
            desktop = self.desktops.get(request.path_params["view_id"])
            state = self.bridge.sessions.get(desktop.session_id) if desktop else None
            runtime = state.runtimes.get(desktop.engine) if state else None
            if desktop is None or runtime is None or getattr(runtime, "live_view", None) is not desktop:
                return JSONResponse({"error": "This runtime generation has ended"}, status_code=404)
            from .session_control import SessionError
            try:
                return JSONResponse(self.bridge.control.operator_action(runtime, request.path_params["action"],
                    request.path_params["identifier"], body.get("approved", True)))
            except SessionError as error:
                return JSONResponse({"error": str(error)}, status_code=404)

        async def pin_session(request: Request):
            if not self.same_origin(request) or request.headers.get("x-cloak-live-view") != "1":
                return JSONResponse({"error": "Same-origin selection required"}, status_code=403)
            try:
                pin = (await request.json()).get("pin")
            except (ValueError, AttributeError):
                pin = None
            if not isinstance(pin, bool):
                return JSONResponse({"error": "pin must be true or false"}, status_code=400)
            desktop = self.desktops.get(request.path_params["view_id"])
            state = self.bridge.sessions.get(desktop.session_id) if desktop else None
            runtime = state.runtimes.get(desktop.engine) if state else None
            if desktop is None or runtime is None or getattr(runtime, "live_view", None) is not desktop:
                return JSONResponse({"error": "Session is no longer active"}, status_code=404)
            from .bridge import BridgeToolError
            try:
                result = await self.bridge.select_session(state.key, desktop.engine, pin=pin, expected_runtime=runtime)
                return JSONResponse(result)
            except BridgeToolError as error:
                return JSONResponse({"error": str(error)}, status_code=404)

        async def close_session(request: Request):
            if not self.same_origin(request) or request.headers.get("x-cloak-live-view") != "1":
                return JSONResponse({"error": "Same-origin session request required"}, status_code=403)
            try:
                body = await request.json() if await request.body() else {}
                if body.get("confirm", True) is not True:
                    return JSONResponse({"error": "Session close was declined"}, status_code=400)
            except (ValueError, AttributeError):
                return JSONResponse({"error": "Invalid session close request"}, status_code=400)
            try:
                released = await self.bridge.release_live_view(request.path_params["view_id"])
            except Exception:
                logging.getLogger(__name__).exception("Could not finish closing a live-view runtime")
                return JSONResponse({"error": "Session shutdown did not complete"}, status_code=500)
            return JSONResponse({"released": released}, status_code=200 if released else 404)

        async def websocket(ws: WebSocket):
            desktop = self.desktops.get(ws.path_params["view_id"])
            if not self.same_origin(ws) or desktop is None or not desktop.healthy:
                await ws.close(code=1008)
                return
            writer = None
            tasks = []
            watching = False
            try:
                reader, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", desktop.port), 5)
                await ws.accept(subprotocol="binary" if "binary" in ws.scope.get("subprotocols", []) else None)
                desktop.viewers += 1
                desktop.ever_viewed = True
                watching = True

                async def from_browser():
                    while True:
                        writer.write(await ws.receive_bytes())
                        await writer.drain()

                async def to_browser():
                    while data := await reader.read(65536):
                        await ws.send_bytes(data)

                tasks = [asyncio.create_task(from_browser()), asyncio.create_task(to_browser())]
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            except (OSError, TimeoutError, WebSocketDisconnect):
                pass
            finally:
                if watching:
                    desktop.viewers -= 1
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                if writer is not None:
                    writer.close()
                    with contextlib.suppress(OSError):
                        await writer.wait_closed()
                with contextlib.suppress(RuntimeError, OSError, WebSocketDisconnect):
                    await ws.close()

        return Starlette(routes=[*file_routes, Route("/", page), Route("/view/{view_id}", page),
            Route("/logo.png", logo), Route("/icon.png", logo), Route("/favicon.ico", logo),
            Route("/api/sessions", sessions), Route("/api/sessions/{view_id}/close", close_session, methods=["POST"]),
            Route("/api/sessions/{view_id}/pin", pin_session, methods=["POST"]),
            Route("/api/sessions/{view_id}/{action}/{identifier}", operator_action, methods=["POST"]),
            WebSocketRoute("/ws/{view_id}", websocket),
            Mount("/novnc", StaticFiles(directory=self.config.assets, check_dir=False))])
