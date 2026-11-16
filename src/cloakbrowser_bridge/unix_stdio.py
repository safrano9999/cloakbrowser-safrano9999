"""Relay MCP stdio to the bridge's Unix socket without changing protocol messages.

Run inside the existing container with `podman exec -i`; no additional TCP
listener, browser instance, or host-side Python packages are needed.
"""
from __future__ import annotations

import argparse
import os

import anyio
import httpx2
from mcp.client.streamable_http import streamable_http_client
from mcp.server.stdio import stdio_server


async def relay(path: str) -> None:
    transport = httpx2.AsyncHTTPTransport(uds=path)
    async with httpx2.AsyncClient(transport=transport, timeout=httpx2.Timeout(900, connect=10),
                                follow_redirects=False, trust_env=False) as http:
        async with streamable_http_client("http://localhost/mcp", http_client=http) as (upstream_read, upstream_write, _):
            async with stdio_server() as (local_read, local_write):
                async with anyio.create_task_group() as tasks:
                    async def copy(source, destination):
                        async for message in source:
                            if isinstance(message, Exception):
                                raise message
                            await destination.send(message)
                        tasks.cancel_scope.cancel()

                    tasks.start_soon(copy, local_read, upstream_write)
                    tasks.start_soon(copy, upstream_read, local_write)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", default=os.getenv("CLOAK_HTTP_SOCKET", "/run/cloakbrowser/mcp.sock"))
    args = parser.parse_args()
    anyio.run(relay, args.socket)


if __name__ == "__main__":
    main()
