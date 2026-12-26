import asyncio
import json
import time

import pytest

from cloakbrowser_bridge.bridge import BridgeToolError
from cloakbrowser_bridge.live_view import Desktop
from cloakbrowser_bridge.security import read_operation, redact, safe_url
from cloakbrowser_bridge.security import sanitize_result
from cloakbrowser_bridge.bridge import _tool_result
from mcp.types import CallToolResult, TextContent
from test_regressions import seeded_bridge, stub, http_request
from test_live_view import HEADERS, owned


def test_twenty_initializations_do_not_create_browser_sessions(stub, monkeypatch):
    async def run():
        bridge = seeded_bridge()
        for i in range(20):
            await bridge.capture_initialize(f"client-{i}", {})
        assert not bridge.sessions
        for _ in range(20):
            await bridge.call_tool("browser_navigate", {})
        assert len((await bridge.status())["known_sessions"]) == 1
        assert len(bridge.profile_owners) == 1
        await bridge.close()
    asyncio.run(run())


def test_reaping_an_empty_owned_state_does_not_detach_its_client_from_another_browser(stub, monkeypatch):
    async def run():
        bridge = seeded_bridge()
        await bridge.call_tool("browser_navigate", {})
        await bridge._session("agent-B")
        bridge.sessions["agent-B"].last_used = time.monotonic() - 2000
        await bridge.control.attach("agent-B", "direct", "latest", pin=True)
        assert await bridge.release_session("agent-B", idle_before=time.monotonic() - 900)
        monkeypatch.setattr("cloakbrowser_bridge.bridge.current_session_key", lambda: "agent-B")
        result = await bridge.call_tool("browser_snapshot", {})
        assert result.meta["cloakbrowser"]["session_id"] == "direct"
        assert bridge.control.access[("agent-B", id(bridge.sessions["direct"].runtimes["latest"]))].pinned
        await bridge.close()
    asyncio.run(run())


def test_read_only_attach_needs_operator_grant_and_alias_cannot_bypass(stub, monkeypatch):
    async def run():
        bridge = seeded_bridge()
        await bridge.call_tool("browser_navigate", {})
        runtime = bridge.sessions["direct"].runtimes["latest"]
        runtime.live_view = Desktop("direct", "latest", port=5900, ever_viewed=True)
        bridge.live_view.desktops[runtime.live_view.id] = runtime.live_view
        monkeypatch.setattr("cloakbrowser_bridge.bridge.current_session_key", lambda: "agent-B")
        result = await bridge.control.attach("agent-B", "direct", "latest")
        assert result["access"] == "read_only" and result["tabs"][0]["title"] == "Existing page"
        before = len(stub.calls)
        for args in ({}, {"session_id": "direct"}, {"browser_session_id": "direct"}):
            with pytest.raises(BridgeToolError, match="read-only"):
                await bridge.call_tool("browser_navigate", args)
        assert len(stub.calls) == before
        projection = await bridge.call_tool("browser_evaluate", {"function": "() => location.href"})
        assert "https://example.test/page" in projection.content[0].text
        assert len(stub.calls) == before  # No JS dispatched.
        for expression in ["() => document.body.remove()", "() => fetch('/delete')", "() => document.cookie"]:
            with pytest.raises(BridgeToolError):
                await bridge.call_tool("browser_evaluate", {"function": expression})
        request = await bridge.control.attach("agent-B", "direct", "latest", read_only=False)
        with pytest.raises(BridgeToolError):
            await bridge.call_tool("browser_navigate", {})
        path = f'/api/sessions/{runtime.live_view.id}/write/{request["approval_id"]}'
        assert (await http_request(bridge.live_view.app(), "POST", {"confirm": True}, path=path))[0] == 403
        assert (await http_request(bridge.live_view.app(), "POST", {"confirm": False}, HEADERS, path=path))[0] == 400
        assert (await http_request(bridge.live_view.app(), "POST", {"confirm": True, "approved": True}, HEADERS, path=path))[0] == 200
        await bridge.call_tool("browser_navigate", {})
        assert len(stub.calls) == before + 1
        bridge.detach_client("agent-B")
        with pytest.raises(BridgeToolError):
            await bridge.call_tool("browser_navigate", {"session_id": "direct"})
        assert (await http_request(bridge.live_view.app(), "POST", {"confirm": True}, HEADERS, path=path))[0] == 404
        await bridge.close()
    asyncio.run(run())


