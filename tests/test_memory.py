import asyncio
import os
from pathlib import Path

from cloakbrowser_bridge.memory_client import MemoryClient
from cloakbrowser_bridge.memory_client import MemoryClientError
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
