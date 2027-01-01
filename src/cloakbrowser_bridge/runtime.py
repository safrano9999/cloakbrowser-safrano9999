from __future__ import annotations

import asyncio
import logging
import os
import re
import shlex
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from .models import UpstreamToolSpec, tool_spec_from_mcp
from .live_view import Desktop
from .security import redact_text, safe_url


class EngineStartError(RuntimeError):
    """The child MCP process could not be started or initialized."""

    def __init__(self, engine: str, message: str, *, capacity: bool = False, blocker: dict[str, Any] | None = None):
        super().__init__(message)
        self.engine = engine
        self.capacity = capacity
        self.blocker = blocker


def looks_like_capacity_error(error: BaseException) -> bool:
    if isinstance(error, BaseExceptionGroup):
        return any(looks_like_capacity_error(child) for child in error.exceptions)
    text = str(error).lower()
    markers = (
        "license",
        "session limit",
        "concurrent session",
        "already in use",
        "seat limit",
        "capacity",
        "too many sessions",
    )
    return any(marker in text for marker in markers)


def _command_parts(value: str, default: tuple[str, ...]) -> tuple[str, ...]:
    parts = tuple(shlex.split(value)) if value.strip() else default
    if not parts:
        raise ValueError("An engine command must not be empty")
    return parts


@dataclass(frozen=True)
class EngineDefinition:
    name: str
    command: tuple[str, ...]
    profile_root: Path
    cache_root: Path
    binary_path: str | None = None
    license_key: str | None = None
    version: str = "configured"

    @classmethod
    def from_env(cls, name: str) -> "EngineDefinition":
        if name == "latest":
            command = _command_parts(
                os.getenv("CLOAK_LATEST_COMMAND", "node /opt/cloakbrowser-mcp/dist/cli.js"),
                ("node", "/opt/cloakbrowser-mcp/dist/cli.js"),
            )
            return cls(
                name=name,
                command=command,
                profile_root=Path(os.getenv("CLOAK_LATEST_PROFILE_ROOT", "/data/profiles/latest")),
                cache_root=Path(os.getenv("CLOAK_LATEST_CACHE_ROOT", "/home/node/.cloakbrowser")),
                license_key=os.getenv("CLOAKBROWSER_LICENSE_KEY") or None,
                version=os.getenv("CLOAK_LATEST_VERSION", "latest"),
            )
        command = _command_parts(
            os.getenv("CLOAK_LEGACY_COMMAND", "node /opt/cloakbrowser-mcp/dist/cli.js"),
            ("node", "/opt/cloakbrowser-mcp/dist/cli.js"),
        )
        return cls(
            name=name,
            command=command,
            profile_root=Path(os.getenv("CLOAK_LEGACY_PROFILE_ROOT", "/data/profiles/146")),
            cache_root=Path(os.getenv("CLOAK_LEGACY_CACHE_ROOT", "/data/cache/146")),
            binary_path=os.getenv(
                "CLOAK_LEGACY_BINARY_PATH", "/opt/cloakbrowser-146/cloakbrowser"
            ),
            version=os.getenv("CLOAK_LEGACY_VERSION", "146"),
        )

    def prepare_cache(self) -> None:
        self.cache_root.mkdir(parents=True, exist_ok=True)
        if self.name != "latest" or not self.license_key:
            return
        bundled = Path("/opt/cloakbrowser-pro") / f"chromium-{self.version}-pro"
        if (bundled / "chrome").is_file():
            cached = self.cache_root / bundled.name
            try:
                cached.symlink_to(bundled, target_is_directory=True)
            except FileExistsError:
                if not (cached / "chrome").is_file():
                    raise RuntimeError(f"Incomplete Chromium cache entry: {cached}") from None

    def environment(self, profile: Path) -> dict[str, str]:
        """Build a child environment without leaking the latest key to legacy."""

        env = {str(key): str(value) for key, value in os.environ.items() if key != "MAI_TRANSCRIBE_API_KEY"}
        env.pop("CLOAKBROWSER_LICENSE_KEY", None)
        env.pop("CLOAKBROWSER_BINARY_PATH", None)
        env.pop("CLOAKBROWSER_VERSION", None)
        env["CLOAK_PLAYWRIGHT_MCP_TRANSPORT"] = "stdio"
        env["PLAYWRIGHT_MCP_TRANSPORT"] = "stdio"
        env["PLAYWRIGHT_MCP_USER_DATA_DIR"] = str(profile)
        env["CLOAKBROWSER_CACHE_DIR"] = str(self.cache_root)
        env["PLAYWRIGHT_MCP_OUTPUT_DIR"] = "/data"
        if self.name == "latest":
            if self.license_key:
                env["CLOAKBROWSER_LICENSE_KEY"] = self.license_key
                if re.fullmatch(r"[0-9]+(?:\.[0-9]+){4}", self.version):
                    env["CLOAKBROWSER_VERSION"] = self.version
        elif self.binary_path:
            env["CLOAKBROWSER_BINARY_PATH"] = self.binary_path
        return env


