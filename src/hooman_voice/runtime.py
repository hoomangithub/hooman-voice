from __future__ import annotations

import json
import os
import re
import secrets
import socket
import subprocess
import sys
from collections.abc import Callable, Iterator
from concurrent.futures import CancelledError
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from threading import Condition, Event, Lock, RLock, Thread
from time import monotonic
from typing import TYPE_CHECKING, Any, TypeVar, cast

import httpx

from . import rewrite as text_model
from . import stt
from .hardware import ExecutionPlan, HardwareInfo

if sys.platform == "win32":
    import msvcrt

    import pywintypes
    import win32api
    import win32con
    import win32event
    import win32job
    import win32process

    _SPAWN_ERRORS = (OSError, pywintypes.error)
else:
    _SPAWN_ERRORS = (OSError,)

if TYPE_CHECKING:
    from typing import BinaryIO

_T = TypeVar("_T")
_HOST = "127.0.0.1"
_LABEL = {"stt": "Spracherkennung", "rewrite": "Textüberarbeitung"}
_EXECUTABLE = {"stt": ("whisper", "whisper-server"), "rewrite": ("llama", "llama-server")}
_MAGIC = {"stt": b"lmgg", "rewrite": b"GGUF"}
_START_TIMEOUT = 150
_RESPONSE_LIMIT = 4 * 1024 * 1024
_BIND_ERROR = re.compile(r"couldn't bind (?:to server socket|HTTP server socket)", re.I)
_MODEL_ERROR = re.compile(
    r"invalid model|bad magic|whisper_init_from_file_with_params_no_state: failed to open"
    r"|failed to load GGUF|llama_model_loader: failed to load model"
    r"|missing tensor|wrong number of tensors|unknown model architecture|not all tensors loaded"
    r"|(?:invalid|wrong|unknown) [^\r\n]* in model file", re.I,
)
_MEMORY_ERROR = re.compile(
    r"out[_ ]?of[_ ]?(?:(?:device|host|gpu|video)[_ ]?)?memory|std::bad_alloc"
    r"|failed to allocate (?:the [\w ]+ buffer|memory for [\w ]+)"
    r"|(?:CPU|Vulkan\d+) buffer allocation failed", re.I,
)
_GPU_ERROR = re.compile(
    r"device[_ ]?lost|error[_ ]?initialization[_ ]?failed"
    r"|vulkan.{0,80}(?:allocation failure|failed to (?:allocate|initialize))"
    r"|Vulkan 1\.[23] required|invalid Vulkan device index|unsupported device|does not support 16-bit storage"
    r"|failed to initialize Vulkan\d+ backend"
    r"|ggml_vulkan.*(?:no devices found|unable to find (?:a )?memory type)", re.I,
)
_PROBE_DEVICE = re.compile(r"\s*(Vulkan\d+): (.+) \(\d+ MiB, \d+ MiB free\)\s*$")
_LLAMA_DEVICE = re.compile(r"llama_prepare_model_devices: using device (Vulkan\d+) \((.+)\) \([^\r\n]*\) - \d+ MiB free")
_VK_BUFFER = re.compile(r"\b(Vulkan\d+) (?:model buffer size|total size)\s*=\s*(\d+(?:\.\d+)?)")
_DLL_ERRORS = {0xC000007B, 0xC0000135, 0xC0000139, 0xC0000142}


class InferenceError(RuntimeError):
    """Local inference could not finish the requested work."""


class _GpuFailure(InferenceError):
    pass


class _PortConflict(InferenceError):
    pass


