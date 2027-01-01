import asyncio
import importlib.util
import io
import json
import sys
import time
from email.message import Message
from pathlib import Path

import pytest
from mcp.types import CallToolResult, TextContent

from cloakbrowser_bridge.bridge import BridgeConfig, BridgeState, BridgeToolError
from cloakbrowser_bridge.models import UpstreamToolSpec, add_engine_parameter
from cloakbrowser_bridge.runtime import EngineDefinition, EngineRuntime, EngineStartError
from cloakbrowser_bridge.server import create_server


def seeded_bridge(**config):
    bridge = BridgeState(BridgeConfig(session_idle_seconds=0, **config))
    bridge._catalog = {
        name: UpstreamToolSpec(name, name, add_engine_parameter({"type": "object"}))
        for name in ("browser_close", "browser_click", "browser_navigate", "browser_snapshot", "browser_tabs", "browser_evaluate")
    }
    bridge._catalog_updated = time.monotonic()
    return bridge


class StubRuntime:
    calls = []
    start_error = False
    call_error = False
    error_result = False

    def __init__(self, definition, profile):
        self.definition = definition
        self.profile = profile
        self.closed = False

    async def start(self):
        if self.start_error and self.definition.name == "latest":
            raise EngineStartError("latest", "session limit", capacity=True)
        return []

    async def call(self, name, args):
        self.calls.append((self.definition.name, name, self.profile))
        if self.definition.name == "latest" and self.call_error:
            raise RuntimeError("session limit after dispatch")
        error = self.definition.name == "latest" and self.error_result
        return CallToolResult(content=[TextContent(type="text", text="session limit" if error else str(self.profile))], is_error=error)

    def request_stop(self):
        self.stopping = True

    async def close(self):
        self.closed = True

    async def inspect_tabs(self):
        return [{"index": 0, "current": True, "url": "https://example.test/page", "title": "Existing page"}]


@pytest.fixture
def stub(monkeypatch):
    monkeypatch.setattr("cloakbrowser_bridge.bridge.EngineRuntime", StubRuntime)
    monkeypatch.setattr(StubRuntime, "calls", [])
    monkeypatch.setenv("CLOAK_DEFAULT_PROFILE", "")
    return StubRuntime


def test_start_failure_falls_back_once_and_reports_targeted_release(stub, monkeypatch):
    monkeypatch.setattr(stub, "start_error", True)

    async def run():
        bridge = seeded_bridge()
        result = await bridge.call_tool("browser_click", {})
        assert [x[0] for x in stub.calls] == ["146"]
        notice = result.meta["cloakbrowser"]
        assert not notice["release_requires_approval"] and not notice["replayed"]
        assert "cloakbrowser_release" in notice["message"]
        assert "fallback-" in str(stub.calls[0][2])
        await bridge.close()

    asyncio.run(run())


def test_failed_fallback_still_reports_original_blockage(stub, monkeypatch):
    monkeypatch.setattr(stub, "start_error", True)

    async def fail_call(runtime, name, args):
        raise RuntimeError("legacy unavailable during call")

    monkeypatch.setattr(stub, "call", fail_call)

    async def run():
        bridge = seeded_bridge()
        result = await bridge.call_tool("browser_click", {})
        assert result.is_error
        assert "legacy unavailable" in result.content[0].text
        assert "cloakbrowser_release" in result.meta["cloakbrowser"]["message"]
        await bridge.close()

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["call_error", "error_result"])
def test_dispatched_failure_never_replays_and_next_independent_call_uses_separate_profile(stub, monkeypatch, failure):
    monkeypatch.setattr(stub, failure, True)

    async def run():
        bridge = seeded_bridge()
        result = await bridge.call_tool("browser_click", {})
        assert result.is_error
        assert [x[0] for x in stub.calls] == ["latest"]
        assert "not replayed" in result.meta["cloakbrowser"]["message"]
        await bridge.call_tool("browser_navigate", {})
        assert [x[0] for x in stub.calls] == ["latest", "146"]
        assert stub.calls[0][2] != stub.calls[1][2]
        await bridge.close()

    asyncio.run(run())


def test_same_session_cannot_open_same_profile_in_two_engines(stub, monkeypatch, tmp_path):
    monkeypatch.setenv("CLOAK_DEFAULT_PROFILE", str(tmp_path / "login"))

    async def run():
        bridge = seeded_bridge()
        await bridge.call_tool("browser_navigate", {"engine": "latest"})
        with pytest.raises(BridgeToolError, match="occupied"):
            await bridge.call_tool("browser_navigate", {"engine": "146"})
        assert len(stub.calls) == 1
        assert len(bridge.profile_owners) == 1
        await bridge.close()
        assert not bridge.profile_owners

    asyncio.run(run())


def test_sdk_runtime_can_start_call_and_close_in_different_request_tasks(tmp_path):
    async def run():
        code = ('from fastmcp import FastMCP; m=FastMCP("stub"); '
                'm.tool(lambda: "ok", name="ping"); m.run(transport="stdio", show_banner=False)')
        definition = EngineDefinition("146", (sys.executable, "-c", code), tmp_path / "p", tmp_path / "c")
        runtime = EngineRuntime(definition, tmp_path / "p")
        try:
            await asyncio.wait_for(asyncio.create_task(runtime.start()), 15)
            result = await asyncio.create_task(runtime.call("ping", {}))
            assert not result.is_error
        finally:
            await asyncio.wait_for(asyncio.create_task(runtime.close()), 10)
        assert runtime.session is None
        assert runtime._owner.done()

    asyncio.run(run())


