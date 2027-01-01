import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mediatranscript.azure import transcribe
from mediatranscript.db import JobStore
from mediatranscript.pipeline import JobManager


class AzureTests(unittest.TestCase):
    def test_audio_submission_and_timestamps(self):
        with tempfile.TemporaryDirectory() as directory:
            audio = Path(directory) / "track.mp3"
            audio.write_bytes(b"fixture-audio")
            settings = SimpleNamespace(azure_key="test-key", azure_region="northeurope",
                                       azure_max_bytes=128, azure_version="2025-10-15")
            response = io.BytesIO(json.dumps({"phrases": [{"text": "Test.", "locale": "de-DE",
                                                 "offsetMilliseconds": 1200, "durationMilliseconds": 550}]}).encode())
            response.status = 200
            with patch("mediatranscript.azure.http.client.HTTPSConnection") as factory:
                client = factory.return_value
                client.getresponse.return_value = response
                segments, language = transcribe(audio, settings, "MAI-Transcribe-2", "auto", 60)
                method, endpoint, body, headers = client.request.call_args.args
                self.assertEqual(method, "POST")
                self.assertIn("api-version=2025-10-15", endpoint)
                self.assertIn(b"fixture-audio", body)
                self.assertIn(b'MAI-Transcribe-2', body)
                self.assertEqual(headers["Ocp-Apim-Subscription-Key"], "test-key")
                self.assertEqual((segments[0].start, segments[0].end, language), (1.2, 1.75, "de-DE"))
                settings.azure_max_bytes = 1
                with self.assertRaisesRegex(ValueError, "MAX_FILE_SIZE"):
                    transcribe(audio, settings, "MAI-Transcribe-2", "de", 60)
                self.assertEqual(client.request.call_count, 1)

    def test_automatic_order_reuses_audio_and_explicit_azure_stays_selected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = JobStore(root / "jobs.db", root)
            store.migrate()
            settings = SimpleNamespace(auto_backend="azure,whisper", azure_key="test-key", azure_model="standard",
                                       model="small", language="de", use_subtitles_first=True, job_timeout_seconds=60,
                                       max_duration_seconds=100, subtitle_languages=("de",), data_dir=root)
            manager = JobManager(store, settings)
            for backend in ("auto", "azure"):
                media = root / backend / "audio.mp3"
                media.parent.mkdir()
                with (
                    patch("mediatranscript.pipeline.validate_url"),
                    patch.object(manager, "_extract_info", return_value=({}, None)),
                    patch.object(manager, "_download_audio", return_value=media) as download,
                    patch("mediatranscript.azure.transcribe", side_effect=RuntimeError("Azure unavailable")),
                    patch.object(manager, "_transcribe", return_value=([], "de")) as whisper,
                ):
                    key = manager.start("https://example.com/video", None, None, None, False, backend)["job_id"]
                    manager._run(store.claim_next())
                    job = store.get(key)
                    download.assert_called_once()
                    if backend == "auto":
                        self.assertEqual((job["state"], job["source"], job["model"]), ("done", "whisper", "small"))
                        self.assertEqual(whisper.call_args.args[:2], (media, "small"))
                    else:
                        self.assertEqual(job["state"], "failed")
                        whisper.assert_not_called()

    def test_queue_selection_and_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = JobStore(root / "jobs.db", root)
            store.migrate()
            settings = SimpleNamespace(auto_backend="azure", azure_key="", azure_model="MAI-Transcribe-2",
                                       model="small", language="auto", use_subtitles_first=True)
            manager = JobManager(store, settings)
            with patch("mediatranscript.pipeline.validate_url"):
                url = "https://example.com/video"
                with self.assertRaisesRegex(ValueError, "API_KEY"):
                    manager.start(url, None, "de", None, False, "azure")
                normal = manager.start(url, None, "de", None, False)
                self.assertTrue(store.get(normal["job_id"])["use_subtitles_first"])
                self.assertEqual(store.get(normal["job_id"])["backend"], "azure")
                local = manager.start(url, None, "de", None, True)
                self.assertEqual(store.get(local["job_id"])["model"], "small")
                settings.azure_key = "test-key"
                selected = manager.start(url, None, "de", None, False, "azure")
                key = selected["job_id"]
                job = store.get(key)
                self.assertEqual((job["backend"], job["model"]), ("azure", "MAI-Transcribe-2"))
                self.assertFalse(job["use_subtitles_first"])
                store.update(key, state="transcribing")
                store.recover_interrupted()
                self.assertEqual(store.get(key)["state"], "failed")
