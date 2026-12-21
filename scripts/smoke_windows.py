"""Realer Qt-/Notepad-Smoke mit Hotkey, TTS, Clipboard und SendInput."""

import argparse
import ipaddress
import os
import subprocess
import sys
import time
from _ctypes import COMError
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import psutil
import pywintypes
import win32api
import win32clipboard
import win32con
import win32gui
import win32process
from pywinauto import Desktop, keyboard
from pywinauto.uia_defines import NoPatternInterfaceError
from smoke_models import require_words, synthesize

from hooman_voice.app import hotkey_label
from hooman_voice.audio import Microphone
from hooman_voice.config import Settings, program_dir
from hooman_voice.models import ModelStore
from hooman_voice.windows import MOD_CONTROL, MOD_NOREPEAT, _Win32


def wait_for(predicate: Callable[[], bool], *, timeout: float = 12, message: str) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            if predicate():
                return
        except COMError as error:
            # Notepad's UIA provider can transiently fail while its editor is changing.
            if error.hresult not in (-2147220991, -2147418113):  # EVENT_E_ALL_SUBSCRIBERS_FAILED, E_UNEXPECTED
                raise
            if time.monotonic() >= deadline:
                raise AssertionError(message) from error
        if time.monotonic() >= deadline:
            raise AssertionError(message)
        time.sleep(.025)


def microphone_smoke() -> None:
    microphone = Microphone()
    microphone.start()
    try:
        time.sleep(.35)
        frames = len(microphone.stop().pcm) // (2 * microphone.channels)
    finally:
        microphone.abort()
    if not frames:
        raise AssertionError("Das echte Standardmikrofon hat keine Frames geliefert.")
    print(f"Mikrofon: {frames} Frames bei {microphone.rate} Hz (keine Nutzer-Sprachbewertung).")


def clipboard(text: str | None = None, *, owner: int = 0) -> str:
    try:
        win32clipboard.OpenClipboard(owner)
    except pywintypes.error:
        return ""
    try:
        if text is not None:
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardText(text, win32con.CF_UNICODETEXT)
        if not win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
            return ""
        return str(win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT))
    finally:
        win32clipboard.CloseClipboard()


def open_notepad(desktop: Any, handles: list[int], scratch: Path,
                 existing: tuple[Any, Any] | None = None) -> tuple[Any, Any]:
    visible = {item.handle for item in desktop.windows()}
    if existing is None:
        scratch.touch(exist_ok=False)
        subprocess.Popen(["notepad.exe", str(scratch)])
    else:
        focus(*existing)
        keyboard.send_keys("^+n", vk_packet=False)  # New window, not a second tab.
    fresh: list[Any] = []

    def find() -> bool:
        for window in desktop.windows():
            if window.class_name() != "Notepad":
                continue
            if existing is None:
                if scratch.stem not in window.window_text():
                    continue
            elif window.handle in visible:
                continue
            editors = window.descendants(class_name="RichEditD2DPT", control_type="Document")
            if not editors:
                editors = window.descendants(class_name="RichEditD2DPT") or window.descendants(control_type="Edit")
            if editors:
                fresh.extend((window, editors[0]))
                return True
        return False

    wait_for(find, message="Notepad hat den Testeditor nicht geöffnet.")
    window, editor = fresh
    if window.handle in visible:
        # Modern Notepad may have opened our empty file as a tab in an existing window.
        try:
            separate = open_notepad(desktop, handles, scratch, (window, editor))
        finally:
            if scratch.stem in win32gui.GetWindowText(window.handle):
                focus(window, editor)
                if scratch.stem in win32gui.GetWindowText(window.handle):
                    keyboard.send_keys("^w", vk_packet=False)  # Close only our identified tab.
        focus(*separate)
        return separate
    handles.append(window.handle)
    focus(window, editor)
    return window, editor


def editor_text(editor: Any) -> str:
    try:
        text = editor.iface_text.DocumentRange.GetText(-1)
    except NoPatternInterfaceError:
        text = editor.iface_value.CurrentValue
    return str(text).rstrip("\r\n")


