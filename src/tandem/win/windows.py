"""Top-level window enumeration and activation (ctypes only, no extra dependencies).

Adapted from the patterns that are known to work on Windows 11:

* Packaged (Store) apps own a frame window of class ``ApplicationFrameWindow`` that belongs to
  ``ApplicationFrameHost.exe``; the real app process owns a child ``CoreWindow``. The real
  process name is read from that child and the window's AUMID from its property store.
* Foreground changes are refused by the foreground lock unless our thread is attached to the
  current foreground thread, so activation attaches, and falls back to an ALT tap.
* Elevation is read from the process token and fails closed (unreadable == elevated).

Nothing here injects keys or touches windows except :func:`activate`, :func:`minimize`,
:func:`maximize` and :func:`close` (a graceful WM_CLOSE, never a process kill).
"""

from __future__ import annotations

import ctypes
import logging
import os
import time
from collections.abc import Callable
from ctypes import wintypes
from dataclasses import dataclass

log = logging.getLogger(__name__)

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
_shell32 = ctypes.WinDLL("shell32", use_last_error=True)
_ole32 = ctypes.WinDLL("ole32", use_last_error=True)

GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
DWMWA_CLOAKED = 14
SW_MINIMIZE = 6
SW_RESTORE = 9
SW_MAXIMIZE = 3
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x0008
TOKEN_ELEVATION_CLASS = 20
WM_CLOSE = 0x0010
VK_MENU = 0x12
KEYEVENTF_KEYUP = 0x0002
INPUT_KEYBOARD = 1
VT_LPWSTR = 31
_SHOW_WAIT_S = 0.5  # how long a minimize/maximize/restore may take before we move on

FRAME_HOST = "applicationframehost"
FRAME_CLASS = "ApplicationFrameWindow"
_SKIP_CLASSES = frozenset({"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"})

_WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

_user32.EnumWindows.argtypes = [_WNDENUMPROC, wintypes.LPARAM]
_user32.EnumWindows.restype = wintypes.BOOL
_user32.EnumChildWindows.argtypes = [wintypes.HWND, _WNDENUMPROC, wintypes.LPARAM]
_user32.EnumChildWindows.restype = wintypes.BOOL
_user32.IsHungAppWindow.argtypes = [wintypes.HWND]
_user32.IsHungAppWindow.restype = wintypes.BOOL
_user32.ShowWindowAsync.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.ShowWindowAsync.restype = wintypes.BOOL
_user32.IsWindowVisible.argtypes = [wintypes.HWND]
_user32.IsWindowVisible.restype = wintypes.BOOL
_user32.IsWindow.argtypes = [wintypes.HWND]
_user32.IsWindow.restype = wintypes.BOOL
_user32.IsIconic.argtypes = [wintypes.HWND]
_user32.IsIconic.restype = wintypes.BOOL
_user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
_user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
_user32.GetWindowTextLengthW.restype = ctypes.c_int
_user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
_user32.GetWindowTextW.restype = ctypes.c_int
_user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
_user32.GetClassNameW.restype = ctypes.c_int
_user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
_user32.GetWindowThreadProcessId.restype = wintypes.DWORD
_user32.GetForegroundWindow.argtypes = []
_user32.GetForegroundWindow.restype = wintypes.HWND
_user32.IsZoomed.argtypes = [wintypes.HWND]
_user32.IsZoomed.restype = wintypes.BOOL
_user32.BringWindowToTop.argtypes = [wintypes.HWND]
_user32.BringWindowToTop.restype = wintypes.BOOL
_user32.SetForegroundWindow.argtypes = [wintypes.HWND]
_user32.SetForegroundWindow.restype = wintypes.BOOL
_user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
_user32.AttachThreadInput.restype = wintypes.BOOL
_user32.SwitchToThisWindow.argtypes = [wintypes.HWND, wintypes.BOOL]
_user32.SwitchToThisWindow.restype = None
_user32.PostMessageW.argtypes = [
    wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
]
_user32.PostMessageW.restype = wintypes.BOOL

