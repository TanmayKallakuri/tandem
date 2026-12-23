"""What the UI asks of AppKit: the Mac's side of `ui/native.py`.

A window of ours goes by its winId(), the address of an NSView; a window of another app by its
CGWindowID. Addresses never fit in 32 bits and ids always do, so a handle is one or the other.
Rectangles and points are in points from the top left of the main screen. GUI thread only.
Without real windows (QT_QPA_PLATFORM=offscreen) nothing here does anything.
"""

from __future__ import annotations

import math
import os
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import AppKit
import objc
import Quartz

from tandem.contracts import Rect

IS_WINDOWS = False

# How the UI describes its windows, in Windows' words.
WS_EX_TOPMOST = 0x00000008  # over everything; what never has the keyboard is, unless removed
WS_EX_TRANSPARENT = 0x00000020  # clicks go to what is behind it
WS_EX_TOOLWINDOW = 0x00000080  # floats, and isn't one of the app's normal windows
WS_EX_LAYERED = 0x00080000  # nothing to do on a Mac
WS_EX_NOACTIVATE = 0x08000000  # never has the keyboard

# Set to 1 to let screenshots see our windows (for UI review screenshots only).
CAPTURABLE_ENV = "TANDEM_UI_CAPTURABLE"

_GLASS_LEVEL = AppKit.NSScreenSaverWindowLevel  # over the menu bar, the Dock and open menus
_CARD_LEVEL = AppKit.NSPopUpMenuWindowLevel  # over the Dock, under what an input method shows
_UNDER_CARD_LEVEL = _CARD_LEVEL - 1
_EVERYWHERE = (AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
               | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary
               | AppKit.NSWindowCollectionBehaviorStationary
               | AppKit.NSWindowCollectionBehaviorIgnoresCycle)


@dataclass(frozen=True)
class NativeMonitor:
    device: str  # the CGDirectDisplayID
    rect: Rect
    work: Rect  # without the menu bar and the Dock
    is_primary: bool


def prepare_process() -> None:
    """Make this a menu bar app: windows, but no Dock icon. Call it before QApplication."""
    # Qt would put a tandem that isn't started from its .app in the Dock...
    os.environ["QT_MAC_DISABLE_FOREGROUND_APPLICATION_TRANSFORM"] = "1"
    # ...and bring tandem to the front whenever one of its windows is raised.
    os.environ["QT_MAC_SET_RAISE_PROCESS"] = "0"
    _app().setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)


def _app() -> Any:
    return AppKit.NSApplication.sharedApplication()


def _cocoa() -> bool:
    """Whether winId() is an NSView: not under QT_QPA_PLATFORM=offscreen."""
    from PySide6.QtGui import QGuiApplication

    return (QGuiApplication.instance() is not None
            and QGuiApplication.platformName() == "cocoa")


def _own(handle: int) -> Any:
    """The NSWindow behind a winId(), or None. Looks it up rather than trusting the address:
    the window may be gone."""
    if handle >> 32 and _cocoa():
        for window in _app().windows():
            view = window.contentView()
            if view is not None and objc.pyobjc_id(view) == handle:
                return window
    return None


def _others(options: int) -> Sequence[Any]:
    return Quartz.CGWindowListCopyWindowInfo(options, Quartz.kCGNullWindowID) or ()


def _other(handle: int) -> Any:
    """What macOS says about another app's window, on whichever Space it is, or None."""
    if not handle or handle >> 32 or not _cocoa():
        return None
    return next((w for w in _others(Quartz.kCGWindowListOptionAll)
                 if w.get(Quartz.kCGWindowNumber) == handle), None)


# --------------------------------------------------------------------------- how a window behaves


