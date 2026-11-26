import os

from cloakbrowser_bridge.runtime import EngineDefinition


def test_legacy_environment_never_inherits_latest_key(monkeypatch, tmp_path):
    monkeypatch.setenv("CLOAKBROWSER_LICENSE_KEY", "cb_secret")
    definition = EngineDefinition(
        name="146",
        command=("node", "bridge.js"),
        profile_root=tmp_path / "profiles",
        cache_root=tmp_path / "cache",
        binary_path="/opt/legacy/chrome",
    )
    env = definition.environment(tmp_path / "profiles" / "one")
    assert "CLOAKBROWSER_LICENSE_KEY" not in env
    assert env["CLOAKBROWSER_BINARY_PATH"] == "/opt/legacy/chrome"
    assert env["PLAYWRIGHT_MCP_USER_DATA_DIR"].endswith("profiles/one")


def test_latest_environment_only_uses_explicit_key(monkeypatch, tmp_path):
    monkeypatch.setenv("CLOAKBROWSER_LICENSE_KEY", "cb_secret")
    definition = EngineDefinition(
        name="latest",
        command=("node", "bridge.js"),
        profile_root=tmp_path / "profiles",
        cache_root=tmp_path / "cache",
        license_key=os.environ["CLOAKBROWSER_LICENSE_KEY"],
        version="156.0.8078.47.8",
    )
    env = definition.environment(tmp_path / "profiles" / "one")
    assert env["CLOAKBROWSER_VERSION"] == "156.0.8078.47.8"
    assert env["CLOAKBROWSER_LICENSE_KEY"] == "cb_secret"
    assert "CLOAKBROWSER_BINARY_PATH" not in env

