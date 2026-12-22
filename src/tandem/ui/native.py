"""The handful of Win32 calls the UI needs, via ctypes.

Everything here is Windows-only. On other platforms (and under QT_QPA_PLATFORM=offscreen,
where window handles are not real HWNDs) the functions degrade to harmless no-ops so the
pure-logic tests can import the UI package anywhere.

The process is per-monitor DPI aware v2 (Qt 6 default), so every rectangle and point that
crosses this module is in *physical* screen pixels.
"""

from __future__ import annotations

import ctypes
import logging
import os
import sys
from ctypes import wintypes as wt
from dataclasses import dataclass

from tandem.contracts import Rect

log = logging.getLogger(__name__)

IS_WINDOWS = sys.platform == "win32"

GWL_EXSTYLE = -20
WS_EX_TOPMOST = 0x00000008
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000

WDA_NONE = 0x00
WDA_EXCLUDEFROMCAPTURE = 0x11

DWMWA_USE_IMMERSIVE_DARK_MODE = 20
DWMWA_CAPTION_COLOR = 35
DWMWA_TEXT_COLOR = 36

SPI_GETCLIENTAREAANIMATION = 0x1042

HWND_TOPMOST = -1
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SWP_NOOWNERZORDER = 0x0200

MONITOR_DEFAULTTONEAREST = 2
MONITORINFOF_PRIMARY = 1

# Set to 1 to let screenshots see our windows (for UI review screenshots only).
CAPTURABLE_ENV = "TANDEM_UI_CAPTURABLE"


class _MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD),
        ("rcMonitor", wt.RECT),
        ("rcWork", wt.RECT),
        ("dwFlags", wt.DWORD),
        ("szDevice", wt.WCHAR * 32),
    ]


if IS_WINDOWS:
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _LONG_PTR = ctypes.c_ssize_t
    _user32.GetWindowLongPtrW.restype = _LONG_PTR
    _user32.GetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int]
    _user32.SetWindowLongPtrW.restype = _LONG_PTR
    _user32.SetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int, _LONG_PTR]
    _user32.SetWindowDisplayAffinity.restype = wt.BOOL
    _user32.SetWindowDisplayAffinity.argtypes = [wt.HWND, wt.DWORD]
    _user32.GetWindowDisplayAffinity.restype = wt.BOOL
    _user32.GetWindowDisplayAffinity.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    _user32.GetForegroundWindow.restype = wt.HWND
    _user32.GetForegroundWindow.argtypes = []
    _user32.SetForegroundWindow.restype = wt.BOOL
    _user32.SetForegroundWindow.argtypes = [wt.HWND]
    _user32.BringWindowToTop.restype = wt.BOOL
    _user32.BringWindowToTop.argtypes = [wt.HWND]
    _user32.IsWindow.restype = wt.BOOL
    _user32.IsWindow.argtypes = [wt.HWND]
    _user32.IsWindowVisible.restype = wt.BOOL
    _user32.IsWindowVisible.argtypes = [wt.HWND]
    _user32.GetWindowThreadProcessId.restype = wt.DWORD
    _user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    _user32.AttachThreadInput.restype = wt.BOOL
    _user32.AttachThreadInput.argtypes = [wt.DWORD, wt.DWORD, wt.BOOL]
    _user32.SetWindowPos.restype = wt.BOOL
    _user32.SetWindowPos.argtypes = [
        wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT,
    ]
    _user32.GetWindowRect.restype = wt.BOOL
    _user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
    _MONITORENUMPROC = ctypes.WINFUNCTYPE(
        wt.BOOL, wt.HMONITOR, wt.HDC, ctypes.POINTER(wt.RECT), wt.LPARAM
    )
    _user32.EnumDisplayMonitors.restype = wt.BOOL
    _user32.EnumDisplayMonitors.argtypes = [wt.HDC, ctypes.c_void_p, _MONITORENUMPROC, wt.LPARAM]
    _user32.GetMonitorInfoW.restype = wt.BOOL
    _user32.GetMonitorInfoW.argtypes = [wt.HMONITOR, ctypes.POINTER(_MONITORINFOEXW)]
    _user32.MonitorFromWindow.restype = wt.HMONITOR
    _user32.MonitorFromWindow.argtypes = [wt.HWND, wt.DWORD]
    _user32.MonitorFromPoint.restype = wt.HMONITOR
    _user32.MonitorFromPoint.argtypes = [wt.POINT, wt.DWORD]
    _user32.GetCursorPos.restype = wt.BOOL
    _user32.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
    _user32.SystemParametersInfoW.restype = wt.BOOL
    _user32.SystemParametersInfoW.argtypes = [wt.UINT, wt.UINT, ctypes.c_void_p, wt.UINT]
    _kernel32.GetCurrentThreadId.restype = wt.DWORD
    _kernel32.GetCurrentThreadId.argtypes = []


