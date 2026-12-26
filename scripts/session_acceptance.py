#!/usr/bin/env python3
"""Real browser/session/memory acceptance; GitHub-hosted runner only."""
import concurrent.futures
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess
from threading import Thread
import time
import urllib.request

from playwright.sync_api import sync_playwright, expect

from mcp_smoke import rpc
from novnc_smoke import initialize_session, sessions, close_view, window, MCP, LIVE


def call(headers, name, **args):
    response = rpc(MCP, headers, 100, "tools/call", {"name": name, "arguments": args}, timeout=120 if name == "browser_navigate" else 50)
    assert "error" not in response and not response["result"].get("isError"), response
    return response["result"]


def data(result):
    if "structuredContent" in result:
        return result["structuredContent"]
    return json.loads(next(c["text"] for c in result["content"] if c["type"] == "text"))


def denied(headers, name, **args):
    result = rpc(MCP, headers, 101, "tools/call", {"name": name, "arguments": args}, timeout=50)
    assert "error" in result or result["result"].get("isError"), result


def transport_delete(headers):
    with urllib.request.urlopen(urllib.request.Request(MCP, headers=headers, method="DELETE"), timeout=30):
        pass


def poll_health():
    endpoint = MCP.removesuffix("/mcp") + "/healthz"
    end = time.monotonic() + 60
    while time.monotonic() < end:
        try:
            with urllib.request.urlopen(endpoint, timeout=2) as response:
                if json.load(response)["ready"]:
                    return
        except OSError:
            pass
        time.sleep(1)
    raise AssertionError("Bridge and memory did not become healthy")


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        label = "Session A" if self.path == "/a" else "Session B"
        body = f"<html><title>{label}</title><body style='background:rgb(23,76,117)'><h1>{label}</h1></body></html>".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main():
    assert os.environ.get("GITHUB_ACTIONS") == "true", "Run acceptance on a GitHub runner only"
    fixture = ThreadingHTTPServer(("0.0.0.0", 0), Fixture)
    Thread(target=fixture.serve_forever, daemon=True).start()
    gateway = subprocess.check_output(["docker", "inspect", "cloakbrowser-live", "--format", "{{range .NetworkSettings.Networks}}{{.Gateway}}{{end}}"], text=True).strip()
    url_a = f"http://{gateway}:{fixture.server_port}/a"
    url_b = f"http://{gateway}:{fixture.server_port}/b"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            for engine in ("latest", "146"):
                owner, agent = initialize_session("owner-" + engine), initialize_session("agent-" + engine)
                page = browser.new_page(viewport={"width": 1440, "height": 1000})
                try:
                    # Enumeration is truly read-only, including before launch.
                    tabs = call(owner, "browser_tabs", engine=engine, action="list")
                    assert "No open tabs" in json.dumps(tabs), tabs
                    listed = data(call(owner, "cloakbrowser_sessions"))["sessions"]
                    assert len(listed) == 1 and listed[0]["tabs"] == [], listed
                    call(owner, "browser_navigate", engine=engine, url=url_a)
                    sid = owner["Mcp-Session-Id"]
                    assert url_a in json.dumps(call(owner, "browser_evaluate", engine=engine, function="() => location.href"))
                    for _ in range(20):
                        assert "Session A" in json.dumps(call(owner, "browser_snapshot", engine=engine))
                    assert len(data(call(owner, "cloakbrowser_engines"))["known_sessions"]) == 1
                    # A second independent browser cannot overwrite the first.
                    second = initialize_session("isolated")
                    try:
                        call(second, "browser_navigate", engine="146", url=url_b)
                        assert "Session A" in json.dumps(call(owner, "browser_snapshot", engine=engine))
                        call(second, "browser_close", engine="146")
                    finally:
                        transport_delete(second)
                    entry = next(e for e in sessions() if e["session_id"] == sid)
                    window(page, entry, (23, 76, 117))
                    attached = data(call(agent, "cloakbrowser_attach", session_id=sid, engine=engine))
                    assert attached["access"] == "read_only" and attached["tabs"][0]["url"] == url_a, attached
                    assert "Session A" in json.dumps(call(agent, "browser_snapshot", engine=engine))
                    denied(agent, "browser_navigate", engine=engine, url=url_b)
                    denied(agent, "browser_tabs", engine=engine, action="close")
                    denied(agent, "browser_evaluate", engine=engine, function="() => document.body.remove()")
                    denied(owner, "browser_navigate", engine=engine, url=url_b)
                    requested = data(call(agent, "cloakbrowser_attach", session_id=sid, engine=engine, read_only=False))
                    denied(agent, "browser_navigate", engine=engine, url=url_b)
                    page.locator("#picker-label").click()
                    button = page.locator(f'[data-request-id="{requested["approval_id"]}"]')
                    expect(button).to_be_visible(timeout=10000)
                    button.click()
                    page.locator("#approve-write").click()
                    expect(page.locator("#access-confirm")).not_to_be_visible()
                    call(agent, "browser_navigate", engine=engine, url=url_b)
                    assert "Session B" in json.dumps(call(owner, "browser_snapshot", engine=engine))
                    call(agent, "cloakbrowser_pin", session_id=sid, engine=engine)
                    assert url_b in json.dumps(call(agent, "browser_evaluate", function="() => location.href"))
                    if engine == "146":
                        # A real three-minute user wait, composed of bounded calls.
                        def wait_loop():
                            identifier = None
                            durations = []
                            for _ in range(8):
                                started = time.monotonic()
                                result = data(call(agent, "cloakbrowser_wait_for_user", session_id=sid, engine=engine,
                                                   wait_seconds=40, **({"wait_id": identifier} if identifier else {})))
                                durations.append(time.monotonic() - started)
                                identifier = result["wait_id"]
                                if result["status"] == "completed":
                                    return durations
                                assert result["status"] == "pending", result
                            raise AssertionError("User wait did not finish")
                        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                            future = pool.submit(wait_loop)
                            if not page.locator("#picker").get_attribute("open") == "":
                                page.locator("#picker-label").click()
                            done = page.locator('[data-wait-id]')
                            expect(done).to_be_visible(timeout=10000)
                            page.wait_for_timeout(180000)
                            done.click()
                            durations = future.result(timeout=50)
                            assert sum(durations) >= 180 and all(d < 45 for d in durations), durations
                    Path("artifacts").mkdir(exist_ok=True)
                    page.screenshot(path=f"artifacts/novnc-acceptance-{engine}.png")
                    if page.locator("#picker").get_attribute("open") is None:
                        page.locator("#picker-label").click()
                    revoke = page.locator(f'[data-request-id="{requested["approval_id"]}"]')
                    expect(revoke).to_have_text("Revoke writes")
                    revoke.click()
                    expect(revoke).to_have_count(0)
                    denied(agent, "browser_navigate", engine=engine, url=url_a)
                    # Disconnect must remove this client's permission, not its browser.
                    transport_delete(agent)
                    agent = initialize_session("after-disconnect")
                    denied(agent, "browser_navigate", session_id=sid, engine=engine, url=url_a)
                    assert "Session B" in json.dumps(call(agent, "browser_snapshot", session_id=sid, engine=engine))
                    denied(agent, "browser_close", session_id=sid, engine=engine)
                    call(owner, "browser_close", session_id=sid, engine=engine)
                    assert not data(call(owner, "cloakbrowser_engines"))["known_sessions"]
                    print(f"{engine}: owner close, persistence, 20 calls, isolation, read-only attach, UI grant and disconnect protection verified")
                finally:
                    page.close()
                    for entry in sessions():
                        close_view(entry["id"])
                    transport_delete(owner)
                    transport_delete(agent)
            memory = initialize_session("memory-before-restart")
            note = data(call(memory, "AGI_add_note", content="Persist through a bridge restart", title="CI persistence"))
            identity = data(call(memory, "cloakbrowser_memory_health"))["database_identity"]
            transport_delete(memory)
            subprocess.run(["docker", "restart", "cloakbrowser-live"], check=True, stdout=subprocess.DEVNULL)
            poll_health()
            memory = initialize_session("memory-after-restart")
            health = data(call(memory, "cloakbrowser_memory_health"))
            assert health["healthy"] and health["database_identity"] == identity
            notes = data(call(memory, "AGI_read_notes", limit=50))
            if isinstance(notes, dict):
                notes = notes.get("result", notes)
            assert any(n["id"] == note["id"] and n["content"] == "Persist through a bridge restart" for n in notes), notes
            call(memory, "AGI_delete_note", note_id=note["id"])
            transport_delete(memory)
            print("Bridge restart: memory identity and saved notes retained")
        finally:
            browser.close()
            fixture.shutdown()
            fixture.server_close()


if __name__ == "__main__":
    main()
