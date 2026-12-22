"""Per-monitor DPI awareness and virtual-screen geometry."""

from __future__ import annotations

import ctypes

_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
_PROCESS_PER_MONITOR_DPI_AWARE = 2

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.GetSystemMetrics.argtypes = [ctypes.c_int]
_user32.GetSystemMetrics.restype = ctypes.c_int


def make_dpi_aware() -> None:
    """Make this process per-monitor DPI aware v2. Idempotent; errors are swallowed."""
    try:
        fn = _user32.SetProcessDpiAwarenessContext
        fn.argtypes = [ctypes.c_void_p]
        fn.restype = ctypes.c_int
        if fn(ctypes.c_void_p(_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)):
            return
    except (AttributeError, OSError):
        pass
    try:
        shcore = ctypes.WinDLL("shcore")
        shcore.SetProcessDpiAwareness.argtypes = [ctypes.c_int]
        shcore.SetProcessDpiAwareness.restype = ctypes.c_long
        shcore.SetProcessDpiAwareness(_PROCESS_PER_MONITOR_DPI_AWARE)  # E_ACCESSDENIED if set
    except (AttributeError, OSError):
        pass


def virtual_screen() -> tuple[int, int, int, int]:
    """(left, top, width, height) of the whole virtual desktop, physical pixels."""
    gm = _user32.GetSystemMetrics
    return (
        gm(SM_XVIRTUALSCREEN),
        gm(SM_YVIRTUALSCREEN),
        gm(SM_CXVIRTUALSCREEN),
        gm(SM_CYVIRTUALSCREEN),
    )