def app_window(desktop: Any, process: subprocess.Popen[Any]) -> Any:
    found: list[int] = []

    def discover() -> bool:
        if (status := process.poll()) is not None:
            raise AssertionError(f"Hooman Voice vor Fensterstart beendet (Exit {status}).")
        ids = {process.pid, *(child.pid for child in psutil.Process(process.pid).children(recursive=True))}

        def match(handle: int, _data: object) -> None:
            if (win32process.GetWindowThreadProcessId(handle)[1] in ids and
                    win32gui.IsWindowVisible(handle) and win32gui.GetWindowText(handle) == "Hooman Voice"):
                found.append(handle)

        win32gui.EnumWindows(match, None)
        return bool(found)

    wait_for(discover, timeout=20, message="Eigenes Hooman-Voice-Fenster nicht gefunden.")
    return desktop.window(handle=found[0])


def terminate_test_process(process: subprocess.Popen[Any]) -> None:
    if process.poll() is not None:
        return
    with_children = psutil.Process(process.pid).children(recursive=True)
    for child in reversed(with_children):
        try:
            child.terminate()
        except psutil.NoSuchProcess:
            pass
    if process.poll() is None:
        process.terminate()
    process.wait(timeout=10)
    _, alive = psutil.wait_procs(with_children, timeout=10)
    if alive:
        raise AssertionError(f"Testprozesse nach Beenden noch aktiv: {[child.pid for child in alive]}")


def has_status(window: Any, *texts: str) -> bool:
    return any(item.window_text() in texts for item in window.descendants(control_type="Text"))


def focus(window: Any, editor: Any) -> None:
    window.set_focus()
    hwnd = window.handle
    wait_for(lambda: win32gui.GetForegroundWindow() == hwnd,
             message="Testfenster wurde nicht zum Vordergrundfenster.")
    # UIA SetFocus alone can activate modern Notepad without setting hwndFocus.
    editor.set_focus()
    editor.click_input()
    native = _Win32()
    control = editor.handle

    def editor_has_focus() -> bool:
        current = native.focus(hwnd)
        return current is not None and current.control == control and native.foreground() == hwnd

    wait_for(editor_has_focus, timeout=3, message="Notepad-Editor hat keinen nativen Tastaturfokus.")


def _test_hotkey(profile: Path) -> tuple[str, int]:
    native = _Win32()
    for key, vk in (("Ctrl+Space", win32con.VK_SPACE), ("Ctrl+F8", win32con.VK_F8)):
        if native.register(None, 1, MOD_CONTROL | MOD_NOREPEAT, vk):
            if not native.unregister(None, 1):
                raise RuntimeError("Test-Hotkey konnte nicht freigegeben werden.")
            settings = Settings(profile / "HoomanVoice")
            settings.store.setValue("window/hotkey", key)
            settings.store.sync()
            print(f"Hotkey im separaten Testprofil: {hotkey_label(key)}", flush=True)
            return key, vk
    raise RuntimeError("Strg+Leertaste und Strg+F8 sind belegt. Kein Hotkey gesendet.")


def pressed_hotkey(window: Any, hotkey: tuple[str, int], *, held: bool = False) -> None:
    key, vk = hotkey
    # Registration can be lost between the preflight and launch. The app only
    # labels its record button with the shortcut it successfully registered.
    labels = {f"{action} ({hotkey_label(key)})" for action in ("Start", "Stopp")}
    if not any(button.window_text().replace("&", "") in labels
               for button in window.descendants(control_type="Button")):
        raise AssertionError("Hotkey nicht in der Testinstanz registriert. Keine Eingabe gesendet.")
    # Repeated down while still held also exercises MOD_NOREPEAT on the actual registered key.
    win32api.keybd_event(win32con.VK_CONTROL, 0, 0, 0)
    try:
        win32api.keybd_event(vk, 0, 0, 0)
        if held:
            time.sleep(.18)
            win32api.keybd_event(vk, 0, 0, 0)
            time.sleep(.18)
    finally:
        win32api.keybd_event(vk, 0, win32con.KEYEVENTF_KEYUP, 0)
        win32api.keybd_event(win32con.VK_CONTROL, 0, win32con.KEYEVENTF_KEYUP, 0)


