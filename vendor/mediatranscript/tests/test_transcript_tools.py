import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from fastmcp import Client

from mediatranscript.server import create_server


class TranscriptToolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "transcript.json"
        self.segments = [{"start": i, "end": i + 1, "text": f"Line {i}"} for i in range(609)]
        self.path.write_text(json.dumps({"segments": self.segments}))
        store = {"example": {"state": "done", "transcript_path": str(self.path)}}
        self.client = await self.enterAsyncContext(Client(create_server(SimpleNamespace(store=store))))

    async def transcript(self, **args):
        result = await self.client.call_tool("get_transcript", {"job_id": "example", **args})
        return result.structured_content

    async def test_full_default_and_explicit_formats(self):
        default = await self.transcript()
        self.assertEqual(default["content"], "\n".join(s["text"] for s in self.segments))
        self.assertEqual((default["total"], default["limit"], default["next_offset"]), (609, 609, None))
        self.assertEqual(default, await self.transcript(full=True))
        self.assertEqual((await self.transcript(format="json"))["content"], self.segments)
        for fmt in ("srt", "vtt"):
            self.assertTrue((await self.transcript(format=fmt))["content"].endswith("Line 608"))

    async def test_explicit_pages_and_bounds(self):
        first = await self.transcript(full=False)
        self.assertEqual((first["next_offset"], first["limit"]), (100, 100))
        self.assertEqual((await self.transcript(offset=0)), first)
        first = await self.transcript(limit=500)
        last = await self.transcript(full=True, offset=first["next_offset"], limit=500)
        self.assertIsNone(last["next_offset"])
        self.assertEqual(first["content"] + "\n" + last["content"], (await self.transcript())["content"])
        for args in ({"offset": -1}, {"limit": 0}, {"limit": 501}):
            result = await self.client.call_tool("get_transcript", {"job_id": "example", **args}, raise_on_error=False)
            self.assertTrue(result.is_error)
        self.path.write_text('{"segments":[]}')
        self.assertEqual((await self.transcript(format="json"))["content"], [])

    async def test_guide_matches_catalog(self):
        tools = await self.client.list_tools()
        result = await self.client.call_tool("guide", {})
        text = result.content[0].text
        for tool in tools:
            self.assertIn(f"`mediatranscript_{tool.name}`", text)
        schema = next(tool.input_schema for tool in tools if tool.name == "get_transcript")
        self.assertIs(schema["properties"]["full"]["default"], True)
        self.assertEqual(schema["required"], ["job_id"])
