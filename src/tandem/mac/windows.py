"""Other apps' windows: list them, bring one forward, minimize, enlarge or close it.

* The window server (CGWindowList) knows every window with its number and order, and needs no
  permission for that. Titles need Screen Recording.
* Only Accessibility can touch a window. ``_ax_window`` finds the one that belongs to a number;
  without the permission nothing is touched and the functions say False.
* An app may only ask to come forward (macOS 14), so :func:`activate` has several ways and checks.

Blocking: call from a worker thread. NSWorkspace learns which app is in front from the main run
loop, so that one has to turn meanwhile.
"""

from __future__ import annotations

import ctypes
import functools
import logging
import os
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

import objc
from AppKit import (
    NSApplicationActivationPolicyProhibited,
    NSApplicationActivationPolicyRegular,
    NSRunningApplication,
    NSWorkspace,
)
from ApplicationServices import (
    AXUIElementCopyAttributeValue,
    AXUIElementCreateApplication,
    AXUIElementPerformAction,
    AXUIElementSetAttributeValue,
    AXUIElementSetMessagingTimeout,
    AXValueCreate,
    AXValueGetValue,
    kAXCloseButtonAttribute,
    kAXEnabledAttribute,
    kAXErrorCannotComplete,
    kAXErrorNoValue,
    kAXErrorSuccess,
    kAXFocusedWindowAttribute,
    kAXFrontmostAttribute,
    kAXMainAttribute,
    kAXMainWindowAttribute,
    kAXMinimizeButtonAttribute,
    kAXMinimizedAttribute,
    kAXPositionAttribute,
    kAXPressAction,
    kAXRaiseAction,
    kAXSizeAttribute,
    kAXTitleAttribute,
    kAXValueCGPointType,
    kAXValueCGSizeType,
    kAXWindowsAttribute,
    kAXZoomButtonAttribute,
)
from Quartz import (
    CGRectMakeWithDictionaryRepresentation,
    CGWindowListCopyWindowInfo,
    CGWindowListCreateDescriptionFromArray,
    kCGNullWindowID,
    kCGWindowAlpha,
    kCGWindowBounds,
    kCGWindowLayer,
    kCGWindowListExcludeDesktopElements,
    kCGWindowListOptionAll,
    kCGWindowListOptionOnScreenOnly,
    kCGWindowName,
    kCGWindowNumber,
    kCGWindowOwnerName,
    kCGWindowOwnerPID,
)

from .apps import open_bundle, process_of_running, visible

log = logging.getLogger(__name__)

# Not in Apple's headers, but in every window.
_FULL_SCREEN = "AXFullScreen"
_ZOOM = "AXZoomWindow"  # the green button's other action: never full screen
_ENHANCED = "AXEnhancedUserInterface"  # makes an app animate its windows into place

_CALL_S = 0.4  # how long an app may take to answer one question
_ANSWER_S = 2.5  # an app that has just started doesn't answer at first
_SHOW_WAIT_S = 1.5  # how long minimizing, with its animation, may take
_RESIZE_WAIT_S = 0.5
_SLIDE_S = 1.5  # macOS sliding over to another Space
_SMALLEST = (100, 50)  # what is smaller and off screen is some app's helper window
_CLOSE_PX = 2  # two frames of the same window
_FILL_PX = 40  # terminals grow by whole lines

Box = tuple[float, float, float, float]  # x, y, width, height in points


@dataclass(frozen=True)
class WindowInfo:
    hwnd: int  # CGWindowID
    title: str
    pid: int
    process: str  # the .app's file name, lowercase, without ".app"; "" when unreadable
    aumid: str | None  # Windows only
    minimized: bool
    elevated: bool  # Windows only
    app: str = ""  # what people see: the app's name in their language


@dataclass(frozen=True)
class _Seen:
    """A window as the window server describes it."""

    id: int
    pid: int
    owner: str
    title: str
    box: Box