def test_creator_is_protected_after_live_view_and_foreign_attach_is_always_protected(stub, monkeypatch):
    async def run():
        bridge = seeded_bridge()
        await bridge.call_tool("browser_navigate", {})
        runtime = bridge.sessions["direct"].runtimes["latest"]
        # A foreign client cannot request read-write and self-authorize, even
        # before this browser has ever been shown in noVNC.
        monkeypatch.setattr("cloakbrowser_bridge.bridge.current_session_key", lambda: "foreign")
        await bridge.control.attach("foreign", "direct", "latest", read_only=False)
        with pytest.raises(BridgeToolError):
            await bridge.call_tool("browser_navigate", {})
        monkeypatch.setattr("cloakbrowser_bridge.bridge.current_session_key", lambda: "direct")
        runtime.protected = True
        with pytest.raises(BridgeToolError):
            await bridge.call_tool("browser_navigate", {})
        with pytest.raises(BridgeToolError):
            await bridge.release_named_session("direct", "latest", True)
        await bridge.close()
    asyncio.run(run())


def test_cleanup_never_reaps_open_unknown_viewed_or_locked_runtime(tmp_path):
    async def run():
        bridge = seeded_bridge()
        runtime = owned(bridge, tmp_path, "A", "latest")
        state = bridge.sessions["A"]
        state.last_used = time.monotonic() - 2000
        cutoff = time.monotonic() - 900
        for tabs in (None, [{"url": "about:blank"}]):
            async def inspect(): return tabs
            runtime.inspect_tabs = inspect
            assert not await bridge.release_session("A", idle_before=cutoff)
        async def empty(): return []
        runtime.inspect_tabs = empty
        runtime.live_view.ever_viewed = True
        assert not await bridge.release_session("A", idle_before=cutoff)
        runtime.live_view.ever_viewed = False
        runtime.profile.mkdir()
        (runtime.profile / "SingletonLock").symlink_to("unknown-host-1234")
        assert not await bridge.release_session("A", idle_before=cutoff)
        (runtime.profile / "SingletonLock").unlink()
        async with state.lock:
            assert not await bridge.release_session("A", idle_before=cutoff)
        assert await bridge.release_session("A", idle_before=cutoff)
        await bridge.close()
    asyncio.run(run())


def test_wait_repeats_without_browser_calls_and_is_scoped_to_client(tmp_path):
    async def run():
        bridge = seeded_bridge()
        runtime = owned(bridge, tmp_path, "A", "latest")
        pending = await bridge.control.wait_for_user("C", "A", "latest", 0)
        assert pending["status"] == "pending"
        for _ in range(5):
            again = await bridge.control.wait_for_user("C", "A", "latest", 0, pending["wait_id"])
            assert again["wait_id"] == pending["wait_id"]
        with pytest.raises(BridgeToolError):
            await bridge.control.wait_for_user("other", "A", "latest", 0, pending["wait_id"])
        with pytest.raises(BridgeToolError):
            await bridge.control.wait_for_user("C", "A", "latest", 180)
        operation = asyncio.create_task(bridge.control.wait_for_user("C", "A", "latest", 40, pending["wait_id"]))
        await asyncio.sleep(0)
        path = f'/api/sessions/{runtime.live_view.id}/wait/{pending["wait_id"]}'
        assert (await http_request(bridge.live_view.app(), "POST", {"confirm": True}, HEADERS, path=path))[0] == 200
        assert (await asyncio.wait_for(operation, 1))["status"] == "completed"
        pending = await bridge.control.wait_for_user("C", "A", "latest", 0)
        operation = asyncio.create_task(bridge.control.wait_for_user("C", "A", "latest", 40, pending["wait_id"]))
        await asyncio.sleep(0)
        await bridge.release_engine("A", "latest")
        assert (await asyncio.wait_for(operation, 1))["status"] == "closed"
        await bridge.close()
    asyncio.run(run())


def test_unsafe_disabled_and_secret_boundaries(stub, monkeypatch):
    async def run():
        bridge = seeded_bridge()
        with pytest.raises(BridgeToolError, match="disabled"):
            await bridge.call_tool("browser_run_code_unsafe", {"code": "throw 'SECRET'"})
        assert not stub.calls and not bridge.sessions
        with pytest.raises(BridgeToolError, match="credentials"):
            await bridge.memory_call("AGI_add_note", {"content": "password=do-not-store-this"})
        await bridge.close()
    asyncio.run(run())
    monkeypatch.setenv("CLOAKBROWSER_LICENSE_KEY", "license-value-for-redaction")
    result = redact({"cookie": "private", "message": "Bearer abc123 token=private password=secret license-value-for-redaction"})
    assert "private" not in json.dumps(result) and "license-value" not in json.dumps(result)
    assert safe_url("https://user:pass@example.test/page?token=foo#secret") == "https://example.test/page"
    assert not read_operation("browser_tabs", {"action": "close"})
    assert not read_operation("browser_evaluate", {"function": "() => location.href", "filename": "/tmp/file"})


