"""Ein echter Modelllauf mit Windows-TTS und überprüfbaren deutschen Fakten."""

import argparse
import os
import re
import subprocess
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event

from hooman_voice.audio import WavSource, has_speech, wav_bytes
from hooman_voice.config import program_dir
from hooman_voice.hardware import choose_execution, detect_hardware
from hooman_voice.models import ModelStore
from hooman_voice.runtime import RuntimeManager

TTS = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
$speech = New-Object System.Speech.Synthesis.SpeechSynthesizer
try {
    $speech.SelectVoice('Microsoft Hedda Desktop')
    $format = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(
        16000, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen,
        [System.Speech.AudioFormat.AudioChannel]::Mono)
    $speech.SetOutputToWaveFile($env:HOOMAN_TEST_WAV, $format)
    $speech.Speak('Ich komme morgen nicht.')
    $speech.SetOutputToNull()
} finally {
    $speech.Dispose()
}
"""


def synthesize(path: Path) -> None:
    subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", TTS],
                   env={**os.environ, "HOOMAN_TEST_WAV": str(path)}, check=True, timeout=20)


def require_words(text: str, *words: str) -> None:
    missing = set(words) - set(re.findall(r"\b\w+\b", text.casefold()))
    if missing:
        raise AssertionError(f"Fehlende Fakten: {', '.join(sorted(missing))}: {text}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", choices=("auto", "cpu"), required=True)
    device = parser.parse_args().device
    root = program_dir()
    store = ModelStore(root)
    if not store.ready():
        raise SystemExit(f"Zuerst beide gepinnten Modelle einrichten: {store.directory}")
    models = store.ensure(Event(), lambda _name, _received, _total: None)
    with TemporaryDirectory(prefix="HoomanVoice-TTS-") as temporary:
        wav = Path(temporary) / "hed da.wav"
        synthesize(wav)
        pcm = WavSource(wav.read_bytes()).stop().normalized()
    if not has_speech(pcm):
        raise AssertionError("Lokale TTS-WAV enthält keine erkannte Sprache.")
    info = detect_hardware(root)
    plan = choose_execution(info, device)
    print(plan.reason, flush=True)
    runtime = RuntimeManager(root, models, info, plan, print)
    try:
        start = time.perf_counter()
        runtime.warmup()
        print(f"Laden: {time.perf_counter() - start:.2f} s ({runtime.stt_device}/{runtime.rewrite_device})")
        if device == "auto" and plan.stt_device == "vulkan" and runtime.stt_device != "vulkan":
            raise AssertionError("Vulkan war geplant, das Warmup ist aber auf CPU zurückgefallen.")
        if device == "auto" and plan.rewrite_device == "vulkan" and runtime.rewrite_device != "vulkan":
            raise AssertionError("Qwen war für Vulkan geplant, nutzt aber CPU.")
        if device == "cpu" and (runtime.stt_device, runtime.rewrite_device) != ("cpu", "cpu"):
            raise AssertionError("CPU-Zwang nicht eingehalten.")
        start = time.perf_counter()
        text = runtime.transcribe(wav_bytes(pcm))
        print(f"STT ({time.perf_counter() - start:.2f} s): {text}")
        require_words(text, "morgen", "nicht")
        start = time.perf_counter()
        result = runtime.rewrite("äh ich habe gestern die Unterlagen geschickt und ich brauche bis Freitag eine Antwort")
        print(f"Überarbeitung ({time.perf_counter() - start:.2f} s): {result}")
        require_words(result, "ich", "gestern", "unterlagen", "bis", "freitag", "antwort")
        if re.search(r"\b(?:äh|nicht)\b", result, re.IGNORECASE) or "?" in result:
            raise AssertionError("Füllwort nicht entfernt oder Aussage verändert.")
    finally:
        runtime.close()


if __name__ == "__main__":
    main()