@dataclass(frozen=True)
class NativeMonitor:
    device: str  # e.g. "\\\\.\\DISPLAY2"
    rect: Rect  # physical px
    work: Rect  # physical px, minus the taskbar
    is_primary: bool


def _rect(r: wt.RECT) -> Rect:
    return (int(r.left), int(r.top), int(r.right), int(r.bottom))


def _qt_on_windows_platform() -> bool:
    """False under QT_QPA_PLATFORM=offscreen (tests), where winId() is not an HWND and
    must never be handed to Win32."""
    try:
        from PySide6.QtGui import QGuiApplication
    except ImportError:  # pragma: no cover - PySide6 is a hard dependency
        return True
    app = QGuiApplication.instance()
    return app is None or QGuiApplication.platformName() == "windows"


def _real(hwnd: int) -> bool:
    return (IS_WINDOWS and bool(hwnd) and _qt_on_windows_platform()
            and bool(_user32.IsWindow(hwnd)))


# --------------------------------------------------------------------------- styles


def add_ex_style(hwnd: int, add: int, remove: int = 0) -> int:
    """OR ``add`` into (and clear ``remove`` from) the window's extended style.
    Returns the resulting style, 0 if nothing was done."""
    if not _real(hwnd):
        return 0
    before = int(_user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE))
    after = (before | add) & ~remove
    if after != before:
        _user32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, after)
        # Frame/style caches only refresh on a SetWindowPos with SWP_FRAMECHANGED.
        _user32.SetWindowPos(hwnd, None, 0, 0, 0, 0,
                             SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_NOOWNERZORDER
                             | SWP_NOZORDER | SWP_FRAMECHANGED)
    return int(_user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE))


def ex_style(hwnd: int) -> int:
    if not _real(hwnd):
        return 0
    return int(_user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE))


def capturable_requested() -> bool:
    return os.environ.get(CAPTURABLE_ENV, "").strip() in {"1", "true", "yes"}


def exclude_from_capture(hwnd: int, *, exclude: bool = True) -> bool:
    """Hide ``hwnd`` from every screen capture (ours, mss, Snipping Tool, Teams...) while
    leaving it on the physical display. Returns True when the window is excluded."""
    if not _real(hwnd):
        return False
    want = WDA_EXCLUDEFROMCAPTURE if exclude else WDA_NONE
    if not _user32.SetWindowDisplayAffinity(hwnd, want):
        err = ctypes.get_last_error()
        log.warning("SetWindowDisplayAffinity(%#x, %#x) failed: error %d", hwnd, want, err)
        return False
    return display_affinity(hwnd) == WDA_EXCLUDEFROMCAPTURE


def display_affinity(hwnd: int) -> int:
    if not _real(hwnd):
        return WDA_NONE
    value = wt.DWORD(0)
    if not _user32.GetWindowDisplayAffinity(hwnd, ctypes.byref(value)):
        return WDA_NONE
    return int(value.value)


def tint_title_bar(hwnd: int, paper: tuple[int, int, int], text: tuple[int, int, int],
                   *, dark: bool) -> None:
    """Make a normal window's title bar match its paper. Windows versions that can't just
    keep the standard one."""
    if not _real(hwnd):
        return
    dwm = ctypes.WinDLL("dwmapi")
    dwm.DwmSetWindowAttribute.argtypes = [wt.HWND, wt.DWORD, ctypes.c_void_p, wt.DWORD]
    dwm.DwmSetWindowAttribute.restype = ctypes.c_long
    for attribute, value in ((DWMWA_USE_IMMERSIVE_DARK_MODE, int(dark)),
                             (DWMWA_CAPTION_COLOR, paper[0] | paper[1] << 8 | paper[2] << 16),
                             (DWMWA_TEXT_COLOR, text[0] | text[1] << 8 | text[2] << 16)):
        v = ctypes.c_uint32(value)
        dwm.DwmSetWindowAttribute(hwnd, attribute, ctypes.byref(v), ctypes.sizeof(v))


