"""Hide the real mouse pointer while Claude drives, and always give it back.

While Claude has the pointer you watch its drawn cursor (``ui/pointer.py``) glide to each
target; the real pointer then jumps there instantly underneath it. Showing both would put a
second arrow on screen that teleports ahead of the drawn one, so the real one is hidden for
those stretches and only Claude's is on screen.

How: every standard system cursor (arrow, I-beam, hand, busy, resize arrows...) is replaced
with a fully transparent one through ``SetSystemCursor``. Windows keeps the replacements in
memory only (nothing is written to the registry) and ``SystemParametersInfo(SPI_SETCURSORS)``
reloads the user's own pointer scheme, size and colour included. That reload is ``restore()``.

Limit: an app that draws its own custom cursor (some games and design tools, a web page with a
CSS cursor) keeps showing it, because only the system cursors are replaced.

Never leaving the user without a pointer
----------------------------------------
* ``restore()`` is idempotent and safe from any thread.
* ``atexit`` restores on any normal interpreter exit.
* On the first ``hide()`` a tiny watcher process starts. It waits for this process to end and
  reloads the cursors if it died while they were hidden (a crash, End task, ``taskkill /F``).
  A named event tells it whether they were hidden at that moment, so a clean exit costs nothing.
* ``reset_system_cursors()`` at start-up covers anything else (say the watcher could not start
  because tandem runs inside a job that kills its children).

The app must restore on every path where Claude stops driving: you take over (pause), Stop,
done, error, waiting for you, a review card that needs your mouse, and quit.
``ui.bridge.QtSurface`` does exactly that from ``set_state``/``close`` when it is given a hider.
"""

from __future__ import annotations

import atexit
import ctypes
import logging
import os
import subprocess
import sys
import threading
from ctypes import wintypes as wt

log = logging.getLogger(__name__)

IS_WINDOWS = sys.platform == "win32"

# Every standard system cursor. The documented SetSystemCursor ids, plus Help, Pin and Person,
# which the pointer scheme also carries (older Windows builds may refuse the last two).
OCR_NORMAL = 32512
OCR_IBEAM = 32513
OCR_WAIT = 32514
OCR_CROSS = 32515
OCR_UP = 32516
OCR_SIZENWSE = 32642
OCR_SIZENESW = 32643
OCR_SIZEWE = 32644
OCR_SIZENS = 32645
OCR_SIZEALL = 32646
OCR_NO = 32648
OCR_HAND = 32649
OCR_APPSTARTING = 32650
OCR_HELP = 32651
OCR_PIN = 32671
OCR_PERSON = 32672

SYSTEM_CURSORS: tuple[int, ...] = (
    OCR_NORMAL, OCR_IBEAM, OCR_WAIT, OCR_CROSS, OCR_UP, OCR_SIZENWSE, OCR_SIZENESW,
    OCR_SIZEWE, OCR_SIZENS, OCR_SIZEALL, OCR_NO, OCR_HAND, OCR_APPSTARTING, OCR_HELP,
    OCR_PIN, OCR_PERSON,
)  # fmt: skip

SPI_SETCURSORS = 0x0057
SM_CXCURSOR = 13
SM_CYCURSOR = 14

CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000
CREATE_BREAKAWAY_FROM_JOB = 0x01000000

if IS_WINDOWS:
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _user32.CreateCursor.restype = wt.HANDLE
    _user32.CreateCursor.argtypes = [wt.HINSTANCE, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                     ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p]
    _user32.SetSystemCursor.restype = wt.BOOL
    _user32.SetSystemCursor.argtypes = [wt.HANDLE, wt.DWORD]
    _user32.DestroyCursor.restype = wt.BOOL
    _user32.DestroyCursor.argtypes = [wt.HANDLE]
    _user32.SystemParametersInfoW.restype = wt.BOOL
    _user32.SystemParametersInfoW.argtypes = [wt.UINT, wt.UINT, ctypes.c_void_p, wt.UINT]
    _user32.GetSystemMetrics.restype = ctypes.c_int
    _user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    _kernel32.GetModuleHandleW.restype = wt.HMODULE
    _kernel32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
    _kernel32.CreateEventW.restype = wt.HANDLE
    _kernel32.CreateEventW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.BOOL, wt.LPCWSTR]
    _kernel32.SetEvent.restype = wt.BOOL
    _kernel32.SetEvent.argtypes = [wt.HANDLE]
    _kernel32.ResetEvent.restype = wt.BOOL
    _kernel32.ResetEvent.argtypes = [wt.HANDLE]


def reset_system_cursors() -> bool:
    """Reload the user's pointer scheme from the registry, undoing any SetSystemCursor.

    Call once at start-up: a previous run that crashed while the pointer was hidden would
    otherwise leave the user without one until they sign out. Harmless when nothing is hidden.
    """
    if not IS_WINDOWS:
        return False
    if _user32.SystemParametersInfoW(SPI_SETCURSORS, 0, None, 0):
        return True
    log.warning("SPI_SETCURSORS failed: error %d", ctypes.get_last_error())
    return False


