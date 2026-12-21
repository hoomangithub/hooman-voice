"""Qt-Lebenszyklus, modellbezogene Einrichtung und Windows-Integration."""

import argparse
import ctypes
import hashlib
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import monotonic
from typing import cast

from PySide6.QtCore import QObject, QTimer, QWinEventNotifier, Signal, Slot
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import QApplication, QMessageBox, QSystemTrayIcon

from .audio import Microphone, WavSource, input_devices
from .config import Settings, program_dir
from .hardware import HardwareInfo, choose_execution, detect_hardware
from .models import ModelDownloadCancelled, ModelError, ModelStore
from .pipeline import Pipeline, State
from .runtime import InferenceError, RuntimeManager
from .ui import SettingsDialog, Window
from .windows import MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_WIN, NativeWindows, Target


def hotkey_values(sequence: QKeySequence) -> tuple[int, int] | None:
    if sequence.count() != 1:
        return None
    *modifiers, key = sequence.toString(QKeySequence.SequenceFormat.PortableText).split("+")
    native = {"Ctrl": MOD_CONTROL, "Alt": MOD_ALT, "Shift": MOD_SHIFT, "Meta": MOD_WIN}
    flags = 0
    for modifier in modifiers:
        if modifier not in native:
            return None
        flags |= native[modifier]
    if not flags & (MOD_CONTROL | MOD_ALT | MOD_WIN):
        return None
    if key == "Space":
        return flags, 0x20
    if len(key) == 1 and ("0" <= key <= "9" or "A" <= key <= "Z"):
        return flags, ord(key)
    if key.startswith("F") and key[1:].isascii() and key[1:].isdigit():
        number = int(key[1:])
        if 1 <= number <= 24:
            return flags, 0x6f + number
    return None


def hotkey_label(key: str) -> str:
    return key.replace("Ctrl", "Strg").replace("Space", "Leertaste")


class SingleInstance(QObject):
    requested = Signal()

    def __init__(self) -> None:
        super().__init__()
        import pywintypes
        import win32api
        import win32event
        from shiboken6 import VoidPtr

        session = ctypes.c_ulong()
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.ProcessIdToSessionId.argtypes = (ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong))
        kernel.ProcessIdToSessionId.restype = ctypes.c_int
        if not kernel.ProcessIdToSessionId(os.getpid(), ctypes.byref(session)):
            raise ctypes.WinError(ctypes.get_last_error())
        identity = f'{os.environ["LOCALAPPDATA"].casefold()}|{session.value}'
        name = "Local\\HoomanVoice-" + hashlib.sha256(identity.encode()).hexdigest()[:24]
        # Create the auto-reset event first: a simultaneous second launch can signal
        # it before the primary enters Qt's event loop. No named pipe is required.
        self._open_event = win32event.CreateEvent(None, False, False, name + "-Open")
        self.handle = win32event.CreateMutex(pywintypes.SECURITY_ATTRIBUTES(), False, name)
        self.primary = win32api.GetLastError() != 183  # ERROR_ALREADY_EXISTS
        self._notifier: QWinEventNotifier | None = None
        if self.primary:
            # PySide declares HANDLE as int but requires a native pointer at runtime.
            event_handle = cast(int, VoidPtr(int(self._open_event)))
            self._notifier = QWinEventNotifier(event_handle, self)
            self._notifier.activated.connect(self.requested)

    def notify_primary(self) -> bool:
        import pywintypes
        import win32event

        try:
            # This freshly started process may take the foreground; pass that right on (ASFW_ANY).
            ctypes.WinDLL("user32").AllowSetForegroundWindow(0xFFFFFFFF)
            win32event.SetEvent(self._open_event)
        except pywintypes.error:
            return False
        return True

    def close(self) -> None:
        import win32api

        if self._notifier is not None:
            self._notifier.setEnabled(False)
        win32api.CloseHandle(self._open_event)
        self.handle.Close()


