"""The UI on the real desktop. Opt in with TANDEM_DESKTOP=1.

None of these move the mouse or type. The composer test takes keyboard focus for well
under a second and hands it back.

Run on its own (it needs the real "windows" Qt platform, not offscreen):
    set TANDEM_DESKTOP=1 && .venv\\Scripts\\python -m pytest tests/desktop/test_ui_desktop.py -v
"""

from __future__ import annotations

import ctypes
import os
import time
from collections.abc import Iterator
from ctypes import wintypes as wt

import pytest

pytestmark = [
    pytest.mark.desktop,
    pytest.mark.skipif(os.environ.get("TANDEM_DESKTOP") != "1",
                       reason="drives the real desktop; set TANDEM_DESKTOP=1"),
]

MAGENTA = (255, 0, 255)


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


@pytest.fixture(scope="module")
def qapp() -> Iterator[object]:
    if os.environ.get("QT_QPA_PLATFORM", "") not in ("", "windows"):
        pytest.skip("needs the real windows platform, not " + os.environ["QT_QPA_PLATFORM"])
    if _input_desktop() != "Default":
        pytest.skip(f"the interactive desktop is {_input_desktop()!r} (locked or screen saver); "
                    "nothing can be captured or focused")
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    if QApplication.platformName() != "windows":
        pytest.skip("a QApplication already exists on another platform")
    yield app


def pump(app: object, seconds: float) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()  # type: ignore[attr-defined]
        time.sleep(0.01)


def primary():  # type: ignore[no-untyped-def]
    from PySide6.QtGui import QGuiApplication

    from tandem.ui.dpi import qt_screen_maps

    maps = qt_screen_maps()
    m = next(x for x in maps if x.is_primary)
    qs = next(s for s in QGuiApplication.screens() if s.name() == m.name)
    return m, qs


def magenta_fraction(rect: tuple[int, int, int, int]) -> float:
    import mss

    x0, y0, x1, y1 = rect
    with mss.MSS() as sct:
        shot = sct.grab({"left": x0, "top": y0, "width": x1 - x0, "height": y1 - y0})
    rgb = shot.rgb
    samples = range(0, len(rgb) - 2, 3 * 7)  # every 7th pixel is plenty
    hits = sum(1 for i in samples
               if rgb[i] > 247 and rgb[i + 1] < 8 and rgb[i + 2] > 247)
    return hits / max(1, len(samples))


def test_overlay_is_invisible_to_screen_capture(qapp: object,
                                                monkeypatch: pytest.MonkeyPatch) -> None:
    from PySide6.QtCore import QRectF
    from PySide6.QtGui import QColor

    from tandem.ui import ink, native
    from tandem.ui.overlay import Overlay

    monkeypatch.delenv("TANDEM_UI_CAPTURABLE", raising=False)
    m, qs = primary()
    local = QRectF(120, 140, 420, 300)  # logical, inside the overlay
    phys = m.logical_rect_to_physical((m.logical_origin[0] + local.x(),
                                       m.logical_origin[1] + local.y(),
                                       local.width(), local.height()))
    inner = (phys[0] + 6, phys[1] + 6, phys[2] - 6, phys[3] - 6)

    hidden = Overlay(m, qs, exclude_from_capture=True)
    try:
        assert hidden.capture_excluded
        assert native.display_affinity(int(hidden.winId())) == native.WDA_EXCLUDEFROMCAPTURE
        hidden.debug_fill(local, QColor(*MAGENTA))
        hidden.annotate([ink.Box((phys[0] - 40.0, phys[1] - 40.0, phys[2] + 40.0,
                                  phys[3] + 40.0), "big solid annotation")], animate=False)
        pump(qapp, 0.5)
        assert hidden.isVisible()
        assert magenta_fraction(inner) < 0.01, "the excluded overlay showed up in a capture"
    finally:
        hidden.debug_fill(None)
        hidden.close()
    pump(qapp, 0.3)

    # Control: the same drawing with exclusion off must be captured, or the check above
    # proves nothing (e.g. if the overlay never painted at all).
    shown = Overlay(m, qs, exclude_from_capture=False)
    try:
        assert not shown.capture_excluded
        shown.debug_fill(local, QColor(*MAGENTA))
        pump(qapp, 0.5)
        assert magenta_fraction(inner) > 0.9, "control overlay was not captured"
    finally:
        shown.debug_fill(None)
        shown.close()
    pump(qapp, 0.2)


