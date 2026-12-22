"""Process integrity levels and secure-desktop detection.

Windows UIPI silently drops SendInput aimed at a window of a higher-integrity (elevated)
process, and while a secure desktop is showing (UAC consent, Ctrl+Alt+Del, lock screen)
both screen capture and input fail. tandem runs at medium integrity, so it asks here
instead of finding out by failing.
"""

from __future__ import annotations

import ctypes
import logging
import sys
import threading
import time
from ctypes import wintypes

log = logging.getLogger(__name__)

RID_LOW = 0x1000
RID_MEDIUM = 0x2000
RID_HIGH = 0x3000
RID_SYSTEM = 0x4000

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x0008
TOKEN_INTEGRITY_LEVEL = 25  # TOKEN_INFORMATION_CLASS.TokenIntegrityLevel
DESKTOP_READOBJECTS = 0x0001
UOI_NAME = 2
SW_SHOWNORMAL = 1

_CACHE_TTL_S = 30.0
_CACHE_MAX = 256


class _SidAndAttributes(ctypes.Structure):
    _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]


class _TokenMandatoryLabel(ctypes.Structure):
    _fields_ = [("Label", _SidAndAttributes)]


_libs: tuple[ctypes.WinDLL, ctypes.WinDLL, ctypes.WinDLL, ctypes.WinDLL] | None = None
_libs_lock = threading.Lock()


def _dlls() -> tuple[ctypes.WinDLL, ctypes.WinDLL, ctypes.WinDLL, ctypes.WinDLL]:
    """Private kernel32 / advapi32 / user32 / shell32 handles with full prototypes."""
    global _libs
    with _libs_lock:
        if _libs is not None:
            return _libs
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        a = ctypes.WinDLL("advapi32", use_last_error=True)
        u = ctypes.WinDLL("user32", use_last_error=True)
        s = ctypes.WinDLL("shell32", use_last_error=True)

        k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.OpenProcess.restype = wintypes.HANDLE
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        k.CloseHandle.restype = wintypes.BOOL
        k.GetCurrentProcess.argtypes = []
        k.GetCurrentProcess.restype = wintypes.HANDLE

        a.OpenProcessToken.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)
        ]
        a.OpenProcessToken.restype = wintypes.BOOL
        a.GetTokenInformation.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        a.GetTokenInformation.restype = wintypes.BOOL
        a.GetSidSubAuthorityCount.argtypes = [ctypes.c_void_p]
        a.GetSidSubAuthorityCount.restype = ctypes.POINTER(ctypes.c_ubyte)
        a.GetSidSubAuthority.argtypes = [ctypes.c_void_p, wintypes.DWORD]
        a.GetSidSubAuthority.restype = ctypes.POINTER(wintypes.DWORD)

        u.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        u.OpenInputDesktop.restype = wintypes.HANDLE
        u.CloseDesktop.argtypes = [wintypes.HANDLE]
        u.CloseDesktop.restype = wintypes.BOOL
        u.GetUserObjectInformationW.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        u.GetUserObjectInformationW.restype = wintypes.BOOL

        s.ShellExecuteW.argtypes = [
            wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR,
            wintypes.LPCWSTR, ctypes.c_int,
        ]
        s.ShellExecuteW.restype = wintypes.HINSTANCE
        _libs = (k, a, u, s)
        return _libs


# --------------------------------------------------------------------------- integrity


def _read_rid(token: wintypes.HANDLE) -> int | None:
    _, adv, _, _ = _dlls()
    needed = wintypes.DWORD(0)
    adv.GetTokenInformation(token, TOKEN_INTEGRITY_LEVEL, None, 0, ctypes.byref(needed))
    if needed.value == 0:
        return None
    buf = ctypes.create_string_buffer(needed.value)
    if not adv.GetTokenInformation(
        token, TOKEN_INTEGRITY_LEVEL, buf, needed.value, ctypes.byref(needed)
    ):
        return None
    label = _TokenMandatoryLabel.from_buffer(buf)
    sid = label.Label.Sid
    if not sid:
        return None
    count = adv.GetSidSubAuthorityCount(sid)
    if not count or count[0] == 0:
        return None
    sub = adv.GetSidSubAuthority(sid, count[0] - 1)
    return int(sub[0]) if sub else None


def _query_integrity(pid: int) -> int | None:
    kernel, adv, _, _ = _dlls()
    proc = kernel.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not proc:
        return None
    try:
        token = wintypes.HANDLE()
        if not adv.OpenProcessToken(proc, TOKEN_QUERY, ctypes.byref(token)):
            return None
        try:
            return _read_rid(token)
        finally:
            kernel.CloseHandle(token)
    finally:
        kernel.CloseHandle(proc)


_cache: dict[int, tuple[float, int | None]] = {}
_cache_lock = threading.Lock()


def process_integrity(pid: int) -> int | None:
    """Integrity RID of ``pid`` (0x1000 low, 0x2000 medium, 0x3000 high, 0x4000 system), or
    None if it can't be read (often a protected or system process: treat as unknown).
    Cached for 30 s because pids get reused."""
    if pid <= 0:
        return None
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(pid)
        if hit is not None and now - hit[0] < _CACHE_TTL_S:
            return hit[1]
    try:
        rid = _query_integrity(pid)
    except OSError:
        rid = None
    with _cache_lock:
        if len(_cache) >= _CACHE_MAX:
            _cache.pop(min(_cache, key=lambda k: _cache[k][0]), None)
        _cache[pid] = (now, rid)
    return rid


_own: int | None = None


def own_integrity() -> int:
    """This process's integrity RID (medium if it can't be read)."""
    global _own
    if _own is None:
        kernel, adv, _, _ = _dlls()
        rid: int | None = None
        token = wintypes.HANDLE()
        if adv.OpenProcessToken(kernel.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)):
            try:
                rid = _read_rid(token)
            finally:
                kernel.CloseHandle(token)
        _own = rid if rid is not None else RID_MEDIUM
    return _own


def is_above_us(pid: int) -> bool:
    """True if ``pid`` is known to run at a higher integrity level than tandem."""
    rid = process_integrity(pid)
    return rid is not None and rid > own_integrity()


# --------------------------------------------------------------------------- secure desktop


def secure_desktop_active() -> bool:
    """True while the input desktop is not the user's default desktop (UAC consent,
    Ctrl+Alt+Del, lock screen) or can't be opened at all."""
    _, _, user, _ = _dlls()
    desk = user.OpenInputDesktop(0, False, DESKTOP_READOBJECTS)
    if not desk:
        return True
    try:
        needed = wintypes.DWORD(0)
        buf = ctypes.create_unicode_buffer(256)
        if not user.GetUserObjectInformationW(
            desk, UOI_NAME, buf, ctypes.sizeof(buf), ctypes.byref(needed)
        ):
            return True
        return buf.value.lower() != "default"
    finally:
        user.CloseDesktop(desk)


# --------------------------------------------------------------------------- relaunch


def relaunch_as_admin(argv: list[str]) -> bool:
    """Start this program again elevated (shows the UAC prompt). True if Windows accepted
    the request; the caller should then quit. Only ever call this from a user action."""
    _, _, _, shell = _dlls()
    params = " ".join(_quote(a) for a in argv)
    res = shell.ShellExecuteW(None, "runas", sys.executable, params, None, SW_SHOWNORMAL)
    return (res or 0) > 32


def _quote(arg: str) -> str:
    if arg and not any(c in arg for c in ' \t"'):
        return arg
    return '"' + arg.replace('"', '\\"') + '"'
