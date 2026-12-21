"""Win32 hotkey, focus history, and clipboard delivery for the Qt window."""

import ctypes as C
import os
import time
from _ctypes import COMError
from collections.abc import Callable
from concurrent.futures import Future
from ctypes import wintypes as W
from dataclasses import dataclass
from queue import Full, Queue, SimpleQueue
from threading import Event, Lock, Thread

from PySide6.QtCore import (
    QAbstractNativeEventFilter,
    QCoreApplication,
    QObject,
    Qt,
    QTimer,
    Signal,
    Slot,
)

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000
VK_SPACE = 0x20

_WM_HOTKEY = 0x0312
_WM_WTSSESSION_CHANGE = 0x02B1
_WTS_SESSION_LOCK = 0x7
_EVENT_SYSTEM_FOREGROUND = 0x0003
_EVENT_OBJECT_DESTROY = 0x8001
_EVENT_OBJECT_FOCUS = 0x8005
_VK_CONTROL = 0x11
_VK_V = 0x56
_MODIFIER_KEYS = (0x10, _VK_CONTROL, 0x12, 0x5B, 0x5C)  # Shift, Ctrl, Alt, both Windows keys
_KEYEVENTF_KEYUP = 0x0002
_CF_UNICODETEXT = 13

COPIED = "Text kopiert"
TARGET_CHANGED = "Ziel geändert – Text kopiert"
COPY_FAILED = "Zwischenablage nicht verfügbar – erneut kopieren"
MODIFIERS_HELD = "Modifikatortaste noch gedrückt – Text kopiert"
PASTE_SENT = "Text kopiert · Einfügen gesendet"

_U32 = C.c_uint32
_I32 = C.c_int32
_U16 = C.c_uint16
_UPTR = C.c_size_t
_IPTR = C.c_ssize_t


class _Point(C.Structure):
    _fields_ = [("x", _I32), ("y", _I32)]


class _Rect(C.Structure):
    _fields_ = [("left", _I32), ("top", _I32), ("right", _I32), ("bottom", _I32)]


class _Message(C.Structure):
    _fields_ = [
        ("hwnd", W.HWND), ("message", _U32), ("wparam", _UPTR), ("lparam", _IPTR),
        ("time", _U32), ("point", _Point), ("private", _U32),
    ]


class _GuiThreadInfo(C.Structure):
    _fields_ = [
        ("size", _U32), ("flags", _U32), ("active", W.HWND), ("focus", W.HWND),
        ("capture", W.HWND), ("menu_owner", W.HWND), ("move_size", W.HWND),
        ("caret", W.HWND), ("caret_rect", _Rect),
    ]


class _MouseInput(C.Structure):
    _fields_ = [
        ("dx", _I32), ("dy", _I32), ("mouse_data", _U32), ("flags", _U32),
        ("time", _U32), ("extra_info", _UPTR),
    ]


class _KeyboardInput(C.Structure):
    _fields_ = [
        ("vk", _U16), ("scan", _U16), ("flags", _U32), ("time", _U32), ("extra_info", _UPTR),
    ]


class _HardwareInput(C.Structure):
    _fields_ = [("message", _U32), ("param_low", _U16), ("param_high", _U16)]


class _InputData(C.Union):
    _fields_ = [("mouse", _MouseInput), ("keyboard", _KeyboardInput), ("hardware", _HardwareInput)]


class _Input(C.Structure):
    _fields_ = [("type", _U32), ("data", _InputData)]


class _SidAndAttributes(C.Structure):
    _fields_ = [("sid", C.c_void_p), ("attributes", _U32)]


def _bind(dll, name, result, *params):
    function = getattr(dll, name)
    function.restype = result
    function.argtypes = params
    return function


@dataclass(frozen=True, slots=True)
class _NativeFocus:
    hwnd: int
    pid: int
    thread: int
    control: int


@dataclass(frozen=True, slots=True)
class _AutomationFocus:
    pid: int
    runtime_id: tuple[int, ...]
    password: bool


@dataclass(frozen=True, slots=True)
class Target:
    native: _NativeFocus
    automation: _AutomationFocus | None
    automation_version: int
    started: int
    accessible_object: tuple[int, int] | None