def _pooled[**P, R](fn: Callable[P, R]) -> Callable[P, R]:
    """Frees Apple's objects at once: a worker thread would keep them for good."""
    @functools.wraps(fn)
    def run(*args: P.args, **kwargs: P.kwargs) -> R:
        with objc.autorelease_pool():
            return fn(*args, **kwargs)
    return run


# ------------------------------------------------------------------------- window server


def _read(row: Any) -> _Seen:
    ok, rect = CGRectMakeWithDictionaryRepresentation(row.get(kCGWindowBounds) or {}, None)
    box = (rect.origin.x, rect.origin.y, rect.size.width, rect.size.height) if ok else (0,) * 4
    return _Seen(int(row[kCGWindowNumber]), int(row[kCGWindowOwnerPID]),
                 visible(str(row.get(kCGWindowOwnerName) or "")),
                 str(row.get(kCGWindowName) or ""), box)


def _server_windows(option: int) -> Iterator[_Seen]:
    """Ordinary windows: no menus, Dock, desktop or overlays."""
    rows = CGWindowListCopyWindowInfo(
        option | kCGWindowListExcludeDesktopElements, kCGNullWindowID)
    for row in rows or ():
        if row.get(kCGWindowLayer, 0) == 0 and row.get(kCGWindowAlpha, 1) > 0:
            yield _read(row)


def _on_screen() -> list[_Seen]:
    """What can be seen now, topmost first."""
    return list(_server_windows(kCGWindowListOptionOnScreenOnly))


def _describe(hwnd: int) -> _Seen | None:
    if not 0 < hwnd < 2**32:
        return None
    rows = CGWindowListCreateDescriptionFromArray((hwnd,))
    return _read(rows[0]) if rows else None


# ------------------------------------------------------------------------- accessibility


def _get(element: Any, attribute: str) -> Any:
    err, value = AXUIElementCopyAttributeValue(element, attribute, None)
    return value if err == kAXErrorSuccess else None


def _ax_app(pid: int) -> Any:
    app = AXUIElementCreateApplication(pid)
    AXUIElementSetMessagingTimeout(app, _CALL_S)
    return app


def _ax_windows(pid: int) -> list[Any] | None:
    """The app's windows on this Space, minimized ones too; None if it doesn't answer."""
    err, found = AXUIElementCopyAttributeValue(_ax_app(pid), kAXWindowsAttribute, None)
    if err == kAXErrorCannotComplete:
        return None
    windows = list(found or ()) if err == kAXErrorSuccess else []
    for window in windows:
        AXUIElementSetMessagingTimeout(window, _CALL_S)
    return windows


@functools.cache
def _number_function() -> Any | None:
    """Not a documented function, so everything here also works without it."""
    try:
        fn = ctypes.CDLL("/System/Library/Frameworks/ApplicationServices.framework/"
                         "ApplicationServices")._AXUIElementGetWindow
    except (OSError, AttributeError):
        return None
    fn.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    fn.restype = ctypes.c_int32
    return fn


def _number(element: Any) -> int:
    """The window server's number for a window of Accessibility's, 0 if unknown."""
    fn = _number_function()
    if fn is None:
        return 0
    number = ctypes.c_uint32(0)
    err = fn(objc.pyobjc_id(element), ctypes.byref(number))
    return number.value if err == kAXErrorSuccess else 0


def _box(element: Any) -> Box | None:
    position, size = _get(element, kAXPositionAttribute), _get(element, kAXSizeAttribute)
    if position is None or size is None:
        return None
    at_ok, at = AXValueGetValue(position, kAXValueCGPointType, None)
    size_ok, extent = AXValueGetValue(size, kAXValueCGSizeType, None)
    return (at.x, at.y, extent.width, extent.height) if at_ok and size_ok else None


def _near(a: Box | None, b: Box, px: float) -> bool:
    return a is not None and all(abs(p - q) <= px for p, q in zip(a, b, strict=True))


