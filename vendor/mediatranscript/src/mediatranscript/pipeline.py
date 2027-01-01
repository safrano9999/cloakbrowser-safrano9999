from __future__ import annotations

import json
import logging
import re
import shutil
import socket
import tempfile
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from . import azure
from .config import Settings
from .db import JobStore, now
from .subtitles import Segment, parse_subtitle

LOGGER = logging.getLogger(__name__)
_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")


class JobCancelled(Exception):
    pass


def validate_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("url must be an absolute http or https URL")
    try:
        addresses = {item[4][0] for item in socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)}
    except OSError as exc:
        raise ValueError("hostname could not be resolved") from exc
    import ipaddress
    for address in addresses:
        ip = ipaddress.ip_address(address)
        # is_global excludes private, loopback, link-local, multicast, reserved
        # and the carrier-grade/tailnet-style shared ranges (100.64/10).
        if not ip.is_global:
            raise ValueError("private, local and reserved destinations are not allowed")


def _subtitle_choice(info: dict[str, Any], language: str, priorities: tuple[str, ...] = ()) -> tuple[str, str, str] | None:
    if language.lower() == "auto" and priorities:
        for code in priorities:
            track = _match_subtitle(info, code)
            if track:
                return track
        return None
    return _match_subtitle(info, language)


def _match_subtitle(info: dict[str, Any], language: str) -> tuple[str, str, str] | None:
    requested = language.lower().replace("_", "-")
    for collection_name in ("subtitles", "automatic_captions"):
        collection = info.get(collection_name) or {}
        # A requested language must match explicitly; silently returning an
        # English track for a German request is worse than using Whisper.
        if requested == "auto":
            keys = list(collection)
        else:
            preferred = [requested, requested.split("-")[0]]
            keys = sorted(
                collection,
                key=lambda key: (
                    0 if key.lower().replace("_", "-") == preferred[0] else
                    1 if key.lower().replace("_", "-").split("-")[0] == preferred[1] else 2,
                    key,
                ),
            )
        for key in keys:
            normalized = key.lower().replace("_", "-")
            if requested != "auto" and normalized != requested and normalized.split("-")[0] != requested.split("-")[0]:
                continue
            tracks = collection.get(key) or []
            for track in tracks:
                if track.get("ext", "").lower() in {"vtt", "srt"} and track.get("url"):
                    if collection_name == "automatic_captions" and "tlang" in parse_qs(urlparse(track["url"]).query):
                        continue
                    source = "manual" if collection_name == "subtitles" else "automatic"
                    return source, key, track["url"]
    return None