_dwmapi.DwmGetWindowAttribute.argtypes = [
    wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
]
_dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long

_kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_kernel32.OpenProcess.restype = wintypes.HANDLE
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_kernel32.CloseHandle.restype = wintypes.BOOL
_kernel32.GetCurrentThreadId.argtypes = []
_kernel32.GetCurrentThreadId.restype = wintypes.DWORD
_kernel32.QueryFullProcessImageNameW.argtypes = [
    wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
]
_kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL

_advapi32.OpenProcessToken.argtypes = [
    wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE),
]
_advapi32.OpenProcessToken.restype = wintypes.BOOL
_advapi32.GetTokenInformation.argtypes = [
    wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
    ctypes.POINTER(wintypes.DWORD),
]
_advapi32.GetTokenInformation.restype = wintypes.BOOL


@dataclass(frozen=True)
class WindowInfo:
    hwnd: int
    title: str
    pid: int  # the real app's process (for packaged apps, not ApplicationFrameHost)
    process: str  # lowercase exe stem without ".exe"; "" when unreadable
    aumid: str | None
    minimized: bool
    elevated: bool  # True also when the token could not be read (fail closed)


# ------------------------------------------------------------------------------ helpers


def _text(hwnd: int) -> str:
    n = _user32.GetWindowTextLengthW(hwnd)
    if n <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(n + 1)
    _user32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def _class_name(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    _user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def _pid_of(hwnd: int) -> int:
    pid = wintypes.DWORD(0)
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def _cloaked(hwnd: int) -> bool:
    v = wintypes.DWORD(0)
    hr = _dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(v), ctypes.sizeof(v))
    return hr == 0 and v.value != 0


def _process_stem(pid: int) -> str:
    h = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ""
    try:
        size = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(1024)
        if not _kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return ""
        base = os.path.basename(buf.value).lower()
        return base[:-4] if base.endswith(".exe") else base
    finally:
        _kernel32.CloseHandle(h)


class _TokenElevation(ctypes.Structure):
    _fields_ = [("TokenIsElevated", wintypes.DWORD)]


def _elevated(pid: int) -> bool:
    """Fail closed: anything unreadable counts as elevated."""
    h = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return True
    try:
        tok = wintypes.HANDLE()
        if not _advapi32.OpenProcessToken(h, TOKEN_QUERY, ctypes.byref(tok)):
            return True
        try:
            el = _TokenElevation()
            got = wintypes.DWORD(0)
            ok = _advapi32.GetTokenInformation(
                tok, TOKEN_ELEVATION_CLASS, ctypes.byref(el), ctypes.sizeof(el), ctypes.byref(got)
            )
            return True if not ok else bool(el.TokenIsElevated)
        finally:
            _kernel32.CloseHandle(tok)
    finally:
        _kernel32.CloseHandle(h)


def _core_window_pid(frame_hwnd: int, host_pid: int) -> int:
    """The real app's pid behind an ApplicationFrameWindow (a child owned by another process)."""
    found: list[int] = []

    def cb(hwnd: int, _lp: int) -> bool:
        pid = _pid_of(hwnd)
        if pid and pid != host_pid:
            found.append(pid)
            return False
        return True

    _user32.EnumChildWindows(frame_hwnd, _WNDENUMPROC(cb), 0)
    return found[0] if found else 0


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_ulong), ("Data2", ctypes.c_ushort),
        ("Data3", ctypes.c_ushort), ("Data4", ctypes.c_ubyte * 8),
    ]


class _PropertyKey(ctypes.Structure):
    _fields_ = [("fmtid", _GUID), ("pid", ctypes.c_ulong)]


class _PropVariant(ctypes.Structure):
    _fields_ = [
        ("vt", ctypes.c_ushort), ("r1", ctypes.c_ushort), ("r2", ctypes.c_ushort),
        ("r3", ctypes.c_ushort), ("val", ctypes.c_void_p), ("val2", ctypes.c_void_p),
    ]


def _guid(text: str) -> _GUID:
    g = _GUID()
    _ole32.CLSIDFromString(ctypes.c_wchar_p(text), ctypes.byref(g))
    return g


