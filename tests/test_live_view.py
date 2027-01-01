import asyncio
import json
import sys

import pytest

from cloakbrowser_bridge.bridge import BridgeConfig, BridgeState, SessionState
from cloakbrowser_bridge.live_view import Desktop, LiveViewConfig
from cloakbrowser_bridge.runtime import EngineDefinition, EngineRuntime
from test_regressions import http_request


class OwnedRuntime:
    def __init__(self, desktop, profile):
        self.live_view = desktop
        self.profile = profile
        self.stopping = asyncio.Event()
        self.finish = asyncio.Event()
        self.finish.set()
        self.closed = False
        self.fail = False

    def request_stop(self):
        self.stopping.set()

    async def close(self):
        await self.finish.wait()
        if self.fail:
            raise RuntimeError("shutdown failed")
        await self.live_view.close()
        self.closed = True

    async def inspect_tabs(self):
        return []


def owned(bridge, tmp_path, session, engine):
    desktop = Desktop(session, engine, port=5900)
    runtime = OwnedRuntime(desktop, tmp_path / (session + engine))
    state = bridge.sessions.setdefault(session, SessionState(session))
    state.runtimes[engine] = runtime
    bridge.profile_owners[runtime.profile] = (session, engine)
    bridge.live_view.desktops[desktop.id] = desktop
    return runtime


HEADERS = {"host": "cloak:8080", "origin": "http://cloak:8080", "x-cloak-live-view": "1"}


def test_off_switch_starts_no_listener_or_displays(monkeypatch):
    monkeypatch.setenv("CLOAK_NOVNC_ENABLED", "false")
    monkeypatch.setenv("CLOAK_NOVNC_PORT", "unused-invalid-value")

    async def run():
        bridge = BridgeState(BridgeConfig(session_idle_seconds=0))
        await bridge.start()
        assert bridge.live_view.ready
        assert bridge.live_view._task is None and bridge.live_view._socket is None
        assert not bridge.live_view.desktops
        await bridge.close()

    asyncio.run(run())


def test_enabled_settings_validate_port_and_resolution(monkeypatch):
    monkeypatch.setenv("CLOAK_NOVNC_ENABLED", "true")
    monkeypatch.setenv("CLOAK_NOVNC_PORT", "8080")
    assert LiveViewConfig.from_env().enabled
    monkeypatch.setenv("CLOAK_NOVNC_RESOLUTION", "9999x9999")
    with pytest.raises(ValueError):
        LiveViewConfig.from_env()


def test_overview_and_red_close_are_exactly_scoped(tmp_path):
    async def run():
        bridge = BridgeState()
        latest = owned(bridge, tmp_path, "session-A", "latest")
        legacy_a = owned(bridge, tmp_path, "session-A", "146")
        legacy_b = owned(bridge, tmp_path, "session-B", "146")
        app = bridge.live_view.app()
        status, _, data = await http_request(app, "GET", path="/api/sessions")
        assert status == 200
        entries = json.loads(data)["sessions"]
        assert len({e["id"] for e in entries}) == 3
        assert next(e for e in entries if e["engine"] == "latest")["label"] == "⭐ latest"
        path = f"/api/sessions/{latest.live_view.id}/close"
        assert (await http_request(app, "POST", {"confirm": True}, path=path))[0] == 403
        assert (await http_request(app, "POST", {"confirm": False}, HEADERS, path=path))[0] == 400
        assert not latest.stopping.is_set()
        assert (await http_request(app, "POST", {}, HEADERS, path=path))[0] == 200
        assert latest.closed and latest.live_view.closed
        assert latest.profile not in bridge.profile_owners
        assert not legacy_a.closed and not legacy_b.closed
        # A stale tab must never close a replacement with the same session/engine.
        replacement = owned(bridge, tmp_path, "session-A", "latest")
        assert (await http_request(app, "POST", {"confirm": True}, HEADERS, path=path))[0] == 404
        assert not replacement.closed and not replacement.stopping.is_set()
        await bridge.close()

    asyncio.run(run())


@pytest.mark.parametrize("interface", ["live_view", "mcp"])
def test_close_survives_client_disconnect_and_reserves_profile_until_finished(tmp_path, interface):
    async def run():
        bridge = BridgeState()
        runtime = owned(bridge, tmp_path, "A", "latest")
        runtime.finish.clear()
        if interface == "mcp":
            close = bridge.release_named_session("A", "latest")
        else:
            close = bridge.release_live_view(runtime.live_view.id)
        operation = asyncio.create_task(close)
        await runtime.stopping.wait()
        assert runtime.profile in bridge.profile_owners
        assert runtime.live_view.id in bridge.live_view.desktops
        operation.cancel()
        with pytest.raises(asyncio.CancelledError):
            await operation
        assert not runtime.closed
        runtime.finish.set()
        await asyncio.gather(*list(bridge._runtime_closures))
        assert runtime.closed and not bridge.profile_owners
        assert runtime.live_view.id not in bridge.live_view.desktops
        await bridge.close()

    asyncio.run(run())


def test_failed_shutdown_does_not_report_success_or_release_profile(tmp_path):
    async def run():
        bridge = BridgeState()
        runtime = owned(bridge, tmp_path, "A", "146")
        runtime.fail = True
        path = f"/api/sessions/{runtime.live_view.id}/close"
        status, _, response = await http_request(bridge.live_view.app(), "POST", {"confirm": True}, HEADERS, path=path)
        assert status == 500 and "released" not in json.loads(response)
        assert runtime.profile in bridge.profile_owners
        assert runtime.live_view.id in bridge.live_view.desktops
        runtime.fail = False
        await bridge.close()

    asyncio.run(run())


def test_close_interrupts_real_sdk_call_instead_of_waiting_for_call_lock(tmp_path):
    async def run():
        entered = tmp_path / "entered"
        code = '\n'.join([
            'import asyncio', 'from pathlib import Path', 'from fastmcp import FastMCP',
            'm = FastMCP("blocked")', '@m.tool', 'async def wait_forever() -> str:',
            f'    Path({str(entered)!r}).touch()', '    await asyncio.sleep(3600)',
            '    return "done"', 'm.run(transport="stdio", show_banner=False)',
        ])
        runtime = EngineRuntime(EngineDefinition("146", (sys.executable, "-c", code), tmp_path / "p", tmp_path / "c"), tmp_path / "p")
        await asyncio.wait_for(runtime.start(), 20)
        call = asyncio.create_task(runtime.call("wait_forever", {}))
        try:
            async with asyncio.timeout(10):
                while not entered.exists():
                    await asyncio.sleep(0.02)
            await asyncio.wait_for(runtime.close(), 15)
            assert runtime._owner.done() and runtime.session is None
            await asyncio.wait_for(asyncio.gather(call, return_exceptions=True), 5)
        finally:
            call.cancel()
            await asyncio.gather(call, return_exceptions=True)
            await runtime.close()

    asyncio.run(run())
