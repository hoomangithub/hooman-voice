from __future__ import annotations

import io
import wave
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .runtime import _LocalHttp

# A 30-minute 16-kHz mono PCM16 recording, including room for the WAV header.
_MAX_WAV_BYTES = 30 * 60 * 16_000 * 2 + 65_536


class TranscriptionError(RuntimeError):
    """The audio could not be transcribed."""


def transcribe(http: _LocalHttp, wav: bytes, *, prompt: str = "", timeout: float = 3600) -> str:
    """Transcribe one passage; `prompt` is the preceding transcript, for a consistent continuation."""
    if len(wav) > _MAX_WAV_BYTES:
        raise TranscriptionError("Die Aufnahme überschreitet das 30-Minuten-Limit.")
    fields = {
        "file": ("audio.wav", wav, "audio/wav"),
        "response_format": (None, "json"),
        "language": (None, "de"),
        "temperature": (None, "0.0"),
    }
    if prompt:
        fields["prompt"] = (None, prompt)
    result = http.request("POST", "/inference", timeout=timeout, files=fields)
    text = result.get("text")
    if not isinstance(text, str):
        raise TranscriptionError("Die Spracherkennung hat keine gültige Textantwort geliefert.")
    return text.strip()


def warmup(http: _LocalHttp) -> None:
    # Longer than Whisper's 100-ms minimum so that this exercises the encoder.
    with io.BytesIO() as buffer:
        with wave.open(buffer, "wb") as audio:
            audio.setparams((1, 2, 16_000, 0, "NONE", "not compressed"))
            audio.writeframes(bytes(32_000))
        transcribe(http, buffer.getvalue(), timeout=120)