def close_notepad(handle: int, desktop: Any) -> None:
    if not win32gui.IsWindow(handle):
        return
    win32gui.PostMessage(handle, win32con.WM_CLOSE, 0, 0)
    window = desktop.window(handle=handle)
    deadline = time.monotonic() + 3
    while win32gui.IsWindow(handle) and time.monotonic() < deadline:
        try:
            for button in window.descendants(control_type="Button"):
                if button.window_text().replace("&", "") in ("Nicht speichern", "Don't save", "Don’t save"):
                    button.invoke()
                    return
        except COMError:
            if win32gui.IsWindow(handle):
                raise
            return
        time.sleep(.05)


def exercise(command: list[str]) -> None:
    desktop = Desktop(backend="uia")
    child: subprocess.Popen[Any] | None = None
    handles: list[int] = []
    owned_runtimes: dict[tuple[int, float], psutil.Process] = {}
    with TemporaryDirectory(prefix="HoomanVoice-Windows-") as temporary:
        hotkey = _test_hotkey(Path(temporary))
        env = {**os.environ, "LOCALAPPDATA": temporary}
        wav = Path(temporary) / "hed da.wav"
        synthesize(wav)
        scratch = Path(temporary) / f"{Path(temporary).name}.txt"
        try:
            first, edit_first = open_notepad(desktop, handles, scratch)
            keyboard.send_keys("+a+b{HOME}{RIGHT}", vk_packet=False)
            wait_for(lambda: editor_text(edit_first) == "AB", timeout=3,
                     message="AB konnte nicht im eigenen Testdokument platziert werden.")
            child = subprocess.Popen([*command, "--audio-wav", str(wav)], env=env)
            window = app_window(desktop, child)

            def inspect_connections() -> None:
                root = psutil.Process(child.pid)
                children = root.children(recursive=True)
                for process in children:
                    owned_runtimes[(process.pid, process.create_time())] = process
                for process in [root, *children]:
                    try:
                        connections = process.net_connections(kind="inet")
                    except psutil.NoSuchProcess:
                        continue
                    for connection in connections:
                        if connection.raddr and not ipaddress.ip_address(connection.raddr.ip).is_loopback:
                            raise AssertionError(f"Externe Verbindung beobachtet: {process.name()} {connection.raddr}")

            def ready() -> bool:
                inspect_connections()
                return has_status(window, "Bereit")

            wait_for(ready, timeout=240, message="Modelle sind nicht bereit (Runtimes und Modelle vorab einrichten).")
            second, edit_second = open_notepad(desktop, handles, scratch, (first, edit_first))
            keyboard.send_keys("+z+w+e+i", vk_packet=False)
            wait_for(lambda: editor_text(edit_second) == "ZWEI", timeout=3,
                     message="ZWEI konnte nicht im zweiten Testfenster platziert werden.")
            focus(first, edit_first)
            keyboard.send_keys("{HOME}{RIGHT}", vk_packet=False)
            pressed_hotkey(window, hotkey, held=True)
            wait_for(lambda: has_status(window, "Aufnahme läuft"), message="Gehaltene Taste startete keine einzelne Aufnahme.")
            pressed_hotkey(window, hotkey)

            def inserted() -> bool:
                inspect_connections()
                if has_status(window, "Ziel geändert – Text kopiert"):
                    raise AssertionError("Das erste Notepad-Ziel war zum Einfügezeitpunkt nicht mehr sicher.")
                if not has_status(window, "Text kopiert · Einfügen gesendet"):
                    return False
                content = editor_text(edit_first)
                return content != "AB" and content.startswith("A") and content.endswith("B")

            wait_for(inserted, timeout=180, message="Kein Text am ursprünglichen Cursor eingefügt.")
            text = clipboard()
            require_words(text, "morgen", "nicht")
            assert editor_text(edit_first) == f"A{text}B"
            keyboard.send_keys("^v", vk_packet=False)
            wait_for(lambda: editor_text(edit_first) == f"A{text}{text}B",
                     message="Die Zwischenablage ließ sich nicht erneut einfügen.")
            assert clipboard() == text
            assert clipboard("HoomanVoice smoke sentinel", owner=first.handle) == "HoomanVoice smoke sentinel"
            pressed_hotkey(window, hotkey)
            wait_for(lambda: has_status(window, "Aufnahme läuft"), message="Zweite Aufnahme nicht gestartet.")
            pressed_hotkey(window, hotkey)
            wait_for(lambda: has_status(window, "Sprache wird erkannt …", "Text wird überarbeitet …"),
                     message="Verarbeitungsphase nicht beobachtet.")
            focus(second, edit_second)

            def copy_only() -> bool:
                inspect_connections()
                return has_status(window, "Ziel geändert – Text kopiert")

            wait_for(copy_only, timeout=180, message="Zielwechsel wurde nicht als Nur-Kopieren behandelt.")
            assert editor_text(edit_second) == "ZWEI"
            assert editor_text(edit_first) == f"A{text}{text}B"
            require_words(clipboard(), "morgen", "nicht")
            window.set_focus()
            window.child_window(title_re="^Start", control_type="Button").click_input()
            wait_for(lambda: has_status(window, "Aufnahme läuft"), message="Startklick hat keine Aufnahme gestartet.")
            assert not window.child_window(title="Abbrechen", control_type="Button").exists(timeout=0)
            window.child_window(title_re="^Stopp", control_type="Button").click_input()
            wait_for(copy_only, timeout=180, message="Stoppklick hat keinen Text fertiggestellt.")
            require_words(clipboard(), "morgen", "nicht")
            reopen_primary(command, window.handle, env)
            inspect_connections()
            win32gui.PostMessage(window.handle, win32con.WM_SYSCOMMAND, win32con.SC_CLOSE, 0)
            assert child.wait(timeout=15) == 0
            wait_for(lambda: not any(process.is_running() for process in owned_runtimes.values()),
                     message="Eigene Laufzeitprozesse wurden nicht beendet.")
            print("Hotkey/Notepad, Start-/Stopp-Klick, Zielwechsel, Clipboard, Einzelinstanz, Fenster-Schließen und Runtime-Cleanup: OK")
        finally:
            if child is not None:
                terminate_test_process(child)
            for handle in reversed(handles):
                close_notepad(handle, desktop)


