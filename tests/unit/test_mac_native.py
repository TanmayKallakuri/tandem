"""`tandem.mac.native` against a pretend AppKit, and the UI behaving as it does on a Mac."""

from __future__ import annotations

import os
from types import SimpleNamespace as NS
from typing import Any

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QFont, QFontDatabase
from PySide6.QtWidgets import QApplication

from tandem.contracts import Review, SessionState, Verdict
from tandem.ui import composer as composer_ui
from tandem.ui import dpi, hover, theme
from tandem.ui import pill as pill_ui
from tandem.ui import speed_card as speed_ui
from tandem.ui.bridge import QtSurface
from tandem.ui.composer import Composer
from tandem.ui.pill import Pill
from tandem.ui.speed_card import SpeedCard
from tandem.ui.wording import review_card

from .mac_fakes import load

NONACTIVATING = 1 << 7
VIEW = 0x6000_0000_1000  # what winId() looks like on a Mac
MAIL, MAIL_PID, MAIL_WINDOW = "Mail", 501, 77


def box(x: float, y: float, w: float, h: float) -> Any:
    return NS(origin=NS(x=x, y=y), size=NS(width=w, height=h))


class Window:
    def __init__(self, mac: Mac, view: int, frame: Any, *, panel: bool = True) -> None:
        self.mac, self.view, self._frame, self.panel = mac, view, frame, panel
        self.did: dict[str, Any] = {"styleMask": 0}
        self.fronts = 0
        self.shown = True
        self.knows_private_call = True

    def __getattr__(self, name: str) -> Any:
        """setLevel_(5) is remembered as did["level"]."""
        if name.startswith("set") and name.endswith("_"):
            key = name[3].lower() + name[4:-1]
            return lambda value: self.did.__setitem__(key, value)
        raise AttributeError(name)

    def contentView(self) -> Any:
        return NS(address=self.view)

    def styleMask(self) -> int:
        return self.did["styleMask"]

    def respondsToSelector_(self, name: str) -> bool:
        return self.knows_private_call and name == "_setPreventsActivation:"

    def _setPreventsActivation_(self, value: bool) -> None:
        self.did["preventsActivation"] = value

    def isVisible(self) -> bool:
        return self.shown

    def orderFrontRegardless(self) -> None:
        self.fronts += 1

    def frame(self) -> Any:
        return self._frame

    def makeKeyAndOrderFront_(self, _sender: None) -> None:
        if self.panel or self.mac.active:
            self.mac.key = self

    def isKeyWindow(self) -> bool:
        return self.mac.key is self


