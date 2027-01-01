"""Submit an audio track to the Azure Speech fast transcription endpoint."""
import http.client
import json
import re
import uuid
from pathlib import Path
from urllib.parse import urlencode

from .config import Settings
from .subtitles import Segment


def transcribe(audio: Path, settings: Settings, model: str, language: str, timeout: float) -> tuple[list[Segment], str]:
    if not settings.azure_key or not re.fullmatch(r"[a-z0-9]+", settings.azure_region):
        raise ValueError("Configure the Azure Speech resource key and region")
    if audio.stat().st_size > settings.azure_max_bytes:
        raise ValueError("Encoded audio exceeds MAI_TRANSCRIBE_MAX_FILE_SIZE")
    definition = {}
    if model != "standard":
        definition["enhancedMode"] = {"enabled": True, "model": model, "modelOptions": {"timestamps": "segment"}}
    if language.lower() != "auto":
        locale = language.replace("_", "-")
        if model == "standard":
            if locale.lower() == "de":
                locale = "de-DE"
            definition["locales"] = [locale]
        else:
            definition["locales"] = [locale.lower().split("-")[0]]
    boundary = uuid.uuid4().hex
    header = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="definition"\r\n'
        f'Content-Type: application/json\r\n\r\n{json.dumps(definition)}\r\n'
        f'--{boundary}\r\nContent-Disposition: form-data; name="audio"; filename="track.mp3"\r\n'
        'Content-Type: audio/mpeg\r\n\r\n'
    ).encode()
    body = header + audio.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
    query = urlencode({"api-version": settings.azure_version})
    client = http.client.HTTPSConnection(f"{settings.azure_region}.api.cognitive.microsoft.com", timeout=timeout)
    try:
        client.request("POST", f"/speechtotext/transcriptions:transcribe?{query}", body, {
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Ocp-Apim-Subscription-Key": settings.azure_key,
        })
        response = client.getresponse()
        if response.status != 200:
            raise RuntimeError(f"Azure Speech returned HTTP {response.status}")
        payload = json.load(response)
    finally:
        client.close()
    segments = []
    detected = language
    for phrase in payload.get("phrases", []):
        text = phrase.get("text", "").strip()
        if text:
            start = phrase["offsetMilliseconds"] / 1000
            segments.append(Segment(start, start + phrase["durationMilliseconds"] / 1000, text))
            if detected == "auto":
                detected = phrase.get("locale") or "auto"
    if not segments:
        raise ValueError("Azure Speech returned no timestamped speech")
    return segments, detected
