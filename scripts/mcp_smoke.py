#!/usr/bin/env python3
"""Read-only MCP handshake smoke test for the GitHub Actions runner."""

from __future__ import annotations

import json
import os
import sys
import urllib.request


class MCPError(RuntimeError):
    pass


def rpc(endpoint: str, headers: dict[str, str], request_id: int | None, method: str, params: dict, *, timeout: float = 30) -> dict:
    body = {"jsonrpc": "2.0", "method": method, "params": params}
    if request_id is not None:
        body["id"] = request_id
    request = urllib.request.Request(
        endpoint,
        data=json.dumps(body).encode(),
        headers={**headers, "Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        if response.headers.get("mcp-session-id"):
            headers["Mcp-Session-Id"] = response.headers["mcp-session-id"]
        if request_id is None and response.status in (202, 204):
            return {}
        if response.headers.get_content_type() == "application/json":
            return json.loads(response.read().decode())
        # Return as soon as our SSE response arrives; the stream may stay open.
        for raw_line in response:
            line = raw_line.decode()
            if line.startswith("data:"):
                message = json.loads(line[5:].strip())
                if request_id is None or message.get("id") == request_id:
                    return message
    raise MCPError(f"No JSON-RPC response for {method}")


def main() -> int:
    endpoint = os.getenv("MCP_ENDPOINT", "http://127.0.0.1:8000/mcp")
    headers: dict[str, str] = {}
    initialized = rpc(
        endpoint,
        headers,
        1,
        "initialize",
        {
            "protocolVersion": "2025-11-25",
            "capabilities": {},
            "clientInfo": {"name": "cloakbrowser-image-smoke", "version": "1.0.0"},
        },
    )
    if "error" in initialized:
        raise MCPError(json.dumps(initialized["error"]))
    negotiated = initialized.get("result", {}).get("protocolVersion")
    headers["MCP-Protocol-Version"] = negotiated or "2025-11-25"
    rpc(endpoint, headers, None, "notifications/initialized", {})
    listed = rpc(endpoint, headers, 2, "tools/list", {})
    if "error" in listed:
        raise MCPError(json.dumps(listed["error"]))
    tools = listed.get("result", {}).get("tools", [])
    names = [tool.get("name") for tool in tools]
    if len(names) != len(set(names)):
        raise MCPError("tools/list contains duplicate names")
    for required in (
        "browser_navigate",
        "browser_snapshot",
        "cloakbrowser_engines",
        "cloakbrowser_guide",
        "cloakbrowser_release",
        "cloakbrowser_select_session",
        "cloakbrowser_sessions", "cloakbrowser_attach", "cloakbrowser_pin",
        "cloakbrowser_wait_for_user", "cloakbrowser_memory_health",
        "AGI_add_note",
        "AGI_read_notes",
        "AGI_search_notes",
        "AGI_delete_note",
        "mediatranscript_guide", "mediatranscript_start_transcription", "mediatranscript_get_status",
        "mediatranscript_get_metadata", "mediatranscript_get_transcript",
        "mediatranscript_get_summary", "mediatranscript_list_jobs",
        "mediatranscript_cancel_job", "mediatranscript_delete_job",
    ):
        if required not in names:
            raise MCPError(f"missing merged tool: {required}")
    browser_tools = [tool for tool in tools if str(tool.get("name", "")).startswith("browser_")]
    if not browser_tools:
        raise MCPError("no upstream browser tools were merged")
    if any("engine" not in (tool.get("inputSchema", {}).get("properties", {})) for tool in browser_tools):
        raise MCPError("an upstream browser tool is missing the engine selector")
    if any("browser_session_id" not in tool.get("inputSchema", {}).get("properties", {}) for tool in browser_tools):
        raise MCPError("an upstream browser tool is missing the reusable session selector")
    if any("session_id" not in tool.get("inputSchema", {}).get("properties", {}) for tool in browser_tools):
        raise MCPError("an upstream browser tool is missing session_id")
    if "browser_run_code_unsafe" in names:
        raise MCPError("unsafe code must be hidden by default")
    for tool in tools:
        if tool["name"].startswith("mediatranscript_"):
            if {"engine", "session_id", "browser_session_id"}.intersection(tool["inputSchema"].get("properties", {})):
                raise MCPError("media tools must not acquire browser session selectors")
    media = rpc(endpoint, headers, 20, "tools/call", {"name": "mediatranscript_list_jobs", "arguments": {"limit": 1}})
    if "error" in media or media.get("result", {}).get("isError"):
        raise MCPError("internal MediaTranscript endpoint is unavailable")
    # Exercise the real socket child in the runner's disposable container.
    for request_id, method in ((3, "AGI_read_notes"), (4, "AGI_search_notes")):
        arguments = {"limit": 1} if method == "AGI_read_notes" else {"query": "smoke", "limit": 1}
        result = rpc(endpoint, headers, request_id, "tools/call", {"name": method, "arguments": arguments})
        if "error" in result or result.get("result", {}).get("isError"):
            raise MCPError(f"memory socket smoke failed: {result}")
    for request_id, method, arguments in (
        (5, "browser_navigate", {"engine": "146", "url": "data:text/html,<h1>CloakBrowser smoke</h1>"}),
        (6, "browser_snapshot", {"engine": "146"}),
        (7, "browser_close", {"engine": "146"}),
    ):
        result = rpc(endpoint, headers, request_id, "tools/call", {"name": method, "arguments": arguments})
        if "error" in result or result.get("result", {}).get("isError"):
            raise MCPError(f"legacy browser smoke failed: {result}")
    if "Mcp-Session-Id" in headers:
        request = urllib.request.Request(endpoint, headers=headers, method="DELETE")
        with urllib.request.urlopen(request, timeout=10):
            pass
    print(f"merged MCP catalog verified: {len(tools)} unique tools")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"smoke failed: {exc}", file=sys.stderr)
        raise SystemExit(1)