class Mac:
    """One laptop screen, a second one to its left and a little higher, and Mail in front."""

    def __init__(self) -> None:
        self.active = False  # tandem is the app in front
        self.key: Window | None = None
        self.windows: list[Window] = []
        self.policy: int | None = None
        self.front = MAIL_PID
        self.activated: list[tuple[str, int]] = []
        self.reduce_motion = False
        self.listed = [
            {"n": 5, "pid": 9, "layer": 25, "b": {"X": 0, "Y": 0, "Width": 30, "Height": 24}},
            {"n": 76, "pid": MAIL_PID, "layer": 3,
             "b": {"X": 1, "Y": 1, "Width": 9, "Height": 9}},
            {"n": MAIL_WINDOW, "pid": MAIL_PID, "layer": 0,
             "b": {"X": -1000.0, "Y": 100.0, "Width": 800.0, "Height": 600.0}},
        ]

    def activate(self, _ignoring: bool) -> None:
        self.active = True
        self.front = 1

    def appkit(self) -> Any:
        screens = [
            NS(frame=lambda: box(0, 0, 1512, 982), visibleFrame=lambda: box(0, 70, 1512, 875),
               deviceDescription=lambda: {"NSScreenNumber": 1}),
            NS(frame=lambda: box(-1920, 102, 1920, 1080),
               visibleFrame=lambda: box(-1920, 102, 1920, 1055),
               deviceDescription=lambda: {"NSScreenNumber": 3}),
        ]
        app = NS(windows=lambda: self.windows, keyWindow=lambda: self.key,
                 isActive=lambda: self.active, activateIgnoringOtherApps_=self.activate,
                 setActivationPolicy_=lambda p: setattr(self, "policy", p),
                 yieldActivationToApplication_=lambda a: self.activated.append(("yield", a.pid)))

        def running(pid: int) -> Any:
            def come(_from: Any, _options: int) -> bool:
                self.activated.append(("activate", pid))
                self.front, self.active = pid, False
                return True

            return NS(pid=pid, activateFromApplication_options_=come)

        workspace = NS(
            frontmostApplication=lambda: NS(processIdentifier=lambda: self.front),
            accessibilityDisplayShouldReduceMotion=lambda: self.reduce_motion)
        return NS(
            NSApplication=NS(sharedApplication=lambda: app),
            NSWorkspace=NS(sharedWorkspace=lambda: workspace),
            NSRunningApplication=NS(runningApplicationWithProcessIdentifier_=running,
                                    currentApplication=lambda: "tandem"),
            NSScreen=NS(screens=lambda: screens),
            NSAppearance=NS(appearanceNamed_=lambda name: name),
            NSColor=NS(colorWithSRGBRed_green_blue_alpha_=lambda *rgba: rgba),
            NSAppearanceNameDarkAqua="dark", NSAppearanceNameAqua="light",
            NSApplicationActivationPolicyAccessory=1,
            NSScreenSaverWindowLevel=1000, NSPopUpMenuWindowLevel=101,
            NSWindowCollectionBehaviorCanJoinAllSpaces=1 << 0,
            NSWindowCollectionBehaviorStationary=1 << 4,
            NSWindowCollectionBehaviorIgnoresCycle=1 << 6,
            NSWindowCollectionBehaviorFullScreenAuxiliary=1 << 8,
            NSWindowStyleMaskNonactivatingPanel=NONACTIVATING,
            NSWindowAnimationBehaviorNone=2,
            NSWindowSharingNone=0, NSWindowSharingReadOnly=1)

    def quartz(self) -> Any:
        def listed(options: int, _relative: int) -> list[dict[str, Any]]:
            assert options in (0, 1 | 16)
            return [{"number": w["n"], "pid": w["pid"], "layer": w["layer"], "bounds": w["b"]}
                    for w in self.listed]

        return NS(CGWindowListCopyWindowInfo=listed, kCGNullWindowID=0,
                  kCGWindowListOptionAll=0, kCGWindowListOptionOnScreenOnly=1,
                  kCGWindowListExcludeDesktopElements=16, kCGWindowNumber="number",
                  kCGWindowOwnerPID="pid", kCGWindowLayer="layer", kCGWindowBounds="bounds",
                  CGEventCreate=lambda _source: "now",
                  CGEventGetLocation=lambda _event: NS(x=-3.5, y=20.75))


@pytest.fixture
def mac() -> Mac:
    return Mac()


@pytest.fixture
def native(mac: Mac, monkeypatch: pytest.MonkeyPatch) -> Any:
    for name in ("QT_MAC_DISABLE_FOREGROUND_APPLICATION_TRANSFORM", "QT_MAC_SET_RAISE_PROCESS"):
        monkeypatch.setenv(name, "")
    module = load(monkeypatch, "native", AppKit=mac.appkit(), Quartz=mac.quartz(),
                  objc=NS(pyobjc_id=lambda view: view.address))
    monkeypatch.setattr(module, "_cocoa", lambda: True)
    return module


@pytest.fixture
def window(mac: Mac) -> Window:
    w = Window(mac, VIEW, box(100, 50, 588, 348))
    mac.windows = [Window(mac, VIEW - 0x100, box(0, 0, 9, 9)), w]
    return w


OVERLAY = ("WS_EX_TRANSPARENT", "WS_EX_LAYERED", "WS_EX_NOACTIVATE", "WS_EX_TOOLWINDOW")