def _spawn(args: list[str], env: dict[str, str], output: BinaryIO):
    """Create the hidden child suspended: it may not run before job assignment."""
    if sys.platform != "win32":
        raise InferenceError("Die lokale Laufzeit benötigt Windows.")
    with ExitStack() as cleanup, open(os.devnull, "rb") as devnull:
        current = win32api.GetCurrentProcess()

        def inheritable(file: BinaryIO):
            handle = win32api.DuplicateHandle(
                current, msvcrt.get_osfhandle(file.fileno()), current, 0, True,
                win32con.DUPLICATE_SAME_ACCESS,
            )
            cleanup.callback(win32api.CloseHandle, handle)
            return handle

        startup = win32process.STARTUPINFO()
        startup.dwFlags = win32con.STARTF_USESTDHANDLES
        startup.hStdInput = inheritable(devnull)
        startup.hStdOutput = startup.hStdError = inheritable(output)
        # pywin32 needs an empty string for an unnamed job and returns a real
        # handle, despite the stub declaring a None return value.
        job = cast(int, win32job.CreateJobObject(None, ""))
        process = None
        try:
            limits = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
            limits["BasicLimitInformation"]["LimitFlags"] = win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, limits)
            process, thread, _, _ = win32process.CreateProcess(
                args[0], subprocess.list2cmdline(args), None, None, True,
                win32con.CREATE_NO_WINDOW | win32con.CREATE_SUSPENDED | win32con.CREATE_UNICODE_ENVIRONMENT,
                env, str(Path(args[0]).parent), startup,
            )
            try:
                win32job.AssignProcessToJobObject(job, process)
                win32process.ResumeThread(thread)
            finally:
                win32api.CloseHandle(thread)
        except BaseException:
            if process is not None:
                try:
                    win32process.TerminateProcess(process, 1)
                finally:
                    win32api.CloseHandle(process)
            win32api.CloseHandle(job)
            raise
        return job, process


class _Native:
    def __init__(self, args: list[str], env: dict[str, str], *, listing: bool = False):
        self._state = Lock()
        self._notified = Condition()
        self._done = False
        self._exit_code: int | None = None
        self.events: set[str] = set()
        self.devices: dict[str, str] = {}
        self.buffers: set[str] = set()
        read_fd, write_fd = os.pipe()
        source = os.fdopen(read_fd, "rb")
        try:
            with os.fdopen(write_fd, "wb") as output:
                job, self._process = _spawn(args, env, output)
                self._job: int | None = job
        except BaseException:
            source.close()
            raise
        self._reader = Thread(target=self._read, args=(source, listing), daemon=True)
        self._reader.start()

    def _read(self, source: BinaryIO, listing: bool) -> None:
        # Only recognize diagnostic facts. Never retain or print server output.
        try:
            with source:
                while line := source.readline(8192):
                    text = line.decode("utf-8", errors="replace")
                    with self._notified:
                        if _BIND_ERROR.search(text):
                            self.events.add("bind")
                        if _MODEL_ERROR.search(text):
                            self.events.add("model")
                        if _GPU_ERROR.search(text):
                            self.events.add("gpu")
                        if _MEMORY_ERROR.search(text):
                            self.events.add("memory")
                        if found := (_PROBE_DEVICE.fullmatch(text) if listing else _LLAMA_DEVICE.search(text)):
                            self.devices[found[1]] = found[2].strip()
                        if (found := _VK_BUFFER.search(text)) and float(found[2]) > 0:
                            self.buffers.add(found[1])
                        self._notified.notify_all()
        finally:
            with self._notified:
                self._done = True
                self._notified.notify_all()

    def wait_logs(self, predicate: Callable[[], bool], timeout: float) -> bool:
        with self._notified:
            self._notified.wait_for(lambda: self._done or predicate(), timeout)
            return predicate()

    def poll(self) -> int | None:
        with self._state:
            if self._process is not None and win32event.WaitForSingleObject(self._process, 0) == 0:
                self._exit_code = win32process.GetExitCodeProcess(self._process)
            return self._exit_code

    def interrupt(self) -> None:
        with self._state:
            if self._job is not None:
                win32api.CloseHandle(self._job)  # Kills the child and any descendants.
                self._job = None

    def close(self) -> None:
        self.interrupt()
        with self._state:
            process, self._process = self._process, None
            if process is not None:
                if win32event.WaitForSingleObject(process, 1000) == 0:
                    self._exit_code = win32process.GetExitCodeProcess(process)
                win32api.CloseHandle(process)
        self._reader.join(1)


def _environment(gpu_index: int | None = None) -> dict[str, str]:
    # The pinned llama CLI accepts environment defaults for network, log, model,
    # and agent features. Inherited user defaults must not turn those on.
    env = {
        k: v for k, v in os.environ.items()
        if not k.upper().startswith(("LLAMA_", "GGML_", "AIP_", "WHISPER_ARG_"))
    }
    if gpu_index is not None:
        env["GGML_VK_VISIBLE_DEVICES"] = str(gpu_index)
    return env


