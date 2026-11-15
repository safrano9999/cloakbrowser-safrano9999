#!/usr/bin/env python3
"""GitHub-runner-only verification of real noVNC pixels and session shutdown."""
import json
import hashlib
import os
from pathlib import Path
import subprocess
import time
import urllib.error
import urllib.request

from playwright.sync_api import sync_playwright, expect

from mcp_smoke import rpc


MCP = os.environ.get("MCP_ENDPOINT", "http://127.0.0.1:13000/mcp")
LIVE = os.environ.get("NOVNC_ENDPOINT", "http://127.0.0.1:16080")


def sessions():
    with urllib.request.urlopen(LIVE + "/api/sessions", timeout=10) as response:
        return json.load(response)["sessions"]


def browser_processes(session_id):
    profile = "/data/profiles/146/session-" + hashlib.sha256(session_id.encode()).hexdigest()[:16]
    code = """from pathlib import Path
import json, sys
needle = ('--user-data-dir=' + sys.argv[1]).encode()
matches = []
for p in Path('/proc').glob('[0-9]*/cmdline'):
    try:
        if needle in p.read_bytes().split(b'\\0'):
            matches.append(int(p.parent.name))
    except (FileNotFoundError, PermissionError):
        pass
print(json.dumps(matches))
"""
    return json.loads(subprocess.check_output(["docker", "exec", "cloakbrowser-live", "python3", "-c", code, profile]))


def start_session(color, label):
    headers = initialize_session(label)
    navigate(headers, color, label)
    return headers


def initialize_session(label):
    headers = {}
    response = rpc(MCP, headers, 1, "initialize", {
        "protocolVersion": "2025-11-25", "capabilities": {},
        "clientInfo": {"name": "novnc-ci-" + label, "version": "1"},
    })
    assert "error" not in response, response
    headers["MCP-Protocol-Version"] = response["result"]["protocolVersion"]
    rpc(MCP, headers, None, "notifications/initialized", {})
    return headers


def navigate(headers, color, label):
    response = rpc(MCP, headers, 2, "tools/call", {"name": "browser_navigate", "arguments": {
        "engine": "146", "url": f"data:text/html,<title>{label}</title><body style='background:rgb{color};color:white'><h1>{label}</h1></body>",
    }})
    assert "error" not in response and not response["result"].get("isError"), response


def stale_close(identifier):
    request = urllib.request.Request(LIVE + f"/api/sessions/{identifier}/close",
        data=b'{"confirm":true}', method="POST", headers={"Content-Type": "application/json",
        "Origin": LIVE, "X-Cloak-Live-View": "1"})
    try:
        urllib.request.urlopen(request, timeout=15)
    except urllib.error.HTTPError as error:
        assert error.code == 404
    else:
        raise AssertionError("A stale view must not close a replacement")


def close_view(identifier):
    request = urllib.request.Request(LIVE + f"/api/sessions/{identifier}/close",
        data=b'{"confirm":true}', method="POST", headers={"Content-Type": "application/json",
        "Origin": LIVE, "X-Cloak-Live-View": "1"})
    with urllib.request.urlopen(request, timeout=30) as response:
        assert response.status == 200
        assert json.load(response)["released"] is True


def window(page, entry, color):
    page.goto(LIVE + entry["url"])
    iframe = page.frame_locator("#viewer")
    canvas = iframe.locator("canvas").first
    expect(canvas).to_be_visible(timeout=45000)
    # Verify actual streamed page pixels, not merely an HTML viewer shell.
    end = time.monotonic() + 40
    script = """(canvas, rgb) => {
      const data=canvas.getContext('2d').getImageData(0,0,canvas.width,canvas.height).data;
      let matches=0; for(let i=0;i<data.length;i+=16) {
        if(Math.abs(data[i]-rgb[0])<15 && Math.abs(data[i+1]-rgb[1])<15 && Math.abs(data[i+2]-rgb[2])<15) matches++;
      } return matches;
    }"""
    while time.monotonic() < end:
        if canvas.evaluate(script, list(color)) > 2000:
            return
        page.wait_for_timeout(250)
    raise AssertionError("noVNC did not show the expected session's browser pixels")