def styles(native: Any, *names: str) -> int:
    return sum(getattr(native, n) for n in names)


# --------------------------------------------------------------------------- how a window behaves


def test_the_overlay_is_over_everything_everywhere_and_takes_no_clicks(native, window):
    native.add_ex_style(VIEW, styles(native, *OVERLAY))
    assert window.did == {
        "styleMask": NONACTIVATING, "preventsActivation": True, "level": 1000,
        "collectionBehavior": 1 | 1 << 4 | 1 << 6 | 1 << 8, "hidesOnDeactivate": False,
        "canHide": False, "animationBehavior": 2, "ignoresMouseEvents": True}


def test_the_pill_is_as_high_but_takes_clicks(native, window):
    native.add_ex_style(VIEW, styles(native, "WS_EX_NOACTIVATE", "WS_EX_TOOLWINDOW"))
    assert window.did["level"] == 1000 and window.did["preventsActivation"]
    assert "ignoresMouseEvents" not in window.did


def test_the_composer_stays_below_what_input_methods_show(native, window):
    native.add_ex_style(VIEW, native.WS_EX_TOOLWINDOW)
    assert window.did["level"] == 101 and window.did["styleMask"] & NONACTIVATING


def test_the_pill_can_be_just_below_the_composer_and_go_back_up(native, window):
    pill = styles(native, "WS_EX_NOACTIVATE", "WS_EX_TOOLWINDOW")
    native.add_ex_style(VIEW, pill, remove=native.WS_EX_TOPMOST)
    assert window.did["level"] == 100 and window.did["preventsActivation"]
    native.add_ex_style(VIEW, pill)
    assert window.did["level"] == 1000


def test_letting_clicks_through_changes_nothing_else(native, window):
    native.add_ex_style(VIEW, native.WS_EX_TRANSPARENT)
    assert window.did == {"styleMask": 0, "ignoresMouseEvents": True}
    native.add_ex_style(VIEW, 0, remove=native.WS_EX_TRANSPARENT)
    assert window.did == {"styleMask": 0, "ignoresMouseEvents": False}


def test_a_macos_without_the_private_call_is_fine(native, window):
    window.knows_private_call = False
    native.add_ex_style(VIEW, native.WS_EX_TOOLWINDOW)
    assert window.did["styleMask"] & NONACTIVATING and "preventsActivation" not in window.did


def test_screenshots_leave_the_window_out(native, window):
    assert native.exclude_from_capture(VIEW) is True and window.did["sharingType"] == 0
    assert native.exclude_from_capture(VIEW, exclude=False) is False
    assert window.did["sharingType"] == 1


def test_the_title_bar_matches_its_paper(native, window):
    native.tint_title_bar(VIEW, (255, 0, 51), (1, 2, 3), dark=True)
    assert window.did["appearance"] == "dark" and window.did["titlebarAppearsTransparent"]
    assert window.did["backgroundColor"] == (1.0, 0.0, 0.2, 1.0)


def test_raising_never_shows_a_hidden_window(native, window):
    window.shown = False
    native.raise_topmost(VIEW)
    assert window.fronts == 0
    window.shown = True
    native.raise_topmost(VIEW)
    assert window.fronts == 1


@pytest.mark.parametrize("handle", [0, 1, 4242, VIEW + 8])
def test_a_window_that_is_gone_is_left_alone(native, window, handle):
    assert native.add_ex_style(handle, native.WS_EX_TOOLWINDOW) == 0
    assert native.exclude_from_capture(handle) is False
    native.tint_title_bar(handle, (0, 0, 0), (0, 0, 0), dark=False)
    native.raise_topmost(handle)
    assert native.window_rect(handle) is None and native.monitor_of_window(handle) is None
    assert not native.is_window(handle) and not native.set_foreground(handle)
    assert window.did == {"styleMask": 0}