class _Win32:
    def __init__(self):
        user = C.WinDLL("user32", use_last_error=True)
        kernel = C.WinDLL("kernel32", use_last_error=True)
        security = C.WinDLL("advapi32", use_last_error=True)
        session = C.WinDLL("wtsapi32", use_last_error=True)
        hwnd, handle, boolean, pointer = W.HWND, W.HANDLE, _I32, C.c_void_p
        p_u32 = C.POINTER(_U32)
        self.event_callback = C.WINFUNCTYPE(None, handle, _U32, hwnd, _I32, _I32, _U32, _U32)
        self.hook = _bind(user, "SetWinEventHook", handle, _U32, _U32, handle, self.event_callback, _U32, _U32, _U32)
        self.unhook = _bind(user, "UnhookWinEvent", boolean, handle)
        self.sessions = _bind(session, "WTSRegisterSessionNotification", boolean, hwnd, _U32)
        self.unsession = _bind(session, "WTSUnRegisterSessionNotification", boolean, hwnd)
        self.register = _bind(user, "RegisterHotKey", boolean, hwnd, _I32, _U32, _U32)
        self.unregister = _bind(user, "UnregisterHotKey", boolean, hwnd, _I32)
        self.foreground = _bind(user, "GetForegroundWindow", hwnd)
        self.root = _bind(user, "GetAncestor", hwnd, hwnd, _U32)
        self._window_thread = _bind(user, "GetWindowThreadProcessId", _U32, hwnd, p_u32)
        self._gui_info = _bind(user, "GetGUIThreadInfo", boolean, _U32, C.POINTER(_GuiThreadInfo))
        self._class_name = _bind(user, "GetClassNameW", _I32, hwnd, W.LPWSTR, _I32)
        self._window_style = _bind(user, "GetWindowLongPtrW", _IPTR, hwnd, _I32)
        self._send_message = _bind(user, "SendMessageTimeoutW", _IPTR, hwnd, _U32, _UPTR, _IPTR, _U32, _U32, C.POINTER(_UPTR))
        self._key_state = _bind(user, "GetAsyncKeyState", C.c_short, _I32)
        self._send_input = _bind(user, "SendInput", _U32, _U32, C.POINTER(_Input), _I32)
        self.tick = _bind(kernel, "GetTickCount", _U32)
        self._open_clipboard = _bind(user, "OpenClipboard", boolean, hwnd)
        self._empty_clipboard = _bind(user, "EmptyClipboard", boolean)
        self._set_clipboard = _bind(user, "SetClipboardData", handle, _U32, handle)
        self._close_clipboard = _bind(user, "CloseClipboard", boolean)
        self.clipboard_sequence = _bind(user, "GetClipboardSequenceNumber", _U32)
        self.clipboard_owner = _bind(user, "GetClipboardOwner", hwnd)
        self._alloc = _bind(kernel, "GlobalAlloc", handle, _U32, _UPTR)
        self._lock = _bind(kernel, "GlobalLock", pointer, handle)
        self._unlock = _bind(kernel, "GlobalUnlock", boolean, handle)
        self._free = _bind(kernel, "GlobalFree", handle, handle)
        self._open_process = _bind(kernel, "OpenProcess", handle, _U32, boolean, _U32)
        self._close_handle = _bind(kernel, "CloseHandle", boolean, handle)
        self._open_token = _bind(security, "OpenProcessToken", boolean, handle, _U32, C.POINTER(handle))
        self._token_info = _bind(security, "GetTokenInformation", boolean, handle, _I32, pointer, _U32, p_u32)
        self._sid_count = _bind(security, "GetSidSubAuthorityCount", C.POINTER(C.c_ubyte), pointer)
        self._sid_authority = _bind(security, "GetSidSubAuthority", p_u32, pointer, _U32)

    def window_ids(self, hwnd: int) -> tuple[int, int]:
        pid = _U32()
        return self._window_thread(hwnd, C.byref(pid)), pid.value

    def focus(self, hwnd: int | None) -> _NativeFocus | None:
        if not hwnd:
            return None
        thread, pid = self.window_ids(hwnd)
        info = _GuiThreadInfo(size=C.sizeof(_GuiThreadInfo))
        if not pid or not self._gui_info(thread, C.byref(info)) or info.active != hwnd or not info.focus:
            return None
        if info.flags & 0x001E:  # Menus and modal move/size loops do not direct text to hwndFocus.
            return None
        if self.root(info.focus, 2) != hwnd or self.window_ids(info.focus)[1] != pid:  # GA_ROOT
            return None
        return _NativeFocus(hwnd, pid, thread, info.focus)

    def native_edit(self, hwnd: int) -> bool:
        name = C.create_unicode_buffer(256)
        if not self._class_name(hwnd, name, len(name)):
            return False
        class_name = name.value.casefold()
        return class_name == "edit" or class_name.startswith("richedit")

    def edit_is_safe(self, hwnd: int) -> bool:
        C.set_last_error(0)
        style = self._window_style(hwnd, -16)  # GWL_STYLE
        if style & 0x0020 or (not style and C.get_last_error()):  # ES_PASSWORD
            return False
        password_char = _UPTR()
        # The password character may also have been set dynamically (EM_SETPASSWORDCHAR).
        return bool(self._send_message(hwnd, 0x00D2, 0, 0, 0x0003, 50, C.byref(password_char))) and not password_char.value

    def integrity(self, pid: int) -> int | None:
        process = self._open_process(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not process:
            return None
        try:
            token = W.HANDLE()
            if not self._open_token(process, 0x0008, C.byref(token)):  # TOKEN_QUERY
                return None
            try:
                size = _U32()
                self._token_info(token, 25, None, 0, C.byref(size))  # TokenIntegrityLevel
                if not size.value:
                    return None
                buffer = C.create_string_buffer(size.value)
                if not self._token_info(token, 25, buffer, size, C.byref(size)):
                    return None
                sid = _SidAndAttributes.from_buffer(buffer).sid
                count = self._sid_count(sid)[0]
                return self._sid_authority(sid, count - 1)[0] if count else None
            finally:
                self._close_handle(token)
        finally:
            self._close_handle(process)

    def copy_text(self, owner: int, text: str) -> int | None:
        if not self._open_clipboard(owner):
            return None
        try:
            if "\0" in text:
                raise ValueError("CF_UNICODETEXT cannot contain embedded NULs")
            data = text.encode("utf-16-le")
            memory = self._alloc(0x0042, len(data) + 2)  # GMEM_MOVEABLE | GMEM_ZEROINIT
            if not memory:
                raise C.WinError(C.get_last_error())
            try:
                address = self._lock(memory)
                if not address:
                    raise C.WinError(C.get_last_error())
                try:
                    C.memmove(address, data, len(data))
                finally:
                    self._unlock(memory)
                if not self._empty_clipboard() or not self._set_clipboard(_CF_UNICODETEXT, memory):
                    raise C.WinError(C.get_last_error())
                memory = None  # The system owns the moveable block after SetClipboardData.
            finally:
                if memory:
                    self._free(memory)
        finally:
            if not self._close_clipboard():
                raise C.WinError(C.get_last_error())
        # Windows can advance the sequence when CloseClipboard publishes the content.
        return self.clipboard_sequence()

    def modifiers_down(self) -> bool:
        return any(self._key_state(key) & 0x8000 for key in _MODIFIER_KEYS)

    def _keys(self, keys: tuple[tuple[int, bool], ...]) -> int:
        inputs = (_Input * len(keys))(*(
            _Input(type=1, data=_InputData(keyboard=_KeyboardInput(vk=key, flags=_KEYEVENTF_KEYUP if up else 0)))
            for key, up in keys
        ))
        return self._send_input(len(inputs), inputs, C.sizeof(_Input))

    def paste(self) -> bool:
        sent = self._keys(((_VK_CONTROL, False), (_VK_V, False), (_VK_V, True), (_VK_CONTROL, True)))
        if sent == 2:
            self._keys(((_VK_V, True), (_VK_CONTROL, True)))
        elif sent in (1, 3):
            self._keys(((_VK_CONTROL, True),))
        # Release inserted keys after a partial write, but never send another key-down.
        return sent == 4


class _UIAutomation:
    """Lookups stay in one MTA; callers see only immutable data.

    No UIA event handler is registered: a focus change inside our own Qt window makes Qt raise
    a UIA event from the GUI thread, which then waits for the handler while holding Python's GIL.
    """

    def __init__(self, observe: Callable[[_AutomationFocus | None], None]):
        # comtypes initializes COM for the thread importing it; initialize the worker separately.
        import comtypes
        import comtypes.client

        self._ready = Event()
        self._stop = Event()
        self._stale = Event()
        self._requests: Queue[Future | None] = Queue(maxsize=1)
        self._thread = Thread(target=self._run, args=(comtypes, observe), daemon=True, name="uia-focus")
        self._thread.start()

    def sample(self) -> _AutomationFocus | None:
        if not self._ready.is_set():
            return None
        future: Future = Future()
        deadline = time.monotonic() + 0.12
        try:
            self._requests.put(future, timeout=0.12)  # A refresh may occupy the only slot.
            return future.result(timeout=max(0, deadline - time.monotonic()))
        except (Full, TimeoutError):
            future.cancel()
            return None

    def refresh(self) -> None:
        """Report the focused element to the observer soon; requests coalesce."""
        self._stale.set()
        try:
            self._requests.put_nowait(None)
        except Full:
            pass  # The request still queued is answered after this call and sees the flag.

    def close(self) -> None:
        self._stop.set()
        try:
            self._requests.put_nowait(None)
        except Full:
            pass
        self._thread.join(timeout=0.25)

    def _run(self, comtypes, observe) -> None:
        try:
            comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
        except comtypes.COMError:
            return
        try:
            self._listen(comtypes, observe)
        except (comtypes.COMError, OSError, ImportError):
            # UIA is supplemental for controls with independent native identity.
            pass
        finally:
            self._ready.clear()
            comtypes.CoUninitialize()

    def _listen(self, comtypes, observe) -> None:
        client = comtypes.client
        system_root = os.environ.get("SystemRoot")
        if not system_root:
            return
        interface = client.GetModule(os.path.join(system_root, "System32", "UIAutomationCore.dll"))
        clsid = "{E22AD333-B25F-460C-83D0-0581107395C9}"  # CUIAutomation8
        automation = client.CreateObject(clsid, interface=interface.IUIAutomation2)
        automation.ConnectionTimeout = 100
        automation.TransactionTimeout = 100
        cache = automation.CreateCacheRequest()
        cache.AutomationElementMode = 0  # AutomationElementMode_None: cached values only.
        runtime_id_property = 30000
        for property_id in (runtime_id_property, 30002, 30019):  # RuntimeId, ProcessId, IsPassword
            cache.AddProperty(property_id)

        def read(element) -> _AutomationFocus | None:
            try:
                if element:
                    pid = element.CachedProcessId
                    runtime_id = element.GetCachedPropertyValue(runtime_id_property)
                    if pid > 0 and isinstance(runtime_id, tuple) and runtime_id:
                        return _AutomationFocus(pid, runtime_id, bool(element.CachedIsPassword))
            except comtypes.COMError:
                pass
            return None

        def focused() -> _AutomationFocus | None:
            try:
                return read(automation.GetFocusedElementBuildCache(cache))
            except comtypes.COMError:
                return None

        observe(focused())
        self._ready.set()
        while True:
            request = self._requests.get()
            if self._stop.is_set():
                return
            stale = self._stale.is_set()
            self._stale.clear()
            focus = focused()
            if stale:
                observe(focus)
            if request is not None and request.set_running_or_notify_cancel():
                request.set_result(focus)


class _NativeEventFilter(QAbstractNativeEventFilter):
    def __init__(self, owner: "NativeWindows"):
        super().__init__()
        self._owner = owner

    def nativeEventFilter(self, event_type, message):
        if event_type not in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
            return False, 0
        msg = _Message.from_address(int(message))
        return self._owner._native_message(msg), 0


@dataclass(slots=True)
class _Operation:
    text: str
    done: Callable[[str], None]
    deadline: float
    delivery: bool = False
    target: Target | None = None
    sequence: int | None = None
    verified: bool = False


def _taskbar_list():
    from comtypes import GUID, CoCreateInstance, IUnknown

    class ITaskbarList3(IUnknown):
        _iid_ = GUID("{EA1AFB91-9E28-4B86-90E9-9E9F8A5EEFAF}")
        _methods_ = []

    # Windows SDK shobjidl_core.h: ITaskbarList::HrInit and ITaskbarList3::SetOverlayIcon.
    taskbar = CoCreateInstance(GUID("{56FDF344-FD6D-11D0-958A-006097C9A090}"), ITaskbarList3)
    initialize = C.WINFUNCTYPE(C.HRESULT)(3, "HrInit")
    initialize(taskbar)
    return taskbar


class NativeWindows(QObject):
    hotkey = Signal()
    locked = Signal()
    taskbar_created = Signal()
    _clipboard_done = Signal(object, bool)

    def __init__(self, hwnd: int):
        super().__init__()
        self._hwnd = hwnd
        self._win = _Win32()
        self._taskbar_message = C.windll.user32.RegisterWindowMessageW("TaskbarButtonCreated")
        self._taskbar = None
        self._pid = os.getpid()
        self._integrity = self._win.integrity(self._pid)
        self._closed = False
        self._hotkey: tuple[int, int, int] | None = None
        self._last_external: _NativeFocus | None = self._external_focus()
        self._last_accessible_focus: tuple[_NativeFocus, tuple[int, int] | None] | None = None
        self._focus_lock = Lock()
        self._automation_focus: _AutomationFocus | None = None
        self._automation_native: _NativeFocus | None = None
        self._automation_version = 0
        self._target: Target | None = None
        self._target_changed = False
        self._operation: _Operation | None = None
        self._copying: _Operation | None = None
        self._clipboard_requests: SimpleQueue[str | None] | None = None
        self._clipboard_done.connect(self._on_clipboard_done)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.timeout.connect(self._advance)
        self._filter = _NativeEventFilter(self)
        application = QCoreApplication.instance()
        assert application is not None
        self._application = application
        self._application.installNativeEventFilter(self._filter)
        self._sessions = self._win.sessions(hwnd, 0)  # NOTIFY_FOR_THIS_SESSION
        self._event_callback = self._win.event_callback(self._focus_event)
        self._hooks = tuple(
            self._win.hook(event, event, None, self._event_callback, 0, 0, 0)
            for event in (_EVENT_SYSTEM_FOREGROUND, _EVENT_OBJECT_FOCUS, _EVENT_OBJECT_DESTROY)
        )
        try:
            self._uia = _UIAutomation(self._observe_automation)
        except (ImportError, OSError):
            self._uia = None

    def set_taskbar_status(self, color: str, description: str) -> None:
        # Explorer may display a pinned shortcut instead of the window icon.
        from PySide6.QtGui import QColor, QImage, QPainter

        if self._closed:
            return
        image = QImage(32, 32, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(Qt.GlobalColor.transparent)
        with QPainter(image) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor("#151515"))
            painter.drawEllipse(2, 2, 30, 30)
            painter.setBrush(QColor(color))
            painter.drawEllipse(5, 5, 24, 24)
        icon = image.toHICON()
        try:
            if self._taskbar is None:
                self._taskbar = _taskbar_list()
            overlay = C.WINFUNCTYPE(C.HRESULT, W.HWND, W.HICON, W.LPCWSTR)(18, "SetOverlayIcon")
            overlay(self._taskbar, self._hwnd, icon, description)
        except (COMError, OSError):
            # Explorer can be unavailable during shell restart; TaskbarButtonCreated restores it.
            self._taskbar = None
        finally:
            C.windll.user32.DestroyIcon(W.HICON(icon))

    def register_hotkey(self, modifiers: int, vk: int) -> bool:
        if self._closed:
            return False
        modifiers |= MOD_NOREPEAT
        if (modifiers, vk) == (MOD_CONTROL | MOD_NOREPEAT, _VK_V):
            return False  # The app cannot also register the chord it uses to paste.
        old = self._hotkey
        if old and old[1:] == (modifiers, vk):
            return True
        registration = 2 if old and old[0] == 1 else 1
        if not self._win.register(self._hwnd, registration, modifiers, vk):
            return False
        self._hotkey = (registration, modifiers, vk)
        if old:
            self._win.unregister(self._hwnd, old[0])
        return True

    def _native_message(self, msg: _Message) -> bool:
        if self._closed or msg.hwnd != self._hwnd:
            return False
        if msg.message == self._taskbar_message:
            self._taskbar = None
            self.taskbar_created.emit()
            return False
        if msg.message == _WM_HOTKEY and self._hotkey and msg.wparam == self._hotkey[0]:
            modifiers, vk = self._hotkey[1:]
            pressed = (msg.lparam & 0xffff) & ~MOD_NOREPEAT
            if pressed == modifiers & ~MOD_NOREPEAT and msg.lparam >> 16 == vk:
                self.hotkey.emit()
            return True
        if msg.message == _WM_WTSSESSION_CHANGE and msg.wparam == _WTS_SESSION_LOCK:
            self._target_changed = True
            self._last_external = None
            self._last_accessible_focus = None
            self.locked.emit()
        return False

    def _external_focus(self) -> _NativeFocus | None:
        hwnd = self._win.foreground()
        if not hwnd or self._win.window_ids(hwnd)[1] == self._pid:
            return None
        focus = self._win.focus(hwnd)
        return focus if self._win.foreground() == hwnd else None

    def _observe_automation(self, focus: _AutomationFocus | None) -> None:
        if self._closed or (focus is not None and focus.pid == self._pid):
            return
        native = self._external_focus() if focus else None
        with self._focus_lock:
            if focus != self._automation_focus:
                self._automation_version += 1
            self._automation_focus = focus
            if focus is None or (native is not None and native.pid == focus.pid):
                self._automation_native = native
            else:
                self._automation_native = None

    def _focus_event(self, _hook, event, hwnd, object_id, child_id, _thread, when):
        if self._closed or not hwnd:
            return
        target = self._target
        # WinEvent timestamps are 32-bit GetTickCount values and may wrap.
        latched = target is not None and ((when - target.started) & 0xffffffff) < 0x80000000
        if event == _EVENT_OBJECT_DESTROY:
            if object_id == 0 and child_id == 0:
                if target is not None and latched and hwnd in (target.native.hwnd, target.native.control):
                    self._target_changed = True
                if self._last_external and hwnd in (self._last_external.hwnd, self._last_external.control):
                    self._last_external = None
                    self._last_accessible_focus = None
            return
        root = self._win.root(hwnd, 2) or hwnd
        _, pid = self._win.window_ids(root)
        if pid == self._pid:
            return
        # OBJID_WINDOW and OBJID_CLIENT with CHILDID_SELF both refer to the HWND itself.
        accessible = None if object_id in (0, -4) and child_id == 0 else (object_id, child_id)
        if self._uia is not None:
            self._uia.refresh()
        if target is not None and latched and (
            root != target.native.hwnd or pid != target.native.pid
            or (event == _EVENT_OBJECT_FOCUS and (
                hwnd != target.native.control or accessible != target.accessible_object
            ))
        ):
            self._target_changed = True
        if root == self._win.foreground():
            native = self._win.focus(root)
            if event == _EVENT_OBJECT_FOCUS and native is not None and hwnd == native.control:
                self._last_accessible_focus = native, accessible
            elif native != self._last_external:
                self._last_accessible_focus = None
            self._last_external = native

    def capture_target(self, from_button: bool) -> Target | None:
        self._target = None
        if self._closed or not all(self._hooks):
            return None
        started = self._win.tick()
        hwnd = self._win.foreground()
        own = hwnd and self._win.window_ids(hwnd)[1] == self._pid
        remembered = bool(from_button and own)
        native = self._last_external if remembered else (None if own else self._win.focus(hwnd))
        if native is None:
            return None
        with self._focus_lock:
            version = self._automation_version
            cached = self._automation_focus if self._automation_native == native else None
        focus = cached if remembered else (self._uia.sample() if self._uia else None)
        if focus is not None and (focus.pid != native.pid or focus.password):
            return None
        edit = self._win.native_edit(native.control)
        if focus is None and (cached is not None or not edit):
            # Without a stable UIA identity, only a dedicated native edit can identify the field.
            return None
        if edit and not self._win.edit_is_safe(native.control):
            return None
        if not remembered and self._external_focus() != native:
            return None
        with self._focus_lock:
            if version != self._automation_version:
                return None
        accessible = self._last_accessible_focus
        self._target_changed = False
        self._target = Target(native, focus, version, started, accessible[1] if accessible and accessible[0] == native else None)
        return self._target

    def copy(self, text: str, done: Callable[[str], None]) -> None:
        self._begin(_Operation(text, done, time.monotonic() + 1))

    def deliver(self, text: str, target: Target | None, done: Callable[[str], None]) -> None:
        self._begin(_Operation(text, done, time.monotonic() + 1, True, target))

    def _begin(self, operation: _Operation) -> None:
        if self._closed:
            return
        previous = self._operation
        self._timer.stop()
        self._operation = operation
        if previous is not None:
            self._forget(previous.target)
            previous.done("Durch neueren Kopiervorgang ersetzt")
        if self._operation is operation:
            self._advance()

    def _forget(self, target: Target | None) -> None:
        if self._target is target:
            self._target = None

    def _finish(self, operation: _Operation, status: str) -> None:
        self._operation = None
        self._forget(operation.target)
        operation.done(status)

    def _target_is_current(self, target: Target | None) -> bool:
        if target is None or target is not self._target or self._target_changed:
            return False
        with self._focus_lock:
            if target.automation_version != self._automation_version:
                return False
        return self._external_focus() == target.native

    def _target_is_safe(self, target: Target) -> bool:
        integrity = self._win.integrity(target.native.pid)
        if integrity is None or self._integrity is None or integrity > self._integrity:
            return False
        control = target.native.control
        edit = self._win.native_edit(control)
        if edit and not self._win.edit_is_safe(control):
            return False
        if target.automation is not None:
            return self._uia is not None and self._uia.sample() == target.automation
        return edit

    def _copy_worker(self, requests: SimpleQueue[str | None]) -> None:
        while (text := requests.get()) is not None:
            try:
                sequence = self._win.copy_text(self._hwnd, text)
            except (OSError, ValueError):
                self._clipboard_done.emit(None, True)
            else:
                self._clipboard_done.emit(sequence, False)

    @Slot(object, bool)
    def _on_clipboard_done(self, sequence: int | None, failed: bool) -> None:
        operation, self._copying = self._copying, None
        if self._closed:
            return
        if operation is None or operation is not self._operation:
            self._advance()
            return
        if failed:
            self._finish(operation, COPY_FAILED)
        elif sequence is None:
            self._retry(operation, COPY_FAILED)
        elif operation.delivery and time.monotonic() < operation.deadline:
            operation.sequence = sequence
            operation.deadline = time.monotonic() + 2
            # Give queued WinEvents a turn after copying, before checking the target.
            self._timer.start(1)
        else:
            self._finish(operation, COPIED)

    def _advance(self) -> None:
        operation = self._operation
        if operation is None or self._closed or self._copying is not None:
            return
        if operation.sequence is None:
            if time.monotonic() >= operation.deadline:
                self._finish(operation, COPY_FAILED)
                return
            if self._clipboard_requests is None:
                self._clipboard_requests = SimpleQueue()
                # EmptyClipboard can wait for another application's window procedure.
                # Do not wait for that window in Qt, including during shutdown.
                Thread(target=self._copy_worker, args=(self._clipboard_requests,),
                       daemon=True, name="clipboard").start()
            self._copying = operation
            self._clipboard_requests.put(operation.text)
            return
        target = operation.target
        if target is None or not self._target_is_current(target):
            self._finish(operation, TARGET_CHANGED)
        elif time.monotonic() >= operation.deadline:
            self._finish(operation, MODIFIERS_HELD)
        elif self._win.modifiers_down():
            operation.verified = False
            self._retry(operation, MODIFIERS_HELD)
        elif not operation.verified:
            if self._target_is_safe(target):
                operation.verified = True
                # Cross-process checks can queue more focus events: drain before input.
                self._timer.start(1)
            else:
                self._finish(operation, TARGET_CHANGED)
        elif (not operation.sequence or self._win.clipboard_sequence() != operation.sequence
              or self._win.clipboard_owner() != self._hwnd):
            self._finish(operation, "Zwischenablage geändert – erneut kopieren")
        elif not self._target_is_current(target):
            self._finish(operation, TARGET_CHANGED)
        elif self._win.paste():
            self._finish(operation, PASTE_SENT)
        else:
            self._finish(operation, "Einfügen nicht vollständig gesendet – Text kopiert")

    def _retry(self, operation: _Operation, status: str) -> None:
        remaining = operation.deadline - time.monotonic()
        if remaining <= 0:
            self._finish(operation, status)
        else:
            self._timer.start(min(25, max(1, int(remaining * 1000))))

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._taskbar = None
        self._timer.stop()
        self._operation = None
        self._target = None
        if self._clipboard_requests is not None:
            self._clipboard_requests.put(None)
        self._application.removeNativeEventFilter(self._filter)
        if self._hotkey is not None:
            self._win.unregister(self._hwnd, self._hotkey[0])
            self._hotkey = None
        if self._sessions:
            self._win.unsession(self._hwnd)
        for hook in self._hooks:
            if hook:
                self._win.unhook(hook)
        if self._uia is not None:
            self._uia.close()