def main():
    assert os.environ.get("GITHUB_ACTIONS") == "true", "Run container verification only on a GitHub runner"
    assert sessions() == [], "Listing the overview must not launch a browser"
    handles = []
    deleted = set()
    verified = False
    colors = [(23, 76, 117), (184, 78, 49)]
    try:
        for index, color in enumerate(colors):
            handles.append(start_session(color, "Cloak live " + str(index)))
        entries = sessions()
        assert len(entries) == 2 and len({x["id"] for x in entries}) == 2
        by_session = {entry["session_id"]: entry for entry in entries}
        first, second = [by_session[h["Mcp-Session-Id"]] for h in handles]
        assert first["engine"] == second["engine"] == "146"
        assert all(entry["created_at"] and entry["last_used_at"] for entry in entries)
        assert browser_processes(first["session_id"]) and browser_processes(second["session_id"])
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            overview = browser.new_page(viewport={"width": 1440, "height": 1000})
            view_a = browser.new_page(viewport={"width": 1440, "height": 1000})
            view_b = browser.new_page(viewport={"width": 1440, "height": 1000})
            try:
                overview.goto(LIVE)
                expect(overview.locator("article")).to_have_count(2)
                window(view_a, first, colors[0])
                window(view_b, second, colors[1])
                Path("artifacts").mkdir(exist_ok=True)
                overview.screenshot(path="artifacts/novnc-overview.png")
                view_a.screenshot(path="artifacts/novnc-session.png")
                # Close A from B's dropdown; B's live iframe must stay connected.
                view_b.locator("#viewer").evaluate("frame => frame.contentWindow.retained = 'still connected'")
                view_b.locator("#picker-label").click()
                view_b.locator(f'[data-view-id="{first["id"]}"] .close').click()
                expect(view_b.locator("#confirm")).to_be_visible()
                expect(view_b.locator("#target")).to_contain_text(first["session_id"])
                view_b.locator("#confirm-close").click()
                expect(view_a.locator("#notice")).to_contain_text("ended", timeout=30000)
                assert view_b.locator("#viewer").evaluate("frame => frame.contentWindow.retained") == "still connected"
                remaining = sessions()
                assert [entry["id"] for entry in remaining] == [second["id"]]
                assert not browser_processes(first["session_id"]), "The actual browser process must exit"
                assert browser_processes(second["session_id"]), "The other browser must remain alive"
                result = rpc(MCP, handles[1], 3, "tools/call", {"name": "browser_snapshot", "arguments": {"engine": "146"}})
                assert "error" not in result and not result["result"].get("isError")
                # A new runtime may reuse the MCP session, never the old view URL.
                navigate(handles[0], colors[0], "Replacement")
                replacement = next(x for x in sessions() if x["session_id"] == first["session_id"])
                assert replacement["id"] != first["id"]
                stale_close(first["id"])
                assert {x["id"] for x in sessions()} == {replacement["id"], second["id"]}
                window(view_b, second, colors[1])
                # Pin B, detach its MCP transport and reconnect without opening
                # a page. The first snapshot must see B's existing document.
                view_b.locator("#picker-label").click()
                pin = view_b.locator(f'[data-view-id="{second["id"]}"] .pin')
                pin.click()
                expect(pin).to_have_attribute("aria-pressed", "true")
                with urllib.request.urlopen(urllib.request.Request(MCP, headers=handles[1], method="DELETE"), timeout=30):
                    pass
                deleted.add(handles[1]["Mcp-Session-Id"])
                reconnect = initialize_session("reconnect")
                handles.append(reconnect)
                result = rpc(MCP, reconnect, 7, "tools/call", {"name": "browser_snapshot", "arguments": {"engine": "146"}})
                assert "error" not in result and not result["result"].get("isError"), result
                assert "Cloak live 1" in json.dumps(result), result
                assert result["result"]["_meta"]["cloakbrowser"]["browser_session_id"] == second["session_id"], result
                assert {x["id"] for x in sessions()} == {replacement["id"], second["id"]}
                assert next(x for x in sessions() if x["id"] == second["id"])["browser_status"] == "open"
                verified = True
            except BaseException:
                Path("artifacts").mkdir(exist_ok=True)
                for name, page in (("overview", overview), ("first", view_a), ("second", view_b)):
                    page.screenshot(path=f"artifacts/novnc-failure-{name}.png")
                raise
            finally:
                browser.close()
    finally:
        retained = {entry["id"] for entry in sessions()}
        for headers in handles:
            if headers["Mcp-Session-Id"] in deleted:
                continue
            request = urllib.request.Request(MCP, headers=headers, method="DELETE")
            with urllib.request.urlopen(request, timeout=30):
                pass
        # MCP DELETE detaches the transport by default; explicit live-view close
        # remains the authoritative browser shutdown operation.
        try:
            if verified:
                assert {entry["id"] for entry in sessions()} == retained, "MCP DELETE must retain every browser"
        finally:
            for entry in sessions():
                close_view(entry["id"])
    assert sessions() == [], "Explicit close must remove all live views"
    subprocess.run(["docker", "exec", "cloakbrowser-live", "python3", "-c",
        "from pathlib import Path; names={p.read_text().strip() for p in Path('/proc').glob('[0-9]*/comm') if p.exists()}; assert not names.intersection({'Xvfb','openbox','x11vnc'}), names"], check=True)
    print("noVNC verified: two isolated live views, real pixels, exact close, stale close, MCP disconnect persistence and complete display cleanup")


if __name__ == "__main__":
    main()