def add_ex_style(hwnd: int, add: int, remove: int = 0) -> int:
    """Give ``hwnd`` the behaviour that goes with these styles. Returns what was added, 0 if
    nothing was done."""
    window = _own(hwnd)
    if window is None:
        return 0
    if add & WS_EX_TOOLWINDOW:
        _float(window, _CARD_LEVEL if not add & WS_EX_NOACTIVATE
               else _UNDER_CARD_LEVEL if remove & WS_EX_TOPMOST else _GLASS_LEVEL)
    if add & WS_EX_TRANSPARENT:
        window.setIgnoresMouseEvents_(True)
    elif remove & WS_EX_TRANSPARENT:
        window.setIgnoresMouseEvents_(False)
    return add


def _float(window: Any, level: int) -> None:
    """Over everything, on every Space and next to full-screen apps, and usable without
    bringing tandem to the front."""
    mask = window.styleMask()
    if not mask & AppKit.NSWindowStyleMaskNonactivatingPanel:
        window.setStyleMask_(mask | AppKit.NSWindowStyleMaskNonactivatingPanel)
    if window.respondsToSelector_("_setPreventsActivation:"):
        # AppKit only tells the window server about panels that were born this way, and Qt's
        # aren't: without this a click would still bring tandem to the front.
        window._setPreventsActivation_(True)
    window.setCollectionBehavior_(_EVERYWHERE)
    window.setLevel_(level)  # after the two above: macOS checks them again here
    window.setHidesOnDeactivate_(False)
    window.setCanHide_(False)  # "Hide Others" is not about these
    window.setAnimationBehavior_(AppKit.NSWindowAnimationBehaviorNone)


def capturable_requested() -> bool:
    return os.environ.get(CAPTURABLE_ENV, "").strip() in {"1", "true", "yes"}


def exclude_from_capture(hwnd: int, *, exclude: bool = True) -> bool:
    """Keep ``hwnd`` out of screenshots. Newer versions of macOS don't always go by this, but
    the pictures Claude gets leave out all of tandem anyway (`mac/screen.py`)."""
    window = _own(hwnd)
    if window is None:
        return False
    window.setSharingType_(AppKit.NSWindowSharingNone if exclude
                           else AppKit.NSWindowSharingReadOnly)
    return exclude


def tint_title_bar(hwnd: int, paper: tuple[int, int, int], text: tuple[int, int, int],
                   *, dark: bool) -> None:
    """Make a normal window's title bar match its paper. macOS picks the title's colour."""
    window = _own(hwnd)
    if window is None:
        return
    window.setAppearance_(AppKit.NSAppearance.appearanceNamed_(
        AppKit.NSAppearanceNameDarkAqua if dark else AppKit.NSAppearanceNameAqua))
    window.setTitlebarAppearsTransparent_(True)
    window.setBackgroundColor_(AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(
        *(c / 255 for c in paper), 1.0))


def raise_topmost(hwnd: int) -> None:
    """Put ``hwnd`` in front of the others on its level, without giving it the keyboard."""
    window = _own(hwnd)
    if window is not None and window.isVisible():
        window.orderFrontRegardless()


def window_rect(hwnd: int) -> Rect | None:
    window = _own(hwnd)
    if window is not None:
        screens = AppKit.NSScreen.screens()
        return _flip(window.frame(), _height(screens)) if screens else None
    other = _other(hwnd)
    if other is None:
        return None
    b = other[Quartz.kCGWindowBounds]
    return (round(b["X"]), round(b["Y"]),
            round(b["X"] + b["Width"]), round(b["Y"] + b["Height"]))


# --------------------------------------------------------------------------- focus


def foreground_window() -> int:
    """The window that has the keyboard."""
    if not _cocoa():
        return 0
    key = _app().keyWindow()
    if key is not None and key.contentView() is not None and _has_keyboard(key):
        return int(objc.pyobjc_id(key.contentView()))
    pid = _front_pid()
    on_screen = (Quartz.kCGWindowListOptionOnScreenOnly
                 | Quartz.kCGWindowListExcludeDesktopElements)
    return next((int(w[Quartz.kCGWindowNumber]) for w in _others(on_screen)
                 if w.get(Quartz.kCGWindowOwnerPID) == pid
                 and w.get(Quartz.kCGWindowLayer) == 0), 0)