def window_aumid(hwnd: int) -> str | None:
    """The window's AppUserModelID from its property store, or None. Never raises."""
    store = ctypes.c_void_p()
    try:
        _ole32.CoInitializeEx(None, 2)  # already-initialised (any mode) is fine
        iid = _guid("{886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99}")  # IPropertyStore
        hr = _shell32.SHGetPropertyStoreForWindow(
            ctypes.c_void_p(hwnd), ctypes.byref(iid), ctypes.byref(store)
        )
        if hr != 0 or not store.value:
            return None
        vtbl = ctypes.cast(store, ctypes.POINTER(ctypes.c_void_p))[0]
        fns = ctypes.cast(vtbl, ctypes.POINTER(ctypes.c_void_p))
        get_value = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(_PropertyKey),
            ctypes.POINTER(_PropVariant),
        )(fns[5])
        release = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(fns[2])
        try:
            key = _PropertyKey(_guid("{9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3}"), 5)
            pv = _PropVariant()
            if get_value(store, ctypes.byref(key), ctypes.byref(pv)) != 0:
                return None
            try:
                if pv.vt == VT_LPWSTR and pv.val:
                    return ctypes.wstring_at(pv.val) or None
                return None
            finally:
                _ole32.PropVariantClear(ctypes.byref(pv))
        finally:
            release(store)
    except Exception:
        return None


# --------------------------------------------------------------------------- enumeration


def list_windows(*, include_own: bool = False) -> list[WindowInfo]:
    """Visible, titled, non-tool, non-cloaked top-level windows, topmost first (Z-order)."""
    own = os.getpid()
    raw: list[tuple[int, str, str, int]] = []

    def cb(hwnd: int, _lp: int) -> bool:
        if not _user32.IsWindowVisible(hwnd):
            return True
        if _user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE) & WS_EX_TOOLWINDOW:
            return True
        title = _text(hwnd)
        if not title:
            return True
        cls = _class_name(hwnd)
        if cls in _SKIP_CLASSES or _cloaked(hwnd):
            return True
        raw.append((hwnd, title, cls, _pid_of(hwnd)))
        return True

    _user32.EnumWindows(_WNDENUMPROC(cb), 0)

    out: list[WindowInfo] = []
    stems: dict[int, str] = {}
    elev: dict[int, bool] = {}
    for hwnd, title, cls, pid in raw:
        if pid == own and not include_own:
            continue
        aumid: str | None = None
        real = pid
        if cls == FRAME_CLASS:
            real = _core_window_pid(hwnd, pid) or pid
            aumid = window_aumid(hwnd)
        if real == own and not include_own:
            continue
        if real not in stems:
            stems[real] = _process_stem(real)
            elev[real] = _elevated(real)
        out.append(
            WindowInfo(
                hwnd=hwnd, title=title, pid=real, process=stems[real], aumid=aumid,
                minimized=bool(_user32.IsIconic(hwnd)), elevated=elev[real],
            )
        )
    return out


def foreground_hwnd() -> int:
    h = _user32.GetForegroundWindow()
    return int(h) if h else 0


def window_pid(hwnd: int) -> int:
    return _pid_of(hwnd)


def exists(hwnd: int) -> bool:
    return bool(_user32.IsWindow(hwnd))


# ---------------------------------------------------------------------------- activation


class _KeybdInput(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t),
    ]


class _MouseInput(ctypes.Structure):  # only here to give the INPUT union its real size
    _fields_ = [
        ("dx", ctypes.c_long), ("dy", ctypes.c_long), ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t),
    ]


class _InputUnion(ctypes.Union):
    _fields_ = [("ki", _KeybdInput), ("mi", _MouseInput)]


class _Input(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _InputUnion)]


_user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_Input), ctypes.c_int]
_user32.SendInput.restype = wintypes.UINT


