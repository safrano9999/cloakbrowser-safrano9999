"""Deterministic extraction fixture; never copied into the production image.

Only network extraction/subtitles/audio download are replaced. The real SQLite
queue, worker, MCP server and CPU Whisper implementation remain in use.
"""
import os
from pathlib import Path
import shutil
import tempfile
import time

if os.environ.get("MEDIATRANSCRIPT_CI_FIXTURE") != "github-actions-only":
    raise RuntimeError("This fixture is only for GitHub Actions acceptance")

import mediatranscript.pipeline as pipeline

ORIGINAL_VALIDATE = pipeline.validate_url


def validate(url):
    if url.startswith("https://fixture.example.invalid/"):
        return
    ORIGINAL_VALIDATE(url)


def extract(self, url, download):
    if not url.startswith("https://fixture.example.invalid/"):
        raise ValueError("unexpected fixture URL")
    # Allows the MCP client to disconnect or cancel while the worker is busy.
    time.sleep(2)
    return {"id": "fixture", "title": "Media acceptance", "duration": 6,
            "webpage_url": url, "subtitles": {"en": [{"ext": "vtt", "url": "https://fixture.example.invalid/subtitles"}]}}, None


def subtitle(self, ydl, url):
    return b"WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nPersistent media transcript.\n\n00:00:02.000 --> 00:00:04.000\nSecond segment.\n"


def download(self, job_id, url, deadline, codec="wav"):
    assert codec == "wav", "This fixture provides local Whisper audio"
    temporary = Path(tempfile.mkdtemp(dir=self.settings.data_dir)) / "speech.wav"
    shutil.copyfile("/ci/speech.wav", temporary)
    return temporary


pipeline.validate_url = validate
pipeline.JobManager._extract_info = extract
pipeline.JobManager._read_subtitle = subtitle
pipeline.JobManager._download_audio = download