def raise_topmost(hwnd: int) -> None:
    """Put ``hwnd`` at the top of the topmost band without activating it."""
    if _real(hwnd):
        _user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0,
                             SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_NOOWNERZORDER)


def window_rect(hwnd: int) -> Rect | None:
    if not _real(hwnd):
        return None
    r = wt.RECT()
    if not _user32.GetWindowRect(hwnd, ctypes.byref(r)):
        return None
    return _rect(r)


def is_visible(hwnd: int) -> bool:
    return _real(hwnd) and bool(_user32.IsWindowVisible(hwnd))


# --------------------------------------------------------------------------- focus


def foreground_window() -> int:
    if not IS_WINDOWS:
        return 0
    return int(_user32.GetForegroundWindow() or 0)


def is_window(hwnd: int) -> bool:
    return _real(hwnd)


def set_foreground(hwnd: int) -> bool:
    """Bring ``hwnd`` to the foreground. Works when this process owns the foreground
    (e.g. right after the user typed into the composer); falls back to briefly attaching
    to the current foreground thread's input queue, the documented way to be allowed."""
    if not _real(hwnd):
        return False
    if foreground_window() == hwnd:
        return True
    if _user32.SetForegroundWindow(hwnd) and foreground_window() == hwnd:
        return True
    fg = foreground_window()
    fg_thread = int(_user32.GetWindowThreadProcessId(fg, None)) if fg else 0
    me = int(_kernel32.GetCurrentThreadId())
    attached = False
    if fg_thread and fg_thread != me:
        attached = bool(_user32.AttachThreadInput(me, fg_thread, True))
    try:
        _user32.BringWindowToTop(hwnd)
        _user32.SetForegroundWindow(hwnd)
    finally:
        if attached:
            _user32.AttachThreadInput(me, fg_thread, False)
    return foreground_window() == hwnd


# --------------------------------------------------------------------------- monitors


def enum_monitors() -> list[NativeMonitor]:
    if not IS_WINDOWS:
        return []
    found: list[NativeMonitor] = []

    def _cb(hmon: int, _hdc: int, _rc: object, _lp: int) -> bool:
        info = _MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(_MONITORINFOEXW)
        if _user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            found.append(NativeMonitor(
                device=str(info.szDevice),
                rect=_rect(info.rcMonitor),
                work=_rect(info.rcWork),
                is_primary=bool(info.dwFlags & MONITORINFOF_PRIMARY),
            ))
        return True

    _user32.EnumDisplayMonitors(None, None, _MONITORENUMPROC(_cb), 0)
    return found


def _monitor_info(hmon: int) -> NativeMonitor | None:
    if not hmon:
        return None
    info = _MONITORINFOEXW()
    info.cbSize = ctypes.sizeof(_MONITORINFOEXW)
    if not _user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
        return None
    return NativeMonitor(str(info.szDevice), _rect(info.rcMonitor), _rect(info.rcWork),
                         bool(info.dwFlags & MONITORINFOF_PRIMARY))


def monitor_of_window(hwnd: int) -> NativeMonitor | None:
    if not _real(hwnd):
        return None
    return _monitor_info(int(_user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST) or 0))


def cursor_pos() -> tuple[int, int] | None:
    if not IS_WINDOWS:
        return None
    pt = wt.POINT()
    if not _user32.GetCursorPos(ctypes.byref(pt)):
        return None
    return (int(pt.x), int(pt.y))


def monitor_at(p: tuple[int, int]) -> NativeMonitor | None:
    if not IS_WINDOWS:
        return None
    return _monitor_info(int(_user32.MonitorFromPoint(wt.POINT(p[0], p[1]),
                                                      MONITOR_DEFAULTTONEAREST) or 0))


# --------------------------------------------------------------------------- settings


def client_area_animation() -> bool:
    """Windows' "Animation effects" setting (Settings > Accessibility > Visual effects).
    The same switch UISettings.AnimationsEnabled reports. Defaults to True if unknown."""
    if not IS_WINDOWS:
        return True
    value = wt.BOOL(1)
    if not _user32.SystemParametersInfoW(SPI_GETCLIENTAREAANIMATION, 0, ctypes.byref(value), 0):
        return True
    return bool(value.value)
