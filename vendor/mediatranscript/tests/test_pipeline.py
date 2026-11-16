import socket
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mediatranscript.db import JobStore
from mediatranscript.pipeline import JobManager, _subtitle_choice, validate_url


class PipelineTests(unittest.TestCase):
    def test_requested_language_does_not_fall_back_to_another_language(self):
        info = {
            "subtitles": {"en": [{"ext": "vtt", "url": "https://cdn.example/en.vtt"}]},
            "automatic_captions": {"de-DE": [{"ext": "vtt", "url": "https://cdn.example/de.vtt"}]},
        }
        self.assertEqual(_subtitle_choice(info, "de"), ("automatic", "de-DE", "https://cdn.example/de.vtt"))
        self.assertIsNone(_subtitle_choice(info, "fr"))

    def test_shared_carrier_and_tailnet_ranges_are_rejected(self):
        with patch("mediatranscript.pipeline.socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("100.64.0.1", 443))]):
            with self.assertRaises(ValueError):
                validate_url("https://media.example/video")

    def test_worker_claim_and_restart_requeue(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = JobStore(root / "jobs.db", root)
            store.migrate()
            job_id = store.create("https://example.com/video", "small", "auto", True, False)
            claimed = store.claim_next()
            self.assertEqual(claimed["id"], job_id)
            self.assertEqual(claimed["state"], "downloading")
            store.recover_interrupted()
            self.assertEqual(store.get(job_id)["state"], "queued")

    def test_start_only_enqueues_for_the_persistent_worker(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = JobStore(root / "jobs.db", root)
            store.migrate()
            settings = SimpleNamespace(model="small", language="auto", use_subtitles_first=True, workers=1)
            manager = JobManager(store, settings)
            with patch("mediatranscript.pipeline.validate_url"):
                result = manager.start("https://example.com/video", None, None, None, False)
            self.assertEqual(result["state"], "queued")
            self.assertEqual(store.get(result["job_id"])["state"], "queued")


if __name__ == "__main__":
    unittest.main()
