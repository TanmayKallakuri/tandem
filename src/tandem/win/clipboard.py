"""Paste text through the clipboard without clobbering what the user had there.

Why: Windows 11 Notepad's editor (and other rich editors) drops and repeats characters
when synthetic keystrokes arrive in bursts; a live run typed "iiiiiiiiies" for a haiku.
A clipboard paste lands the exact text in one go.

The user's clipboard is read and tandem's text written inside ONE OpenClipboard session
(no gap in which another app could slip in). Every format is copied out as raw bytes and
put back afterwards, in the original order. Only formats Windows re-synthesises on its
own are left out: CF_TEXT/CF_OEMTEXT/CF_LOCALE when CF_UNICODETEXT is saved, and
CF_BITMAP/CF_PALETTE when a DIB is saved. If anything else can't be copied faithfully
(GDI handle formats, private GDI ranges, null or empty data, over 64 MB, or reading takes
over a second) the clipboard is left alone and the caller types instead. If the user
copies something themselves while the paste is in flight, their new content is kept and
the old clipboard is not restored over it.

An app that is busy when ctrl+v arrives reads the clipboard late. Restoring too early would
make it paste what the user had there (a password, perhaps), so the restore waits until the
app answers again. If that takes more than a few seconds PasteUnclear is raised, and the
restore happens in the background whenever the app wakes up or closes.
"""

from __future__ import annotations

import ctypes
import logging
import threading
import time
from collections.abc import Callable
from ctypes import wintypes
from dataclasses import dataclass

log = logging.getLogger(__name__)

CF_TEXT = 1
CF_OEMTEXT = 7
CF_UNICODETEXT = 13
CF_LOCALE = 16
GMEM_MOVEABLE = 0x0002

_u = ctypes.WinDLL("user32", use_last_error=True)
_k = ctypes.WinDLL("kernel32", use_last_error=True)
_u.OpenClipboard.argtypes = [wintypes.HWND]
_u.OpenClipboard.restype = wintypes.BOOL
_u.CloseClipboard.restype = wintypes.BOOL
_u.EmptyClipboard.restype = wintypes.BOOL
_u.EnumClipboardFormats.argtypes = [wintypes.UINT]
_u.EnumClipboardFormats.restype = wintypes.UINT
_u.GetClipboardData.argtypes = [wintypes.UINT]
_u.GetClipboardData.restype = wintypes.HANDLE
_u.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
_u.SetClipboardData.restype = wintypes.HANDLE
_u.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
_u.RegisterClipboardFormatW.restype = wintypes.UINT
_k.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
_k.GlobalAlloc.restype = wintypes.HGLOBAL
_k.GlobalLock.argtypes = [wintypes.HGLOBAL]
_k.GlobalLock.restype = wintypes.LPVOID
_k.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
_k.GlobalUnlock.restype = wintypes.BOOL
_k.GlobalFree.argtypes = [wintypes.HGLOBAL]
_k.GlobalFree.restype = wintypes.HGLOBAL
_k.GlobalSize.argtypes = [wintypes.HGLOBAL]
_k.GlobalSize.restype = ctypes.c_size_t

_u.GetClipboardSequenceNumber.argtypes = []
_u.GetClipboardSequenceNumber.restype = wintypes.DWORD

_u.GetForegroundWindow.argtypes = []
_u.GetForegroundWindow.restype = wintypes.HWND
_u.IsWindow.argtypes = [wintypes.HWND]
_u.IsWindow.restype = wintypes.BOOL
_u.SendMessageTimeoutW.argtypes = [
    wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM, wintypes.UINT,
    wintypes.UINT, ctypes.POINTER(ctypes.c_size_t),
]
_u.SendMessageTimeoutW.restype = ctypes.c_ssize_t

