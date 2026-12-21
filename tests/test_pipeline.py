import io
import struct
import threading
import wave
from typing import Any

import httpx
import pytest

from hooman_voice.audio import (
    FRAME_BYTES,
    MAX_SECONDS,
    AudioError,
    Recording,
    Segmenter,
    has_speech,
    wav_bytes,
)
from hooman_voice.pipeline import Pipeline, State, _complete_sentences

VOICED = b"\x01" + b"\0" * (FRAME_BYTES - 1)
SILENT = b"\0" * FRAME_BYTES


class Source:
    level = 0.5
    lost = False
    limited = False

    def start(self) -> None:
        pass

    def __init__(self) -> None:
        self.pcm = VOICED * 20
        self.chunks: list[bytes] = []

    def health(self) -> None:
        if self.lost:
            raise AudioError("Mikrofonverbindung verloren")

    def take(self) -> bytes:
        return self.chunks.pop(0) if self.chunks else b""

    def at_limit(self) -> bool:
        return self.limited

    def cut_off(self) -> None:
        self.level = 0.0

    def stop(self) -> Recording:
        self.health()
        return Recording(self.pcm)

    def abort(self) -> None:
        pass


class Engine:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.text = "äh ich war da"
        self.texts: list[str] = []
        self.prompts: list[str] = []
        self.rewrites: list[str] = []
        self.result = "Ich war da."
        self.failure: Exception | None = None
        self.release = threading.Event()
        self.release.set()

    def transcribe(self, wav: bytes, *, cancel: threading.Event | None = None, prompt: str = "") -> str:
        assert wav.startswith(b"RIFF")
        self.calls.append("stt")
        self.prompts.append(prompt)
        if not self.release.wait(3):
            raise TimeoutError
        return self.texts.pop(0) if self.texts else self.text

    def cancel_current(self, cancel: threading.Event) -> None:
        cancel.set()

    def rewrite(self, text: str, *, cancel: threading.Event | None = None) -> str:
        self.calls.append("rewrite")
        self.rewrites.append(text)
        if self.failure:
            raise self.failure
        return self.result or text.upper()


@pytest.fixture
def rig(qtbot: Any, monkeypatch: pytest.MonkeyPatch):
    now = [100.0]
    source, engine = Source(), Engine()
    end: list[tuple[str, str, object]] = []
    raw_only: list[str] = []
    states: list[tuple[str, str]] = []
    pipeline = Pipeline(lambda: source, lambda button: "button target" if button else "external target",
                        clock=lambda: now[0])
    pipeline.completed.connect(lambda raw, text, target: end.append((raw, text, target)))
    pipeline.raw_only.connect(raw_only.append)
    pipeline.changed.connect(lambda state, status: states.append((state, status)))

    class Vad:
        def __init__(self, _mode: int) -> None:
            pass

        def is_speech(self, frame: bytes, _rate: int) -> bool:
            return bool(frame[0])

    monkeypatch.setattr("hooman_voice.audio.webrtcvad.Vad", Vad)
    pipeline.ready(engine)
    try:
        yield pipeline, source, engine, now, end, raw_only, states
    finally:
        engine.release.set()
        pipeline.close()
        pipeline.wait_closed()


def test_loading_start_stop_and_processing_presses(qtbot: Any, rig: Any) -> None:
    p, _, engine, _, end, _, states = rig
    p.loading()
    p.toggle()
    assert p.state == State.LOADING
    p.ready(engine)
    engine.release.clear()
    p.toggle()
    assert p.state == State.RECORDING
    p.toggle()
    for _ in range(4):
        p.toggle()
    assert p.state == State.STOPPING
    qtbot.waitUntil(lambda: p.state == State.TRANSCRIBING)
    engine.release.set()
    qtbot.waitUntil(lambda: bool(end))
    assert end == [(engine.text, engine.result, "external target")]
    assert engine.calls == ["stt", "rewrite"]
    assert [state for state, _ in states][-5:] == [
        State.RECORDING, State.STOPPING, State.TRANSCRIBING, State.REWRITING, State.READY,
    ]


