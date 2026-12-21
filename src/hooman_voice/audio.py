"""Begrenzte PCM-Aufnahme und lokale Sprachaktivitätserkennung."""

import io
import math
import time
import wave
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from threading import Lock
from typing import Any, Protocol, cast

import numpy as np
import sounddevice as sd
import webrtcvad
from scipy.signal import resample_poly

RATE = 16_000
MAX_SECONDS = 30 * 60
FRAME_BYTES = RATE * 20 // 1000 * 2
# PortAudio delivers blocks every few milliseconds, even in silence.
STALL_SECONDS = 2.0
_PAUSE_FRAMES = 35  # 700 ms without speech separate two passages.
_PASSAGE_FRAMES = 50  # A passage is worth transcribing early from one second of speech.
_WINDOW_FRAMES = 1400  # Whisper hears 30 s at once; longer audio makes it skip or repeat text.
_SPEECH_FRAMES = 10  # 200 ms of speech make a dictation.
_TAIL_FRAMES = 5
_open_streams = 0


class AudioError(RuntimeError):
    pass


@dataclass(frozen=True)
class Recording:
    pcm: bytes | bytearray
    rate: int = RATE
    channels: int = 1

    def normalized(self) -> bytes | bytearray:
        if self.rate == RATE and self.channels == 1:
            return self.pcm
        samples = np.frombuffer(self.pcm, dtype="<i2").astype(np.float32)
        if self.channels > 1:
            samples = samples.reshape(-1, self.channels).mean(axis=1)
        if self.rate != RATE and samples.size:
            divisor = math.gcd(self.rate, RATE)
            samples = resample_poly(samples, RATE // divisor, self.rate // divisor)
        return np.clip(np.rint(samples), -32768, 32767).astype("<i2").tobytes()


class AudioSource(Protocol):
    level: float

    def start(self) -> None: ...
    def health(self) -> None: ...
    def take(self) -> bytes | bytearray: ...
    def at_limit(self) -> bool: ...
    def cut_off(self) -> None: ...
    def stop(self) -> Recording: ...
    def abort(self) -> None: ...


def _refresh_devices() -> None:
    """PortAudio lists devices once; re-read them so later plugged microphones appear."""
    if not _open_streams:
        sd._terminate()
        sd._initialize()


def input_devices() -> list[tuple[str, str]]:
    _refresh_devices()
    devices = cast(list[dict[str, Any]], sd.query_devices())
    apis = cast(list[dict[str, Any]], sd.query_hostapis())
    found: list[tuple[str, str]] = []
    for item in devices:
        if item["max_input_channels"]:
            label = f'{item["name"]} ({apis[item["hostapi"]]["name"]})'
            # PortAudio enumerates in device-index order; persist the human name, not the index.
            found.append((label, label))
    return found


class Microphone:
    def __init__(self, name: str = "", *, clock: Callable[[], float] = time.monotonic) -> None:
        self.name = name
        self._clock = clock
        self._last_block = 0.0
        self._cutoff: float | None = None
        self.level = 0.0
        self.rate = RATE
        self.channels = 1
        self._stream: sd.RawInputStream | None = None
        self._pcm = bytearray()
        self._buffer = Lock()
        self._received = 0
        self._max_bytes = 0
        self._overflow = False

    def start(self) -> None:
        try:
            self._open()
        except AudioError:
            # The device list may predate a newly connected or replaced microphone.
            _refresh_devices()
            self._open()

    def _open(self) -> None:
        global _open_streams
        self._overflow = False
        self._cutoff = None
        self.level = 0.0
        self._received = 0
        self._pcm = bytearray()
        try:
            device: int | None = None
            if self.name:
                devices = cast(list[dict[str, Any]], sd.query_devices())
                apis = cast(list[dict[str, Any]], sd.query_hostapis())
                device = next((index for index, item in enumerate(devices)
                               if item["max_input_channels"] and self.name ==
                               f'{item["name"]} ({apis[item["hostapi"]]["name"]})'), None)
                if device is None:
                    raise AudioError("Das ausgewählte Mikrofon ist nicht verfügbar.")
            try:
                sd.check_input_settings(device=device, channels=1, dtype="int16", samplerate=RATE)
                self.rate, self.channels = RATE, 1
            except sd.PortAudioError:
                info = cast(dict[str, Any], sd.query_devices(device, "input"))
                self.rate = round(info["default_samplerate"])
                self.channels = min(2, info["max_input_channels"])
            self._max_bytes = MAX_SECONDS * self.rate * self.channels * 2
            stream = sd.RawInputStream(device=device, samplerate=self.rate,
                                       channels=self.channels, dtype="int16", callback=self._receive)
            self._stream = stream
            _open_streams += 1
            stream.start()
            self._last_block = self._clock()
        except (sd.PortAudioError, ValueError) as exc:
            self.abort()
            raise AudioError("Mikrofon konnte nicht geöffnet werden.") from exc

    def _receive(self, data: Any, _frames: int, _time: Any, status: Any) -> None:
        with self._buffer:
            if self._cutoff is not None:
                return
            self._last_block = self._clock()
            if status:
                self._overflow = True
                return
            remaining = self._max_bytes - self._received
            if remaining <= 0:
                return
            block = memoryview(data).cast("B")[:remaining]
            self._pcm.extend(block)
            self._received += len(block)
        samples = np.frombuffer(data, dtype="<i2")
        if samples.size:
            self.level = max(abs(int(samples.min())), int(samples.max())) / 32768

    def health(self) -> None:
        if self._overflow:
            raise AudioError("Mikrofonpuffer übergelaufen. Aufnahme verworfen.")
        try:
            active = self._stream is not None and self._stream.active
        except sd.PortAudioError:
            active = False
        # A removed device can leave the stream "active" while its callback has stopped.
        end = self._clock() if self._cutoff is None else self._cutoff
        if not active or end - self._last_block > STALL_SECONDS:
            raise AudioError("Mikrofonverbindung verloren. Aufnahme verworfen.")

    def at_limit(self) -> bool:
        return self._received >= self._max_bytes

    def take(self) -> bytes | bytearray:
        """Hand over what was captured so far; a device needing conversion delivers at stop."""
        if self.rate != RATE or self.channels != 1:
            return b""
        with self._buffer:
            pcm, self._pcm = self._pcm, bytearray()
        return pcm

    def cut_off(self) -> None:
        """Seal the PCM buffer before dispatching potentially slow driver cleanup."""
        with self._buffer:
            if self._cutoff is None:
                self._cutoff = self._clock()

    def _close_stream(self) -> None:
        global _open_streams
        stream, self._stream = self._stream, None
        if stream is None:
            return
        try:
            # Closing an active PortAudio stream aborts pending driver buffers.
            stream.close()
        finally:
            _open_streams -= 1

    def stop(self) -> Recording:
        self.cut_off()
        self.health()
        try:
            self._close_stream()
        except sd.PortAudioError as exc:
            raise AudioError("Mikrofonverbindung verloren. Aufnahme verworfen.") from exc
        pcm, self._pcm = self._pcm, bytearray()
        return Recording(pcm, self.rate, self.channels)

    def abort(self) -> None:
        try:
            self._close_stream()
        except sd.PortAudioError:
            pass
        self._pcm = bytearray()


class Segmenter:
    """Cut 16-kHz mono speech into passages at pauses, so work can start while recording."""

    def __init__(self) -> None:
        self._vad = webrtcvad.Vad(2)
        self._pcm = bytearray()
        self._speech = bytearray()  # One flag per complete 20-ms frame of the buffered audio.
        self.voiced = 0

    def push(self, pcm: bytes | bytearray) -> None:
        self._pcm += pcm
        for start in range(len(self._speech) * FRAME_BYTES, len(self._pcm) - FRAME_BYTES + 1, FRAME_BYTES):
            speech = self._vad.is_speech(bytes(self._pcm[start:start + FRAME_BYTES]), RATE)
            self._speech.append(speech)
            self.voiced += speech

    @property
    def quiet(self) -> bool:
        return self._speech.count(1) < _TAIL_FRAMES

    def passages(self, final: bool = False) -> Iterator[bytes]:
        """Yield the audio up to the latest pause; with `final`, everything that is left."""
        quiet = bytes(_PAUSE_FRAMES)
        while self._pcm:
            # Prefer the last pause that keeps the passage within one Whisper window.
            pause = self._speech.rfind(quiet, 0, _WINDOW_FRAMES)
            if pause < 0:
                pause = self._speech.find(quiet)
            last = final and (pause < 0 or len(self._speech) <= _WINDOW_FRAMES)
            if last:
                frames, size = len(self._speech), len(self._pcm)
            elif pause < 0:
                return
            else:
                frames = pause + _PAUSE_FRAMES // 2
                size = frames * FRAME_BYTES
            voiced = self._speech.count(1, 0, frames)
            if last:
                wanted = voiced >= _TAIL_FRAMES and self.voiced >= _SPEECH_FRAMES
            elif _TAIL_FRAMES <= voiced < _PASSAGE_FRAMES and not final:
                return  # Too little to be worth a pass of its own: wait for more speech.
            else:
                wanted = voiced >= _TAIL_FRAMES
            passage = bytes(self._pcm[:size]) if wanted else None
            del self._pcm[:size], self._speech[:frames]
            if passage is not None:
                yield passage


def has_speech(pcm: bytes | bytearray) -> bool:
    segmenter = Segmenter()
    segmenter.push(pcm)
    return segmenter.voiced >= _SPEECH_FRAMES


def wav_bytes(pcm: bytes | bytearray) -> bytes:
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        wav.writeframes(pcm)
    return output.getvalue()


class WavSource:
    """Deterministic RAM audio input for the end-to-end Windows smoke."""

    level = 0.0

    def __init__(self, wav: bytes) -> None:
        with wave.open(io.BytesIO(wav), "rb") as source:
            if source.getsampwidth() != 2 or source.getnframes() > MAX_SECONDS * source.getframerate():
                raise AudioError("Test-WAV muss PCM16 und höchstens 30 Minuten lang sein.")
            self._recording = Recording(source.readframes(source.getnframes()),
                                        source.getframerate(), source.getnchannels())

    def start(self) -> None:
        self.level = 0.5

    def health(self) -> None:
        pass

    def take(self) -> bytes:
        return b""

    def at_limit(self) -> bool:
        return False

    def cut_off(self) -> None:
        self.level = 0.0

    def stop(self) -> Recording:
        self.cut_off()
        return self._recording

    def abort(self) -> None:
        self.cut_off()