def _front_pid() -> int:
    app = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
    return int(app.processIdentifier()) if app is not None else 0


def _has_keyboard(window: Any) -> bool:
    """Our floating windows get it without tandem being the app in front, others don't."""
    floats = window.styleMask() & AppKit.NSWindowStyleMaskNonactivatingPanel
    return bool(window.isKeyWindow() and (floats or _app().isActive()))


def is_window(hwnd: int) -> bool:
    return _own(hwnd) is not None or _other(hwnd) is not None


def set_foreground(hwnd: int) -> bool:
    """Give ``hwnd`` the keyboard. One of our panels gets it with the other app still in front;
    anything else needs its app brought to the front."""
    window = _own(hwnd)
    if window is not None:
        window.makeKeyAndOrderFront_(None)
        if not _has_keyboard(window):
            _app().activateIgnoringOtherApps_(True)
            window.makeKeyAndOrderFront_(None)
        return _has_keyboard(window)
    other = _other(hwnd)
    if other is None:
        return False
    pid = int(other[Quartz.kCGWindowOwnerPID])
    if pid == _front_pid():
        return True  # it never stopped being in front, and has the keyboard once our panel goes
    app = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
    if app is None:
        return False
    # macOS lets the app in front choose who comes next, and right now that is tandem.
    _app().yieldActivationToApplication_(app)
    return bool(app.activateFromApplication_options_(
        AppKit.NSRunningApplication.currentApplication(), 0))


# --------------------------------------------------------------------------- monitors


def _height(screens: Sequence[Any]) -> float:
    """AppKit counts upwards from the bottom of the main screen, which comes first."""
    return float(screens[0].frame().size.height)


def _flip(area: Any, height: float) -> Rect:
    x, y = area.origin.x, area.origin.y
    return (round(x), round(height - y - area.size.height),
            round(x + area.size.width), round(height - y))


def enum_monitors() -> list[NativeMonitor]:
    if not _cocoa():
        return []
    screens = AppKit.NSScreen.screens()
    return [NativeMonitor(device=str(s.deviceDescription()["NSScreenNumber"]),
                          rect=_flip(s.frame(), _height(screens)),
                          work=_flip(s.visibleFrame(), _height(screens)),
                          is_primary=i == 0) for i, s in enumerate(screens)]


def monitor_of_window(hwnd: int) -> NativeMonitor | None:
    """The monitor that shows most of ``hwnd``."""
    r = window_rect(hwnd)
    if r is None:
        return None

    def shared(m: NativeMonitor) -> int:
        return (max(0, min(r[2], m.rect[2]) - max(r[0], m.rect[0]))
                * max(0, min(r[3], m.rect[3]) - max(r[1], m.rect[1])))

    best = max(enum_monitors(), key=shared, default=None)
    if best is None or not shared(best):
        return monitor_at(((r[0] + r[2]) // 2, (r[1] + r[3]) // 2))
    return best


def monitor_at(p: tuple[int, int]) -> NativeMonitor | None:
    """The monitor ``p`` is on, else the nearest one."""

    def away(m: NativeMonitor) -> float:
        return math.hypot(max(m.rect[0] - p[0], 0, p[0] - (m.rect[2] - 1)),
                          max(m.rect[1] - p[1], 0, p[1] - (m.rect[3] - 1)))

    return min(enum_monitors(), key=away, default=None)


def cursor_pos() -> tuple[int, int] | None:
    if not _cocoa():
        return None
    at = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
    return (math.floor(at.x), math.floor(at.y))


# --------------------------------------------------------------------------- settings


def client_area_animation() -> bool:
    """False with "Reduce motion" on (System Settings > Accessibility > Display)."""
    return (not _cocoa()
            or not AppKit.NSWorkspace.sharedWorkspace().accessibilityDisplayShouldReduceMotion())
