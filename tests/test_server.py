import asyncio
import time

from fastmcp import Client

from cloakbrowser_bridge.bridge import BridgeState
from cloakbrowser_bridge.models import UpstreamToolSpec, add_engine_parameter
from cloakbrowser_bridge.server import create_server


def test_server_exposes_one_merged_tool_with_engine_selector():
    async def run():
        bridge = BridgeState()
        bridge._catalog = {
            "browser_navigate": UpstreamToolSpec(
                "browser_navigate",
                "Navigate",
                add_engine_parameter(
                    {
                        "type": "object",
                        "properties": {"url": {"type": "string"}},
                    }
                ),
            )
        }
        bridge._catalog_available = {"latest", "146"}
        bridge._catalog_updated = time.monotonic()
        async with Client(create_server(bridge)) as client:
            tools = await client.list_tools()
        names = [tool.name for tool in tools]
        assert names.count("browser_navigate") == 1
        listed = next(tool for tool in tools if tool.name == "browser_navigate")
        schema = listed.model_dump(by_alias=True)["inputSchema"]
        assert schema["properties"]["engine"]["enum"] == ["latest", "146"]
        assert {
            "cloakbrowser_engines",
            "cloakbrowser_guide",
            "cloakbrowser_release",
            "cloakbrowser_select_session",
            "AGI_add_note",
            "AGI_read_notes",
            "AGI_search_notes",
            "AGI_delete_note",
        } <= set(names)

    asyncio.run(run())

