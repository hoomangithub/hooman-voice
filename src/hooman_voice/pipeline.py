"""Ein Diktat zurzeit; nur der GUI-Thread verändert den sichtbaren Zustand."""

import re
import time
from collections.abc import Callable
from concurrent.futures import CancelledError, ThreadPoolExecutor
from dataclasses import dataclass, field
from enum import StrEnum
from queue import SimpleQueue
from threading import Event, Thread
from typing import Protocol

from PySide6.QtCore import QObject, QTimer, Signal, Slot

from .audio import MAX_SECONDS, AudioError, AudioSource, Recording, Segmenter, wav_bytes
from .runtime import InferenceError

NO_SPEECH = "Keine Sprache erkannt"
UNREVISED = "Nicht überarbeitet – Rohtext kann kopiert werden."
_CONTEXT_CHARS = 200
_SENTENCE_START = re.compile(r"[.!?…]+[\"'”’»“›)\]]*\s+(?=[\"„»›(]?[A-ZÄÖÜ])")
_ABBREVIATIONS = frozenset({
    "z.b", "u.a", "d.h", "o.ä", "bzw", "evtl", "ggf", "inkl", "zzgl", "vgl", "prof", "str", "tel",
    "abs", "art", "mio", "mrd",
})


class State(StrEnum):
    SETUP = "setup"
    LOADING = "loading"
    READY = "ready"
    RECORDING = "recording"
    STOPPING = "stopping"
    TRANSCRIBING = "transcribing"
    REWRITING = "rewriting"
    ERROR = "error"


_WORKING = {
    State.TRANSCRIBING: "Sprache wird erkannt …",
    State.REWRITING: "Text wird überarbeitet …",
}


class Inference(Protocol):
    def transcribe(self, wav: bytes, *, cancel: Event | None = None, prompt: str = "") -> str: ...
    def rewrite(self, text: str, *, cancel: Event | None = None) -> str: ...
    def cancel_current(self, cancel: Event) -> None: ...


@dataclass(slots=True)
class _Job:
    identifier: int
    audio: SimpleQueue[tuple[bytes | bytearray | Recording, bool]] = field(default_factory=SimpleQueue)
    cancel: Event = field(default_factory=Event)


def _join(text: str, more: str) -> str:
    # Whisper closes every passage with a period, also where the speaker only paused.
    if text.endswith(".") and not text.endswith("..") and more[:1].islower():
        text = text[:-1]
    return f"{text} {more}" if text else more


def _complete_sentences(text: str) -> tuple[str, str]:
    """Split off the last sentence: the next passage may still continue it."""
    cut = 0
    for match in _SENTENCE_START.finditer(text):
        if match[0][0] == "." and match[0][1:2] != ".":
            words = text[:match.start()].split()
            word = words[-1] if words else ""
            # "14. März", "Dr. Weber" and "z.B. Montag" do not end a sentence.
            if len(word) <= 2 or word[-1].isdigit() or word.casefold() in _ABBREVIATIONS:
                continue
        cut = match.end()
    return text[:cut].rstrip(), text[cut:]


def _revise(engine: Inference, text: str, cancel: Event) -> str:
    result = engine.rewrite(text, cancel=cancel).strip()
    if not result:
        raise RuntimeError("Überarbeitung lieferte keinen Text.")
    return result