WM_NULL = 0
SMTO_ABORTIFHUNG = 0x0002
ERROR_ACCESS_DENIED = 5
CF_BITMAP = 2
CF_DIB = 8
CF_PALETTE = 9
CF_DIBV5 = 17
_MAX_SAVE_BYTES = 64 * 1024 * 1024
_MAX_READ_S = 1.0  # total time allowed inside GetClipboardData (delayed rendering can hang)
_RESTORE_BUDGET_S = 2.0
_BUSY_BUDGET_S = 3.0  # how long a busy app gets to answer before we call the paste unclear
_WAKE_POLL_S = 0.5  # how often to look whether an unresponsive app is back
_BUSY_AFTER_S = 0.05  # an app that takes longer than this to answer was busy

# Formats Windows' clipboard history / cloud sync honour: what tandem pastes on your behalf
# shouldn't show up in Win+V or sync to your other devices.
_NO_HISTORY = _u.RegisterClipboardFormatW("CanIncludeInClipboardHistory")
_NO_CLOUD = _u.RegisterClipboardFormatW("CanUploadToCloudClipboard")
_NO_MONITOR = _u.RegisterClipboardFormatW("ExcludeClipboardContentFromMonitorProcessing")
_OURS = {_NO_HISTORY, _NO_CLOUD, _NO_MONITOR}


class PasteUnclear(RuntimeError):
    """The target stopped responding, so what it pasted (or will paste) is unknown."""


class _Opened:
    """OpenClipboard with a few retries (another app may hold it for a moment)."""

    def __enter__(self) -> bool:
        for _ in range(10):
            if _u.OpenClipboard(None):
                self.ok = True
                return True
            time.sleep(0.02)
        self.ok = False
        return False

    def __exit__(self, *exc: object) -> None:
        if self.ok:
            _u.CloseClipboard()


def _read_text() -> str:
    handle = _u.GetClipboardData(CF_UNICODETEXT)
    if not handle:
        return ""
    ptr = _k.GlobalLock(handle)
    if not ptr:
        return ""
    try:
        return ctypes.wstring_at(ptr)
    finally:
        _k.GlobalUnlock(handle)


def _put(fmt: int, data: bytes) -> bool:
    mem = _k.GlobalAlloc(GMEM_MOVEABLE, len(data))
    if not mem:
        return False
    ptr = _k.GlobalLock(mem)
    if not ptr:
        _k.GlobalFree(mem)
        return False
    ctypes.memmove(ptr, data, len(data))
    _k.GlobalUnlock(mem)
    if not _u.SetClipboardData(fmt, mem):
        _k.GlobalFree(mem)  # ownership only passes to the system on success
        return False
    return True


def _write_text(text: str, *, private: bool) -> bool:
    if not _u.EmptyClipboard():
        return False
    ok = _put(CF_UNICODETEXT, (text + "\0").encode("utf-16-le"))
    if ok and private:
        zero = (0).to_bytes(4, "little")
        _put(_NO_HISTORY, zero)
        _put(_NO_CLOUD, zero)
        _put(_NO_MONITOR, zero)
    return ok


Saved = list[tuple[int, bytes]]


def _unsaveable(fmt: int) -> bool:
    """Handle-based or display/private-GDI formats: not a plain memory block we can copy."""
    return (fmt in (3, 14)  # CF_METAFILEPICT, CF_ENHMETAFILE
            or 0x80 <= fmt <= 0x8E  # CF_OWNERDISPLAY and the DSP* display formats
            or 0x200 <= fmt <= 0x3FF)  # CF_PRIVATEFIRST..CF_GDIOBJLAST


def plan_snapshot(formats: list[int]) -> tuple[bool, list[int]]:
    """Decide, from the enumerated formats alone, what to save: (borrowable, formats).

    Pure. Skips only what Windows re-synthesises; anything else it can't save makes the
    clipboard not borrowable, so we never "borrow" while silently dropping data.
    """
    if not formats:
        return True, []
    has_text = CF_UNICODETEXT in formats
    has_dib = CF_DIB in formats or CF_DIBV5 in formats
    save: list[int] = []
    for fmt in formats:
        if has_text and fmt in (CF_TEXT, CF_OEMTEXT, CF_LOCALE):
            continue
        if fmt in (CF_BITMAP, CF_PALETTE):
            if has_dib:
                continue
            return False, []
        if _unsaveable(fmt):
            return False, []
        save.append(fmt)
    return True, save


