"""Hiding the real pointer, and Claude's drawn one, on the real desktop. Opt in with
TANDEM_DESKTOP=1.

Nothing here moves the mouse or takes focus. The pointer disappears for a moment (well under
a second in the round trip, about half a second in the crash test) and every test reloads the
user's pointer scheme on the way out, whatever happened.

    set TANDEM_DESKTOP=1
    .venv\\Scripts\\python -m pytest tests/desktop/test_cursor_desktop.py -v -s

SetSystemCursor replaces a system cursor's *contents* and keeps its handle, so "hidden" is
checked by drawing the cursor that is showing into a white and a black bitmap: a hidden
pointer changes no pixel on either; the arrow changes plenty.
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from ctypes import wintypes as wt

import pytest

pytestmark = [
    pytest.mark.desktop,
    pytest.mark.skipif(os.environ.get("TANDEM_DESKTOP") != "1",
                       reason="drives the real desktop; set TANDEM_DESKTOP=1"),
]

IDC_ARROW, IDC_IBEAM, IDC_HAND = 32512, 32513, 32649
CURSOR_SHOWING = 0x1
DI_NORMAL = 0x3
CANVAS = 256  # big enough for the largest pointer size Windows offers


class _CURSORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("flags", wt.DWORD), ("hCursor", wt.HANDLE),
                ("ptScreenPos", wt.POINT)]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
                ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
                ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG),
                ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD),
                ("biClrImportant", wt.DWORD)]


def _apis() -> tuple[ctypes.WinDLL, ctypes.WinDLL]:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    user32.LoadCursorW.restype = wt.HANDLE
    user32.LoadCursorW.argtypes = [wt.HINSTANCE, ctypes.c_void_p]
    user32.GetCursorInfo.restype = wt.BOOL
    user32.GetCursorInfo.argtypes = [ctypes.POINTER(_CURSORINFO)]
    user32.DrawIconEx.restype = wt.BOOL
    user32.DrawIconEx.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int, wt.HANDLE, ctypes.c_int,
                                  ctypes.c_int, wt.UINT, wt.HBRUSH, wt.UINT]
    gdi32.CreateCompatibleDC.restype = wt.HDC
    gdi32.CreateCompatibleDC.argtypes = [wt.HDC]
    gdi32.CreateDIBSection.restype = wt.HBITMAP
    gdi32.CreateDIBSection.argtypes = [wt.HDC, ctypes.c_void_p, wt.UINT,
                                       ctypes.POINTER(ctypes.c_void_p), wt.HANDLE, wt.DWORD]
    gdi32.SelectObject.restype = wt.HGDIOBJ
    gdi32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
    gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]
    gdi32.DeleteDC.argtypes = [wt.HDC]
    return user32, gdi32


def _input_desktop() -> str:
    user32 = ctypes.windll.user32
    h = user32.OpenInputDesktop(0, False, 0x0100)  # DESKTOP_READOBJECTS
    if not h:
        return "?"
    buf = ctypes.create_unicode_buffer(256)
    n = wt.DWORD()
    user32.GetUserObjectInformationW(h, 2, buf, 512, ctypes.byref(n))  # UOI_NAME
    user32.CloseDesktop(h)
    return buf.value


@pytest.fixture(autouse=True)
def _always_give_the_pointer_back() -> Iterator[None]:
    if _input_desktop() != "Default":
        pytest.skip("the interactive desktop is locked or on a secure prompt")
    from tandem.win import cursor

    yield
    cursor.reset_system_cursors()


def draws_nothing(hcursor: int) -> bool:
    """True when drawing ``hcursor`` onto white and onto black changes no pixel."""
    user32, gdi32 = _apis()
    hdc = gdi32.CreateCompatibleDC(None)
    bmi = _BITMAPINFOHEADER(ctypes.sizeof(_BITMAPINFOHEADER), CANVAS, -CANVAS, 1, 32,
                            0, 0, 0, 0, 0, 0)
    bits = ctypes.c_void_p()
    hbm = gdi32.CreateDIBSection(hdc, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
    assert hbm and bits.value, "CreateDIBSection failed"
    old = gdi32.SelectObject(hdc, hbm)
    n = CANVAS * CANVAS
    try:
        for fill in (0xFF, 0x00):
            ctypes.memset(bits, fill, n * 4)
            assert user32.DrawIconEx(hdc, 0, 0, hcursor, 0, 0, 0, None, DI_NORMAL)
            gdi32.GdiFlush()
            raw = ctypes.string_at(bits, n * 4)
            same = bytes([fill]) * n
            if raw[0::4] != same or raw[1::4] != same or raw[2::4] != same:
                return False
        return True
    finally:
        gdi32.SelectObject(hdc, old)
        gdi32.DeleteObject(hbm)
        gdi32.DeleteDC(hdc)


def system_cursor(idc: int) -> int:
    user32, _ = _apis()
    return int(user32.LoadCursorW(None, idc) or 0)


def shown_cursor() -> tuple[int, int]:
    """(flags, handle) of the pointer on screen right now."""
    user32, _ = _apis()
    info = _CURSORINFO()
    info.cbSize = ctypes.sizeof(_CURSORINFO)
    assert user32.GetCursorInfo(ctypes.byref(info))
    return int(info.flags), int(info.hCursor or 0)


def test_hide_then_restore_round_trip() -> None:
    from tandem.win.cursor import SystemCursorHider

    standard = {system_cursor(i): name for i, name in
                ((IDC_ARROW, "arrow"), (IDC_IBEAM, "ibeam"), (IDC_HAND, "hand"))}
    flags0, shown0 = shown_cursor()
    for h, name in standard.items():
        assert not draws_nothing(h), f"the {name} pointer is already invisible before the test"

    hider = SystemCursorHider(watcher=False)
    t0 = time.perf_counter()
    try:
        assert hider.hide()
        hide_ms = (time.perf_counter() - t0) * 1000
        assert hider.hidden and hider.hide()  # idempotent
        flags1, shown1 = shown_cursor()
        for h, name in standard.items():
            assert draws_nothing(h), f"the {name} pointer still draws after hide()"
        if shown1 in standard:
            assert draws_nothing(shown1), "the pointer on screen still draws after hide()"
    finally:
        t1 = time.perf_counter()
        assert hider.restore()
        restore_ms = (time.perf_counter() - t1) * 1000
    assert not hider.hidden and hider.restore()  # idempotent
    flags2, shown2 = shown_cursor()
    for h, name in standard.items():
        assert not draws_nothing(h), f"the {name} pointer did not come back"
    if shown2 in standard:
        assert not draws_nothing(shown2)
    print(f"\n  on screen: before {shown0:#x} ({standard.get(shown0, 'custom')}, flags {flags0}), "
          f"hidden {shown1:#x} (flags {flags1}), restored {shown2:#x} (flags {flags2})"
          f"\n  hide() {hide_ms:.1f} ms, restore() {restore_ms:.1f} ms")


_CRASHER = """
import os, sys, time
from tandem.win.cursor import SystemCursorHider
h = SystemCursorHider()
ok = h.hide()
print("hidden" if ok else "failed", "watcher" if h.watcher_running else "nowatcher", flush=True)
time.sleep(0.4)   # long enough for the watcher to be waiting on us
os._exit(3)       # die without atexit, like a crash or End task
"""


def test_watcher_gives_the_pointer_back_after_a_crash() -> None:
    arrow = system_cursor(IDC_ARROW)
    assert not draws_nothing(arrow)
    child = subprocess.Popen([sys.executable, "-c", _CRASHER], stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True)
    assert child.stdout is not None
    line = child.stdout.readline().split()
    assert line == ["hidden", "watcher"], (line, child.stderr.read() if child.stderr else "")
    assert draws_nothing(arrow), "the child's hide() didn't take"
    assert child.wait(timeout=10) == 3
    died = time.monotonic()
    while draws_nothing(arrow) and time.monotonic() - died < 5:
        time.sleep(0.02)
    back_after = time.monotonic() - died
    assert not draws_nothing(arrow), "the watcher didn't bring the pointer back"
    print(f"\n  pointer back {back_after * 1000:.0f} ms after the crash")


# ----------------------------------------------------------------------------- the drawn one

INK = (0xD4, 0x58, 0x2C)


def _ink_pixels(rect: tuple[int, int, int, int]) -> int:
    import mss

    x0, y0, x1, y1 = rect
    with mss.MSS() as sct:
        rgb = sct.grab({"left": x0, "top": y0, "width": x1 - x0, "height": y1 - y0}).rgb
    return sum(1 for i in range(0, len(rgb) - 2, 3)
               if abs(rgb[i] - INK[0]) < 14 and abs(rgb[i + 1] - INK[1]) < 14
               and abs(rgb[i + 2] - INK[2]) < 14)


def test_claudes_pointer_is_invisible_to_screen_capture(monkeypatch: pytest.MonkeyPatch) -> None:
    if os.environ.get("QT_QPA_PLATFORM", "") not in ("", "windows"):
        pytest.skip("needs the real windows platform")
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtWidgets import QApplication

    from tandem.ui import pointer
    from tandem.ui.dpi import qt_screen_maps
    from tandem.ui.overlay import Overlay

    app = QApplication.instance() or QApplication([])
    if QApplication.platformName() != "windows":
        pytest.skip("a QApplication already exists on another platform")
    monkeypatch.delenv("TANDEM_UI_CAPTURABLE", raising=False)
    m = next(x for x in qt_screen_maps() if x.is_primary)
    qs = next(s for s in QGuiApplication.screens() if s.name() == m.name)
    tip = ((m.phys[0] + m.phys[2]) // 2, (m.phys[1] + m.phys[3]) // 3)
    rect = (tip[0] - 20, tip[1] - 20, tip[0] + 140, tip[1] + 80)
    sample = pointer.PointerSample((float(tip[0]), float(tip[1])), 1.0, 1.0)

    def pump(seconds: float) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            app.processEvents()
            time.sleep(0.01)

    baseline = _ink_pixels(rect)
    for excluded in (True, False):
        o = Overlay(m, qs, exclude_from_capture=excluded)
        try:
            assert o.capture_excluded is excluded
            o.set_pointer(sample)
            pump(0.4)
            assert o.isVisible()
            seen = _ink_pixels(rect)
        finally:
            o.set_pointer(None)
            o.close()
            pump(0.2)
        if excluded:
            assert seen <= baseline + 5, f"Claude's pointer showed up in a capture ({seen} px)"
        else:  # control: the same drawing, capturable, must be seen or the check proves nothing
            assert seen >= baseline + 40, f"control pointer not captured ({seen} vs {baseline})"
