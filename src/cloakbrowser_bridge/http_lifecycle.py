from __future__ import annotations

from typing import Any

from fastmcp.server.middleware import Middleware

from .bridge import BridgeState


class InitializeProfiles(Middleware):
    def __init__(self, bridge: BridgeState):
        self.bridge = bridge

    async def on_initialize(self, context: Any, call_next: Any) -> Any:
        result = await call_next(context)
        if context.message is not None and context.fastmcp_context is not None:
            params = context.message.params.model_dump(by_alias=True, exclude_none=True)
            await self.bridge.capture_initialize(
                context.fastmcp_context.session_id, params.get("_meta", {})
            )
        return result


class SessionDeletion:
    """Release browser children only after the MCP transport accepts DELETE."""

    def __init__(self, app: Any, bridge: BridgeState):
        self.app = app
        self.bridge = bridge

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope["method"] != "DELETE":
            await self.app(scope, receive, send)
            return
        key = dict(scope.get("headers", [])).get(b"mcp-session-id", b"").decode()

        async def send_after_release(message: Any) -> None:
            if key and message["type"] == "http.response.start" and 200 <= message["status"] < 300:
                await self.bridge.release_session(key)
            await send(message)

        await self.app(scope, receive, send_after_release)