def _free_port(previous: set[int]) -> int:
    with ExitStack() as reserve:
        while True:
            sock = reserve.enter_context(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
            sock.bind((_HOST, 0))
            port = sock.getsockname()[1]
            if port not in previous:
                return port


class _LocalHttp:
    def __init__(
        self, child: _Native, model: str, device: str, port: int, prefix: str,
        key: str | None, check_open: Callable[[], None],
    ):
        self.child = child
        self.model = model
        self.device = device
        self.check_open = check_open
        self._origin = f"http://{_HOST}:{port}{prefix}"
        self._headers = {"Authorization": f"Bearer {key}"} if key else {}
        # Client-level HTTPX logging includes the full URL, which contains our token.
        self._transport = httpx.HTTPTransport(
            trust_env=False, limits=httpx.Limits(max_connections=1, max_keepalive_connections=1),
        )

    def close(self) -> None:
        self._transport.close()

    def _exchange(
        self, method: str, path: str, timeout: float, limit: int, **kwargs: Any,
    ) -> tuple[int, bytearray]:
        self.check_open()
        deadline = monotonic() + timeout
        timeouts = httpx.Timeout(timeout, connect=min(2, timeout), write=min(15, timeout))
        request = httpx.Request(
            method, self._origin + path, headers=self._headers,
            extensions={"timeout": timeouts.as_dict()}, **kwargs,
        )
        with closing(self._transport.handle_request(request)) as response:
            body = bytearray()
            for block in response.iter_bytes():
                self.check_open()
                if monotonic() >= deadline:
                    raise httpx.ReadTimeout("Local request deadline")
                if len(body) + len(block) > limit:
                    raise InferenceError(f"{_LABEL[self.model]}: Antwort des lokalen Modells ist zu groß.")
                body.extend(block)
            self.check_open()
            if monotonic() >= deadline:
                raise httpx.ReadTimeout("Local request deadline")
            return response.status_code, body

    def _failure(
        self, message: str, *, startup: bool = False, detail: bytes | bytearray = b"",
    ) -> InferenceError:
        self.check_open()
        code = self.child.poll()
        self.child.wait_logs(lambda: bool(self.child.events), 0.25)
        self.check_open()
        if startup and "bind" in self.child.events:
            return _PortConflict("Der lokale Port wird bereits verwendet.")
        if "model" in self.child.events:
            return InferenceError(f"{_LABEL[self.model]}: Modelldatei fehlt oder ist ungültig.")
        error = detail.decode("utf-8", errors="replace")
        memory = "memory" in self.child.events or _MEMORY_ERROR.search(error)
        if self.device == "vulkan" and (
            memory or "gpu" in self.child.events or _GPU_ERROR.search(error)
            or (startup and code is not None and (code & 0xFFFFFFFF) in _DLL_ERRORS)
        ):
            return _GpuFailure(f"{_LABEL[self.model]}: Vulkan ist ausgefallen.")
        if memory:
            return InferenceError(f"{_LABEL[self.model]}: Nicht genügend Arbeitsspeicher.")
        return InferenceError(f"{_LABEL[self.model]}: {message}")

    def request(self, method: str, path: str, *, timeout: float, **kwargs: Any) -> dict[str, Any]:
        try:
            status, body = self._exchange(method, path, timeout, _RESPONSE_LIMIT, **kwargs)
        except httpx.TimeoutException:
            raise self._failure("Zeitlimit des lokalen Modells überschritten.") from None
        except httpx.HTTPError:
            raise self._failure("Keine Verbindung zum lokalen Modell.") from None
        if status >= 500:
            raise self._failure(f"Lokales Modell meldet HTTP {status}.", detail=body)
        if status != 200:
            raise InferenceError(f"{_LABEL[self.model]}: Lokales Modell meldet HTTP {status}.")
        try:
            data = json.loads(body)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise InferenceError(f"{_LABEL[self.model]}: Ungültige Antwort des lokalen Modells.")
        return data

    def ready(self, closed: Event) -> None:
        deadline = monotonic() + _START_TIMEOUT
        while (remaining := deadline - monotonic()) > 0:
            self.check_open()
            if self.child.poll() is not None:
                raise self._failure("Lokales Modell konnte nicht geladen werden.", startup=True)
            try:
                status, body = self._exchange("GET", "/health", min(0.5, remaining), 8192)
                if status == 200 and json.loads(body) == {"status": "ok"} and self.child.poll() is None:
                    return
            except (httpx.HTTPError, ValueError):
                pass
            closed.wait(min(0.2, remaining))
        failure = self._failure("Zeitlimit beim Laden des lokalen Modells überschritten.", startup=True)
        if self.device == "vulkan" and type(failure) is InferenceError and "model" not in self.child.events:
            raise _GpuFailure(str(failure))
        raise failure


class RuntimeManager:
    """Own both local model processes for one hardware-selection session."""

    def __init__(
        self, root: Path, models: dict[str, Path], info: HardwareInfo, plan: ExecutionPlan,
        on_fallback: Callable[[str], None],
    ):
        self._root = root.resolve()
        self._models = {key: path.resolve() for key, path in models.items()}
        self._gpu = next((gpu for gpu in info.gpus if gpu.index == plan.gpu_index), None)
        self._ambiguous_gpu = self._gpu is not None and sum(
            g.name.casefold() == self._gpu.name.casefold() for g in info.gpus
        ) > 1
        self._threads = str(plan.threads)
        self._on_fallback = on_fallback
        self._devices = {"stt": plan.stt_device, "rewrite": plan.rewrite_device}
        self._closed = Event()
        self._operation = RLock()
        self._lifecycle = Lock()
        self._children: set[_Native] = set()
        self._servers: dict[str, _LocalHttp] = {}
        self._cancel_event: Event | None = None
        self._active_child: _Native | None = None

    @property
    def stt_device(self) -> str:
        return self._devices["stt"]

    @property
    def rewrite_device(self) -> str:
        return self._devices["rewrite"]

    def _check_open(self) -> None:
        if self._closed.is_set():
            raise InferenceError("Die lokale Laufzeit wurde beendet.")
        if self._cancel_event is not None and self._cancel_event.is_set():
            raise CancelledError()

    def _launch(self, args: list[str], env: dict[str, str], *, listing: bool = False) -> _Native:
        with self._lifecycle:
            self._check_open()
            child = _Native(args, env, listing=listing)
            self._children.add(child)
            if self._cancel_event is not None:
                self._active_child = child
            return child

    def _stop(self, child: _Native) -> None:
        child.close()
        with self._lifecycle:
            self._children.discard(child)
            if self._active_child is child:
                self._active_child = None

    def _llama_device(self, exe: Path, env: dict[str, str], gpu_name: str) -> str:
        child = self._launch([str(exe), "--list-devices"], env, listing=True)
        try:
            deadline = monotonic() + 15
            while child.poll() is None and monotonic() < deadline:
                self._check_open()
                self._closed.wait(0.05)
            self._check_open()
            if child.poll() == 0:
                child.wait_logs(lambda: False, 0.5)
                matches = [alias for alias, name in child.devices.items() if name.casefold() == gpu_name.casefold()]
                if len(matches) == 1:
                    return matches[0]
        finally:
            self._stop(child)
        raise _GpuFailure("Textüberarbeitung: Ausgewählte Vulkan-GPU ist nicht eindeutig verfügbar.")

    @contextmanager
    def _starting(
        self, kind: str, device: str, binary: Path, args: list[str], env: dict[str, str],
        prefix: str, key: str | None,
    ) -> Iterator[_LocalHttp]:
        previous: set[int] = set()
        for _ in range(3):
            port = _free_port(previous)
            previous.add(port)
            child = self._launch([str(binary), *args, "--host", _HOST, "--port", str(port)], env)
            http = _LocalHttp(child, kind, device, port, prefix, key, self._check_open)
            transferred = False
            try:
                try:
                    http.ready(self._closed)
                except _PortConflict:
                    continue
                yield http
                transferred = True
                return
            finally:
                if not transferred:
                    self._stop(child)
                    http.close()
        raise InferenceError(f"{_LABEL[kind]}: Kein freier lokaler Port nach drei Versuchen.")

    def _start(self, kind: str) -> _LocalHttp:
        device = self._devices[kind]
        model = self._models[kind]
        try:
            with model.open("rb") as source:
                valid_header = source.read(4) == _MAGIC[kind]
        except OSError:
            valid_header = False
        if not valid_header:
            raise InferenceError(f"{_LABEL[kind]}: Modelldatei fehlt oder ist ungültig.")

        backend, executable = _EXECUTABLE[kind]
        exe = self._root / "runtime" / backend / device / f"{executable}.exe"
        if not exe.is_file():
            failure = _GpuFailure if device == "vulkan" else InferenceError
            raise failure(f"{_LABEL[kind]}: Lokale {device}-Laufzeit fehlt.")
        if device == "vulkan" and (self._gpu is None or self._ambiguous_gpu):
            raise _GpuFailure(f"{_LABEL[kind]}: Vulkan-GPU kann nicht eindeutig zugeordnet werden.")
        prefix, key = "/" + secrets.token_urlsafe(24), None
        args = ["-m", str(model), "-t", self._threads]
        gpu = self._gpu if device == "vulkan" else None
        env = _environment(gpu.index if gpu is not None and kind == "stt" else None)
        try:
            if kind == "stt":
                # b5907 already has colors and decoding context disabled; it has no -nc.
                args += ["-l", "de", "-nt", "--request-path", prefix]
                alias = "Vulkan0"  # Visibility remaps the one selected physical index to zero.
                if gpu is None:
                    args.append("-ng")
            else:
                key = secrets.token_urlsafe(32)
                alias = self._llama_device(exe, env, gpu.name) if gpu is not None else "none"
                args += [
                    "-c", "4096", "-np", "1", "--jinja", "--no-webui", "--no-agent", "--offline",
                    "--cors-origins", "localhost", "--no-slots", "--cache-ram", "0",
                    "--reasoning", "off", "--chat-template-kwargs", '{"enable_thinking":false}',
                    "--no-reasoning-preserve", "--no-chat-input-special",
                    # The pinned Vulkan build only emits placement and buffer diagnostics at trace.
                    "--log-verbosity", "4" if gpu else "3",
                    "--api-prefix", prefix, "--api-key", key, "--device", alias,
                    "-ngl", "99" if gpu else "0", "--fit", "off",
                ]
            with self._starting(kind, device, exe, args, env, prefix, key) as http:
                if gpu is not None:
                    def on_device() -> bool:
                        return alias in http.child.buffers and (
                            kind == "stt" or http.child.devices.get(alias, "").casefold() == gpu.name.casefold()
                        )

                    if not http.child.wait_logs(on_device, 1):
                        raise _GpuFailure(f"{_LABEL[kind]}: Modell wurde nicht auf der gewählten GPU geladen.")
                (stt.warmup if kind == "stt" else text_model.warmup)(http)
                return http
        except _SPAWN_ERRORS:
            self._check_open()
            raise InferenceError(f"{_LABEL[kind]}: Lokale Laufzeit konnte nicht gestartet werden.") from None

    def _perform(self, kind: str, work: Callable[[_LocalHttp], _T]) -> _T:
        def run() -> _T:
            try:
                if kind not in self._servers:
                    self._servers[kind] = self._start(kind)
                result = work(self._servers[kind])
            except (stt.TranscriptionError, text_model.RewriteError) as error:
                raise InferenceError(str(error)) from None
            self._check_open()
            return result

        self._check_open()
        try:
            return run()
        except _GpuFailure:
            self._check_open()
            if self._devices[kind] != "vulkan":
                raise
            if server := self._servers.pop(kind, None):
                self._stop(server.child)
                server.close()
            self._devices[kind] = "cpu"
            self._on_fallback(f"{_LABEL[kind]}: Vulkan nicht verfügbar – Wechsel zur CPU.")
            self._check_open()
            return run()

    def warmup(self) -> None:
        with self._operation:
            self._perform("stt", lambda _: None)
            self._perform("rewrite", lambda _: None)

    def _request(self, kind: str, work: Callable[[_LocalHttp], _T], cancel: Event | None) -> _T:
        with self._operation:
            with self._lifecycle:
                self._cancel_event = cancel
                cached = self._servers.get(kind)
                self._active_child = cached.child if cached is not None else None
            try:
                return self._perform(kind, work)
            finally:
                with self._lifecycle:
                    self._cancel_event = None
                    self._active_child = None
                if cancel is not None and cancel.is_set() and (server := self._servers.pop(kind, None)):
                    self._stop(server.child)
                    server.close()

    def cancel_current(self, cancel: Event) -> None:
        cancel.set()
        with self._lifecycle:
            child = self._active_child if self._cancel_event is cancel else None
        if child is not None:
            child.interrupt()

    def transcribe(self, wav: bytes, *, cancel: Event | None = None, prompt: str = "") -> str:
        return self._request("stt", lambda http: stt.transcribe(http, wav, prompt=prompt), cancel)

    def rewrite(self, text: str, *, cancel: Event | None = None) -> str:
        return self._request("rewrite", lambda http: text_model.rewrite(http, text), cancel)

    def close(self) -> None:
        self._closed.set()
        with self._lifecycle:
            children = tuple(self._children)
        # Kill before waiting for the operation lock: this interrupts ongoing HTTP.
        for child in children:
            self._stop(child)
        with self._operation:
            for server in self._servers.values():
                server.close()
            self._servers.clear()