def reopen_primary(command: list[str], handle: int, env: dict[str, str]) -> None:
    win32gui.PostMessage(handle, win32con.WM_SYSCOMMAND, win32con.SC_MINIMIZE, 0)
    wait_for(lambda: win32gui.IsIconic(handle), message="Fenster wurde nicht minimiert.")
    subprocess.run(command, check=True, timeout=10, env=env)
    wait_for(lambda: win32gui.IsWindowVisible(handle) and not win32gui.IsIconic(handle),
             message="Zweitstart hat das vorhandene Fenster nicht wiederhergestellt.")


def shell_smoke(command: list[str]) -> None:
    desktop = Desktop(backend="uia")
    with TemporaryDirectory(prefix="HoomanVoice-Windows-") as temporary:
        env = {**os.environ, "LOCALAPPDATA": temporary}
        for shortcut in (False, True):
            child = subprocess.Popen(command, env=env)
            try:
                window = app_window(desktop, child)
                handle = window.handle
                if shortcut:
                    window.set_focus()
                    keyboard.send_keys("^q", vk_packet=False)
                else:
                    reopen_primary(command, handle, env)
                    win32gui.PostMessage(handle, win32con.WM_SYSCOMMAND, win32con.SC_CLOSE, 0)
                assert child.wait(timeout=15) == 0
                assert not win32gui.IsWindow(handle)
            finally:
                terminate_test_process(child)
    print("Natives Qt-Fenster, Zweitstart, Fenster-X und Strg+Q: OK (ohne Diktat).")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--microphone-only", action="store_true")
    modes.add_argument("--shell-only", action="store_true")
    modes.add_argument("--exe", type=Path, help="Gepackte App statt Python-Modul testen")
    args = parser.parse_args()
    if args.microphone_only:
        microphone_smoke()
        return
    command = [str(args.exe.resolve())] if args.exe else [sys.executable, "-m", "hooman_voice"]
    if args.shell_only:
        shell_smoke(command)
        return
    root = args.exe.resolve().parent if args.exe else program_dir()
    missing = [str(path) for engine in ("whisper", "llama")
               if not (path := root / "runtime" / engine / "cpu" / f"{engine}-server.exe").is_file()]
    if missing:
        raise SystemExit("Native Runtimes fehlen: " + ", ".join(missing))
    store = ModelStore(root)
    if not store.ready():
        raise SystemExit(f"Zuerst beide gepinnten Modelle einrichten: {store.directory}")
    exercise(command)
    if args.exe is None:
        microphone_smoke()


if __name__ == "__main__":
    main()
