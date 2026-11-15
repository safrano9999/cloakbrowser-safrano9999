import asyncio
import json
import time

import pytest
from mcp.types import CallToolResult

from cloakbrowser_bridge.bridge import BridgeToolError
from test_regressions import seeded_bridge, stub, http_request
from test_live_view import HEADERS, owned


def test_explicit_resume_routes_to_existing_runtime_and_strips_selector(stub, monkeypatch):
    async def run():
        bridge = seeded_bridge()
        await bridge.call_tool("browser_navigate", {})
        runtime = bridge.sessions["direct"].runtimes["latest"]
        seen = []
        async def call(self, name, args):
            seen.append((self, args))
            return CallToolResult(content=[])
        monkeypatch.setattr(stub, "call", call)
        monkeypatch.setattr("cloakbrowser_bridge.bridge.current_session_key", lambda: "new-connection")
        result = await bridge.call_tool("browser_click", {"engine": "latest", "browser_session_id": "direct", "button": "left"})
        assert seen == [(runtime, {"button": "left"})]
        assert result.meta["cloakbrowser"]["browser_session_id"] == "direct"
        assert "new-connection" not in bridge.sessions
        with pytest.raises(BridgeToolError):
            await bridge.call_tool("browser_click", {"browser_session_id": "missing"})
        with pytest.raises(BridgeToolError):
            await bridge.call_tool("browser_click", {"engine": "146", "browser_session_id": "direct"})
        await bridge.release_engine("direct", "latest")
        with pytest.raises(BridgeToolError):
            await bridge.call_tool("browser_click", {"browser_session_id": "direct"})
        assert len(seen) == 1
        await bridge.close()
    asyncio.run(run())


def test_pin_only_affects_new_connections_and_binding_survives_pin_change(stub, monkeypatch):
    async def run():
        bridge = seeded_bridge()
        async def act(connection, **args):
            monkeypatch.setattr("cloakbrowser_bridge.bridge.current_session_key", lambda: connection)
            return await bridge.call_tool("browser_navigate", args)
        await act("A")
        await act("B")
        runtime_a = bridge.sessions["A"].runtimes["latest"]
        runtime_b = bridge.sessions["B"].runtimes["latest"]
        await bridge.select_session("A", "latest")
        assert (await act("B")).meta["cloakbrowser"]["browser_session_id"] == "B"
        assert (await act("C")).meta["cloakbrowser"]["browser_session_id"] == "A"
        await bridge.select_session("B", "latest")
        assert (await act("C")).meta["cloakbrowser"]["browser_session_id"] == "A"
        assert (await act("D")).meta["cloakbrowser"]["browser_session_id"] == "B"
        await bridge.select_session("B", "latest", pin=False)
        assert (await act("D")).meta["cloakbrowser"]["browser_session_id"] == "B"
        assert (await act("E")).meta["cloakbrowser"]["browser_session_id"] == "E"
        assert (await act("C", engine="146")).meta["cloakbrowser"]["actual_engine"] == "146"
        assert (await act("C", engine="latest")).meta["cloakbrowser"]["browser_session_id"] == "A"
        assert bridge.sessions["A"].runtimes["latest"] is runtime_a
        assert bridge.sessions["B"].runtimes["latest"] is runtime_b
        await bridge.release_engine("A", "latest")
        with pytest.raises(BridgeToolError, match="closed"):
            await act("C", engine="latest")
        await bridge.close()
    asyncio.run(run())


def test_custom_profile_and_explicit_target_take_precedence_over_pin(stub, monkeypatch, tmp_path):
    async def run():
        bridge = seeded_bridge()
        await bridge.call_tool("browser_navigate", {})
        await bridge.select_session("direct", "latest")
        await bridge.capture_initialize("custom", {"io.github.swimmwatch/cloakbrowser-mcp": {"userDataDir": str(tmp_path / "custom")}})
        monkeypatch.setattr("cloakbrowser_bridge.bridge.current_session_key", lambda: "custom")
        assert (await bridge.call_tool("browser_navigate", {})).meta["cloakbrowser"]["browser_session_id"] == "custom"
        assert (await bridge.call_tool("browser_navigate", {"browser_session_id": "direct"})).meta["cloakbrowser"]["browser_session_id"] == "direct"
        await bridge.close()
    asyncio.run(run())


def test_pin_and_live_view_protect_idle_session_without_refreshing_last_use(tmp_path):
    async def run():
        bridge = seeded_bridge()
        runtime = owned(bridge, tmp_path, "A", "latest")
        state = bridge.sessions["A"]
        state.last_used = time.monotonic() - 100
        cutoff = time.monotonic() - 10
        path = f"/api/sessions/{runtime.live_view.id}/pin"
        app = bridge.live_view.app()
        assert (await http_request(app, "POST", {"pin": True}, path=path))[0] == 403
        assert (await http_request(app, "POST", {"pin": "true"}, HEADERS, path=path))[0] == 400
        assert (await http_request(app, "POST", {"pin": True}, HEADERS, path=path))[0] == 200
        assert not await bridge.release_session("A", idle_before=cutoff)
        _, _, response = await http_request(app, "GET", path="/api/sessions")
        entry = json.loads(response)["sessions"][0]
        assert entry["pinned"] and entry["created_at"] and entry["last_used_at"] is None
        assert state.last_used < cutoff
        assert (await http_request(app, "POST", {"pin": False}, HEADERS, path=path))[0] == 200
        runtime.live_view.viewers = 1
        assert not await bridge.release_session("A", idle_before=cutoff)
        runtime.live_view.viewers = 0
        assert await bridge.release_session("A", idle_before=cutoff)
        replacement = owned(bridge, tmp_path, "A", "latest")
        assert (await http_request(app, "POST", {"pin": True}, HEADERS, path=path))[0] == 404
        assert not bridge.pinned_sessions and not replacement.closed
        await bridge.close()
    asyncio.run(run())
