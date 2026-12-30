from __future__ import annotations

import json
import logging
import os
import sys
from concurrent.futures import CancelledError, ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from typing import cast

import httpx
import pytest

from hooman_voice import runtime
from hooman_voice.hardware import ExecutionPlan, GpuInfo, HardwareInfo

_AUDIO = b"dictation submitted by the caller"
_GPU_NAME = "Selected NVIDIA device"


def _create_manager(root: Path, errors: list[str], *, rewrite_gpu: bool = False):
    files = {"stt": root / "stt.bin", "rewrite": root / "rewrite.gguf"}
    files["stt"].write_bytes(b"lmgg")
    files["rewrite"].write_bytes(b"GGUF")
    for name in ("whisper", "llama"):
        for device in ("cpu", "vulkan"):
            folder = root / "runtime" / name / device
            folder.mkdir(parents=True)
            (folder / f"{name}-server.exe").touch()
    gpu = GpuInfo(3, "chosen", _GPU_NAME, 0x10DE, "discrete", 4202496, 16 << 30, 12 << 30)
    info = HardwareInfo(8, 32 << 30, 24 << 30, (gpu,))
    manager = runtime.RuntimeManager(
        root, files, info, ExecutionPlan("vulkan", "vulkan" if rewrite_gpu else "cpu", 3, "", 4), errors.append,
    )
    return manager, files


class _Native:
    def __init__(self, args: list[str], env: dict[str, str], listing: bool):
        self.args = args
        self.env = env
        self.listing = listing
        self.stopped = Event()
        self.events: set[str] = set()
        self.code: int | None = 0 if listing else None
        self.devices = {"Vulkan1": _GPU_NAME}
        self.buffers = {"Vulkan0", "Vulkan1"}

    @property
    def target(self) -> str:
        return Path(self.args[0]).parent.name

    def flag(self, name: str) -> str:
        return self.args[self.args.index(name) + 1]

    def poll(self) -> int | None:
        return self.code

    def wait_logs(self, predicate, timeout: float) -> bool:
        return predicate()

    def interrupt(self) -> None:
        self.stopped.set()

    def close(self) -> None:
        self.interrupt()


class _Harness:
    def __init__(self, monkeypatch: pytest.MonkeyPatch):
        self.children: list[_Native] = []
        self.dictations: list[_Native] = []
        self.revisions: list[tuple[_Native, str]] = []
        self.lose_llama = False
        self.fail_cpu = False
        self.bind_failures = 0
        self.invalid_model = False
        self.block = False
        self.requested = Event()
        monkeypatch.setattr(runtime, "_Native", self.start)
        monkeypatch.setattr(runtime.httpx, "HTTPTransport", self.transport)

    def start(self, args: list[str], env: dict[str, str], *, listing: bool) -> _Native:
        child = _Native(args, env, listing)
        if not listing:
            if self.bind_failures:
                self.bind_failures -= 1
                child.events.add("bind")
                child.code = 1
            if self.invalid_model:
                child.events.update(("model", "memory"))
                child.code = 3
        self.children.append(child)
        return child

    def transport(self, *, trust_env: bool, **kwargs) -> httpx.MockTransport:
        assert trust_env is False
        child = self.children[-1]

        def handle(request: httpx.Request) -> httpx.Response:
            assert request.url.host == "127.0.0.1"
            assert str(request.url.port) == child.flag("--port")
            prefix, endpoint = request.url.path[1:].split("/", 1)
            assert prefix == child.flag("--request-path" if "-nt" in child.args else "--api-prefix")[1:]
            assert len(prefix) >= 32
            if "--api-key" in child.args:
                assert request.headers["Authorization"] == "Bearer " + child.flag("--api-key")
            if endpoint == "health":
                return httpx.Response(200, json={"status": "ok"})
            if endpoint == "tokenize":
                return httpx.Response(200, json={"tokens": [0] * len(json.loads(request.content)["content"])})
            if endpoint == "v1/chat/completions/input_tokens":
                return httpx.Response(200, json={"input_tokens": 134})
            if endpoint == "v1/chat/completions":
                message = json.loads(request.content)["messages"][-1]["content"]
                text = "\n".join(message.split("\n> ")[1:])
                if text != "Guten Tag.":
                    self.revisions.append((child, text))
                    if child.target == "vulkan" and self.lose_llama and text.startswith("Zweitens"):
                        return httpx.Response(500, json={"error": "ErrorDeviceLost"})
                    text = child.target + ":" + text
                return httpx.Response(200, json={"choices": [{
                    "finish_reason": "stop", "message": {"content": text},
                }]})
            assert endpoint == "inference" and "multipart/form-data" in request.headers["content-type"]
            assert all(value in request.content for value in (
                b'name="response_format"\r\n\r\njson', b'name="language"\r\n\r\nde',
                b'name="temperature"\r\n\r\n0.0',
            ))
            if _AUDIO not in request.content:
                assert b"RIFF" in request.content and b"WAVE" in request.content
                return httpx.Response(200, json={"text": ""})
            self.dictations.append(child)
            if self.block:
                self.requested.set()
                assert child.stopped.wait(2), "close must terminate the child before joining inference"
                raise httpx.ReadError("backend terminated")
            if child.target == "vulkan" or self.fail_cpu:
                return httpx.Response(500, json={"error": "vk::Device::allocateMemory: ErrorOutOfDeviceMemory"})
            return httpx.Response(200, json={"text": " Morgen nicht. "})

        return httpx.MockTransport(handle)