def _alt_tap() -> bool:
    """Inject a bare ALT press+release with SendInput; it lifts the foreground lock for us."""
    arr = (_Input * 2)()
    for i, flags in enumerate((0, KEYEVENTF_KEYUP)):
        arr[i].type = INPUT_KEYBOARD
        arr[i].ki = _KeybdInput(VK_MENU, 0, flags, 0, 0)
    return _user32.SendInput(2, arr, ctypes.sizeof(_Input)) == 2


def _attach_and_raise(hwnd: int) -> None:
    me = _kernel32.GetCurrentThreadId()
    fg = foreground_hwnd()
    # sharing an input queue with a hung thread would hang us too
    fg_thread = (_user32.GetWindowThreadProcessId(fg, None)
                 if fg and not _user32.IsHungAppWindow(fg) else 0)
    attached = bool(fg_thread) and fg_thread != me and bool(
        _user32.AttachThreadInput(me, fg_thread, True)
    )
    try:
        _user32.BringWindowToTop(hwnd)
        _user32.SetForegroundWindow(hwnd)
    finally:
        if attached:
            _user32.AttachThreadInput(me, fg_thread, False)


def _confirm_foreground(hwnd: int, timeout_s: float) -> bool:
    deadline = time.monotonic() + timeout_s
    while True:
        if foreground_hwnd() == hwnd:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.02)


def _show(hwnd: int, command: int, reached: Callable[[int], object]) -> bool:
    """ShowWindow without waiting on the window's own thread, which may be busy for seconds.
    False for a hung window; otherwise gives the change a moment to happen."""
    if _user32.IsHungAppWindow(hwnd):
        return False
    _user32.ShowWindowAsync(hwnd, command)
    deadline = time.monotonic() + _SHOW_WAIT_S
    while not reached(hwnd) and time.monotonic() < deadline:
        time.sleep(0.01)
    return True


def activate(hwnd: int) -> bool:
    """Bring ``hwnd`` to the foreground (restoring it if minimized). True once confirmed.

    Works from a background process (the foreground lock normally refuses it): attach-and-raise,
    then an ALT tap via SendInput, then SwitchToThisWindow. Never changes a user setting.
    Refuses elevated, hung or vanished windows. Blocking (about 1.3 s worst case): call from a
    worker thread.
    """
    if not exists(hwnd) or _elevated(_pid_of(hwnd)):
        return False
    if _user32.IsIconic(hwnd):
        if not _show(hwnd, SW_RESTORE, lambda h: not _user32.IsIconic(h)):
            return False
    elif _user32.IsHungAppWindow(hwnd):
        return False
    if foreground_hwnd() == hwnd:
        return True
    _attach_and_raise(hwnd)
    if _confirm_foreground(hwnd, 0.2):
        log.debug("activate %s: attach_and_raise", hwnd)
        return True
    _alt_tap()
    _attach_and_raise(hwnd)
    if _confirm_foreground(hwnd, 0.25):
        log.debug("activate %s: alt_tap+attach_and_raise", hwnd)
        return True
    _user32.SwitchToThisWindow(hwnd, True)
    if _confirm_foreground(hwnd, 0.3):
        log.debug("activate %s: SwitchToThisWindow", hwnd)
        return True
    log.debug("activate %s: all methods failed", hwnd)
    return False


def minimize(hwnd: int) -> bool:
    if not exists(hwnd) or _elevated(_pid_of(hwnd)):
        return False
    return _show(hwnd, SW_MINIMIZE, _user32.IsIconic)


def maximize(hwnd: int) -> bool:
    if not exists(hwnd) or _elevated(_pid_of(hwnd)):
        return False
    return _show(hwnd, SW_MAXIMIZE, _user32.IsZoomed)


def close(hwnd: int) -> bool:
    """Ask ``hwnd`` to close, as clicking its X does (WM_CLOSE), so unsaved work still prompts.

    Returns True once the message is posted; does not wait for the window to go away. Refuses
    vanished, elevated and our own windows. Never terminates a process.
    """
    if not exists(hwnd):
        return False
    pid = _pid_of(hwnd)
    if pid == os.getpid() or _elevated(pid):
        return False
    return bool(_user32.PostMessageW(hwnd, WM_CLOSE, 0, 0))