@dataclass
class EngineRuntime:
    definition: EngineDefinition
    profile: Path
    session: ClientSession | None = field(default=None, init=False)
    tools: list[UpstreamToolSpec] = field(default_factory=list, init=False)
    started_at: float | None = field(default=None, init=False)
    last_used: float = field(default_factory=time.monotonic, init=False)
    browser_started: bool = field(default=False, init=False)
    created_at: float = field(default_factory=time.time, init=False)
    last_used_at: float = field(default_factory=time.time, init=False)
    protected: bool = field(default=False, init=False)
    tabs: list[dict] | None = field(default=None, init=False)
    live_view: Desktop | None = field(default=None, init=False)
    _owner: asyncio.Task[None] | None = field(default=None, init=False)
    _ready: asyncio.Future[list[UpstreamToolSpec]] | None = field(default=None, init=False)
    _stop: asyncio.Event = field(default_factory=asyncio.Event, init=False)
    _closed: bool = field(default=False, init=False)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)

    async def start(self) -> list[UpstreamToolSpec]:
        async with self._lock:
            if self._closed:
                raise EngineStartError(self.definition.name, "engine runtime has been closed")
            if self.session is not None:
                return self.tools
            if self._owner is None:
                self._ready = asyncio.get_running_loop().create_future()
                self._owner = asyncio.create_task(self._serve(), name=f"cloak-{self.definition.name}")
            assert self._ready is not None
            return await asyncio.shield(self._ready)

    async def _serve(self) -> None:
        """Enter and exit the SDK's AnyIO task groups in the SAME owner task."""
        assert self._ready is not None
        try:
            self.profile.mkdir(parents=True, exist_ok=True)
            self.definition.prepare_cache()
            async with AsyncExitStack() as stack:
                command, *args = self.definition.command
                environment = self.definition.environment(self.profile)
                if self.live_view is not None:
                    environment.update(self.live_view.environment)
                elif environment.get("CLOAK_NOVNC_ENABLED", "false").lower() in {"true", "1", "yes", "on"}:
                    # Catalog probes do not need a browser window or a desktop.
                    environment["PLAYWRIGHT_MCP_HEADLESS"] = "true"
                parameters = StdioServerParameters(
                    command=command,
                    args=[*args, "--transport", "stdio"],
                    env=environment,
                )
                async with asyncio.timeout(30):
                    # Upstream stderr may echo arbitrary page/code content. Our
                    # audit records safe identifiers and outcomes instead.
                    error_sink = stack.enter_context(open(os.devnull, "w"))
                    read_stream, write_stream = await stack.enter_async_context(stdio_client(parameters, errlog=error_sink))
                    session = await stack.enter_async_context(ClientSession(read_stream, write_stream))
                    await session.initialize()
                    listed = await session.list_tools()
                self.tools = [tool_spec_from_mcp(tool) for tool in listed.tools]
                self.session = session
                self.started_at = time.monotonic()
                self.last_used = time.monotonic()
                self._ready.set_result(self.tools)
                waits = [asyncio.create_task(self._stop.wait())]
                if self.live_view is not None:
                    waits.append(asyncio.create_task(self.live_view.failed.wait()))
                try:
                    await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for task in waits:
                        task.cancel()
                    await asyncio.gather(*waits, return_exceptions=True)
        except Exception as exc:
            if not self._ready.done():
                self._ready.set_exception(EngineStartError(
                    self.definition.name,
                    f"{self.definition.name} engine failed to initialize: {exc}",
                    capacity=self.definition.name == "latest" and looks_like_capacity_error(exc),
                ))
            else:
                logging.getLogger(__name__).error("Engine owner stopped unexpectedly (%s)", type(exc).__name__)
        finally:
            self.session = None
            if not self._ready.done():
                self._ready.cancel()
            if self.live_view is not None:
                await self.live_view.close()

    async def call(self, name: str, arguments: dict[str, Any]) -> Any:
        await self.start()
        async with self._lock:
            if self.session is None:
                raise EngineStartError(self.definition.name, "engine session is unavailable")
            self.last_used = time.monotonic()
            self.last_used_at = time.time()
            # Once dispatched, an exception is NEVER a retryable startup failure.
            result = await self.session.call_tool(name=name, arguments=arguments)
            self.last_used = time.monotonic()
            if name.startswith("browser_") and name not in {
                "browser_snapshot",
                "browser_console_messages",
                "browser_tabs",
                "browser_take_screenshot",
            }:
                self.browser_started = True
            return result

    async def inspect_tabs(self) -> list[dict] | None:
        """Bounded inspection of an existing upstream; never starts a browser."""
        if self.session is None or self._closed:
            return None
        try:
            async with asyncio.timeout(3):
                async with self._lock:
                    result = await self.session.call_tool("browser_tabs", {"action": "list"})
            if result.is_error:
                return None
            text = "\n".join(getattr(c, "text", "") for c in result.content)
            found = re.findall(r"^- (\d+):( \(current\))? \[(.*)\]\((.*)\)(?: \[crashed\])?$", text, re.M)
            if not found and "No open tabs." not in text:
                return None
            self.tabs = [{"index": int(i), "current": bool(current),
                          "title": redact_text(title), "url": safe_url(url)}
                         for i, current, title, url in found]
            return self.tabs
        except (Exception,):
            return None

    def request_stop(self) -> None:
        """Interrupt this runtime's SDK transport, including an in-flight call."""
        self._closed = True
        self._stop.set()

    async def close(self) -> None:
        # Do not wait on the call lock: a stuck navigation must remain closable.
        self.request_stop()
        if self._owner is not None:
            await asyncio.shield(self._owner)
        if self.live_view is not None:
            await self.live_view.close()
        if self._ready is not None and self._ready.done() and not self._ready.cancelled():
            self._ready.exception()  # consume errors if the initiating request was cancelled
        self.tools = []
        self.browser_started = False