class Pipeline(QObject):
    changed = Signal(str, str)
    notice = Signal(str)
    meter = Signal(float, float)
    completed = Signal(str, str, object)
    raw_only = Signal(str)
    available = Signal()
    _stopped = Signal(int, object)
    _stage = Signal(int, str)
    _done = Signal(int, str, str, str)

    def __init__(self, source: Callable[[], AudioSource],
                 target: Callable[[bool], object], *, clock: Callable[[], float] = time.monotonic) -> None:
        super().__init__()
        self.state = State.SETUP
        self.engine: Inference | None = None
        self._source_factory = source
        self._capture_target = target
        self._clock = clock
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="Diktat")
        self._source: AudioSource | None = None
        self._stopping: Thread | None = None
        self._target: object = None
        self._started = 0.0
        self._id = 0
        self._busy = False
        self._job: _Job | None = None
        self._working = State.TRANSCRIBING
        self._closed = False
        self._timer = QTimer(self, interval=50)
        self._timer.timeout.connect(self.tick)
        self._stopped.connect(self._on_stopped)
        self._stage.connect(self._on_stage)
        self._done.connect(self._on_done)

    @property
    def occupied(self) -> bool:
        return self._busy or self._stopping is not None

    def _transition(self, state: State, status: str) -> None:
        self.state = state
        self.changed.emit(state, status)

    def setup(self) -> None:
        self.engine = None
        self._transition(State.SETUP, "Modelle einrichten")

    def loading(self) -> None:
        self.engine = None
        self._transition(State.LOADING, "Modelle werden geladen …")

    def ready(self, engine: Inference) -> None:
        self.engine = engine
        self._transition(State.READY, "Bereit")

    def fail(self, status: str) -> None:
        self._transition(State.ERROR, status)

    def toggle(self, from_button: bool = False) -> None:
        if self._closed:
            return
        if self.state == State.RECORDING:
            self._stop()
        elif not self.occupied and self.engine is not None and self.state in (State.READY, State.ERROR):
            self._start(from_button)
        elif self.state != State.STOPPING:
            self.notice.emit("Bitte warten – Diktat ist noch nicht verfügbar.")

    def _start(self, from_button: bool) -> None:
        assert self.engine is not None
        self._id += 1
        self._target = self._capture_target(from_button)
        try:
            self._source = self._source_factory()
            self._source.start()
        except AudioError as exc:
            self._release()
            self.fail(str(exc))
            return
        # Recognition and revision begin with the first pause, not only after the last word.
        self._job = _Job(self._id)
        self._busy = True
        self._working = State.TRANSCRIBING
        self._worker.submit(self._process, self._job, self.engine)
        self._started = self._clock()
        self._transition(State.RECORDING, "Aufnahme läuft")
        self._timer.start()

    @Slot()
    def tick(self) -> None:
        source, job = self._source, self._job
        if source is None or job is None:
            return
        try:
            source.health()
            if pcm := source.take():
                job.audio.put((pcm, False))
            elapsed = min(MAX_SECONDS, self._clock() - self._started)
            self.meter.emit(elapsed, source.level)
            if source.at_limit() or elapsed >= MAX_SECONDS:
                self._stop()
        except AudioError as exc:
            self._release()
            self.fail(str(exc))

    def _release(self) -> None:
        """Drop the microphone and whatever the current dictation has produced so far."""
        self._timer.stop()
        if self._source is not None:
            self._source.abort()
            self._source = None
        job, self._job = self._job, None
        if job is not None:
            self._id += 1
            if self.engine is not None:
                self.engine.cancel_current(job.cancel)
            job.cancel.set()
            job.audio.put((b"", True))
        self._target = None
        self.meter.emit(0, 0)

    def _stop(self) -> None:
        self._timer.stop()
        source, self._source = self._source, None
        assert source is not None and self._job is not None
        source.cut_off()
        identifier = self._job.identifier

        def finish_capture() -> None:
            try:
                recording = source.stop()
            except AudioError as exc:
                source.abort()
                self._stopped.emit(identifier, str(exc))
            else:
                self._stopped.emit(identifier, recording)

        # A native audio driver can block while the input stream is being closed.
        self._stopping = Thread(target=finish_capture, name="Aufnahme beenden")
        self.meter.emit(0, 0)
        self._transition(State.STOPPING, "Aufnahme gestoppt")
        self._stopping.start()

    @Slot(int, object)
    def _on_stopped(self, identifier: int, result: Recording | str) -> None:
        self._stopping = None
        if self._closed:
            return
        if self._job is None or identifier != self._id:
            self.available.emit()
            return
        if isinstance(result, str):
            self._release()
            self.fail(result)
            return
        self._job.audio.put((result, True))
        self._transition(self._working, _WORKING[self._working])

    def _process(self, job: _Job, engine: Inference) -> None:
        try:
            raw, result, status = self._dictate(job, engine)
        except CancelledError:
            raw = result = status = ""
        except Exception as exc:
            # Only our own messages are shown: others might include HTTP URLs or dictated content.
            raw = result = ""
            status = "Spracherkennung fehlgeschlagen. Kein Text eingefügt."
            if isinstance(exc, InferenceError):
                status = f"{exc} Kein Text eingefügt."
        self._done.emit(job.identifier, raw, result, status)

    def _dictate(self, job: _Job, engine: Inference) -> tuple[str, str, str]:
        segmenter = Segmenter()
        raw: list[str] = []
        revised: list[str] = []
        pending = ""  # Transcribed, but not yet part of `revised`.
        guess = ("", "")  # A revision made while the speaker was silent, and its source text.
        final = failed = ended = False

        def absorb(wait: bool) -> None:
            nonlocal final
            items = [job.audio.get()] if wait else []
            while not job.audio.empty():
                items.append(job.audio.get())
            if job.cancel.is_set():
                raise CancelledError()
            for pcm, last in items:
                segmenter.push(pcm.normalized() if isinstance(pcm, Recording) else pcm)
                final = final or last

        while not ended:
            absorb(wait=not final)
            ended = final
            for passage in segmenter.passages(ended):
                self._stage.emit(job.identifier, State.TRANSCRIBING)
                context = " ".join(raw)[-_CONTEXT_CHARS:]
                text = engine.transcribe(wav_bytes(passage), cancel=job.cancel, prompt=context).strip()
                if job.cancel.is_set():
                    raise CancelledError()
                if text:
                    raw.append(text)
                    pending = _join(pending, text)
            if failed or not pending:
                continue
            done, rest = (pending, "") if ended else _complete_sentences(pending)
            try:
                if done:
                    if done != guess[0]:
                        self._stage.emit(job.identifier, State.REWRITING)
                        guess = (done, _revise(engine, done, job.cancel))
                    revised.append(guess[1])
                    pending = rest
                if pending and not ended:
                    absorb(wait=False)
                    if not final and segmenter.quiet and pending != guess[0]:
                        # Nothing else to do: if no more speech follows, this already is the end.
                        self._stage.emit(job.identifier, State.REWRITING)
                        guess = (pending, _revise(engine, pending, job.cancel))
            except CancelledError:
                raise
            except Exception:
                failed = True  # Keep transcribing: the complete raw text stays available.
        if job.cancel.is_set():
            raise CancelledError()
        text = " ".join(raw)
        if not text:
            return "", "", NO_SPEECH
        if failed:
            return text, "", UNREVISED
        return text, " ".join(revised), ""

    @Slot(int, str)
    def _on_stage(self, identifier: int, state: str) -> None:
        if identifier != self._id or self._closed:
            return
        self._working = State(state)
        if self.state in _WORKING and self.state != self._working:
            self._transition(self._working, _WORKING[self._working])

    @Slot(int, str, str, str)
    def _on_done(self, identifier: int, raw: str, result: str, status: str) -> None:
        self._busy = False
        if self._closed:
            return
        if identifier != self._id:
            self.available.emit()
            return
        self._job = None
        target = self._target
        self._release()  # Recognition can fail while the microphone is still open.
        if result:
            self._transition(State.READY, "Text fertig")
            self.completed.emit(raw, result, target)
        elif raw:
            self.fail(status)
            self.raw_only.emit(raw)
        elif status == NO_SPEECH:
            self._transition(State.READY, status)
        else:
            self.fail(status)
        self.available.emit()

    @Slot()
    def cancel(self) -> None:
        if self._job is None:
            return
        self._release()
        self._transition(State.READY, "Diktat abgebrochen")

    def close(self) -> None:
        self._closed = True
        self._release()
        self._worker.shutdown(wait=False, cancel_futures=True)

    def wait_closed(self) -> None:
        if self._stopping is not None:
            self._stopping.join()
        self._worker.shutdown(wait=True, cancel_futures=True)
