import ctypes as C
import os
from collections.abc import Callable
from dataclasses import replace
from threading import Event
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QByteArray, QTimer

from hooman_voice import windows

OWN = 0x1_0000_0100
EXTERNAL = 0x2_0000_0100
EDIT = 0x2_0000_0200
OTHER = 0x3_0000_0100
PID = os.getpid() + 1
EDITOR = windows._NativeFocus(EXTERNAL, PID, 31, EDIT)
OTHER_WINDOW = windows._NativeFocus(OTHER, PID + 1, 32, OTHER + 1)
FIELD = windows._AutomationFocus(PID, (42, 91), False)
TEXT = "Grüße aus Köln – nächster Termin: 𐍈"


class Win32:
    def __init__(self):
        self.hwnd = EXTERNAL
        self.foreground = lambda: self.hwnd
        self.windows = {EXTERNAL: EDITOR, OTHER: OTHER_WINDOW}
        self.edits = {EDIT, OTHER + 1}
        self.passwords = set()
        self.integrities = dict.fromkeys((os.getpid(), PID, PID + 1), 0x2000)
        self.timestamp = 2000
        self.now = 100.0
        self.busy = 0
        self.held = False
        self.modifier_checks = 0
        self.paste_ok = True
        self.clipboard = "Benutzertext"
        self.owner = EXTERNAL
        self.sequence = 1
        self.copies = []
        self.pastes = []
        self.copy_attempts = 0
        self.hooks = {}
        self.failed_hook = None
        self.unhooks = []
        self.notifications = []
        self.hotkeys = []
        self.hotkey_conflict = False

    def focus(self, hwnd):
        return self.windows.get(hwnd)

    def root(self, hwnd, _flags):
        return next((window.hwnd for window in self.windows.values() if hwnd == window.control), hwnd)

    def window_ids(self, hwnd):
        if hwnd == OWN:
            return 1, os.getpid()
        window = self.windows.get(self.root(hwnd, 2))
        return (window.thread, window.pid) if window else (0, 0)

    def tick(self):
        return self.timestamp

    def native_edit(self, control):
        return control in self.edits

    def edit_is_safe(self, control):
        return control not in self.passwords

    def integrity(self, pid):
        return self.integrities.get(pid)

    def sessions(self, hwnd, session):
        self.notifications.append((hwnd, session))
        return True

    def unsession(self, hwnd):
        self.notifications.append((hwnd, None))

    def register(self, hwnd, registration, mods, key):
        self.hotkeys.append((hwnd, registration, mods, key))
        return not self.hotkey_conflict

    def unregister(self, hwnd, registration):
        self.hotkeys.append((hwnd, registration))

    def copy_text(self, owner, text):
        assert owner == OWN
        self.copy_attempts += 1
        if self.busy:
            self.busy -= 1
            return None
        self.clipboard = text
        self.owner = owner
        self.copies.append(text)
        self.sequence += 1
        return self.sequence

    def clipboard_sequence(self):
        return self.sequence

    def clipboard_owner(self):
        return self.owner

    def modifiers_down(self):
        self.modifier_checks += 1
        return self.held

    def paste(self):
        self.pastes.append((self.hwnd, self.clipboard))
        return self.paste_ok

    def event_callback(self, listener):
        return listener

    def hook(self, event_min, event_max, _module, callback, _pid, _tid, _flags):
        assert event_min == event_max
        if event_min == self.failed_hook:
            return None
        self.hooks[event_min] = callback
        return event_min

    def unhook(self, hook):
        del self.hooks[hook]
        self.unhooks.append(hook)

    def event(self, event_type, hwnd, *, obj=-4, child=0, when=None):
        self.hooks[event_type](event_type, event_type, hwnd, obj, child, 0,
                               self.timestamp + 1 if when is None else when)

    def switch(self, hwnd):
        self.hwnd = hwnd
        self.event(windows._EVENT_SYSTEM_FOREGROUND, hwnd)


class Automation:
    focus: windows._AutomationFocus | None = FIELD
    observe: Callable[[windows._AutomationFocus | None], None]
    closed = False

    def sample(self):
        return self.focus

    def refresh(self):
        self.observe(self.focus)

    def change(self, focus):
        self.focus = focus
        self.observe(focus)

    def close(self):
        self.closed = True