@pytest.mark.parametrize("cpu_fails", [False, True])
def test_gpu_oom_retries_identical_audio_and_model_once(tmp_path, monkeypatch, cpu_fails) -> None:
    harness = _Harness(monkeypatch)
    harness.fail_cpu = cpu_fails
    fallback: list[str] = []
    manager, files = _create_manager(tmp_path, fallback)
    try:
        if cpu_fails:
            with pytest.raises(runtime.InferenceError, match="Arbeitsspeicher"):
                manager.transcribe(_AUDIO)
        else:
            assert manager.transcribe(_AUDIO) == "Morgen nicht."
        gpu, cpu = harness.dictations
        assert [gpu.target, cpu.target] == ["vulkan", "cpu"]
        assert gpu.stopped.is_set()
        assert gpu.flag("-m") == cpu.flag("-m") == str(files["stt"])
        assert gpu.env["GGML_VK_VISIBLE_DEVICES"] == "3"
        assert "GGML_VK_VISIBLE_DEVICES" not in cpu.env and "-ng" in cpu.args
        assert "--public" not in cpu.args and "--convert" not in cpu.args
        assert manager.stt_device == "cpu" and len(fallback) == 1
        if not cpu_fails:
            assert manager.transcribe(_AUDIO) == "Morgen nicht."
            assert harness.dictations[-1] is cpu
    finally:
        manager.close()


def test_invalid_model_never_falls_back(tmp_path, monkeypatch) -> None:
    harness = _Harness(monkeypatch)
    harness.invalid_model = True
    fallback: list[str] = []
    manager, _ = _create_manager(tmp_path, fallback)
    try:
        with pytest.raises(runtime.InferenceError, match="Modelldatei fehlt oder ist ungültig"):
            manager.warmup()
        assert len(harness.children) == 1 and harness.children[0].stopped.is_set()
        assert not fallback
    finally:
        manager.close()


def test_three_distinct_ports_before_reporting_conflict(tmp_path, monkeypatch) -> None:
    harness = _Harness(monkeypatch)
    harness.bind_failures = 3
    manager, _ = _create_manager(tmp_path, [])
    try:
        with pytest.raises(runtime.InferenceError, match="drei Versuchen"):
            manager.warmup()
        assert len(harness.children) == 3
        assert len({child.flag("--port") for child in harness.children}) == 3
        assert all(child.stopped.is_set() for child in harness.children)
    finally:
        manager.close()


def test_llama_matches_device_by_name_not_probe_index(tmp_path, monkeypatch) -> None:
    harness = _Harness(monkeypatch)
    fallback: list[str] = []
    manager, _ = _create_manager(tmp_path, fallback, rewrite_gpu=True)
    try:
        manager.warmup()
        whisper, listing, llama = harness.children
        assert whisper.flag("--port") != llama.flag("--port")
        assert listing.listing and listing.stopped.is_set()
        assert llama.flag("--device") == "Vulkan1" and llama.flag("--log-verbosity") == "4"
        assert manager.rewrite_device == "vulkan" and not fallback
    finally:
        manager.close()