def test_without_real_windows_nothing_happens(native, mac, window, monkeypatch):
    monkeypatch.undo()  # back to the real check: these tests run offscreen
    assert not native._cocoa()
    mac.reduce_motion = True
    assert native.add_ex_style(VIEW, native.WS_EX_TOOLWINDOW) == 0
    assert native.foreground_window() == 0 and native.enum_monitors() == []
    assert native.cursor_pos() is None and native.client_area_animation() is True
    assert not native.is_window(MAIL_WINDOW) and not native.set_foreground(VIEW)


# --------------------------------------------------------------------------- where things are


def test_monitors_count_down_from_the_main_screens_top(native):
    main, left = native.enum_monitors()
    assert main == native.NativeMonitor("1", (0, 0, 1512, 982), (0, 37, 1512, 912), True)
    assert left == native.NativeMonitor("3", (-1920, -200, 0, 880), (-1920, -175, 0, 880), False)


def test_window_rects_are_the_same_for_ours_and_others(native, window):
    assert native.window_rect(VIEW) == (100, 982 - 50 - 348, 688, 982 - 50)
    assert native.window_rect(MAIL_WINDOW) == (-1000, 100, -200, 700)


def test_a_windows_monitor_is_the_one_showing_most_of_it(native, mac, window):
    assert native.monitor_of_window(MAIL_WINDOW).device == "3"
    assert native.monitor_of_window(VIEW).device == "1"
    mac.listed[-1]["b"] = {"X": -9000, "Y": 9000, "Width": 5, "Height": 5}
    assert native.monitor_of_window(MAIL_WINDOW).device == "3"  # the nearest


@pytest.mark.parametrize("point, device", [((0, 0), "1"), ((-1, 0), "3"), ((1511, 981), "1"),
                                           ((5000, 500), "1"), ((-1900, 4000), "3")])
def test_a_point_belongs_to_a_monitor_or_the_nearest_one(native, point, device):
    assert native.monitor_at(point).device == device


def test_the_pointer_is_in_points(native):
    assert native.cursor_pos() == (-4, 20)


def test_animation_follows_reduce_motion(native, mac):
    assert native.client_area_animation() is True
    mac.reduce_motion = True
    assert native.client_area_animation() is False


# --------------------------------------------------------------------------- focus


def test_the_window_in_front_is_the_apps_first_normal_one(native, mac):
    assert native.foreground_window() == MAIL_WINDOW
    mac.front = 12345  # an app without a window
    assert native.foreground_window() == 0


def test_the_composer_gets_the_keyboard_and_mail_stays_in_front(native, mac, window):
    native.add_ex_style(VIEW, native.WS_EX_TOOLWINDOW)
    assert native.set_foreground(VIEW) and native.foreground_window() == VIEW
    assert not mac.active and mac.front == MAIL_PID
    assert native.set_foreground(MAIL_WINDOW) and mac.activated == []


def test_setup_brings_tandem_to_the_front_and_can_give_that_back(native, mac, window):
    window.panel = False
    assert native.set_foreground(VIEW) and mac.active
    assert native.set_foreground(MAIL_WINDOW)
    assert mac.activated == [("yield", MAIL_PID), ("activate", MAIL_PID)]
    assert not mac.active


def test_a_normal_window_left_behind_does_not_have_the_keyboard(native, mac, window):
    window.panel, mac.key = False, window
    assert native.foreground_window() == MAIL_WINDOW


def test_tandem_is_a_menu_bar_app(native, mac):
    native.prepare_process()
    assert mac.policy == 1
    assert os.environ["QT_MAC_DISABLE_FOREGROUND_APPLICATION_TRANSFORM"] == "1"
    assert os.environ["QT_MAC_SET_RAISE_PROCESS"] == "0"


# --------------------------------------------------------------------------- the UI on a Mac