class JobManager:
    def __init__(self, store: JobStore, settings: Settings):
        self.store = store
        self.settings = settings
        self._shutdown = threading.Event()

    def start(self, url: str, model: str | None, language: str | None, subtitles: bool | None, force_whisper: bool, backend: str = "auto") -> dict[str, Any]:
        validate_url(url)
        if backend not in {"auto", "whisper", "azure"}:
            raise ValueError("backend must be auto, whisper, or azure")
        if backend == "azure" and force_whisper:
            raise ValueError("force_whisper conflicts with the Azure backend")
        if backend == "azure" and not self.settings.azure_key:
            raise ValueError("Azure Speech requires MAI_TRANSCRIBE_API_KEY")
        backends = [item.strip() for item in self.settings.auto_backend.split(",")] if backend == "auto" else [backend]
        if force_whisper:
            backends = ["whisper"]
        selected_backend = backends[0]
        selected_model = model or (self.settings.azure_model if selected_backend == "azure" else self.settings.model)
        selected_language = language or self.settings.language
        if not _SAFE_NAME.fullmatch(selected_model):
            raise ValueError("model contains unsupported characters")
        if not _SAFE_NAME.fullmatch(selected_language) and selected_language.lower() != "auto":
            raise ValueError("language contains unsupported characters")
        use_subtitles = self.settings.use_subtitles_first if subtitles is None else bool(subtitles)
        job_id = self.store.create(url, selected_model, selected_language, use_subtitles and backend == "auto", force_whisper, selected_backend, ",".join(backends[1:]))
        return {"job_id": job_id, "state": "queued", "link": f"/jobs/{job_id}"}

    def run_forever(self) -> None:
        """Process the SQLite queue independently of any MCP session."""
        workers = max(1, min(int(getattr(self.settings, "workers", 1)), 2))
        threads = [
            threading.Thread(target=self._worker_loop, name=f"mediatranscript-worker-{index}", daemon=True)
            for index in range(workers)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    def _worker_loop(self) -> None:
        while not self._shutdown.is_set():
            job = self.store.claim_next()
            if job:
                self._run(job)
                continue
            self._shutdown.wait(1)

    def shutdown(self) -> None:
        self._shutdown.set()

    def _check_limits(self, job_id: str, deadline: float) -> None:
        if self._shutdown.is_set() or self.store.is_cancelled(job_id):
            raise JobCancelled()
        if time.monotonic() > deadline:
            raise TimeoutError(f"job exceeded the {self.settings.job_timeout_seconds}s timeout")

    def _run(self, job: dict[str, Any]) -> None:
        job_id = job["id"]
        temporary: Path | None = None
        deadline = time.monotonic() + self.settings.job_timeout_seconds
        try:
            self.store.update(job_id, state="downloading", progress=0.08, error=None, started_at=job["started_at"] or now())
            self._check_limits(job_id, deadline)
            info, ydl = self._extract_info(job["url"], download=False)
            self.store.update(job_id, state="extracting", progress=0.18, title=info.get("title"), duration_seconds=info.get("duration"), metadata_json=json.dumps(self._metadata(info)))
            duration = info.get("duration")
            if duration and duration > self.settings.max_duration_seconds:
                raise ValueError(f"media exceeds the {self.settings.max_duration_seconds}s duration limit")
            self._check_limits(job_id, deadline)
            subtitle = None if job["force_whisper"] else _subtitle_choice(info, job["language_requested"], self.settings.subtitle_languages)
            if job["use_subtitles_first"] and subtitle:
                subtitle_kind, language, subtitle_url = subtitle
                try:
                    raw = self._read_subtitle(ydl, subtitle_url)
                    segments = parse_subtitle(raw.decode("utf-8", errors="replace"))
                except Exception as exc:
                    LOGGER.info("Subtitle track unavailable for %s: %s", job_id, type(exc).__name__)
                    segments = []
                self._check_limits(job_id, deadline)
                if segments:
                    result = self._save_result(job_id, f"{subtitle_kind}_subtitles", language, segments, info)
                    self.store.update(job_id, **result)
                    return
            self._check_limits(job_id, deadline)
            backend = "azure" if job["backend"] == "azure" else "whisper"
            model = job["model"]
            fallback = job.get("fallback_backend")
            for candidate in filter(None, (backend, fallback)):
                backend = candidate
                try:
                    self._check_limits(job_id, deadline)
                    if backend == "azure" and not self.settings.azure_key:
                        raise ValueError("Azure Speech requires MAI_TRANSCRIBE_API_KEY")
                    if temporary is None or (backend == "azure" and temporary.suffix != ".mp3"):
                        if temporary:
                            shutil.rmtree(temporary.parent, ignore_errors=True)
                        temporary = self._download_audio(job_id, job["url"], deadline, "mp3" if backend == "azure" else "wav")
                    self._check_limits(job_id, deadline)
                    self.store.update(job_id, state="transcribing", progress=0.34)
                    if backend == "azure":
                        segments, language = azure.transcribe(temporary, self.settings, model, job["language_requested"], deadline - time.monotonic())
                    else:
                        segments, language = self._transcribe(temporary, model, job["language_requested"], deadline, job_id)
                    break
                except JobCancelled:
                    raise
                except Exception as exc:
                    if not fallback or backend == fallback:
                        raise
                    self._check_limits(job_id, deadline)
                    LOGGER.info("Trying %s after %s failed for %s: %s", fallback, backend, job_id, type(exc).__name__)
                    model = self.settings.azure_model if fallback == "azure" else self.settings.model
                    self.store.update(job_id, state="extracting", backend=fallback, model=model, fallback_backend="")
            self._check_limits(job_id, deadline)
            result = self._save_result(job_id, backend, language, segments, info)
            self.store.update(job_id, **result)
        except JobCancelled:
            self.store.update(job_id, state="cancelled", progress=0, error="Job cancelled", finished_at=now())
        except Exception as exc:  # worker errors are reported through get_status
            LOGGER.warning("mediatranscript job %s failed: %s", job_id, exc)
            self.store.update(job_id, state="failed", progress=0, error=str(exc)[:1000], finished_at=now())
        finally:
            if temporary:
                shutil.rmtree(temporary.parent, ignore_errors=True)

    def _browser_options(self) -> dict[str, Any]:
        options = {"js_runtimes": {"node": {}}, "remote_components": {"ejs:github"}}
        browser = self.settings.cookie_browser
        if browser != "none":
            extractor = "firefox" if browser == "librewolf" else browser
            options["cookiesfrombrowser"] = (extractor, self.settings.cookie_profile)
        return options

    def _extract_info(self, url: str, download: bool) -> tuple[dict[str, Any], Any]:
        from yt_dlp import YoutubeDL
        options = {
            **self._browser_options(),
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "skip_download": not download,
            "socket_timeout": 30,
            "max_filesize": self.settings.max_download_bytes,
            "cachedir": False,
        }
        ydl = YoutubeDL(options)
        return ydl.extract_info(url, download=download), ydl

    def _read_subtitle(self, ydl: Any, url: str) -> bytes:
        validate_url(url)
        response = ydl.urlopen(url)
        try:
            final_url = response.geturl() if hasattr(response, "geturl") else url
            validate_url(final_url)
            limit = min(self.settings.max_download_bytes, 16 * 1024 * 1024)
            raw = response.read(limit + 1)
            if len(raw) > limit:
                raise ValueError("subtitle track exceeds the subtitle size limit")
            return raw
        finally:
            close = getattr(response, "close", None)
            if close:
                close()

    def _download_audio(self, job_id: str, url: str, deadline: float, codec: str = "wav") -> Path:
        self.store.update(job_id, state="downloading", progress=0.24)
        from yt_dlp import YoutubeDL
        temporary_dir = Path(tempfile.mkdtemp(prefix=f"{job_id}-", dir=self.settings.data_dir))
        try:
            template = str(temporary_dir / "audio.%(ext)s")
            options = {
                **self._browser_options(),
                "quiet": True,
                "no_warnings": True,
                "noplaylist": True,
                "format": "bestaudio/best",
                "outtmpl": template,
                "max_filesize": self.settings.max_download_bytes,
                "socket_timeout": 30,
                "cachedir": False,
                "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": codec, "preferredquality": "48" if codec == "mp3" else "192"}],
                "progress_hooks": [lambda status: self._check_limits(job_id, deadline)],
            }
            with YoutubeDL(options) as ydl:
                ydl.download([url])
            if codec == "mp3":
                encoded = temporary_dir / "audio.mp3"
                if not encoded.is_file():
                    raise RuntimeError("Audio conversion to MP3 failed")
                return encoded
            files = sorted(temporary_dir.glob("audio.wav")) or sorted(temporary_dir.glob("audio.*"))
            if not files:
                raise RuntimeError("yt-dlp did not produce an audio file")
            return files[0]
        except Exception:
            shutil.rmtree(temporary_dir, ignore_errors=True)
            raise

    def _transcribe(self, audio: Path, model_name: str, language: str, deadline: float, job_id: str) -> tuple[list[Segment], str]:
        from faster_whisper import WhisperModel
        model = WhisperModel(model_name, device="cpu", compute_type=self.settings.compute_type, cpu_threads=self.settings.cpu_threads, num_workers=1, download_root=str(self.settings.model_dir))
        kwargs = {"vad_filter": True, "beam_size": 5}
        if language.lower() != "auto":
            kwargs["language"] = language.lower().replace("_", "-").split("-")[0]
        segments, info = model.transcribe(str(audio), **kwargs)
        result = []
        for item in segments:
            self._check_limits(job_id, deadline)
            if item.text.strip():
                result.append(Segment(float(item.start), float(item.end), item.text.strip()))
        return result, getattr(info, "language", language)

    def _save_result(self, job_id: str, source: str, language: str, segments: list[Segment], info: dict[str, Any]) -> dict[str, Any]:
        output = self.settings.data_dir / f"{job_id}.json"
        payload = {"job_id": job_id, "source": source, "language": language, "segments": [{"start": s.start, "end": s.end, "text": s.text} for s in segments]}
        temporary = output.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        temporary.replace(output)
        return {
            "state": "done", "progress": 1, "source": source, "language_detected": language,
            "title": info.get("title"), "duration_seconds": info.get("duration"),
            "metadata_json": json.dumps(self._metadata(info)), "transcript_path": str(output),
            "finished_at": now(),
        }

    @staticmethod
    def _metadata(info: dict[str, Any]) -> dict[str, Any]:
        keys = ("id", "title", "uploader", "channel", "webpage_url", "duration", "upload_date", "extractor")
        return {key: info.get(key) for key in keys if info.get(key) is not None}
