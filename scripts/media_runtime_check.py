"""Execute inside the runner's image using MediaTranscript's Python."""
import io
import sys
import wave

import ctranslate2
from faster_whisper.audio import decode_audio
import yt_dlp

assert sys.version_info[:2] == (3, 12)
assert "int8" in ctranslate2.get_supported_compute_types("cpu")
audio = io.BytesIO()
with wave.open(audio, "wb") as output:
    output.setnchannels(1)
    output.setsampwidth(2)
    output.setframerate(16000)
    output.writeframes(b"\x00\x00" * 16000)
audio.seek(0)
decoded = decode_audio(audio)
assert len(decoded) == 16000 and decoded.dtype.name == "float32"
print("Media native runtime: Python 3.12, int8 CPU and real WAV decoding verified")
