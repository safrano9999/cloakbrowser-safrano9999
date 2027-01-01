from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import dotenv_values


def load_config(directory: Path | None = None) -> None:
    """Load generated config files without overriding explicit environment values."""
    root = directory or Path.cwd()
    for name in ("config.conf", ".env", "mediatranscript_config.conf", "mediatranscript.env"):
        path = root / name
        if not path.is_file():
            continue
        for key, value in dotenv_values(path, interpolate=False).items():
            if value is not None:
                os.environ.setdefault(key, value)


def _value(name: str, default: str = "") -> str:
    return os.environ.get(f"MEDIATRANSCRIPT_{name}", os.environ.get(name, default))


def _int(name: str, default: int) -> int:
    raw = _value(name, str(default)).strip()
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"MEDIATRANSCRIPT_{name} must be an integer") from exc


def _bool(name: str, default: bool) -> bool:
    raw = _value(name, "1" if default else "0").strip().lower()
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"MEDIATRANSCRIPT_{name} must be boolean")


@dataclass(frozen=True)
class Settings:
    host: str
    port: int
    bearer: str
    model: str
    language: str
    cpu_threads: int
    compute_type: str
    workers: int
    use_subtitles_first: bool
    max_duration_seconds: int
    max_download_bytes: int
    job_timeout_seconds: int
    retention_days: int
    data_dir: Path
    model_dir: Path
    db_backend: str
    db_path: Path
    subtitle_languages: tuple[str, ...]
    cookie_browser: str
    cookie_profile: str
    auto_backend: str
    azure_key: str = field(repr=False)
    azure_region: str
    azure_model: str
    azure_version: str
    azure_max_bytes: int
    log_level: str

    @classmethod
    def from_environment(cls) -> "Settings":
        root = Path.cwd()
        data_dir = Path(_value("DATA_DIR", str(root / "data"))).expanduser()
        model_dir = Path(_value("MODEL_DIR", str(root / "models"))).expanduser()
        db_backend = os.environ.get("MEDIATRANSCRIPT_DB_BACKEND", os.environ.get("DB_BACKEND", "sqlite")).lower()
        db_path = Path(_value("DB_PATH", str(root / "sqlite" / "mediatranscript.db"))).expanduser()
        settings = cls(
            host=_value("HOST", "0.0.0.0"),
            port=_int("PORT", 8000),
            bearer=_value("BEARER", ""),
            model=_value("MODEL", "small"),
            language=_value("LANGUAGE", "auto"),
            subtitle_languages=tuple(
                code.strip().lower().replace("_", "-")
                for code in _value("SUBTITLE_LANGUAGES", "de,en").split(",")
                if code.strip()
            ),
            cookie_browser=_value("COOKIE_BROWSER", "none").strip().lower(),
            cookie_profile=_value("COOKIE_PROFILE").strip(),
            cpu_threads=max(1, _int("CPU_THREADS", 2)),
            compute_type=_value("COMPUTE_TYPE", "int8"),
            workers=max(1, _int("WORKERS", 1)),
            use_subtitles_first=_bool("USE_SUBTITLES_FIRST", True),
            max_duration_seconds=max(1, _int("MAX_DURATION_SECONDS", 14400)),
            max_download_bytes=max(1, _int("MAX_DOWNLOAD_BYTES", 1024 * 1024 * 1024)),
            job_timeout_seconds=max(1, _int("JOB_TIMEOUT_SECONDS", 43200)),
            retention_days=max(0, _int("RETENTION_DAYS", 30)),
            data_dir=data_dir,
            model_dir=model_dir,
            db_backend=db_backend,
            db_path=db_path,
            auto_backend=_value("AUTO_BACKEND", "whisper").strip().lower(),
            azure_key=os.getenv("MAI_TRANSCRIBE_API_KEY", "").strip(),
            azure_region=os.getenv("MAI_TRANSCRIBE_REGION", "northeurope").strip(),
            azure_model=os.getenv("MAI_TRANSCRIBE_MODEL", "MAI-Transcribe-2"),
            azure_version=os.getenv("MAI_TRANSCRIBE_API_VERSION", "2025-10-15"),
            azure_max_bytes=int(os.getenv("MAI_TRANSCRIBE_MAX_FILE_SIZE", "26214400")),
            log_level=_value("LOG_LEVEL", "INFO").upper(),
        )
        backends = [item.strip() for item in settings.auto_backend.split(",")]
        if len(set(backends)) != len(backends) or any(item not in {"azure", "whisper"} for item in backends):
            raise ValueError("MEDIATRANSCRIPT_AUTO_BACKEND must list distinct azure or whisper backends")
        if settings.cookie_browser not in {"none", "librewolf", "chromium"}:
            raise ValueError("MEDIATRANSCRIPT_COOKIE_BROWSER must be none, librewolf, or chromium")
        if settings.cookie_browser != "none" and not Path(settings.cookie_profile).is_absolute():
            raise ValueError("MEDIATRANSCRIPT_COOKIE_PROFILE must be an absolute browser profile path")
        if settings.port < 1 or settings.port > 65535:
            raise ValueError("MEDIATRANSCRIPT_PORT must be between 1 and 65535")
        if settings.workers > 2:
            raise ValueError("MEDIATRANSCRIPT_WORKERS must be 1 or 2 on the Oracle target")
        if settings.db_backend != "sqlite":
            raise ValueError("Only SQLite is implemented in the first mediatranscript release")
        for path in (settings.data_dir, settings.model_dir, settings.db_path.parent):
            path.mkdir(parents=True, exist_ok=True)
        return settings

    def validate_bearer(self) -> None:
        if len(self.bearer) < 32 or any(char.isspace() for char in self.bearer) or self.bearer.startswith("example:"):
            raise ValueError("MEDIATRANSCRIPT_BEARER must contain at least 32 non-whitespace characters")