def test_profile_stays_reserved_until_inflight_operation_and_close_finish(stub, monkeypatch, tmp_path):
    monkeypatch.setenv("CLOAK_DEFAULT_PROFILE", str(tmp_path / "login"))

    async def run():
        bridge = seeded_bridge()
        entered, finish, closing, closed = (asyncio.Event() for _ in range(4))

        async def call(runtime, name, args):
            entered.set()
            await finish.wait()
            return CallToolResult(content=[])

        async def close(runtime):
            closing.set()
            await closed.wait()

        monkeypatch.setattr(stub, "call", call)
        monkeypatch.setattr(stub, "close", close)
        operation = asyncio.create_task(bridge.call_tool("browser_click", {}))
        await entered.wait()
        release = asyncio.create_task(bridge.release_session("direct"))
        await asyncio.sleep(0)
        assert not closing.is_set() and bridge.profile_owners
        finish.set()
        await operation
        await closing.wait()
        assert bridge.profile_owners
        closed.set()
        assert await release
        assert not bridge.profile_owners and not bridge.sessions
        await bridge.close()

    asyncio.run(run())


async def http_request(app, method, body=None, headers=None, path="/mcp"):
    data = json.dumps(body).encode() if body else b""
    output = []
    first = True
    done = asyncio.Event()

    async def receive():
        nonlocal first
        if first:
            first = False
            return {"type": "http.request", "body": data, "more_body": False}
        await done.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        output.append(message)
        if message["type"] == "http.response.body" and not message.get("more_body"):
            done.set()

    request_headers = {"host": "127.0.0.1:8000", "accept": "application/json, text/event-stream", "content-type": "application/json", **(headers or {})}
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
             "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
             "headers": [(k.lower().encode(), v.encode()) for k, v in request_headers.items()],
             "client": ("127.0.0.1", 1234), "server": ("127.0.0.1", 8000)}
    await asyncio.wait_for(app(scope, receive, send), 5)
    start = next(m for m in output if m["type"] == "http.response.start")
    return start["status"], dict(start["headers"]), b"".join(m.get("body", b"") for m in output).decode()


def test_http_initialize_profile_persists_and_delete_closes_runtime(stub, tmp_path):
    async def run():
        bridge = seeded_bridge(release_on_mcp_delete=True)
        app = create_server(bridge).http_app()
        profile = str(tmp_path / "authenticated")
        async with app.router.lifespan_context(app):
            assert (await http_request(app, "GET", path="/healthz"))[0] == 200
            status, headers, _ = await http_request(app, "POST", {
                "jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                    "protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"},
                    "_meta": {"io.github.swimmwatch/cloakbrowser-mcp": {"userDataDir": profile}},
                },
            })
            assert status == 200
            key = headers[b"mcp-session-id"].decode()
            h = {"mcp-session-id": key, "mcp-protocol-version": "2025-11-25"}
            notified = await http_request(app, "POST", {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}, h)
            assert notified[0] == 202 and not notified[2]
            status, _, body = await http_request(app, "POST", {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "browser_navigate", "arguments": {}}}, h)
            assert status == 200 and profile in body
            runtime = bridge.sessions[key].runtimes["latest"]
            assert (await http_request(app, "DELETE", headers=h))[0] == 200
            assert runtime.closed and key not in bridge.sessions and not bridge.profile_owners

    asyncio.run(run())


def test_http_delete_detaches_runtime_by_default(stub, tmp_path):
    async def run():
        bridge = seeded_bridge()
        app = create_server(bridge).http_app()
        async with app.router.lifespan_context(app):
            status, headers, _ = await http_request(app, "POST", {
                "jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                    "protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"},
                },
            })
            assert status == 200
            key = headers[b"mcp-session-id"].decode()
            h = {"mcp-session-id": key, "mcp-protocol-version": "2025-11-25"}
            assert (await http_request(app, "POST", {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "browser_navigate", "arguments": {}}}, h))[0] == 200
            runtime = bridge.sessions[key].runtimes["latest"]
            assert (await http_request(app, "DELETE", headers=h))[0] == 200
            assert not runtime.closed and key in bridge.sessions and bridge.profile_owners
            # A genuinely new transport can explicitly resume the retained browser.
            status, reconnect, _ = await http_request(app, "POST", {
                "jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                    "protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "reconnect", "version": "1"},
                },
            })
            assert status == 200 and reconnect[b"mcp-session-id"].decode() != key
            new_headers = {"mcp-session-id": reconnect[b"mcp-session-id"].decode(), "mcp-protocol-version": "2025-11-25"}
            status, _, body = await http_request(app, "POST", {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                "name": "browser_snapshot", "arguments": {"browser_session_id": key},
            }}, new_headers)
            assert status == 200 and str(runtime.profile) in body
            wire = json.loads(next((line[5:] for line in body.splitlines() if line.startswith("data:")), body))
            assert wire["result"]["_meta"]["cloakbrowser"]["session_id"] == key
            assert sum(len(s.runtimes) for s in bridge.sessions.values()) == 1
            assert stub.calls[-1][2] == runtime.profile

    asyncio.run(run())


def test_smoke_accepts_notifications_and_does_not_read_sse_until_eof(monkeypatch):
    spec = importlib.util.spec_from_file_location("smoke", Path(__file__).parents[1] / "scripts/mcp_smoke.py")
    smoke = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(smoke)

    class Reply(io.BytesIO):
        headers = Message()
        status = 202

        def read(self, *args):
            raise AssertionError("must not wait for EOF on accepted notifications or SSE")

    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: Reply(b""))
    assert smoke.rpc("http://unused/mcp", {}, None, "notifications/initialized", {}) == {}
    Reply.status = 200
    Reply.headers["Content-Type"] = "text/event-stream"
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: Reply(b'data: {"id":2,"result":{}}\n\n'))
    assert smoke.rpc("http://unused/mcp", {}, 2, "tools/list", {}) == {"id": 2, "result": {}}