def _match(w: _Seen, elements: list[Any]) -> Any | None:
    """Accessibility's window for the window server's: by number, else by place and title."""
    numbers = [_number(e) for e in elements]
    if any(numbers):
        return next((e for e, n in zip(elements, numbers, strict=True) if n == w.id), None)
    there = [e for e in elements if _near(_box(e), w.box, _CLOSE_PX)]
    named = [e for e in there or elements if w.title and _get(e, kAXTitleAttribute) == w.title]
    if there and named:
        return named[0]  # two alike lie on top of each other: the upper one
    sure = there or named
    return sure[0] if len(sure) == 1 else None


def _ax_window(w: _Seen) -> Any | None:
    deadline = time.monotonic() + _ANSWER_S
    while (elements := _ax_windows(w.pid)) is None:
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.1)
    return _match(w, elements)


def _wait(reached: Callable[[], object], timeout_s: float) -> bool:
    deadline = time.monotonic() + timeout_s
    while not reached():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.02)
    return True


# --------------------------------------------------------------------------- enumeration


def _app(pid: int) -> Any | None:
    return NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)


def _is_minimized(element: Any) -> bool:
    return bool(_get(element, kAXMinimizedAttribute))


class _Lister:
    """Asks each app only once, and only when there is something to ask."""

    def __init__(self) -> None:
        self._apps: dict[int, Any | None] = {}
        self._elements: dict[int, list[Any]] = {}

    def policy(self, w: _Seen) -> int | None:
        app = self._running(w.pid)
        return None if app is None else app.activationPolicy()

    def _running(self, pid: int) -> Any | None:
        if pid not in self._apps:
            self._apps[pid] = _app(pid)
        return self._apps[pid]

    def element(self, w: _Seen) -> Any | None:
        if w.pid not in self._elements:
            self._elements[w.pid] = _ax_windows(w.pid) or []
        return _match(w, self._elements[w.pid])

    def info(self, w: _Seen, title: str, *, minimized: bool = False) -> WindowInfo:
        app = self._running(w.pid)
        name = visible(str(app.localizedName() or "")) if app is not None else ""
        process = process_of_running(app) if app is not None else ""
        return WindowInfo(w.id, title, w.pid, process or w.owner.lower(), None, minimized, False,
                          name or w.owner)


@_pooled
def list_windows(*, include_own: bool = False) -> list[WindowInfo]:
    """The windows people would count, topmost first, then minimized and hidden ones, then
    those of apps that are only on another Space."""
    own = 0 if include_own else os.getpid()
    ask = _Lister()
    visible_now = _on_screen()
    out: list[WindowInfo] = []
    for w in visible_now:
        if w.pid == own or ask.policy(w) == NSApplicationActivationPolicyProhibited:
            continue
        title = w.title
        if not title:  # a tooltip, a window without a title, or no Screen Recording
            element = ask.element(w)
            if element is None:
                continue
            title = str(_get(element, kAXTitleAttribute) or "") or w.owner
        out.append(ask.info(w, title))

    shown = {w.id for w in visible_now}
    here = {w.pid for w in out}
    elsewhere: list[WindowInfo] = []
    for w in _server_windows(kCGWindowListOptionAll):
        if (w.id in shown or w.pid == own or w.box[2] < _SMALLEST[0] or w.box[3] < _SMALLEST[1]
                or ask.policy(w) != NSApplicationActivationPolicyRegular):
            continue
        element = ask.element(w)
        if element is not None:
            title = w.title or str(_get(element, kAXTitleAttribute) or "") or w.owner
            out.append(ask.info(w, title, minimized=_is_minimized(element)))
        elif w.title and w.pid not in here:  # otherwise a tab, or one its app keeps for later
            elsewhere.append(ask.info(w, w.title))
    return out + elsewhere


def _front_pid() -> int:
    app = NSWorkspace.sharedWorkspace().frontmostApplication()
    return int(app.processIdentifier()) if app is not None else 0


def _top_of(pid: int) -> int:
    return next((w.id for w in _on_screen() if w.pid == pid), 0)