def test_overlay_is_click_through(qapp: object) -> None:
    from PySide6.QtCore import QRectF
    from PySide6.QtGui import QColor

    from tandem.ui import native
    from tandem.ui.overlay import Overlay

    m, qs = primary()
    o = Overlay(m, qs)
    try:
        o.debug_fill(QRectF(0, 0, 300, 300), QColor(*MAGENTA))
        pump(qapp, 0.3)
        hwnd = int(o.winId())
        style = native.ex_style(hwnd)
        for flag in (native.WS_EX_TRANSPARENT, native.WS_EX_LAYERED, native.WS_EX_NOACTIVATE,
                     native.WS_EX_TOOLWINDOW):
            assert style & flag, hex(flag)
        user32 = ctypes.windll.user32
        user32.WindowFromPoint.restype = wt.HWND
        user32.WindowFromPoint.argtypes = [wt.POINT]
        user32.GetAncestor.restype = wt.HWND
        user32.GetAncestor.argtypes = [wt.HWND, wt.UINT]
        p = m.from_local((150.0, 150.0))
        under = user32.WindowFromPoint(wt.POINT(*p)) or 0
        assert int(user32.GetAncestor(under, 2) or 0) != hwnd  # GA_ROOT
    finally:
        o.debug_fill(None)
        o.close()


def test_showing_the_pill_does_not_take_focus(qapp: object) -> None:
    from tandem.contracts import Review, SessionState, Verdict
    from tandem.ui import native, wording
    from tandem.ui.pill import Pill

    before = native.foreground_window()
    if not before:
        pytest.skip("no foreground window to compare against")
    m, qs = primary()
    pill = Pill()
    try:
        pill.set_screen(m, qs)
        pill.set_state(SessionState.ACTING, "Opening Downloads")
        pump(qapp, 0.4)
        assert pill.isVisible()
        assert native.foreground_window() == before
        pill.show_review(wording.review_card(Review(Verdict.APPROVE, "pays $40"), "click Pay"),
                         None)
        pump(qapp, 0.4)
        assert native.foreground_window() == before
        style = native.ex_style(int(pill.winId()))
        assert style & native.WS_EX_NOACTIVATE and style & native.WS_EX_TOOLWINDOW
        assert pill.capture_excluded
        rect = pill.protected_rect()
        assert rect is not None
        assert m.phys[0] <= rect[0] < rect[2] <= m.phys[2]
        assert m.phys[1] <= rect[1] < rect[3] <= m.phys[3]
    finally:
        pill.set_state(SessionState.IDLE)
        pump(qapp, 0.3)
        pill.close()


def test_pill_steps_aside_and_reports_where_it_went(qapp: object) -> None:
    from tandem.contracts import SessionState
    from tandem.ui.bridge import QtSurface

    m, _qs = primary()
    surface = QtSurface()
    try:
        surface.set_monitor((m.phys[0], m.phys[1], m.phys[2], m.phys[3]))
        surface.set_state(SessionState.ACTING)
        pump(qapp, 0.4)
        (r,) = surface.protected_rects()
        assert r[3] > (m.phys[1] + m.phys[3]) // 2  # starts at the bottom
        surface.step_aside(((r[0] + r[2]) // 2, (r[1] + r[3]) // 2))
        pump(qapp, 0.4)
        (r2,) = surface.protected_rects()
        assert r2[3] < (m.phys[1] + m.phys[3]) // 2  # now at the top
        surface.step_aside((m.phys[0] + 5, m.phys[1] + 5))  # not under it: stays put
        pump(qapp, 0.2)
        assert surface.protected_rects() == [r2]
    finally:
        surface.set_state(SessionState.IDLE)
        pump(qapp, 0.4)
        assert surface.protected_rects() == []
        surface.close()


def test_composer_takes_focus_and_gives_it_back(qapp: object) -> None:
    from tandem.ui import native
    from tandem.ui.composer import Composer

    before = native.foreground_window()
    if not before:
        pytest.skip("no foreground window to hand focus back to")
    composer = Composer()
    dismissed: list[bool] = []
    composer.dismissed.connect(lambda: dismissed.append(True))
    try:
        composer.open()
        pump(qapp, 0.4)
        assert native.foreground_window() == int(composer.winId())
        assert composer.previous_foreground == before
        composer.dismiss()
        pump(qapp, 0.4)
        assert native.foreground_window() == before
        assert dismissed == [True]
        assert not composer.isVisible()
    finally:
        composer.close()