def _blank_cursor() -> int:
    """A fresh, fully transparent cursor (AND mask all ones keeps the screen, XOR all zeros
    adds nothing). SetSystemCursor destroys the handle it is given, so make one per call."""
    w = _user32.GetSystemMetrics(SM_CXCURSOR) or 32
    h = _user32.GetSystemMetrics(SM_CYCURSOR) or 32
    stride = (w + 15) // 16 * 2  # monochrome rows are WORD aligned
    and_mask = ctypes.create_string_buffer(b"\xff" * (stride * h), stride * h)
    xor_mask = ctypes.create_string_buffer(stride * h)
    return int(_user32.CreateCursor(_kernel32.GetModuleHandleW(None), 0, 0, w, h,
                                    and_mask, xor_mask) or 0)


# Runs in a separate, minimal interpreter (-I -S): stdlib ctypes only, no tandem imports.
_WATCHER = r"""
import ctypes, sys
from ctypes import wintypes as wt
k = ctypes.WinDLL("kernel32"); u = ctypes.WinDLL("user32")
k.OpenProcess.restype = wt.HANDLE; k.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
k.OpenEventW.restype = wt.HANDLE; k.OpenEventW.argtypes = [wt.DWORD, wt.BOOL, wt.LPCWSTR]
k.WaitForSingleObject.restype = wt.DWORD
k.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
u.SystemParametersInfoW.argtypes = [wt.UINT, wt.UINT, ctypes.c_void_p, wt.UINT]
SYNCHRONIZE = 0x00100000
pid, name = int(sys.argv[1]), sys.argv[2]
proc = k.OpenProcess(SYNCHRONIZE, False, pid)
event = k.OpenEventW(SYNCHRONIZE, False, name)
if proc:
    k.WaitForSingleObject(proc, 0xFFFFFFFF)
# Signalled event = the pointer was hidden when tandem ended. No event = unknown: reload.
if not event or k.WaitForSingleObject(event, 0) == 0:
    u.SystemParametersInfoW(0x57, 0, None, 0)
"""


class SystemCursorHider:
    """Hides and restores every system cursor. All methods: any thread, idempotent."""

    def __init__(self, *, watcher: bool = True) -> None:
        self._lock = threading.Lock()
        self._hidden = False
        self._want_watcher = watcher and IS_WINDOWS and not getattr(sys, "frozen", False)
        self._event_name = f"Local\\tandem-pointer-hidden-{os.getpid()}"
        self._event = 0
        self._watcher: subprocess.Popen[bytes] | None = None
        self._atexit = False

    @property
    def hidden(self) -> bool:
        with self._lock:
            return self._hidden

    @property
    def watcher_running(self) -> bool:
        w = self._watcher
        return w is not None and w.poll() is None

    def hide(self) -> bool:
        """Swap every system cursor for a transparent one. True when the arrow is hidden."""
        if not IS_WINDOWS:
            return False
        with self._lock:
            if self._hidden:
                return True
            self._arm_safety_nets()
            replaced: list[int] = []
            for ocr in SYSTEM_CURSORS:
                handle = _blank_cursor()
                if not handle:
                    log.warning("CreateCursor failed: error %d", ctypes.get_last_error())
                    continue
                if _user32.SetSystemCursor(handle, ocr):
                    replaced.append(ocr)
                else:  # not taken over by the system, so it is still ours to free
                    log.debug("SetSystemCursor(%d) failed: error %d", ocr,
                              ctypes.get_last_error())
                    _user32.DestroyCursor(handle)
            if not replaced:
                return False
            self._hidden = True
            if self._event:
                _kernel32.SetEvent(self._event)
            if OCR_NORMAL not in replaced:
                log.warning("the arrow pointer could not be hidden")
            return OCR_NORMAL in replaced

    def restore(self) -> bool:
        """Bring the user's own pointers back. True when nothing is left hidden."""
        if not IS_WINDOWS:
            return True
        with self._lock:
            if not self._hidden:
                return True
            if not reset_system_cursors():
                return False  # still hidden: the watcher and the next start-up stay armed
            self._hidden = False
            if self._event:
                _kernel32.ResetEvent(self._event)
            return True

    # ------------------------------------------------------------------ safety nets

    def _arm_safety_nets(self) -> None:
        """Lock held. Register atexit and start the crash watcher, once each."""
        if not self._atexit:
            atexit.register(self.restore)
            self._atexit = True
        if not self._want_watcher or self.watcher_running:
            return
        if not self._event:
            self._event = int(_kernel32.CreateEventW(None, True, False, self._event_name) or 0)
            if not self._event:
                log.warning("CreateEventW failed: error %d", ctypes.get_last_error())
        self._watcher = _spawn_watcher(os.getpid(), self._event_name)


def _spawn_watcher(pid: int, event_name: str) -> subprocess.Popen[bytes] | None:
    args = [sys.executable, "-I", "-S", "-c", _WATCHER, str(pid), event_name]
    base = CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
    # Break away from our job when allowed, so a job that kills its children on close
    # (some terminals and launchers) can't take the watcher down with us.
    for flags in (base | CREATE_BREAKAWAY_FROM_JOB, base):
        try:
            return subprocess.Popen(args, creationflags=flags, close_fds=True,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
        except OSError as exc:
            log.debug("pointer watcher spawn (flags %#x) failed: %s", flags, exc)
    log.warning("couldn't start the pointer watcher; a crash could leave the pointer hidden "
                "until tandem starts again")
    return None
