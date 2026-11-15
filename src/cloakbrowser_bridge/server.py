from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import Any, Literal, Sequence

from fastmcp import FastMCP
from fastmcp.server.context import Context
from fastmcp.server.providers import Provider
from pydantic import PrivateAttr
from fastmcp.tools.base import Tool, ToolResult

from .bridge import BridgeState
from .models import EngineName, UpstreamToolSpec


class BridgeTool(Tool):
    """A dynamic FastMCP tool that forwards to one merged upstream name."""

    _bridge: BridgeState = PrivateAttr()

    def __init__(self, bridge: BridgeState, spec: UpstreamToolSpec):
        super().__init__(
            name=spec.name,
            title=spec.title,
            description=spec.description,
            parameters=spec.input_schema,
            output_schema=spec.output_schema,
            annotations=spec.annotations,
            icons=spec.icons,
            meta=spec.meta,
        )
        self._bridge = bridge

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        return await self._bridge.call_tool(self.name, arguments)


class BridgeProvider(Provider):
    def __init__(self, bridge: BridgeState):
        super().__init__()
        self.bridge = bridge

    async def _list_tools(self) -> Sequence[Tool]:
        specs = await self.bridge.dynamic_tools()
        reserved = {
            "cloakbrowser_engines",
            "cloakbrowser_guide",
            "cloakbrowser_release",
        }
        conflict = sorted(reserved.intersection(spec.name for spec in specs))
        if conflict:
            raise RuntimeError(
                "Upstream tool names collide with bridge tools: " + ", ".join(conflict)
            )
        return [BridgeTool(self.bridge, spec) for spec in specs]

    async def _get_tool(self, name: str, version: Any = None) -> Tool | None:
        specs = await self.bridge.dynamic_tools()
        spec = next((item for item in specs if item.name == name), None)
        return BridgeTool(self.bridge, spec) if spec else None


def _server_instructions() -> str:
    return (
        "One container exposes one merged MCP tools/list at /mcp. Upstream browser tools "
        "appear once and route internally to latest or 146 through an optional engine "
        "argument. Keep browser state in the selected session and profile. If latest is "
        "occupied, ask whether the identified blocking session should be released, then "
        "continue independent work immediately on 146 in a separate profile while that "
        "answer is pending. Do not kill an unknown session, remove an active profile lock, "
        "or replay an uncertain side effect on fallback."
    )


def create_server(bridge: BridgeState | None = None) -> FastMCP:
    bridge = bridge or BridgeState()

    @asynccontextmanager
    async def lifespan(_: FastMCP):
        await bridge.start()
        try:
            yield {}
        finally:
            await bridge.close()

    server = FastMCP(
        "cloakbrowser-safrano9999",
        instructions=_server_instructions(),
        providers=[BridgeProvider(bridge)],
        lifespan=lifespan,
    )

    @server.tool
    async def cloakbrowser_engines() -> dict[str, Any]:
        """Show both engine states, local ownership and fallback availability.

        The result never contains a license key. Provider-wide seat state may be
        unknown when the bridge does not own the blocking session.
        """

        return await bridge.status()

    @server.tool
    async def cloakbrowser_guide() -> str:
        """Explain engine routing, profile boundaries, release approval and fallback."""

        return await bridge.guide()

    @server.tool
    async def cloakbrowser_release(
        engine: Literal["latest", "146"],
        session_id: str,
        confirm: bool = False,
    ) -> dict[str, Any]:
        """Release one exact bridge-owned session after explicit confirmation.

        This is deliberately targeted. It cannot discover or forcibly clear a
        provider-side session that this bridge does not own.
        """

        return await bridge.release_named_session(session_id, engine, confirm)

    # Keep a reference for tests and graceful embedding without exposing it as a
    # tool. FastMCP itself owns the lifecycle and transport.
    server._cloak_bridge = bridge  # type: ignore[attr-defined]
    return server


bridge = BridgeState()
mcp = create_server(bridge)


def run() -> None:
    host = os.getenv("CLOAK_HTTP_HOST", "0.0.0.0")
    port = int(os.getenv("CLOAK_HTTP_PORT", "3000"))
    path = os.getenv("CLOAK_HTTP_PATH", "/mcp")
    mcp.run(transport="streamable-http", host=host, port=port, path=path)

