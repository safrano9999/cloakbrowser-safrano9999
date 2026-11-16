import pytest


@pytest.fixture(autouse=True)
def isolated_memory_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("CLOAK_MEDIATRANSCRIPT_ENABLED", "false")
    monkeypatch.setenv("AGI_MEMORY_SOCKET", str(tmp_path / "bridge-memory.sock"))
    monkeypatch.setenv("AGI_MEMORY_DB", str(tmp_path / "bridge-memory.sqlite3"))