class Pretend:
    """What the UI's windows ask for, without AppKit."""

    IS_WINDOWS = False
    WS_EX_TRANSPARENT, WS_EX_TOOLWINDOW, WS_EX_LAYERED, WS_EX_NOACTIVATE = 0x20, 0x80, 1 << 19, 1
    WS_EX_TOPMOST = 8

    def __init__(self) -> None:
        self.pointer = (-1, -1)
        self.through: bool | None = None
        self.lowered: dict[int, bool] = {}  # of the windows that never have the keyboard
        self.front = MAIL_WINDOW
        self.returned: list[int] = []

    def add_ex_style(self, hwnd: int, add: int, remove: int = 0) -> int:
        if add & self.WS_EX_NOACTIVATE:
            self.lowered[hwnd] = bool(remove & self.WS_EX_TOPMOST)
        if (add | remove) & self.WS_EX_TRANSPARENT:
            self.through = bool(add & self.WS_EX_TRANSPARENT)
        return add

    def cursor_pos(self) -> tuple[int, int]:
        return self.pointer

    def foreground_window(self) -> int:
        return self.front

    def set_foreground(self, hwnd: int) -> bool:
        self.returned.append(hwnd)
        return True

    def is_window(self, _hwnd: int) -> bool:
        return True

    def client_area_animation(self) -> bool:
        return True

    def enum_monitors(self) -> list[Any]:
        return []

    def __getattr__(self, _name: str) -> Any:
        return lambda *_args, **_kwargs: None


@pytest.fixture
def on_mac(monkeypatch: pytest.MonkeyPatch) -> Pretend:
    global _qt
    _qt = QApplication.instance() or QApplication([])
    pretend = Pretend()
    for module in (composer_ui, pill_ui, hover, theme, dpi, speed_ui):
        monkeypatch.setattr(module, "MAC", True)
    for name in ("composer", "pill", "hover", "speed_card"):
        monkeypatch.setattr(f"tandem.ui.{name}.native", pretend)
    return pretend


def test_the_pill_takes_clicks_only_with_the_pointer_on_it(on_mac):
    pill = Pill(exclude_from_capture=False)
    pill.set_state(SessionState.PAUSED)
    pill._size_from = pill._size_to
    moved: list[Any] = []
    pill.geometry_changed.connect(lambda: moved.append(pill.protected_rect()))
    card, stop = pill.card_rect(), next(b for b in pill._buttons if b.id == "stop")
    origin = pill.geometry().topLeft()
    assert on_mac.through is True and pill._watch._timer.isActive()

    pill._watch._look()
    assert on_mac.through is True and moved == []

    spot = origin + (card.topLeft() + stop.rect.center()).toPoint()
    on_mac.pointer = (spot.x(), spot.y())
    pill._watch._look()
    assert on_mac.through is False and pill._hover == "stop" and pill._card_hovered
    g = pill.geometry()  # all of the window takes clicks now, so Claude must avoid all of it
    assert moved == [(g.x(), g.y(), g.x() + g.width(), g.y() + g.height())]

    on_mac.pointer = (g.x() + 1, g.y() + 1)  # inside the window, beside the card
    pill._watch._look()
    assert on_mac.through is True and pill._hover is None and not pill._card_hovered
    assert moved[-1] != moved[0]
    pill.hide()
    pill._watch._look()
    assert not pill._watch._timer.isActive()


def test_a_card_on_the_pill_is_never_over_the_composer(on_mac):
    composer = Composer(exclude_from_capture=False)
    surface = QtSurface(composer=composer, exclude_from_capture=False)
    pill = surface.pill
    card = review_card(Review(Verdict.HANDOFF, "This page asks for a password"), "Sign in")
    pill.show_review(card, None)
    hwnd = int(pill.winId())
    assert on_mac.lowered[hwnd] is False
    composer.open()
    assert on_mac.lowered[hwnd] is True
    pill.hide()
    pill.show_review(card, None)  # a card that comes while you type
    assert on_mac.lowered[hwnd] is True
    composer.dismiss()
    assert on_mac.lowered[hwnd] is False
    surface.close()


def test_the_composer_goes_at_once_and_gives_the_keyboard_back(on_mac):
    composer = Composer(exclude_from_capture=False)
    composer.open()
    assert composer.previous_foreground == MAIL_WINDOW
    composer.editor.setPlainText("open mail")
    composer.submit()
    assert not composer.isVisible() and on_mac.returned[-1] == MAIL_WINDOW