@pytest.fixture
def rest(monkeypatch, qapp, request):
    api = Win32()
    api.failed_hook = getattr(request, "param", None)
    automation = Automation()

    def uia(observe):
        automation.observe = observe
        observe(automation.focus)
        return automation

    monkeypatch.setattr(windows, "_Win32", lambda: api)
    monkeypatch.setattr(windows, "_UIAutomation", uia)
    monkeypatch.setattr(windows, "time", SimpleNamespace(monotonic=lambda: api.now))
    native = windows.NativeWindows(OWN)
    try:
        yield native, api, automation
    finally:
        native.close()


def native_message(native, kind, wparam, lparam=0, *, hwnd=OWN):
    message = windows._Message(hwnd=hwnd, message=kind, wparam=wparam, lparam=lparam)
    return native._filter.nativeEventFilter(QByteArray(b"windows_generic_MSG"), C.addressof(message))[0]


def complete(native, qtbot, target, text=TEXT):
    statuses = []
    native.deliver(text, target, statuses.append)
    qtbot.waitUntil(lambda: len(statuses) == 1, timeout=500)
    return statuses[0]


def test_hotkey_change_preserves_old_registration_on_conflict_and_cleans_up(rest):
    native, api, automation = rest
    ctrl, space = windows.MOD_CONTROL, windows.VK_SPACE
    chord = space << 16 | ctrl
    hotkey = windows._WM_HOTKEY
    pressed = []
    native.hotkey.connect(lambda: pressed.append(True))
    assert native.register_hotkey(ctrl, space)
    assert api.hotkeys == [(OWN, 1, ctrl | windows.MOD_NOREPEAT, space)]
    api.hotkey_conflict = True
    assert not native.register_hotkey(ctrl, ord("F"))
    assert api.hotkeys[-1] == (OWN, 2, ctrl | windows.MOD_NOREPEAT, ord("F"))
    assert not native_message(native, hotkey, 1, chord, hwnd=OTHER)
    assert native_message(native, hotkey, 1, chord)
    assert pressed == [True]
    api.hotkey_conflict = False
    assert native.register_hotkey(ctrl, ord("F"))
    assert api.hotkeys[-2:] == [(OWN, 2, ctrl | windows.MOD_NOREPEAT, ord("F")), (OWN, 1)]
    assert not native.register_hotkey(ctrl, ord("V"))
    assert not native_message(native, hotkey, 1, chord)
    assert native_message(native, hotkey, 2, ord("F") << 16 | ctrl)
    assert pressed == [True, True]
    hooks = set(api.hooks)
    native.close()
    native.close()
    assert api.hotkeys[-1] == (OWN, 2)
    assert api.notifications == [(OWN, 0), (OWN, None)]
    assert not api.hooks and set(api.unhooks) == hooks
    assert automation.closed


def test_valid_target_gets_unicode_and_keeps_clipboard(rest, qtbot):
    native, api, _ = rest
    target = native.capture_target(False)
    assert target is not None
    api.event(windows._EVENT_OBJECT_FOCUS, EDIT)  # Same field, not a different target.
    assert complete(native, qtbot, target) == "Text kopiert · Einfügen gesendet"
    assert api.copies == [TEXT] and api.clipboard == TEXT
    assert api.pastes == [(EXTERNAL, TEXT)]


def test_button_remembers_last_external_window_but_never_pastes_into_own_ui(rest, qtbot):
    native, api, automation = rest
    api.switch(OTHER)
    other_field = windows._AutomationFocus(PID + 1, (3, 2), False)
    automation.change(other_field)
    api.switch(OWN)
    automation.change(windows._AutomationFocus(os.getpid(), (2, 2), False))
    assert native.capture_target(False) is None
    target = native.capture_target(True)
    assert target is not None
    assert complete(native, qtbot, target) == "Ziel geändert – Text kopiert"
    assert not api.pastes
    target = native.capture_target(True)
    assert target is not None
    api.switch(OTHER)
    automation.change(other_field)
    assert complete(native, qtbot, target) == "Text kopiert · Einfügen gesendet"
    assert api.pastes == [(OTHER, TEXT)]


