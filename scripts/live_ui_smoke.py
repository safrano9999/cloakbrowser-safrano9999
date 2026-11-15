#!/usr/bin/env python3
"""Exercise the shipped UI against a deterministic API on a GitHub runner."""
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from playwright.sync_api import sync_playwright, expect


def main():
    assert os.environ.get("GITHUB_ACTIONS") == "true", "UI checks run on GitHub runners only"
    source = Path(__file__).parents[1] / "src/cloakbrowser_bridge/live_view.html"
    entries = [{"id": f"view-{i}", "session_id": f"session-{i}", "engine": "latest" if i == 1 else "146",
                "label": "⭐ latest" if i == 1 else "146", "url": f"/view/view-{i}", "ready": True,
                "title": "Claude login" if i == 1 else "<script>unsafe title</script>",
                "created_at": "2026-11-15T12:00:00+00:00", "last_used_at": "2026-11-15T13:00:00+00:00",
                "viewers": 1, "pinned": False, "browser_status": "open"} for i in (1, 2, 3)]
    calls = []
    failures = set()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, body, content_type="application/json", code=200):
            data = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == "/api/sessions":
                self.reply(json.dumps({"sessions": entries}))
            elif self.path.startswith("/novnc/"):
                self.reply("<html><body>Fake desktop</body></html>", "text/html")
            else:
                self.reply(source.read_text(), "text/html")

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, body))
            identifier = self.path.split("/")[3]
            entry = next((e for e in entries if e["id"] == identifier), None)
            if identifier in failures:
                self.reply('{"error":"Session shutdown did not complete"}', code=500)
            elif not entry:
                self.reply('{"error":"Session is no longer active"}', code=404)
            elif self.path.endswith("/close"):
                assert body == {"confirm": True}
                entries.remove(entry)
                self.reply('{"released":true}')
            elif "/write/" in self.path:
                entry = next(e for e in entries if e["id"] == self.path.split("/")[3])
                entry["write_requests"][0]["status"] = "approved" if body["approved"] else "revoked"
                if not body["approved"]:
                    entry["write_requests"] = []
                self.reply(json.dumps({"approved": body["approved"]}))
            elif "/wait/" in self.path:
                entry = next(e for e in entries if e["id"] == self.path.split("/")[3])
                entry["user_waits"] = []
                self.reply('{"completed":true}')
            else:
                entry["pinned"] = body["pin"]
                self.reply(json.dumps({"pinned": entry["pinned"]}))

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        try:
            page.goto(base + "/view/view-1")
            expect(page.locator("#viewer")).to_be_visible()
            frame = page.frame_locator("#viewer")
            expect(frame.locator("body")).to_contain_text("Fake desktop")
            frame.locator("body").evaluate("body => body.dataset.retained = 'yes'")
            original_src = page.locator("#viewer").get_attribute("src")
            page.locator("#picker-label").click()
            row2 = page.locator('[data-view-id="view-2"]')
            expect(row2).to_contain_text("Created:")
            expect(row2).to_contain_text("Last MCP use:")
            expect(row2).to_contain_text("<script>unsafe title</script>")
            assert row2.locator("script").count() == 0
            # Refresh keeps the open dropdown and keyboard focus intact.
            row2.locator(".close").focus()
            page.evaluate("refresh()")
            expect(row2.locator(".close")).to_be_focused()
            expect(page.locator("#picker")).to_have_attribute("open", "")
            row2.locator(".close").click()
            expect(page.locator("#target")).to_contain_text("session-2")
            page.locator("#cancel").click()
            assert not calls
            page.locator("#picker-label").click()
            row2.locator(".close").click()
            page.locator("#confirm-close").click()
            expect(row2).to_have_count(0)
            assert calls == [("/api/sessions/view-2/close", {"confirm": True})]
            assert page.url == base + "/view/view-1"
            assert page.locator("#viewer").get_attribute("src") == original_src
            expect(frame.locator("body")).to_have_attribute("data-retained", "yes")
            # Pinning is explicit and separate from opening a live view.
            page.locator("#picker-label").click()
            row3 = page.locator('[data-view-id="view-3"]')
            row3.locator(".pin").click()
            expect(row3.locator(".pin")).to_have_attribute("aria-pressed", "true")
            row3.locator(".session-select").click()
            expect(page).to_have_url(base + "/view/view-3")
            assert calls[-1] == ("/api/sessions/view-3/pin", {"pin": True})
            # Operator writes need their own explicit dialog; Done is separate.
            entries[-1]["write_requests"] = [{"id": "approval-1", "client_id": "agent-A", "status": "pending"}]
            entries[-1]["user_waits"] = [{"id": "wait-1", "client_id": "agent-A"}]
            page.evaluate("refresh()")
            page.locator("#picker-label").click()
            review = page.locator('[data-request-id="approval-1"]')
            review.click()
            expect(page.locator("#access-target")).to_contain_text("agent-A")
            page.locator("#cancel-write").click()
            assert not any('/write/' in path for path, _ in calls)
            page.locator("#picker-label").click()
            review.click()
            page.locator("#approve-write").click()
            expect(page.locator("#access-confirm")).not_to_be_visible()
            assert calls[-1] == ("/api/sessions/view-3/write/approval-1", {"confirm": True, "approved": True})
            page.locator("#picker-label").click()
            expect(review).to_have_text("Revoke writes")
            page.locator('[data-wait-id="wait-1"]').click()
            expect(page.locator('[data-wait-id="wait-1"]')).to_have_count(0)
            review.click()
            expect(review).to_have_count(0)
            page.keyboard.press("Escape")
            # Failed termination keeps the exact target and viewer available.
            failures.add("view-1")
            page.locator("#picker-label").click()
            page.locator('[data-view-id="view-1"] .close').click()
            page.locator("#confirm-close").click()
            expect(page.locator("#dialog-error")).to_contain_text("shutdown did not complete")
            expect(page.locator("#confirm")).to_be_visible()
            expect(page.locator("#target")).to_contain_text("session-1")
            page.locator("#cancel").click()
            # Empty desktops are labelled; refreshing never touches the browser.
            entries[-1]["browser_status"] = "no_window"
            page.evaluate("refresh()")
            expect(page.locator("#view-status")).to_contain_text("no browser window")
            page.locator("#picker-label").click()
            Path("artifacts").mkdir(exist_ok=True)
            page.screenshot(path="artifacts/session-dropdown.png")
            page.set_viewport_size({"width": 390, "height": 844})
            expect(page.locator('[data-view-id="view-1"] .close')).to_be_visible()
            assert page.locator("#menu").evaluate("el => el.getBoundingClientRect().left >= 0")
            page.screenshot(path="artifacts/session-dropdown-mobile.png")
            page.keyboard.press("Escape")
            expect(page.locator("#picker-label")).to_be_focused()
            assert not errors, errors
        finally:
            browser.close()
            server.shutdown()
            server.server_close()
    print("UI verified: close another session without reloading current view, cancel, exact IDs, pin, selection, errors, metadata, keyboard and mobile")


if __name__ == "__main__":
    main()
