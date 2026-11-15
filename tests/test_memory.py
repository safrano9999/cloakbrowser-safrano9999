import asyncio
import os
from pathlib import Path

from cloakbrowser_bridge.memory_client import MemoryClient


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