def _focused(pid: int) -> int:
    """The window of this app that has the keyboard, 0 if none has."""
    app, answered = _ax_app(pid), False
    for attribute in (kAXFocusedWindowAttribute, kAXMainWindowAttribute):
        err, element = AXUIElementCopyAttributeValue(app, attribute, None)
        if err == kAXErrorSuccess and element is not None:
            return _number(element) or next(
                (w.id for w in _on_screen() if w.pid == pid and _match(w, [element])), 0)
        answered = answered or err in (kAXErrorSuccess, kAXErrorNoValue)
    return 0 if answered else _top_of(pid)


@_pooled
def foreground_hwnd() -> int:
    pid = _front_pid()
    return _focused(pid) if pid else 0


@_pooled
def window_pid(hwnd: int) -> int:
    w = _describe(hwnd)
    return w.pid if w else 0


@_pooled
def exists(hwnd: int) -> bool:
    return _describe(hwnd) is not None


# ---------------------------------------------------------------------------- activation


def _in_front(w: _Seen, element: Any | None) -> bool:
    """Its app is in front, and it is the app's topmost or main window (a sheet or a panel of
    its own may have the keyboard). An app also says that of a window on another Space."""
    if _front_pid() != w.pid:
        return False
    shown = [seen.id for seen in _on_screen() if seen.pid == w.pid]
    return w.id in shown and (
        shown[0] == w.id
        or (element is not None and bool(_get(element, kAXMainAttribute)))
        or _focused(w.pid) == w.id)


def _restore(element: Any) -> bool:
    AXUIElementSetAttributeValue(element, kAXMinimizedAttribute, False)
    return _wait(lambda: not _is_minimized(element), _SHOW_WAIT_S)


def _make_frontmost(app: Any) -> None:
    AXUIElementSetAttributeValue(
        _ax_app(app.processIdentifier()), kAXFrontmostAttribute, True)


def _ask(app: Any) -> None:
    """Needs no permission, but macOS mostly listens only while tandem itself is in front."""
    app.activateWithOptions_(0)


def _open_again(app: Any) -> None:
    url = app.bundleURL()
    if url is not None:
        open_bundle(str(url.path()))


@_pooled
def activate(hwnd: int) -> bool:
    """Bring this window and its app to the front, out of the Dock or from another Space if it
    has to be. True once confirmed. Blocking: some seconds if its app doesn't answer."""
    w = _describe(hwnd)
    app = _app(w.pid) if w else None
    if w is None or app is None:
        return False
    element = _ax_window(w)
    if element is not None and _is_minimized(element) and not _restore(element):
        return False
    if app.isHidden():
        app.unhide()
        _wait(lambda: not app.isHidden(), _SHOW_WAIT_S)  # until then it may miss what follows
    here = any(seen.id == hwnd for seen in _on_screen())
    for bring, wait_s in ((_make_frontmost, 0.5 if here else _SLIDE_S), (_ask, 0.3),
                          (_make_frontmost, 0.5), (_open_again, 1.2)):
        if element is not None:
            AXUIElementPerformAction(element, kAXRaiseAction)
        bring(app)
        if _wait(functools.partial(_in_front, w, element), wait_s):
            log.debug("activate %s: %s", hwnd, bring.__name__)
            return True
        element = element or _match(w, _ax_windows(w.pid) or [])  # now on its Space
    if _in_front(w, element):
        return True
    log.debug("activate %s: all methods failed", hwnd)
    return False


# --------------------------------------------------------------- minimize, maximize, close


def _press(element: Any, button: str, action: str = kAXPressAction) -> int | None:
    """What came of pressing a window's button; None if it has none that works."""
    found = _get(element, button)
    if found is None or _get(found, kAXEnabledAttribute) is False:
        return None
    return int(AXUIElementPerformAction(found, action))