def test_stop_processes_audio_after_a_slow_driver_closes(
    qtbot: Any, rig: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    p, source, engine, _, end, _, _ = rig
    release = threading.Event()
    closing = threading.Event()
    original_stop = source.stop

    def slow_stop() -> Recording:
        closing.set()
        if not release.wait(3):
            raise AudioError("Mikrofon konnte nicht rechtzeitig geschlossen werden")
        return original_stop()

    monkeypatch.setattr(source, "stop", slow_stop)
    try:
        p.toggle(True)
        p.toggle(True)
        qtbot.waitUntil(closing.is_set)
        assert p.state == State.STOPPING and source.level == 0 and not end
    finally:
        release.set()
    qtbot.waitUntil(lambda: bool(end))
    assert end == [(engine.text, engine.result, "button target")]


def test_cancel_ignores_in_flight_job_without_queueing(qtbot: Any, rig: Any) -> None:
    p, _, engine, _, end, _, _ = rig
    engine.release.clear()
    p.toggle()
    p.toggle()
    qtbot.waitUntil(lambda: engine.calls == ["stt"])
    p.cancel()
    p.toggle()
    assert p.state == State.READY and p.occupied
    engine.release.set()
    qtbot.waitUntil(lambda: not p.occupied)
    assert not end and engine.calls == ["stt"]
    p.toggle(True)
    p.toggle()
    qtbot.waitUntil(lambda: bool(end))
    assert end == [(engine.text, engine.result, "button target")]


def test_cancel_recording_without_inference(qtbot: Any, rig: Any) -> None:
    p, _, engine, _, end, _, _ = rig
    p.toggle()
    p.cancel()
    assert p.state == State.READY
    qtbot.waitUntil(lambda: not p.occupied)
    assert not engine.calls and not end


@pytest.mark.parametrize("reason", ["stille", "leeres transkript"])
def test_no_speech_does_not_emit_result(qtbot: Any, rig: Any, monkeypatch: pytest.MonkeyPatch,
                                       reason: str) -> None:
    p, source, engine, _, end, raw, states = rig
    if reason == "stille":
        source.pcm = VOICED * 9 + SILENT * 300
    else:
        engine.text = "  "
    p.toggle()
    p.toggle()
    qtbot.waitUntil(lambda: not p.occupied)
    assert states[-1] == (State.READY, "Keine Sprache erkannt") and not end and not raw
    assert engine.calls == ([] if reason == "stille" else ["stt"])


def test_microphone_loss_drops_recording(qtbot: Any, rig: Any) -> None:
    p, source, engine, _, end, _, states = rig
    source.chunks = [VOICED * 60 + SILENT * 40]
    p.toggle()
    p.tick()
    qtbot.waitUntil(lambda: engine.calls == ["stt", "rewrite"])
    source.lost = True
    p.tick()
    assert states[-1] == (State.ERROR, "Mikrofonverbindung verloren")
    qtbot.waitUntil(lambda: not p.occupied)
    assert not end and states[-1][0] == State.ERROR


def test_work_starts_at_pauses_and_only_the_end_remains_after_stop(qtbot: Any, rig: Any) -> None:
    p, source, engine, _, end, _, _ = rig
    engine.result = ""
    engine.texts = ["Erster Satz. Zweiter Satz beginnt.", "und endet am 14. März hier."]
    source.pcm = b""
    source.chunks = [VOICED * 60 + SILENT * 40]
    p.toggle()
    p.tick()
    # The first sentence is final; the second may continue and is only revised provisionally.
    qtbot.waitUntil(lambda: engine.rewrites == ["Erster Satz.", "Zweiter Satz beginnt."])
    assert p.state == State.RECORDING
    source.chunks = [VOICED * 60 + SILENT * 40]
    p.tick()
    whole = "Zweiter Satz beginnt und endet am 14. März hier."
    qtbot.waitUntil(lambda: engine.rewrites[2:] == [whole])
    p.toggle()
    qtbot.waitUntil(lambda: bool(end))
    assert end == [("Erster Satz. Zweiter Satz beginnt. und endet am 14. März hier.",
                    f"ERSTER SATZ. {whole.upper()}", "external target")]
    assert engine.prompts == ["", "Erster Satz. Zweiter Satz beginnt."]
    assert engine.calls.count("stt") == 2 and len(engine.rewrites) == 3


def test_sentences_are_not_cut_at_dates_titles_or_their_possible_continuation() -> None:
    text = "Wir treffen uns am 14. März mit Dr. Weber, z.B. Montag. Passt das? Ich melde mich."
    assert _complete_sentences(text) == (
        "Wir treffen uns am 14. März mit Dr. Weber, z.B. Montag. Passt das?", "Ich melde mich."
    )
    assert _complete_sentences("Nur ein Satz.") == ("", "Nur ein Satz.")


@pytest.mark.parametrize("cap", ["time", "buffer"])
def test_limit_stops_and_processes(qtbot: Any, rig: Any, cap: str) -> None:
    p, source, engine, now, end, _, _ = rig
    p.toggle()
    if cap == "time":
        now[0] += MAX_SECONDS
    else:
        source.limited = True
    p.tick()
    qtbot.waitUntil(lambda: bool(end))
    assert end == [(engine.text, engine.result, "external target")]


def test_rewrite_timeout_leaves_only_manual_raw_copy(qtbot: Any, rig: Any) -> None:
    p, _, engine, _, end, raw, states = rig
    engine.failure = httpx.ReadTimeout("internal URL must not be visible")
    p.toggle()
    p.toggle()
    qtbot.waitUntil(lambda: bool(raw))
    assert raw == [engine.text] and not end
    assert states[-1] == (State.ERROR, "Nicht überarbeitet – Rohtext kann kopiert werden.")
    engine.failure = None
    p.toggle()  # The hotkey must keep working after a failed dictation.
    assert p.state == State.RECORDING


def test_silent_microphone_stall_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    from hooman_voice import audio

    class Stream:
        active = True

        def __init__(self, **_options: Any) -> None:
            pass

        def start(self) -> None:
            pass

        def close(self) -> None:
            pass

    now = [10.0]
    monkeypatch.setattr(audio.sd, "check_input_settings", lambda **_options: None)
    monkeypatch.setattr(audio.sd, "RawInputStream", Stream)
    microphone = audio.Microphone(clock=lambda: now[0])
    microphone.start()
    now[0] += audio.STALL_SECONDS
    microphone.health()
    microphone._receive(bytes(FRAME_BYTES), 320, None, None)
    now[0] += audio.STALL_SECONDS
    microphone.cut_off()
    now[0] += audio.STALL_SECONDS + 1
    microphone._receive(VOICED, 320, None, None)
    microphone._receive(VOICED, 320, None, True)
    assert microphone.stop().pcm == bytes(FRAME_BYTES)

    microphone.start()
    now[0] += audio.STALL_SECONDS + 0.1
    with pytest.raises(AudioError, match="verloren"):
        microphone.stop()
    microphone.abort()


@pytest.mark.parametrize(("voiced", "expected"), [(9, False), (10, True)])
def test_vad_requires_two_hundred_ms_not_just_elapsed_time(monkeypatch: pytest.MonkeyPatch,
                                                            voiced: int, expected: bool) -> None:
    class Vad:
        def __init__(self, mode: int) -> None:
            assert mode == 2

        def is_speech(self, frame: bytes, rate: int) -> bool:
            assert len(frame) == FRAME_BYTES and rate == 16_000
            return bool(frame[0])

    monkeypatch.setattr("hooman_voice.audio.webrtcvad.Vad", Vad)
    pcm = ((b"\x01" + b"\0" * (FRAME_BYTES - 1)) + b"\0" * FRAME_BYTES) * voiced
    assert has_speech(pcm + b"\x01" * (FRAME_BYTES - 1)) == expected


def test_passages_end_at_pauses_and_fit_one_recognition_window(monkeypatch: pytest.MonkeyPatch) -> None:
    class Vad:
        def __init__(self, _mode: int) -> None:
            pass

        def is_speech(self, frame: bytes, _rate: int) -> bool:
            return bool(frame[0])

    monkeypatch.setattr("hooman_voice.audio.webrtcvad.Vad", Vad)
    live = Segmenter()
    live.push(VOICED * 20 + SILENT * 40)
    assert not list(live.passages())  # Less than a second of speech waits for more.
    live.push(VOICED * 40 + SILENT * 40 + VOICED * 30)
    (passage,) = live.passages()
    assert passage.count(b"\x01") == 60 and not live.quiet
    assert [part.count(b"\x01") for part in live.passages(final=True)] == [30]

    recorded = (VOICED * 500 + SILENT * 40) * 4  # 43 s delivered at once, as from a file.
    whole = Segmenter()
    whole.push(recorded)
    parts = list(whole.passages(final=True))
    assert b"".join(parts) == recorded and len(parts) == 2
    assert all(len(part) <= 28 * 32_000 and part.endswith(SILENT * 17) for part in parts)


def test_native_stereo_is_averaged_and_resampled_to_whisper_wav() -> None:
    recording = Recording(struct.pack("<hh", 1000, -1000) * 480, 48_000, 2)
    with wave.open(io.BytesIO(wav_bytes(recording.normalized())), "rb") as wav:
        assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate(), wav.getnframes()) == (1, 2, 16_000, 160)
        assert wav.readframes(160) == bytes(320)