class Controller(QObject):
    _progress = Signal(str, object, object)
    _load_stage = Signal()
    _finished = Signal(object, object, str)
    _fallback = Signal(str)
    _checked = Signal(bool, str)

    def __init__(self, qt: QApplication, window: Window, settings: Settings,
                 audio: WavSource | None = None) -> None:
        super().__init__()
        self.qt = qt
        self.window = window
        self.settings = settings
        self.store = ModelStore(program_dir())
        self.native = NativeWindows(int(window.winId()))
        self.native.taskbar_created.connect(window.refresh_taskbar)
        window.taskbar_status.connect(self.native.set_taskbar_status)
        self.pipeline = Pipeline(lambda: audio if audio is not None else Microphone(settings.microphone()),
                                 self.native.capture_target)
        self._setup_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="Einrichtung")
        self._cancel = threading.Event()
        self._runtime_lock = threading.Lock()
        self._runtime: RuntimeManager | None = None
        self._info: HardwareInfo | None = None
        self._preparing = True
        self._models_ready = False
        self._can_setup = False
        self._closing = False
        self._delivering = False
        self._registered = ""
        self._status = "Modelle werden geprüft …"
        self._dialog: SettingsDialog | None = None
        window.start_stop.connect(lambda: self._toggle(True))
        self.native.hotkey.connect(lambda: self._toggle(False))
        self.native.locked.connect(self.pipeline.cancel)
        window.copy.connect(self._copy)
        window.settings.connect(self.open_settings)
        window.setup.connect(self.confirm_setup)
        window.quit.connect(qt.quit)
        self.pipeline.changed.connect(self._state_changed)
        self.pipeline.notice.connect(self._notice)
        self.pipeline.meter.connect(window.update_meter)
        self.pipeline.completed.connect(self._deliver)
        self.pipeline.raw_only.connect(lambda raw: window.show_result(raw, ""))
        self.pipeline.available.connect(self._update_controls)
        self._checked.connect(self._models_checked)
        self._progress.connect(self._show_progress)
        self._load_stage.connect(self._enter_loading)
        self._finished.connect(self._load_finished)
        self._fallback.connect(self._show_fallback)
        qt.aboutToQuit.connect(self.close)
        if not settings.geometry().isEmpty():
            window.restoreGeometry(settings.geometry())
        self._apply_on_top()
        self._set_hotkey(settings.hotkey())
        self._update_controls()
        self._setup_worker.submit(self._check_models)

    def _set_hotkey(self, value: str) -> bool:
        if self._registered and value == self._registered:
            return True
        sequence = QKeySequence.fromString(value, QKeySequence.SequenceFormat.PortableText)
        args = hotkey_values(sequence)
        if args is None:
            warning = "Hotkey: Strg, Alt oder Windows zusammen mit Buchstabe, Ziffer, Leertaste oder F-Taste wählen."
        elif self.native.register_hotkey(*args):
            self._registered = value
            self.window.set_hotkey(hotkey_label(value))
            return True
        else:
            warning = f"{hotkey_label(value)} ist bereits belegt."
        self.window.set_hotkey(hotkey_label(self._registered), warning)
        return False

    def _apply_on_top(self) -> None:
        import win32con
        import win32gui

        order = win32con.HWND_TOPMOST if self.settings.on_top() else win32con.HWND_NOTOPMOST
        win32gui.SetWindowPos(int(self.window.winId()), order, 0, 0, 0, 0,
                              win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE)

    def _check_models(self) -> None:
        try:
            self._checked.emit(self.store.ready(self._cancel), "")
        except ModelDownloadCancelled:
            pass  # The application is closing.
        except ModelError as exc:
            self._checked.emit(False, str(exc))

    @Slot(bool, str)
    def _models_checked(self, ready: bool, error: str) -> None:
        if self._closing:
            return
        self._preparing = False
        self._models_ready = ready
        self._can_setup = not ready
        if error:
            self.pipeline.fail(error)
        elif ready:
            self._prepare()
        else:
            self.pipeline.setup()

    @Slot()
    def confirm_setup(self) -> None:
        if self._preparing or not self._can_setup:
            return
        if not self._models_ready:
            reply = QMessageBox.question(
                self.window, "Lokale Modelle einrichten",
                f"Einmalig ca. 3,4 GB nach\n{self.store.directory}\nherunterladen?\n\n"
                "Audio und Diktat bleiben bei der Verarbeitung auf diesem Computer. "
                "Bei aktivierter Zwischenablagesynchronisierung kann Windows kopierten Text selbst synchronisieren.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return
        self._prepare()

    def _prepare(self) -> None:
        if self._preparing:
            return
        self._preparing = True
        self._can_setup = False
        self._cancel.clear()
        if self._models_ready:
            self.pipeline.loading()
        else:
            self.pipeline.setup()
        self._setup_worker.submit(self._load, self.settings.mode())

    @Slot()
    def _enter_loading(self) -> None:
        if self._closing:
            return
        self._models_ready = True
        self.window.progress.hide()
        if self._dialog is not None:
            self._dialog.model_status.setText("Validiert")
        self.pipeline.loading()

    def _load(self, mode: str) -> None:
        runtime: RuntimeManager | None = None
        info: HardwareInfo | None = None
        status = ""
        last_update = 0.0

        def progress(name: str, received: int, total: int) -> None:
            nonlocal last_update
            now = monotonic()
            if received in (0, total) or now - last_update >= 0.1:
                self._progress.emit(name, received, total)
                last_update = now

        try:
            with self._runtime_lock:
                old, self._runtime = self._runtime, None
            if old is not None:
                old.close()
            paths = self.store.ensure(self._cancel, progress)
            self._load_stage.emit()
            root = program_dir()
            info = detect_hardware(root)
            runtime = RuntimeManager(root, paths, info, choose_execution(info, mode), self._fallback.emit)
            with self._runtime_lock:
                if self._cancel.is_set():
                    raise ModelDownloadCancelled()
                self._runtime = runtime
            runtime.warmup()
        except ModelDownloadCancelled:
            status = "Download abgebrochen. Beim nächsten Versuch wird fortgesetzt."
        except (ModelError, InferenceError) as exc:
            status = str(exc)
        except Exception:
            status = "Modelle konnten nicht geladen werden. Runtimes, Modelldateien und freien Arbeitsspeicher prüfen."
        if status and runtime is not None:
            runtime.close()
            with self._runtime_lock:
                if self._runtime is runtime:
                    self._runtime = None
            runtime = None
        self._finished.emit(runtime, info, status)

    @Slot(object, object, str)
    def _load_finished(self, runtime: RuntimeManager | None, info: HardwareInfo | None,
                       status: str) -> None:
        if self._closing:
            return
        self._preparing = False
        self.window.progress.hide()
        if info is not None:
            self._models_ready = True
            self._info = info
        self._show_hardware()
        if runtime is None:
            self._can_setup = True
            self.pipeline.fail(status)
        else:
            self.pipeline.ready(runtime)

    @Slot(str, object, object)
    def _show_progress(self, name: str, received: int, total: int) -> None:
        self.window.progress.setValue(round(1000 * received / total) if total else 0)
        self.window.progress.setFormat(f"{name}: %p %")
        self.window.progress.show()
        if self._dialog is not None:
            self._dialog.model_status.setText(f"{name}: {received / 1e6:.0f}/{total / 1e6:.0f} MB")

    def _show_hardware(self) -> None:
        info, runtime = self._info, self._runtime
        if runtime is None:
            self.window.backends.setText("STT: – · Text: –")
        else:
            stt = "GPU" if runtime.stt_device == "vulkan" else "CPU"
            rewrite = "GPU" if runtime.rewrite_device == "vulkan" else "CPU"
            self.window.backends.setText(f"STT: {stt} · Text: {rewrite}")
        if info is None:
            return
        plan = choose_execution(info, self.settings.mode())
        lines = [f"RAM verfügbar: {info.available_ram / 2**30:.1f} GiB · {plan.threads} CPU-Threads", plan.reason]
        for gpu in info.gpus:
            kind = "gemeinsamer Speicher" if gpu.device_type == "integrated" else "Gerätespeicher"
            estimate = " (geschätzt)" if gpu.free_bytes is None else ""
            lines.append(f"{gpu.name}: {gpu.budget_bytes(info.available_ram) / 2**30:.1f} GiB "
                         f"freies Budget{estimate} · {kind}")
        self.window.details.setText("\n".join(lines))

    @Slot(str)
    def _show_fallback(self, status: str) -> None:
        self._show_hardware()
        self.window.fallback.setText(status)
        self.window.fallback.show()

    def _toggle(self, button: bool) -> None:
        if self._delivering:
            self._notice("Bitte warten – Text wird kopiert.")
        else:
            self.pipeline.toggle(button)

    @Slot(str)
    def _notice(self, status: str) -> None:
        self.window.status.setText(status)

    @Slot(str, str)
    def _state_changed(self, _state: str, status: str) -> None:
        self._status = status
        self._update_controls()

    @Slot()
    def _update_controls(self) -> None:
        state = self.pipeline.state
        action = ""
        if self._can_setup:
            if self._models_ready:
                action = "Erneut laden"
            else:
                action = "Download fortsetzen" if state == State.ERROR else "Modelle herunterladen"
        self.window.show_state(
            state, self._status,
            can_record=(not self._delivering and not self.pipeline.occupied and
                        self.pipeline.engine is not None and state in (State.READY, State.ERROR)),
            setup_action=action,
        )

    @Slot(str, str, object)
    def _deliver(self, raw: str, result: str, target: object) -> None:
        self.window.show_result(raw, result)
        self._delivering = True
        self._status = "Text wird kopiert …"
        self._update_controls()
        self.native.deliver(result, cast(Target | None, target), self._delivery_done)

    def _delivery_done(self, status: str) -> None:
        self._delivering = False
        self._status = status
        self._update_controls()
        self.window.copy_status(status)

    @Slot(str)
    def _copy(self, text: str) -> None:
        self.native.copy(text, self._copy_done)

    def _copy_done(self, status: str) -> None:
        self._status = status
        self.window.copy_status(status)

    @Slot()
    def open_settings(self) -> None:
        if self._dialog is not None:
            return
        try:
            microphones = input_devices()
        except Exception:
            microphones = []
        dialog = SettingsDialog(
            self.window, microphones, microphone=self.settings.microphone(), hotkey=self.settings.hotkey(),
            mode=self.settings.mode(), on_top=self.settings.on_top(), model_path=str(self.store.directory),
            model_state="Validiert" if self._models_ready else "Nicht vollständig" if not self._preparing else "In Arbeit",
        )
        self._dialog = dialog
        recheck = False

        def submit(check: bool = False) -> None:
            nonlocal recheck
            mode_changed = dialog.mode.currentData() != self.settings.mode()
            if (check or mode_changed) and (self._preparing or self.pipeline.occupied or self._delivering):
                dialog.warning.setText("Warten Sie, bis der aktuelle Vorgang beendet ist.")
                return
            value = dialog.hotkey.keySequence().toString(QKeySequence.SequenceFormat.PortableText)
            if value != self._registered and not self._set_hotkey(value):
                dialog.warning.setText(self.window.warning.text())
                return
            data = self.settings.store
            data.setValue("window/hotkey", value)
            data.setValue("window/on_top", dialog.on_top.isChecked())
            data.setValue("device/microphone", dialog.microphone.currentData())
            data.setValue("device/mode", dialog.mode.currentData())
            data.sync()
            self._apply_on_top()
            recheck = (check or mode_changed) and self._models_ready
            dialog.accept()

        dialog.buttons.accepted.connect(lambda: submit())
        dialog.recheck.clicked.connect(lambda: submit(True))
        dialog.exec()
        self._dialog = None
        dialog.deleteLater()
        if recheck:
            self.window.fallback.hide()
            self._prepare()

    @Slot()
    def close(self) -> None:
        self._closing = True
        self._cancel.set()
        self.pipeline.close()
        self.settings.store.setValue("window/geometry", self.window.saveGeometry())
        self.settings.store.sync()
        self.native.close()
        self.window.shutdown()
        with self._runtime_lock:
            runtime = self._runtime
        if runtime is not None:
            runtime.close()
        self._setup_worker.shutdown(wait=True, cancel_futures=True)
        self.pipeline.wait_closed()


def main(argv: list[str] | None = None) -> int:
    arguments = argparse.ArgumentParser(description="Lokales deutsches Diktat für Windows")
    arguments.add_argument("--audio-wav", type=Path, help=argparse.SUPPRESS)
    options = arguments.parse_args(argv)
    if sys.platform != "win32":
        return 1
    # Keep the running window independent of path-based Explorer shortcut grouping.
    ctypes.OleDLL("shell32").SetCurrentProcessExplicitAppUserModelID("HoomanVoice.Desktop")
    qt = QApplication(["HoomanVoice"])
    qt.setApplicationName("Hooman Voice")
    qt.setQuitOnLastWindowClosed(False)
    try:
        instance = SingleInstance()
    except (OSError, RuntimeError) as exc:
        QMessageBox.critical(None, "Hooman Voice", str(exc))
        return 1
    try:
        if not instance.primary:
            return 0 if instance.notify_primary() else 1
        window = Window()
        qt.setWindowIcon(window.windowIcon())
        window.windowIconChanged.connect(qt.setWindowIcon)
        try:
            audio = WavSource(options.audio_wav.read_bytes()) if options.audio_wav else None
            controller = Controller(qt, window, Settings(), audio)
        except (OSError, RuntimeError) as exc:
            QMessageBox.critical(None, "Hooman Voice", str(exc))
            return 1
        instance.requested.connect(window.open_window)
        if QSystemTrayIcon.isSystemTrayAvailable():
            window.tray.show()
        QTimer.singleShot(0, window.show)
        try:
            return qt.exec()
        finally:
            if not controller._closing:
                controller.close()
    finally:
        instance.close()
