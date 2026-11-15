from __future__ import annotations

import asyncio
import os
import shlex
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from .models import UpstreamToolSpec, tool_spec_from_mcp


class EngineStartError(RuntimeError):
    """The child MCP process could not be started or initialized."""

    def __init__(self, engine: str, message: str, *, capacity: bool = False):
        super().__init__(message)
        self.engine = engine
        self.capacity = capacity


def looks_like_capacity_error(error: BaseException) -> bool:
    text = str(error).lower()
    markers = (
        "license",
        "session limit",
        "concurrent session",
        "already in use",
        "seat",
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

    def environment(self, profile: Path) -> dict[str, str]:
        """Build a child environment without leaking the latest key to legacy."""

        env = {str(key): str(value) for key, value in os.environ.items()}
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
    _stack: AsyncExitStack | None = field(default=None, init=False)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)

    async def start(self) -> list[UpstreamToolSpec]:
        async with self._lock:
            if self.session is not None:
                return self.tools
            self.profile.mkdir(parents=True, exist_ok=True)
            self.definition.cache_root.mkdir(parents=True, exist_ok=True)
            stack = AsyncExitStack()
            try:
                command, *args = self.definition.command
                parameters = StdioServerParameters(
                    command=command,
                    args=[*args, "--transport", "stdio"],
                    env=self.definition.environment(self.profile),
                )
                read_stream, write_stream = await stack.enter_async_context(
                    stdio_client(parameters)
                )
                session = await stack.enter_async_context(
                    ClientSession(read_stream, write_stream)
                )
                await session.initialize()
                listed = await session.list_tools()
                self.tools = [tool_spec_from_mcp(tool) for tool in listed.tools]
                self.session = session
                self._stack = stack
                self.started_at = time.monotonic()
                self.last_used = time.monotonic()
                return self.tools
            except Exception as exc:
                await stack.aclose()
                raise EngineStartError(
                    self.definition.name,
                    f"{self.definition.name} engine failed to initialize: {exc}",
                    capacity=self.definition.name == "latest" and looks_like_capacity_error(exc),
                ) from exc

    async def call(self, name: str, arguments: dict[str, Any]) -> Any:
        await self.start()
        async with self._lock:
            if self.session is None:
                raise EngineStartError(self.definition.name, "engine session is unavailable")
            self.last_used = time.monotonic()
            try:
                result = await self.session.call_tool(name=name, arguments=arguments)
            except Exception as exc:
                if self.definition.name == "latest" and looks_like_capacity_error(exc):
                    raise EngineStartError(
                        "latest",
                        f"latest engine reported a license or session-capacity error: {exc}",
                        capacity=True,
                    ) from exc
                raise
            self.last_used = time.monotonic()
            if name.startswith("browser_") and name not in {
                "browser_snapshot",
                "browser_console_messages",
                "browser_tabs",
                "browser_take_screenshot",
            }:
                self.browser_started = True
            return result

    async def close(self) -> None:
        async with self._lock:
            self.session = None
            self.tools = []
            self.browser_started = False
            if self._stack is not None:
                stack, self._stack = self._stack, None
                await stack.aclose()