@_pooled
def minimize(hwnd: int) -> bool:
    """True once its app has agreed; the animation gets a moment, and the app may be silent
    during it. A full-screen window has no place in the Dock."""
    w = _describe(hwnd)
    element = _ax_window(w) if w else None
    if element is None or _get(element, _FULL_SCREEN):
        return False
    agreed = (kAXErrorSuccess, kAXErrorCannotComplete)
    if (AXUIElementSetAttributeValue(element, kAXMinimizedAttribute, True) not in agreed
            and _press(element, kAXMinimizeButtonAttribute) not in agreed):
        return False
    _wait(lambda: _is_minimized(element), _SHOW_WAIT_S)
    return True


def _screen(box: Box, *, whole: bool = False) -> Box | None:
    """The screen the window is on, without the menu bar and the Dock or as a ``whole``."""
    from .native import monitor_at

    x, y, width, height = box
    monitor = monitor_at((round(x + width / 2), round(y + height / 2)))
    if monitor is None:
        return None
    x0, y0, x1, y1 = monitor.rect if whole else monitor.work
    return (x0, y0, x1 - x0, y1 - y0)


def _place(pid: int, element: Any, box: Box) -> None:
    app = _ax_app(pid)
    animated = _get(app, _ENHANCED)
    if animated:
        AXUIElementSetAttributeValue(app, _ENHANCED, False)
    try:
        AXUIElementSetAttributeValue(element, kAXPositionAttribute,
                                     AXValueCreate(kAXValueCGPointType, box[:2]))
        AXUIElementSetAttributeValue(element, kAXSizeAttribute,
                                     AXValueCreate(kAXValueCGSizeType, box[2:]))
    finally:
        if animated:
            AXUIElementSetAttributeValue(app, _ENHANCED, True)


def _enlarge(pid: int, element: Any) -> bool:
    """Fill the screen, or get as near as the app allows. If it allows nothing, the window is
    back where it was."""
    before = _box(element)
    area = _screen(before) if before else None
    if before is None or area is None:
        return False
    if _near(before, area, _CLOSE_PX):
        return True

    def filled() -> bool:  # a window that reached behind the Dock gets smaller
        now = _box(element)
        return now is not None and (_near(now, area, _FILL_PX)
                                    or now[2] * now[3] > before[2] * before[3])

    _place(pid, element, area)
    if _wait(filled, _RESIZE_WAIT_S) or (
            _press(element, kAXZoomButtonAttribute, _ZOOM) == kAXErrorSuccess
            and _wait(filled, _RESIZE_WAIT_S)):
        return True
    _place(pid, element, before)
    return False


def _in_full_screen(w: _Seen, element: Any | None) -> bool:
    """Its size says so too: Accessibility may not list the window while macOS moves it."""
    if element is not None and _get(element, _FULL_SCREEN):
        return True
    whole = _screen(w.box, whole=True)
    return whole is not None and _near(w.box, whole, _CLOSE_PX)


@_pooled
def maximize(hwnd: int) -> bool:
    """Fill the screen the window is on, beside menu bar and Dock, and bring it forward. Never
    macOS's full-screen mode; a window that is in it already stays there."""
    w = _describe(hwnd)
    if w is None:
        return False
    element = _ax_window(w)
    if element is not None and _is_minimized(element) and not _restore(element):
        return False
    if not _in_full_screen(w, element) and (
            element is None or not _enlarge(w.pid, element)):
        return False
    activate(hwnd)
    return True


@_pooled
def close(hwnd: int) -> bool:
    """Press the window's red button, so unsaved work still prompts. The app stays open.

    Returns True once it is pressed; does not wait for the window to go away. Refuses vanished
    windows and our own.
    """
    w = _describe(hwnd)
    if w is None or w.pid == os.getpid():
        return False
    element = _ax_window(w)
    # An app that asks "Save?" in a dialog doesn't answer before that is gone.
    return element is not None and _press(element, kAXCloseButtonAttribute) in (
        kAXErrorSuccess, kAXErrorCannotComplete)
