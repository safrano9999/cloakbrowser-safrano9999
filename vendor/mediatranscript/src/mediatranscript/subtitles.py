from __future__ import annotations

import html
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Segment:
    start: float
    end: float
    text: str


_TIMING = re.compile(
    r"(?P<start>\d{1,2}:\d{2}(?::\d{2})?[\.,]\d{3})\s+-->\s+(?P<end>\d{1,2}:\d{2}(?::\d{2})?[\.,]\d{3})"
)
_TAG = re.compile(r"<[^>]+>")


def _seconds(value: str) -> float:
    value = value.replace(",", ".")
    parts = value.split(":")
    if len(parts) == 2:
        minutes, seconds = parts
        return int(minutes) * 60 + float(seconds)
    hours, minutes, seconds = parts
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def parse_subtitle(content: str) -> list[Segment]:
    lines = content.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    segments: list[Segment] = []
    index = 0
    while index < len(lines):
        match = _TIMING.search(lines[index])
        if not match:
            index += 1
            continue
        text_lines: list[str] = []
        index += 1
        while index < len(lines) and lines[index].strip():
            line = lines[index].strip()
            if not line.startswith("NOTE"):
                text_lines.append(line)
            index += 1
        text = html.unescape(_TAG.sub("", " ".join(text_lines))).strip()
        text = re.sub(r"\s+", " ", text)
        if text:
            segments.append(Segment(_seconds(match.group("start")), _seconds(match.group("end")), text))
        index += 1
    return segments


def plain_text(segments: list[Segment]) -> str:
    return "\n".join(segment.text for segment in segments)


def _timestamp(seconds: float, decimal: str = ".") -> str:
    milliseconds = int(round(seconds * 1000))
    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    secs, millis = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}{decimal}{millis:03d}"


def format_segments(segments: list[Segment], output_format: str) -> str | list[dict[str, object]]:
    if output_format == "json":
        return [{"start": item.start, "end": item.end, "text": item.text} for item in segments]
    if output_format == "srt":
        return "\n\n".join(
            f"{index}\n{_timestamp(item.start, ',')} --> {_timestamp(item.end, ',')}\n{item.text}"
            for index, item in enumerate(segments, 1)
        )
    if output_format == "vtt":
        body = "\n\n".join(f"{_timestamp(item.start)} --> {_timestamp(item.end)}\n{item.text}" for item in segments)
        return f"WEBVTT\n\n{body}" if body else "WEBVTT"
    if output_format == "text":
        return plain_text(segments)
    raise ValueError("format must be text, srt, vtt or json")