def test_stateless_request_ids_cannot_become_write_identities(stub, monkeypatch):
    async def run():
        bridge = seeded_bridge()
        await bridge.call_tool("browser_navigate", {})
        monkeypatch.setattr("cloakbrowser_bridge.bridge.current_session_key", lambda: "request:1")
        with pytest.raises(BridgeToolError, match="stateful"):
            await bridge.control.attach("request:1", "direct", "latest", read_only=False)
        with pytest.raises(BridgeToolError, match="stateful"):
            await bridge.control.attach("request:1", "direct", "latest", pin=True)
        with pytest.raises(BridgeToolError, match="stateful"):
            await bridge.call_tool("browser_navigate", {"session_id": "direct"})
        assert not bridge.control.operator_requests(bridge.sessions["direct"].runtimes["latest"])["write_requests"]
        assert "Existing page" in json.dumps((await bridge.control.attach("request:1", "direct", "latest"))["tabs"])
        await bridge.close()
    asyncio.run(run())


def test_metadata_and_redaction_reach_serialized_mcp_result():
    upstream = CallToolResult(content=[TextContent(type="text", text="token=private")],
                              structured_content={"cookie": "private"}, is_error=False)
    result = _tool_result(upstream)
    result.meta = {"cloakbrowser": {"session_id": "browser-A"}}
    wire = sanitize_result(result).to_mcp_result()
    assert wire.meta["cloakbrowser"]["session_id"] == "browser-A"
    assert "private" not in wire.content[0].text
    assert wire.structured_content["cookie"] == "[REDACTED]"


@pytest.mark.parametrize("engine", ["latest", "146"])
def test_only_creator_can_close_viewed_browser_without_grant(stub, monkeypatch, engine):
    async def run():
        bridge = seeded_bridge()
        await bridge.call_tool("browser_navigate", {"engine": engine})
        state = bridge.sessions["direct"]
        runtime = state.runtimes[engine]
        runtime.protected = True
        await bridge.control.attach("foreign", "direct", engine)
        monkeypatch.setattr("cloakbrowser_bridge.bridge.current_session_key", lambda: "foreign")
        for args in ({}, {"session_id": "direct"}, {"browser_session_id": "direct"}):
            with pytest.raises(BridgeToolError, match="read-only"):
                await bridge.call_tool("browser_close", args)
        monkeypatch.setattr("cloakbrowser_bridge.bridge.current_session_key", lambda: "direct")
        await bridge.control.attach("direct", "direct", engine)
        with pytest.raises(BridgeToolError, match="read-only"):
            await bridge.call_tool("browser_tabs", {"action": "close"})
        await bridge.call_tool("browser_close", {"session_id": "direct", "engine": engine})
        assert runtime.closed and not state.runtimes and not bridge.profile_owners
        assert not bridge.control.access
        assert [name for _, name, _ in stub.calls] == ["browser_navigate", "browser_close"]
        await bridge.close()
    asyncio.run(run())


def test_close_does_not_launch_a_browser(stub):
    async def run():
        bridge = seeded_bridge()
        with pytest.raises(BridgeToolError, match="No active browser"):
            await bridge.call_tool("browser_close", {"engine": "latest"})
        assert not stub.calls and not bridge.profile_owners
        await bridge.close()
    asyncio.run(run())


def test_live_catalog_recovers_from_failed_premium_probe(stub, monkeypatch):
    async def run():
        bridge = seeded_bridge()
        bridge._catalog_errors["latest"] = "Probe failed"
        probes = []

        async def start(runtime):
            if runtime.profile.name == ".catalog-probe":
                probes.append(runtime.definition.name)
            runtime.tools = [bridge._catalog["browser_snapshot"]]
            return runtime.tools

        monkeypatch.setattr(stub, "start", start)
        await bridge.call_tool("browser_navigate", {})
        status = (await bridge.status())["engines"]["latest"]
        assert status["catalog_available"] and status["catalog_error"] is None
        assert probes == ["146"]
        await bridge.close()
    asyncio.run(run())