@pytest.mark.parametrize("category", ["window", "control", "accessible child", "UIA", "destroy"])
def test_leaving_and_returning_does_not_reauthorize_paste(rest, qtbot, category):
    native, api, automation = rest
    target = native.capture_target(False)
    assert target is not None
    if category == "window":
        api.switch(OTHER)
        api.switch(EXTERNAL)
    elif category == "control":
        api.windows[EXTERNAL] = replace(EDITOR, control=EDIT + 1)
        api.event(windows._EVENT_OBJECT_FOCUS, EDIT + 1)
        api.windows[EXTERNAL] = EDITOR
        api.event(windows._EVENT_OBJECT_FOCUS, EDIT)
    elif category == "accessible child":
        api.event(windows._EVENT_OBJECT_FOCUS, EDIT, child=3)
        api.event(windows._EVENT_OBJECT_FOCUS, EDIT)
    elif category == "UIA":
        automation.change(replace(FIELD, runtime_id=(42, 93)))
        automation.change(FIELD)
    elif category == "destroy":
        api.event(windows._EVENT_OBJECT_DESTROY, EDIT, obj=0)
    assert complete(native, qtbot, target) == "Ziel geändert – Text kopiert"
    assert api.clipboard == TEXT and not api.pastes


def test_event_before_capture_is_not_a_target_change(rest, qtbot):
    native, api, _ = rest
    api.timestamp = 1  # Previous tick value falls just before the 32-bit wrap.
    target = native.capture_target(False)
    assert target is not None
    api.event(windows._EVENT_SYSTEM_FOREGROUND, OTHER, when=0xffffffff)
    assert complete(native, qtbot, target) == "Text kopiert · Einfügen gesendet"


@pytest.mark.parametrize("condition", ["new PID", "different control", "different UIA id", "native password",
                                        "UIA password", "higher integrity", "unknown integrity", "destroyed window"])
def test_revalidates_current_input_target_before_pasting(rest, qtbot, condition):
    native, api, automation = rest
    target = native.capture_target(False)
    assert target is not None
    if condition == "new PID":
        api.windows[EXTERNAL] = replace(EDITOR, pid=PID + 1)
    elif condition == "different control":
        api.windows[EXTERNAL] = replace(EDITOR, control=EDIT + 1)
    elif condition == "different UIA id":
        automation.focus = replace(FIELD, runtime_id=(42, 93))
    elif condition == "native password":
        api.passwords.add(EDIT)
    elif condition == "UIA password":
        automation.focus = replace(FIELD, password=True)
    elif condition == "higher integrity":
        api.integrities[PID] = 0x3000
    elif condition == "unknown integrity":
        del api.integrities[PID]
    elif condition == "destroyed window":
        del api.windows[EXTERNAL]
    assert complete(native, qtbot, target) == "Ziel geändert – Text kopiert"
    assert api.clipboard == TEXT and not api.pastes


def test_nested_windowless_control_needs_uia_but_native_edit_does_not(rest, qtbot):
    native, api, automation = rest
    automation.change(None)
    api.edits.clear()
    assert native.capture_target(False) is None
    api.edits.add(EDIT)
    target = native.capture_target(False)
    assert target is not None
    assert complete(native, qtbot, target) == "Text kopiert · Einfügen gesendet"


def test_lock_invalidates_target_and_emits_signal(rest, qtbot):
    native, api, _ = rest
    received = []
    native.locked.connect(lambda: received.append(True))
    target = native.capture_target(False)
    assert target is not None
    native_message(native, windows._WM_WTSSESSION_CHANGE, windows._WTS_SESSION_LOCK)
    assert received == [True]
    assert complete(native, qtbot, target) == "Ziel geändert – Text kopiert"
    assert not api.pastes


def test_busy_clipboard_retries_without_inserting_twice(rest, qtbot):
    native, api, _ = rest
    api.busy = 2
    target = native.capture_target(False)
    assert target is not None
    assert complete(native, qtbot, target) == "Text kopiert · Einfügen gesendet"
    assert api.copy_attempts == 3 and api.copies == [TEXT] and api.pastes == [(EXTERNAL, TEXT)]


