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
            try:
                key = context.fastmcp_context.session_id
            except (RuntimeError, ValueError):
                key = None
            if key:
                await self.bridge.capture_initialize(str(key), params.get("_meta", {}))
        return result


class SessionDeletion:
    """Detach the MCP transport without closing the browser by default.

    Streamable HTTP clients commonly send DELETE while cleaning up a transport,
    including after a network disconnect or request timeout. The browser is a
    separately visible resource, so closing it here would unexpectedly destroy
    a live noVNC session. Operators can opt back into the old behavior with
    ``CLOAK_RELEASE_ON_MCP_DELETE=true``.
    """

    def __init__(self, app: Any, bridge: BridgeState):
        self.app = app
        self.bridge = bridge

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope["method"] != "DELETE":
            await self.app(scope, receive, send)
            return
        key = dict(scope.get("headers", [])).get(b"mcp-session-id", b"").decode()

        async def send_after_release(message: Any) -> None:
            if (
                key
                and self.bridge.config.release_on_mcp_delete
                and message["type"] == "http.response.start"
                and 200 <= message["status"] < 300
            ):
                await self.bridge.release_session(key)
            if key and message["type"] == "http.response.start" and 200 <= message["status"] < 300:
                self.bridge.detach_client(key)
            await send(message)

        await self.app(scope, receive, send_after_release)