def _formats_in_order() -> list[int]:
    out: list[int] = []
    fmt = 0
    while True:
        fmt = _u.EnumClipboardFormats(fmt)
        if not fmt:
            return out
        out.append(fmt)


def _snapshot_open() -> tuple[bool, Saved]:
    """snapshot() for a clipboard the caller already has open."""
    borrowable, wanted = plan_snapshot([f for f in _formats_in_order() if f not in _OURS])
    if not borrowable:
        return False, []
    saved: Saved = []
    total = 0
    spent = 0.0
    for fmt in wanted:
        t0 = time.perf_counter()
        handle = _u.GetClipboardData(fmt)
        spent += time.perf_counter() - t0
        if spent > _MAX_READ_S:
            return False, []
        if not handle:
            return False, []
        size = _k.GlobalSize(handle)
        ptr = _k.GlobalLock(handle) if size else None
        if not ptr:
            return False, []  # not a memory block we understand: leave it alone
        try:
            saved.append((fmt, ctypes.string_at(ptr, size)))
        finally:
            _k.GlobalUnlock(handle)
        total += size
        if total > _MAX_SAVE_BYTES:
            return False, []
    return True, saved


def snapshot() -> tuple[bool, Saved]:
    """(borrowable, saved formats). Not borrowable if the clipboard can't be opened or
    holds something we can't copy faithfully."""
    with _Opened() as ok:
        if not ok:
            return False, []
        return _snapshot_open()


def _restore_open(saved: Saved) -> bool:
    """Put ``saved`` back (clipboard already open). An empty ``saved`` empties it."""
    if not _u.EmptyClipboard():
        return False
    all_ok = True
    for fmt, data in saved:
        all_ok = _put(fmt, data) and all_ok
    if saved:
        # the user's content was already in their clipboard history once
        zero = (0).to_bytes(4, "little")
        for fmt in (_NO_HISTORY, _NO_CLOUD, _NO_MONITOR):
            _put(fmt, zero)
    return all_ok


def _restore(saved: Saved, seq: int) -> None:
    """Restore with retries (up to ~2 s). Leaves the clipboard alone if the user copied
    something since ``seq``."""
    deadline = time.monotonic() + _RESTORE_BUDGET_S
    delay = 0.02
    while True:
        if _u.OpenClipboard(None):
            try:
                if _u.GetClipboardSequenceNumber() != seq:
                    log.info("clipboard changed while pasting; keeping the user's new content")
                    return
                if not _restore_open(saved):
                    log.warning("clipboard restore was incomplete")
                return
            finally:
                _u.CloseClipboard()
        if time.monotonic() >= deadline:
            log.warning("could not restore the clipboard after pasting")
            return
        time.sleep(delay)
        delay = min(delay * 2, 0.2)


def _target_caught_up(hwnd: int, settle_s: float) -> bool:
    """Wait for ``hwnd`` to handle messages again. False if it still doesn't."""
    if not hwnd:
        return True
    t0 = time.monotonic()
    result = ctypes.c_size_t(0)
    ctypes.set_last_error(0)  # a timeout may set none, and an older error would mislead us
    answered = _u.SendMessageTimeoutW(hwnd, WM_NULL, 0, 0, SMTO_ABORTIFHUNG,
                                      int(_BUSY_BUDGET_S * 1000), ctypes.byref(result))
    if not answered:
        # a window that has closed, or one we may not message, isn't a busy one
        denied = ctypes.get_last_error() == ERROR_ACCESS_DENIED
        return denied or not _u.IsWindow(hwnd)
    if time.monotonic() - t0 > _BUSY_AFTER_S:
        time.sleep(settle_s)  # it was busy: the ctrl+v is only being handled now
    return True


