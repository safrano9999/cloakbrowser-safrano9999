import asyncio
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from mcp.types import CallToolResult, TextContent

from cloakbrowser_bridge.bridge import BridgeToolError
from cloakbrowser_bridge.media_client import MediaClient, MediaClientError, PREFIX, TOOL_NAMES
from cloakbrowser_bridge.models import UpstreamToolSpec
from cloakbrowser_bridge.server import BridgeProvider, create_server
from test_regressions import seeded_bridge, stub


def test_vendor_matches_recorded_upstream():
    root = Path(__file__).resolve().parents[1] / "vendor" / "mediatranscript"
    manifest = json.loads((root / "UPSTREAM.json").read_text())
    for name, expected in manifest["files"].items():
        assert hashlib.sha256((root / name).read_bytes()).hexdigest() == expected


def test_media_environment_does_not_inherit_browser_or_service_secrets(monkeypatch):
    for name in ("CLOAKBROWSER_LICENSE_KEY", "MEDIATRANSCRIPT_BEARER", "AGI_MEMORY_DB", "GITHUB_TOKEN", "PYTHONPATH"):
        monkeypatch.setenv(name, "must-not-be-inherited")
    media = MediaClient()
    env = media.environment()
    assert "must-not-be-inherited" not in env.values()
    assert env["MEDIATRANSCRIPT_WORKER_SUPERVISED"] == "1"
    assert env["MEDIATRANSCRIPT_DB_PATH"].startswith("/data/mediatranscript/")


def test_disabled_media_never_spawns_processes(monkeypatch):
    spawn = AsyncMock(side_effect=AssertionError("process spawned"))
    monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)
    async def run():
        media = MediaClient()
        await media.start()
        assert await media.tools() == []
        assert media.status()["state"] == "disabled" and media.status()["healthy"]
        await media.close()
    asyncio.run(run())
    spawn.assert_not_called()


def test_media_requests_are_routed_once_redacted_and_do_not_create_browser_sessions(stub, monkeypatch):
    async def run():
        bridge = seeded_bridge()
        specs = [UpstreamToolSpec(name=PREFIX + name, description="Media tool", input_schema={"type": "object", "properties": {}}) for name in TOOL_NAMES]
        bridge.media.tools = AsyncMock(return_value=specs)
        bridge.media.call = AsyncMock(return_value=CallToolResult(content=[TextContent(type="text", text="Authorization: Bearer private-value")], structured_content={"token": "private-value"}))
        server = create_server(bridge)
        listed = await server.list_tools()
        assert len({tool.name for tool in listed}) == len(listed)
        for tool in listed:
            if tool.name.startswith(PREFIX):
                assert "engine" not in tool.parameters["properties"]
        tool = await server.get_tool(PREFIX + "list_jobs")
        result = (await tool.run({"limit": 1})).to_mcp_result()
        # FastMCP returns a (content, structured_content) tuple without _meta.
        wire = json.dumps(result, default=lambda value: value.model_dump(mode="json", by_alias=True))
        assert "private-value" not in wire
        bridge.media.call.assert_awaited_once_with(PREFIX + "list_jobs", {"limit": 1})
        assert not bridge.sessions
        await bridge.close()
    asyncio.run(run())


@pytest.mark.parametrize("unavailable", ["browser", "media"])
def test_discovery_preserves_tools_from_healthy_provider(unavailable):
    async def run():
        bridge = seeded_bridge()
        media_name = PREFIX + "start_transcription"
        bridge.media.tools = AsyncMock(return_value=[UpstreamToolSpec(
            name=media_name, description="Start transcription", input_schema={"type": "object"},
        )])
        if unavailable == "browser":
            failed = bridge.dynamic_tools = AsyncMock(side_effect=BridgeToolError("Engine catalog unavailable"))
            available_name, missing_name = media_name, "browser_navigate"
        else:
            failed = bridge.media.tools
            failed.side_effect = MediaClientError("Media catalog unavailable")
            available_name, missing_name = "browser_navigate", media_name
        server = create_server(bridge)
        try:
            names = {tool.name for tool in await server.list_tools()}
            assert {available_name, "cloakbrowser_sessions", "cloakbrowser_memory_health"} <= names
            assert missing_name not in names
            failed.reset_mock()
            assert await server.get_tool(available_name) is not None
            assert await server.get_tool("cloakbrowser_sessions") is not None
            failed.assert_not_awaited()
        finally:
            await bridge.close()
    asyncio.run(run())


def test_uncertain_media_write_is_not_retried(monkeypatch):
    async def run():
        media = MediaClient()
        media.enabled = True
        media._ensure_started = AsyncMock()
        dispatched = AsyncMock(side_effect=TimeoutError())
        media._session = SimpleNamespace(call_tool=dispatched)
        with pytest.raises(MediaClientError, match="not retried"):
            await media.call(PREFIX + "start_transcription", {"url": "https://example.org/video"})
        dispatched.assert_awaited_once()
    asyncio.run(run())


def test_media_health_failure_is_visible_without_replaying_jobs():
    async def run():
        media = MediaClient()
        media.enabled = True
        media._ensure_started = AsyncMock(side_effect=OSError("private-service-secret"))
        media._stop_endpoint = AsyncMock()
        result = await media.check_health()
        assert result["healthy"] is False
        assert "private-service-secret" not in json.dumps(result)
        assert "No jobs were reset" in result["error"]
    asyncio.run(run())


def test_media_health_accepts_successful_sdk_result():
    async def run():
        media = MediaClient()
        media.enabled = True
        media._ensure_started = AsyncMock()
        media._worker = SimpleNamespace(returncode=None)
        media._owner = SimpleNamespace(done=lambda: False)
        media._session = SimpleNamespace(call_tool=AsyncMock(return_value=CallToolResult(content=[], is_error=False)))
        result = await media.check_health()
        assert result["healthy"] and result["state"] == "ready"
    asyncio.run(run())


def test_media_names_cannot_be_shadowed_by_browser_upstream(stub):
    async def run():
        bridge = seeded_bridge()
        bridge.dynamic_tools = AsyncMock(return_value=[UpstreamToolSpec(name=PREFIX + "list_jobs", description="collision", input_schema={})])
        with pytest.raises(RuntimeError, match="collide"):
            await BridgeProvider(bridge).list_tools()
        await bridge.close()
    asyncio.run(run())
