"""Read-only checks against the live desktop. Opt in with TANDEM_DESKTOP=1."""

from __future__ import annotations

import os
import time

import pytest

from tandem.inspect import UiaInspector
from tandem.win.dpi import make_dpi_aware

pytestmark = [
    pytest.mark.desktop,
    pytest.mark.skipif(os.environ.get("TANDEM_DESKTOP") != "1", reason="set TANDEM_DESKTOP=1"),
]


def _wait_for_foreground(i: UiaInspector) -> None:
    # Briefly there can be no foreground window (focus handoff, locked session).
    for _ in range(15):
        if i.foreground_hwnd():
            return
        time.sleep(0.2)
    pytest.skip("no foreground window in this session")


@pytest.fixture
def insp():
    make_dpi_aware()  # as the app does: without it, points are off at any scaling but 100 %
    i = UiaInspector(timeout_s=3.0)
    yield i
    i.close()


def test_foreground_non_empty(insp):
    _wait_for_foreground(insp)
    fg = insp.foreground()
    assert fg.process_id > 0
    assert fg.process_name.endswith(".exe")
    assert insp.foreground_hwnd() != 0


def test_target_at_the_bottom_of_the_screen(insp):
    """The taskbar, or whatever covers it: the same window that Windows says is there."""
    import ctypes
    from ctypes import wintypes

    _wait_for_foreground(insp)
    u = ctypes.WinDLL("user32")
    u.WindowFromPoint.argtypes, u.WindowFromPoint.restype = [wintypes.POINT], wintypes.HWND
    u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    x, y = u.GetSystemMetrics(0) // 2, u.GetSystemMetrics(1) - 5
    pid = wintypes.DWORD()
    u.GetWindowThreadProcessId(u.WindowFromPoint(wintypes.POINT(x, y)), ctypes.byref(pid))
    t = insp.target_at((x, y))
    assert t is not None and t.process_id == pid.value > 0
    assert t.process_name.endswith(".exe")


def test_outline_has_lines(insp):
    _wait_for_foreground(insp)
    out = insp.outline(max_nodes=40, to_frame=lambda p: p)
    assert out.splitlines()
    assert out.startswith("Window ")