def test_rewrite_gpu_loss_restarts_all_chunks_on_same_cpu_model(tmp_path, monkeypatch) -> None:
    harness = _Harness(monkeypatch)
    harness.lose_llama = True
    fallback: list[str] = []
    manager, files = _create_manager(tmp_path, fallback, rewrite_gpu=True)
    first = "Erstens" + (" weil uns das betrifft" * 40) + "."
    second = "Zweitens" + (" weil es ihnen gehört" * 40) + "."
    try:
        assert manager.rewrite(f"{first} {second}") == f"cpu:{first} cpu:{second}"
        assert [(child.target, text) for child, text in harness.revisions] == [
            ("vulkan", first), ("vulkan", second), ("cpu", first), ("cpu", second),
        ]
        assert {child.flag("-m") for child, _ in harness.revisions} == {str(files["rewrite"])}
        assert manager.stt_device == "vulkan" and manager.rewrite_device == "cpu"
        assert len(fallback) == 1
    finally:
        manager.close()


def test_close_interrupts_inflight_inference_without_falling_back(tmp_path, monkeypatch) -> None:
    harness = _Harness(monkeypatch)
    harness.block = True
    fallback: list[str] = []
    manager, _ = _create_manager(tmp_path, fallback)
    with ThreadPoolExecutor(1) as worker:
        future = worker.submit(manager.transcribe, _AUDIO)
        try:
            assert harness.requested.wait(2)
        finally:
            manager.close()
        with pytest.raises(runtime.InferenceError, match="beendet"):
            future.result(timeout=2)
    assert not fallback and len(harness.children) == 1


def test_abort_stops_active_server_without_fallback_or_stopping_other_model(tmp_path, monkeypatch) -> None:
    harness = _Harness(monkeypatch)
    harness.block = True
    fallback: list[str] = []
    manager, _ = _create_manager(tmp_path, fallback)
    try:
        manager.warmup()
        stt, rewrite = harness.children
        cancel = Event()
        with ThreadPoolExecutor(1) as worker:
            future = worker.submit(manager.transcribe, _AUDIO, cancel=cancel)
            assert harness.requested.wait(2)
            manager.cancel_current(cancel)
            with pytest.raises(CancelledError):
                future.result(timeout=2)
        assert stt.stopped.is_set() and not rewrite.stopped.is_set()
        assert not fallback and manager.stt_device == "vulkan"
        assert manager.rewrite("Gültiger Folgeauftrag.") == "cpu:Gültiger Folgeauftrag."
        harness.block = False
        assert manager.transcribe(_AUDIO) == "Morgen nicht."
        assert [child.target for child in harness.dictations] == ["vulkan", "vulkan", "cpu"]
    finally:
        manager.close()


def test_actual_loopback_transport_keeps_tokens_out_of_logs(monkeypatch, caplog) -> None:
    prefix, key = "/private_session_token", "private_api_key"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args) -> None:
            pass

        def do_GET(self) -> None:
            if self.path != prefix + "/health" or self.headers.get("Authorization") != f"Bearer {key}":
                self.send_error(403)
                return
            body = b'{"status":"ok"}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.delenv("NO_PROXY", raising=False)
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        child = cast(runtime._Native, _Native([], {}, False))
        http = runtime._LocalHttp(child, "rewrite", "cpu", server.server_port, prefix, key, lambda: None)
        try:
            with caplog.at_level(logging.DEBUG):
                assert http.request("GET", "/health", timeout=2) == {"status": "ok"}
            assert prefix not in caplog.text and key not in caplog.text
        finally:
            http.close()
            server.shutdown()
            thread.join(1)


@pytest.mark.skipif(sys.platform != "win32", reason="requires a real Windows Job Object")
def test_real_job_terminates_child_while_it_is_running() -> None:
    child = runtime._Native(
        [sys.executable, "-c", "import time; print('Vulkan1: Local (10 MiB, 9 MiB free)', "
         "flush=True); time.sleep(5)"],
        dict(os.environ), listing=True,
    )
    try:
        assert child.wait_logs(lambda: child.devices.get("Vulkan1") == "Local", 2)
        assert child.poll() is None
    finally:
        child.close()
    assert child.poll() is not None