def test_slow_clipboard_leaves_qt_responsive_and_does_not_paste_late(rest, qtbot, monkeypatch):
    native, api, _ = rest
    entered, release = Event(), Event()
    original_copy = api.copy_text
    ticks, statuses = [], []

    def slow_copy(owner, text):
        entered.set()
        if not release.wait(2):
            raise OSError("blocked clipboard")
        return original_copy(owner, text)

    monkeypatch.setattr(api, "copy_text", slow_copy)
    try:
        QTimer.singleShot(0, lambda: ticks.append(True))
        native.deliver(TEXT, native.capture_target(False), statuses.append)
        qtbot.waitUntil(lambda: entered.is_set() and bool(ticks), timeout=500)
        assert not statuses and api.clipboard == "Benutzertext"
        api.now += 1.01
    finally:
        release.set()
    qtbot.waitUntil(lambda: bool(statuses), timeout=500)
    assert statuses == ["Text kopiert"] and api.clipboard == TEXT and not api.pastes


def test_clipboard_deadline_preserves_old_contents_and_allows_explicit_retry(rest, qtbot):
    native, api, _ = rest
    api.busy = 1
    target = native.capture_target(False)
    assert target is not None
    statuses = []
    native.deliver(TEXT, target, statuses.append)
    api.now += 1.01  # Simulate expiry without waiting a real second.
    qtbot.waitUntil(lambda: len(statuses) == 1, timeout=500)
    assert statuses == ["Zwischenablage nicht verfügbar – erneut kopieren"]
    assert api.clipboard == "Benutzertext" and not api.pastes
    assert api.copy_attempts == 1
    native.copy(TEXT, statuses.append)
    qtbot.waitUntil(lambda: len(statuses) == 2, timeout=500)
    assert statuses[-1] == "Text kopiert" and api.clipboard == TEXT and not api.pastes


def test_waits_for_modifier_release_without_blocking_qt(rest, qtbot):
    native, api, _ = rest
    target = native.capture_target(False)
    assert target is not None
    api.held = True
    statuses = []
    native.deliver(TEXT, target, statuses.append)
    qtbot.wait(15)
    assert api.clipboard == TEXT and not statuses and not api.pastes
    api.held = False
    qtbot.waitUntil(lambda: len(statuses) == 1, timeout=500)
    assert statuses == ["Text kopiert · Einfügen gesendet"] and api.pastes == [(EXTERNAL, TEXT)]


def test_modifier_timeout_never_pastes_after_deadline(rest, qtbot):
    native, api, _ = rest
    target = native.capture_target(False)
    assert target is not None
    api.held = True
    statuses = []
    native.deliver(TEXT, target, statuses.append)
    qtbot.waitUntil(lambda: api.modifier_checks > 0, timeout=500)
    api.now += 2.01
    qtbot.waitUntil(lambda: bool(statuses), timeout=500)
    assert statuses == ["Modifikatortaste noch gedrückt – Text kopiert"]
    assert not api.pastes and api.clipboard == TEXT


def test_window_change_during_modifier_wait_is_copy_only(rest, qtbot):
    native, api, _ = rest
    target = native.capture_target(False)
    assert target is not None
    api.held = True
    statuses = []
    native.deliver(TEXT, target, statuses.append)
    qtbot.wait(15)
    assert not statuses
    api.switch(OTHER)
    api.switch(EXTERNAL)
    api.held = False
    qtbot.waitUntil(lambda: len(statuses) == 1, timeout=500)
    assert statuses == ["Ziel geändert – Text kopiert"] and not api.pastes


def test_copy_supersedes_pending_paste_and_never_types_new_clipboard_contents(rest, qtbot):
    native, api, _ = rest
    target = native.capture_target(False)
    assert target is not None
    api.held = True
    delivery, copied = [], []
    native.deliver(TEXT, target, delivery.append)
    native.copy("Ersatz", copied.append)
    api.held = False
    qtbot.waitUntil(lambda: bool(copied), timeout=500)
    assert delivery == ["Durch neueren Kopiervorgang ersetzt"]
    assert copied == ["Text kopiert"] and api.clipboard == "Ersatz" and not api.pastes


def test_replacement_by_other_app_during_wait_is_not_pasted(rest, qtbot):
    native, api, _ = rest
    target = native.capture_target(False)
    assert target is not None
    api.held = True
    statuses = []
    native.deliver(TEXT, target, statuses.append)
    qtbot.waitUntil(lambda: api.modifier_checks > 0, timeout=500)
    api.sequence += 1
    api.clipboard = "Nicht das Diktat"
    api.held = False
    qtbot.waitUntil(lambda: len(statuses) == 1, timeout=500)
    assert statuses == ["Zwischenablage geändert – erneut kopieren"]
    assert api.clipboard == "Nicht das Diktat" and not api.pastes