def paste_text(text: str, send_paste: Callable[[], None], *, settle_s: float = 0.4) -> bool:
    """Put ``text`` on the clipboard, press paste, then put back what was there.

    Returns False (having changed nothing) if the clipboard holds content we can't
    save faithfully or can't be opened; the caller should type instead. If ``send_paste``
    raises, the clipboard is still restored and the exception propagates. Raises
    PasteUnclear if the target stops responding; the restore then follows once it is back.
    """
    with _paste_lock:
        return _paste(text, send_paste, settle_s)


def _paste(text: str, send_paste: Callable[[], None], settle_s: float) -> bool:
    asleep: list[int] = []  # apps from earlier pastes that still have to handle their ctrl+v
    with _Opened() as ok:
        if not ok:
            return False
        owed = _take_owed()
        if owed is not None:
            saved, asleep = owed.saved, owed.waiting  # the clipboard holds our own text now
        else:
            borrowable, saved = _snapshot_open()
            if not borrowable:
                return False
        written = _write_text(text.replace("\r\n", "\n").replace("\n", "\r\n"), private=True)
        if not written and not asleep:
            _restore_open(saved)
            return False
    # read after closing: closing a session that wrote may itself bump the counter
    seq = _u.GetClipboardSequenceNumber()
    if not written:
        _give_back(_Owed(saved, seq, asleep, settle_s))
        return False
    target = int(_u.GetForegroundWindow() or 0)
    try:
        send_paste()
        time.sleep(settle_s)  # the target reads the clipboard while handling ctrl+v
        caught_up = _target_caught_up(target, settle_s)
    except BaseException:
        _give_back(_Owed(saved, seq, asleep, settle_s))
        raise
    asleep = [h for h in asleep if h != target] + ([] if caught_up else [target])
    _give_back(_Owed(saved, seq, asleep, settle_s))
    if not caught_up:
        raise PasteUnclear("the app stopped responding during the paste, so it is unclear "
                           "what arrived; look before going on")
    return True


# ------------------------------------------------------------------ the late restore


@dataclass(frozen=True, eq=False)
class _Owed:
    """The user's clipboard, still to be put back once the apps in ``waiting`` have pasted."""

    saved: Saved
    seq: int
    waiting: list[int]
    settle_s: float


_owed: _Owed | None = None
# Held for a whole paste and for a whole late restore: in between the two, a paste would
# take our own text for the user's. Everything that touches _owed holds it.
_paste_lock = threading.Lock()


def _in_background(work: Callable[[], None]) -> None:
    threading.Thread(target=work, name="tandem-clipboard", daemon=True).start()


def _give_back(owed: _Owed) -> None:
    """Restore now, or once every app that still has to paste is awake again."""
    global _owed
    if not owed.waiting:
        _restore(owed.saved, owed.seq)
        return
    _owed = owed
    log.info("an app stopped responding during a paste; restoring the clipboard later")
    _in_background(lambda: _settle(owed))


def restore_pending() -> bool:
    """The user's clipboard has yet to be put back (and won't be if tandem quits now)."""
    return _owed is not None


def _take_owed() -> _Owed | None:
    """Take over a pending restore, if the clipboard still holds the text we put there."""
    global _owed
    owed, _owed = _owed, None
    if owed is not None and _u.GetClipboardSequenceNumber() == owed.seq:
        return owed
    return None


def _settle(owed: _Owed) -> None:
    global _owed
    for hwnd in owed.waiting:
        while not _target_caught_up(hwnd, owed.settle_s):
            if _owed is not owed:
                return  # another paste took this over
            time.sleep(_WAKE_POLL_S)
    time.sleep(owed.settle_s)  # it answers before it gets to the ctrl+v in its queue
    with _paste_lock:
        if _owed is owed:
            _owed = None
            _restore(owed.saved, owed.seq)
