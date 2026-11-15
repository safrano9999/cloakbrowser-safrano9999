import asyncio
import os
from pathlib import Path

from cloakbrowser_bridge.memory_client import MemoryClient
from cloakbrowser_bridge.memory_client import MemoryClientError
from claude_memory_mcp.store import MemoryStore
import pytest


def test_memory_socket_round_trip(tmp_path, monkeypatch):
    # The installed image does not need this, but source-tree tests need the
    # vendored package visible to the child Python process.
    source_root = Path(__file__).parents[1] / "src"
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(source_root), os.getenv("PYTHONPATH", "")]))

    async def run():
        client = MemoryClient(tmp_path / "memory.sock", tmp_path / "memory.sqlite3")
        try:
            note = await client.call(
                "AGI_add_note",
                {"content": "socket round trip", "title": "test", "tags": ["unit"]},
            )
            assert note["id"] == 1
            assert (await client.call("AGI_search_notes", {"query": "round"}))[0]["id"] == 1
            assert await client.call("AGI_delete_note", {"note_id": 1}) == {
                "deleted": True,
                "id": 1,
            }
        finally:
            await client.close()

    asyncio.run(run())


def test_notes_survive_service_restart_and_dead_child_is_restarted(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).parents[1] / "src"))

    async def run():
        socket, database = tmp_path / "memory.sock", tmp_path / "memory.sqlite3"
        first = MemoryClient(socket, database)
        await first.start()
        assert first.status()["healthy"]
        note = await first.call("AGI_add_note", {"content": "survive a full restart"})
        identity = first.status()["database_identity"]
        first._process.kill()
        await first._process.wait()
        assert (await first.check_health())["healthy"]
        assert (await first.call("AGI_read_notes", {}))[0]["id"] == note["id"]
        await first.close()
        second = MemoryClient(socket, database)
        try:
            await second.start()
            assert second.status()["database_identity"] == identity
            assert (await second.call("AGI_read_notes", {}))[0]["content"] == "survive a full restart"
        finally:
            await second.close()
        database.unlink()
        missing = MemoryClient(socket, database)
        try:
            health = await missing.check_health()
            assert not health["healthy"] and "missing" in health["error"]
            assert not database.exists(), "Missing persisted notes must not become an empty replacement"
        finally:
            await missing.close()
    asyncio.run(run())


def test_replaced_database_is_reported(tmp_path):
    database = tmp_path / "notes.sqlite3"
    original = MemoryStore(database)
    original.add_note("keep this note")
    replacement = tmp_path / "replacement.sqlite3"
    other = MemoryStore(replacement)
    other.close()
    replacement.replace(database)
    try:
        with pytest.raises(RuntimeError, match="replaced"):
            original.health()
    finally:
        original.close()
    with pytest.raises(RuntimeError, match="identity changed"):
        MemoryStore(database)


def test_large_memory_page_and_competing_client(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).parents[1] / "src"))

    async def run():
        client = MemoryClient(tmp_path / "memory.sock", tmp_path / "memory.sqlite3")
        competitor = MemoryClient(tmp_path / "memory.sock", tmp_path / "other.sqlite3")
        try:
            for index in range(50):
                await client.call("AGI_add_note", {"content": f"{index}:" + "x" * 1400})
            assert len(await client.call("AGI_read_notes", {})) == 50
            assert len(await client.call("AGI_search_notes", {"query": "xxx"})) == 50
            with pytest.raises(MemoryClientError, match="could not acquire"):
                await competitor.call("AGI_add_note", {"content": "must not reach first service"})
            await competitor.close()
            assert len(await client.call("AGI_read_notes", {"limit": 100})) == 50
            assert not (tmp_path / "other.sqlite3").exists()
        finally:
            await competitor.close()
            await client.close()
        assert not (tmp_path / "memory.sock").exists()

    asyncio.run(run())