def test_partial_send_reports_clipboard_only_without_repeat_paste(rest, qtbot):
    native, api, _ = rest
    target = native.capture_target(False)
    assert target is not None
    api.paste_ok = False
    assert complete(native, qtbot, target) == "Einfügen nicht vollständig gesendet – Text kopiert"
    assert api.pastes == [(EXTERNAL, TEXT)] and api.clipboard == TEXT


@pytest.mark.parametrize("rest", [windows._EVENT_OBJECT_FOCUS], indirect=True)
def test_missing_focus_tracking_only_copies(rest, qtbot):
    native, api, _ = rest
    assert native.capture_target(False) is None
    assert complete(native, qtbot, None) == "Ziel geändert – Text kopiert"
    assert api.clipboard == TEXT and not api.pastes


def test_close_cancels_pending_clipboard_retry(rest, qtbot):
    native, api, _ = rest
    api.busy = 1
    statuses = []
    native.copy(TEXT, statuses.append)
    native.close()
    qtbot.wait(35)
    assert api.copy_attempts == 1 and api.clipboard == "Benutzertext" and not statuses


def test_queued_focus_change_during_verification_prevents_paste(rest, qtbot):
    native, api, automation = rest
    target = native.capture_target(False)
    assert target is not None

    def switch_away_and_back():
        api.switch(OTHER)
        api.switch(EXTERNAL)

    def sample():
        QTimer.singleShot(0, switch_away_and_back)
        return FIELD

    automation.sample = sample
    assert complete(native, qtbot, target) == "Ziel geändert – Text kopiert"
    assert api.clipboard == TEXT and not api.pastes


def test_native_buffer_is_transferred_as_terminated_unicode():
    backend = windows._Win32.__new__(windows._Win32)
    storage = C.create_string_buffer(len(TEXT.encode("utf-16-le")) + 2)
    events = []
    backend._open_clipboard = lambda owner: events.append(("open", owner)) or True
    backend._close_clipboard = lambda: events.append(("close",)) or True
    backend._empty_clipboard = lambda: events.append(("empty",)) or True
    backend._alloc = lambda flags, size: len(storage) == size and flags == 0x0042 and 36
    backend._lock = lambda handle: C.addressof(storage) if handle == 36 else None
    backend._unlock = lambda handle: events.append(("unlock", handle))
    backend._free = lambda handle: events.append(("free", handle))
    backend._set_clipboard = lambda fmt, handle: events.append(("set", fmt, handle)) or True
    backend.clipboard_sequence = lambda: events.append(("sequence",)) or 333
    assert backend.copy_text(OWN, TEXT) == 333
    assert storage.raw == TEXT.encode("utf-16-le") + b"\0\0"
    assert events == [("open", OWN), ("unlock", 36), ("empty",), ("set", 13, 36), ("close",), ("sequence",)]


def test_foreign_clipboard_owner_prevents_paste_even_at_original_sequence(rest, qtbot):
    native, api, _ = rest
    statuses = []
    api.held = True
    native.deliver(TEXT, native.capture_target(False), statuses.append)
    qtbot.waitUntil(lambda: api.modifier_checks > 0, timeout=500)
    api.owner = OTHER
    api.held = False
    qtbot.waitUntil(lambda: bool(statuses))
    assert statuses == ["Zwischenablage geändert – erneut kopieren"] and not api.pastes


@pytest.mark.parametrize(("sent", "keyups"), [(0, []), (1, [0x11]), (2, [0x56, 0x11]), (3, [0x11]), (4, [])])
def test_sendinput_uses_x64_input_stride_and_only_releases_after_partial_send(sent, keyups):
    backend = windows._Win32.__new__(windows._Win32)
    calls = []

    def send(count, inputs, size):
        assert size == 40
        calls.append([(inputs[i].type, inputs[i].data.keyboard.vk, inputs[i].data.keyboard.flags) for i in range(count)])
        return sent if len(calls) == 1 else count

    backend._send_input = send
    assert backend.paste() is (sent == 4)
    assert calls[0] == [(1, 0x11, 0), (1, 0x56, 0), (1, 0x56, 2), (1, 0x11, 2)]
    assert calls[1:] == ([[(1, vk, 2) for vk in keyups]] if keyups else [])
