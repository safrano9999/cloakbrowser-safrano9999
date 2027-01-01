import asyncio

from cloakbrowser_bridge import data_browser
from cloakbrowser_bridge.bridge import BridgeState
from test_regressions import http_request


def test_read_only_file_menu_and_switch(tmp_path, monkeypatch):
    monkeypatch.setenv("CLOAK_NOVNC_ENABLED", "true")
    monkeypatch.setattr(data_browser, "DATA_ROOT", tmp_path)
    (tmp_path / ".hidden.txt").write_text("contents")
    (tmp_path / "link").symlink_to(tmp_path / ".hidden.txt")
    async def run():
        for enabled in (True, False):
            monkeypatch.setenv("CLOAK_NOVNC_FILES_ENABLED", str(int(enabled)))
            app = BridgeState().live_view.app()
            _, _, page = await http_request(app, "GET", path="/")
            assert ('href="/data/"' in page) == enabled
            status, _, listing = await http_request(app, "GET", path="/data/")
            assert status == (200 if enabled else 404)
            if enabled:
                assert ".hidden.txt" in listing and "link (symlink)" in listing
                assert (await http_request(app, "GET", path="/data/.hidden.txt"))[2] == "contents"
                assert (await http_request(app, "GET", path="/data/link"))[0] == 404
                assert (await http_request(app, "GET", path="/data/../outside"))[0] == 404
                assert (await http_request(app, "POST", path="/data/.hidden.txt"))[0] == 405
    asyncio.run(run())
