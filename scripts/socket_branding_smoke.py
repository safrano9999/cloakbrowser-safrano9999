#!/usr/bin/env python3
"""Real HTTP and stdio-to-UDS verification on a GitHub-hosted runner."""
import asyncio
import base64
import os
from pathlib import Path
import subprocess
import urllib.request

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


ASSETS = Path(__file__).resolve().parents[1] / "src/cloakbrowser_bridge/assets"
CONTAINER = os.getenv("CLOAK_TEST_CONTAINER", "cloakbrowser-smoke")


async def check_socket():
    params = StdioServerParameters(command="docker", args=[
        "exec", "-i", CONTAINER, "python3", "-m", "cloakbrowser_bridge.unix_stdio",
    ])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as client:
            initialized = await client.initialize()
            assert initialized.server_info.name == "cloakbrowser-safrano9999"
            icons = initialized.server_info.icons
            assert icons and icons[0].mime_type == "image/png"
            assert base64.b64decode(icons[0].src.split(",", 1)[1]) == (ASSETS / "mcp-icon.png").read_bytes()
            listed = await client.list_tools()
            names = {tool.name for tool in listed.tools}
            assert {"browser_navigate", "cloakbrowser_sessions", "AGI_read_notes"} <= names
            result = await client.call_tool("cloakbrowser_sessions", {})
            assert not result.is_error


def main():
    endpoints = [os.getenv("MCP_ENDPOINT", "http://127.0.0.1:13000/mcp").removesuffix("/mcp")]
    if os.getenv("NOVNC_ENDPOINT"):
        endpoints.append(os.environ["NOVNC_ENDPOINT"])
    for endpoint in endpoints:
        for route, filename in [("/logo.png", "logo.png"), ("/icon.png", "icon.png"), ("/favicon.ico", "icon.png")]:
            with urllib.request.urlopen(endpoint + route, timeout=10) as response:
                assert response.headers.get_content_type() == "image/png"
                expected = "mcp-icon.png" if endpoint == endpoints[0] else filename
                assert response.read() == (ASSETS / expected).read_bytes()
    if os.getenv("NOVNC_ENDPOINT"):
        with urllib.request.urlopen(os.environ["NOVNC_ENDPOINT"], timeout=10) as response:
            assert b'rel="icon" type="image/png" href="/icon.png"' in response.read()
    # Sequential connections verify that stdio EOF terminates only its own MCP
    # transport and leaves the shared service usable.
    for _ in range(2):
        asyncio.run(asyncio.wait_for(check_socket(), timeout=90))
    subprocess.run(["docker", "exec", CONTAINER, "python3", "-c",
                    "import socket; s=socket.socket(); assert s.connect_ex(('127.0.0.1',3000)) != 0; s.close()"], check=True)
    print("Logo, favicon, MCP icon, port 8000 and repeated stdio/Unix-socket connections verified")


if __name__ == "__main__":
    main()