def test_the_composer_closes_when_it_loses_the_keyboard_and_keeps_the_draft(on_mac, monkeypatch):
    now = 100.0
    monkeypatch.setattr(hover, "time", NS(monotonic=lambda: now))
    composer = Composer(exclude_from_capture=False)
    gone: list[bool] = []
    composer.dismissed.connect(lambda: gone.append(True))
    composer.open()
    composer.editor.setPlainText("open mail")
    now += 0.2
    composer._watch._look()  # macOS may still be handing it over
    assert composer.isVisible()

    on_mac.front = int(composer.winId())
    now += 60
    composer._watch._look()
    assert composer.isVisible()

    on_mac.front = MAIL_WINDOW  # a click there, or Cmd+Tab: Qt says nothing
    composer._watch._look()
    composer._watch._look()
    assert not composer.isVisible() and gone == [True]
    assert MAIL_WINDOW not in on_mac.returned  # you chose where to go
    composer.open()
    assert composer.editor.toPlainText() == "open mail"
    composer.dismiss()


def test_the_pill_stays_without_the_keyboard(on_mac, monkeypatch):
    now = 100.0
    monkeypatch.setattr(hover, "time", NS(monotonic=lambda: now))
    pill = Pill(exclude_from_capture=False)
    pill.set_state(SessionState.PAUSED)
    now += 60
    pill._watch._look()
    assert pill.isVisible()
    pill.hide()


def test_the_composer_knows_the_pointer_is_on_a_speed(on_mac):
    composer = Composer(exclude_from_capture=False)
    composer.open()
    key, _label, rect = composer._speed_rects()[2]
    at = composer.geometry().topLeft() + rect.center().toPoint()
    on_mac.pointer = (at.x(), at.y())
    composer._watch._look()
    assert composer._hover_speed == key and on_mac.through is False
    on_mac.pointer = (at.x(), composer.geometry().top() + 1)
    composer._watch._look()
    assert composer._hover_speed is None and on_mac.through is True
    composer.dismiss()


def test_the_composer_closes_when_it_did_not_get_the_keyboard(on_mac, monkeypatch):
    composer = Composer(exclude_from_capture=False)
    checks: list[Any] = []
    monkeypatch.setattr(composer_ui.QTimer, "singleShot", lambda _ms, do: checks.append(do))
    composer.open()
    for check in checks:
        check()
    assert not composer.isVisible()

    checks.clear()
    composer.open()
    on_mac.front = int(composer.winId())
    for check in checks:
        check()
    assert composer.isVisible()
    composer.dismiss()


def test_points_stay_points_on_a_sharp_screen(on_mac, monkeypatch):
    monkeypatch.setattr(dpi, "native", on_mac)
    window = NS(devicePixelRatioF=lambda: 2.0)
    assert dpi.scale_of(window) == 1.0
    assert all(m.dpr == 1.0 for m in dpi.qt_screen_maps())
    retina = dpi.QtScreenInfo("Built-in", (0, 0, 1512, 982), (0, 37, 1512, 875), 1.0)
    here = dpi.match_screens([retina], [])[0]
    assert here.phys == (0, 0, 1512, 982) and here.work == (0, 37, 1512, 912)
    assert here.to_local((700, 500)) == (700.0, 500.0)


def test_the_speed_card_is_under_the_menu_bar(on_mac):
    card = SpeedCard("auto")
    card.present()
    area = card.screen().availableGeometry()
    assert card.geometry().top() - area.top() < 60
    card.hide()


def test_a_mac_uses_its_own_font(on_mac, monkeypatch):
    monkeypatch.setattr(theme, "_families", lambda: pytest.fail("looked for a Windows font"))
    system = QFontDatabase.systemFont(QFontDatabase.SystemFont.GeneralFont)
    font = theme.font(14, weight=QFont.Weight.DemiBold)
    assert font.family() == system.family() and font.pixelSize() == 14
