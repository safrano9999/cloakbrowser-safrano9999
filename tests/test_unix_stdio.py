import asyncio
import os
from pathlib import Path
import sys

from fastmcp import FastMCP
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import uvicorn

from cloakbrowser_bridge.branding import server_icon
from cloakbrowser_bridge.http_socket import http_listeners


def test_stdio_relay_preserves_metadata_and_tool_calls_across_reconnects(tmp_path):
    async def run():
        app = FastMCP("unix-relay-test", icons=[server_icon()])

        @app.tool
        async def echo(value: str) -> str:
            return value

        path = str(tmp_path / "mcp.sock")
        params = StdioServerParameters(command=sys.executable,
            args=["-m", "cloakbrowser_bridge.unix_stdio", "--socket", path],
            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")})
        with http_listeners("127.0.0.1", 0, path) as sockets:
            server = uvicorn.Server(uvicorn.Config(app.http_app(), lifespan="on", log_level="warning"))
            task = asyncio.create_task(server.serve(sockets=sockets))
            try:
                async with asyncio.timeout(30):
                    while not server.started:
                        if task.done():
                            await task
                            raise AssertionError("HTTP server exited before startup")
                        await asyncio.sleep(0.01)
                    for index in range(2):
                        async with stdio_client(params) as (read, write):
                            async with ClientSession(read, write) as client:
                                initialized = await client.initialize()
                                assert initialized.server_info.name == "unix-relay-test"
                                assert initialized.server_info.icons[0].src == server_icon().src
                                assert [tool.name for tool in (await client.list_tools()).tools] == ["echo"]
                                result = await client.call_tool("echo", {"value": f"hello {index}"})
                                assert not result.is_error
                                assert result.content[0].text == f"hello {index}"
            finally:
                server.should_exit = True
                await asyncio.wait_for(task, 5)

    asyncio.run(run())
