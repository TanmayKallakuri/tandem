"""Screen capture on a Mac: `capture.MssScreen` with ScreenCaptureKit behind it.

Monitors are measured in points, pictures in pixels (twice as many on a Retina display), so
frames carry their own ``full_size``. Settling and waiting look at small pictures, which macOS
scales down before they reach us; the full one is only taken for a frame Claude gets to see.
"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import objc
import Quartz
import ScreenCaptureKit
from PIL import Image

from tandem.capture import MssScreen, _Grab, signature_of
from tandem.contracts import Frame, MonitorInfo, Rect

from . import permissions

log = logging.getLogger(__name__)

_TIMEOUT_S = 5.0  # for one answer from macOS; a picture normally takes well under 0.1 s
_MAX_DISPLAYS = 32
# Long edge of the pictures that are only compared: still four of its pixels for each cell
# of the change-detection map.
_GLANCE_EDGE = 1280
_FRONT_MIN = 40  # points; smaller "windows" are helpers nobody sees
_ALPHA_FIRST = (Quartz.kCGImageAlphaPremultipliedFirst, Quartz.kCGImageAlphaFirst,
                Quartz.kCGImageAlphaNoneSkipFirst)


class ScreenError(RuntimeError):
    """macOS gave no picture of the screen."""


class ScreenNotAllowed(ScreenError):
    def __init__(self) -> None:
        switch = permissions.pane_name(permissions.Permission.SCREEN)
        super().__init__("tandem isn't allowed to see the screen yet. Open Setup from tandem's "
                         f"menu bar icon and allow {switch}.")


class ScreenTimeout(ScreenError):
    def __init__(self) -> None:
        super().__init__(f"macOS gave no picture of the screen within {_TIMEOUT_S:.0f} seconds.")


# --------------------------------------------------------------------------- displays, windows


@dataclass(frozen=True)
class _Display:
    id: int  # CGDirectDisplayID
    info: MonitorInfo  # in points
    pixels: tuple[int, int]


def _displays() -> list[_Display]:
    """The main one first. Also those that sleep, which the list of active displays leaves out."""
    error, ids, count = Quartz.CGGetOnlineDisplayList(_MAX_DISPLAYS, None, None)
    if error:
        raise ScreenError(f"macOS didn't list the displays (error {error}).")
    main = Quartz.CGMainDisplayID()
    found: list[_Display] = []
    for display in sorted(ids[:count], key=lambda d: d != main):
        if Quartz.CGDisplayMirrorsDisplay(display) != Quartz.kCGNullDirectDisplay:
            continue  # shows the same as one that is in the list already
        area = Quartz.CGDisplayBounds(display)
        width, height = round(area.size.width), round(area.size.height)
        if not (width and height):
            continue  # connected, but not part of the desktop
        mode = Quartz.CGDisplayCopyDisplayMode(display)
        points = Quartz.CGDisplayModeGetWidth(mode) if mode is not None else 0
        scale = Quartz.CGDisplayModeGetPixelWidth(mode) / points if points else 1.0
        info = MonitorInfo(len(found) + 1, round(area.origin.x), round(area.origin.y),
                           width, height, display == main)
        found.append(_Display(display, info, (round(width * scale), round(height * scale))))
    return found


def _windows_on_screen() -> list[Any]:
    """Front to back. Needs no permission as long as nobody asks for window titles."""
    options = Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements
    return Quartz.CGWindowListCopyWindowInfo(options, Quartz.kCGNullWindowID) or []


def _own_windows() -> frozenset[int]:
    me = os.getpid()
    return frozenset(int(w[Quartz.kCGWindowNumber]) for w in _windows_on_screen()
                     if w.get(Quartz.kCGWindowOwnerPID) == me)


def front_rect() -> Rect | None:
    """Where the window in front is, in points: the topmost ordinary one that isn't ours."""
    me = os.getpid()
    with objc.autorelease_pool():
        for window in _windows_on_screen():
            if (window.get(Quartz.kCGWindowLayer) != 0
                    or window.get(Quartz.kCGWindowOwnerPID) == me
                    or window.get(Quartz.kCGWindowAlpha, 1) == 0):
                continue
            area = window.get(Quartz.kCGWindowBounds)
            if area is None or min(area["Width"], area["Height"]) < _FRONT_MIN:
                continue
            left, top = round(area["X"]), round(area["Y"])
            return (left, top, left + round(area["Width"]), top + round(area["Height"]))
    return None


# --------------------------------------------------------------------------- ScreenCaptureKit


def _answer(ask: Callable[[Callable[[Any, Any], None]], None]) -> Any:
    """Start a call that answers through a completion handler, and wait for the answer.
    The handler runs on a thread of the system's own, so any thread may wait here."""
    came = threading.Event()
    got: list[Any] = []

    def done(result: Any, error: Any) -> None:
        got.extend((result, error))
        came.set()

    ask(done)
    if not came.wait(_TIMEOUT_S):
        raise ScreenTimeout
    result, error = got
    if error is not None:
        if error.code() == ScreenCaptureKit.SCStreamErrorUserDeclined:
            raise ScreenNotAllowed
        raise ScreenError(f"macOS gave no picture of the screen: {error.localizedDescription()}")
    if result is None:
        raise ScreenError("macOS gave no picture of the screen.")
    return result


def _to_pil(image: Any) -> Image.Image:
    """The pixels of a CGImage as RGB."""
    info = Quartz.CGImageGetBitmapInfo(image)
    plain = (Quartz.CGImageGetBitsPerPixel(image) == 32
             and Quartz.CGImageGetBitsPerComponent(image) == 8
             and info & Quartz.kCGBitmapByteOrderMask == Quartz.kCGBitmapByteOrder32Little
             and info & Quartz.kCGBitmapAlphaInfoMask in _ALPHA_FIRST)
    if not plain:
        image = _redrawn(image)
    size = (Quartz.CGImageGetWidth(image), Quartz.CGImageGetHeight(image))
    data = Quartz.CGDataProviderCopyData(Quartz.CGImageGetDataProvider(image))
    if data is None:
        raise ScreenError("macOS gave an empty picture of the screen.")
    return Image.frombytes("RGB", size, data.bytes(), "raw", "BGRX",
                           Quartz.CGImageGetBytesPerRow(image))


def _redrawn(image: Any) -> Any:
    """The same picture with 8-bit BGRX pixels, whatever it had."""
    width, height = Quartz.CGImageGetWidth(image), Quartz.CGImageGetHeight(image)
    canvas = Quartz.CGBitmapContextCreate(
        None, width, height, 8, 0, Quartz.CGColorSpaceCreateWithName(Quartz.kCGColorSpaceSRGB),
        Quartz.kCGBitmapByteOrder32Little | Quartz.kCGImageAlphaNoneSkipFirst)
    if canvas is None:
        raise ScreenError("macOS gave a picture of the screen that tandem can't read.")
    Quartz.CGContextDrawImage(canvas, Quartz.CGRectMake(0, 0, width, height), image)
    return Quartz.CGBitmapContextCreateImage(canvas)


@dataclass(frozen=True)
class _Filter:
    """What to capture: one display without tandem."""

    what: Any  # SCContentFilter
    # Our windows it leaves out one by one. None: it leaves out tandem as a whole, and then
    # macOS does so for windows that open later too.
    windows: frozenset[int] | None

    def current(self) -> bool:
        return self.windows is None or self.windows == _own_windows()


class _Camera:
    """Pictures of a display without tandem's own windows and without the mouse pointer.
    Any thread. Asking what there is to capture is slow, so the filters are kept."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._filters: dict[_Display, _Filter] = {}  # a display that changed is a new key

    def shoot(self, display: _Display, size: tuple[int, int]) -> Image.Image:
        # Worker threads have no autorelease pool of their own: without one, pictures pile up.
        with objc.autorelease_pool():
            try:
                return self._shoot(display, size)
            except (ScreenNotAllowed, ScreenTimeout):
                self._forget()
                raise
            except ScreenError as exc:
                log.info("capture failed (%s); trying again with a new filter", exc)
                self._forget()
                return self._shoot(display, size)

    def _shoot(self, display: _Display, size: tuple[int, int]) -> Image.Image:
        settings = ScreenCaptureKit.SCStreamConfiguration.alloc().init()
        settings.setWidth_(size[0])
        settings.setHeight_(size[1])
        settings.setShowsCursor_(False)
        settings.setPixelFormat_(Quartz.kCVPixelFormatType_32BGRA)
        settings.setColorSpaceName_(Quartz.kCGColorSpaceSRGB)
        what = self._filter(display)
        manager = ScreenCaptureKit.SCScreenshotManager
        return _to_pil(_answer(
            lambda done: manager.captureImageWithFilter_configuration_completionHandler_(
                what, settings, done)))

    def _forget(self) -> None:
        with self._lock:
            self._filters.clear()

    def _filter(self, display: _Display) -> Any:
        with self._lock:
            kept = self._filters.get(display)
            if kept is None or not kept.current():
                kept = self._filters[display] = self._new_filter(display)
            return kept.what

    def _new_filter(self, display: _Display) -> _Filter:
        if not Quartz.CGPreflightScreenCaptureAccess():  # asking below would show a prompt
            raise ScreenNotAllowed
        ours = _own_windows()  # before asking: one that opens meanwhile makes this out of date
        content = _answer(
            lambda done: ScreenCaptureKit.SCShareableContent
            .getShareableContentExcludingDesktopWindows_onScreenWindowsOnly_completionHandler_(
                False, False, done))
        screen = next((d for d in content.displays() if d.displayID() == display.id), None)
        if screen is None:
            raise ScreenError(f"macOS doesn't offer display {display.info.index} for capture.")
        me = os.getpid()
        tandem = [a for a in content.applications() if a.processID() == me]
        blank = ScreenCaptureKit.SCContentFilter.alloc()
        if tandem:
            return _Filter(blank.initWithDisplay_excludingApplications_exceptingWindows_(
                screen, tandem, []), None)
        # tandem is only listed while it has a window
        windows = [w for w in content.windows() if w.windowID() in ours]
        return _Filter(blank.initWithDisplay_excludingWindows_(screen, windows), ours)


# --------------------------------------------------------------------------- MacScreen


class MacScreen(MssScreen):
    """``ScreenSource`` backed by ScreenCaptureKit."""

    def __init__(self, *, max_edge: int = 1280, jpeg_quality: int = 70) -> None:
        super().__init__(max_edge=max_edge, jpeg_quality=jpeg_quality, grab=self._glance,
                         monitors=self._list_monitors, foreground_rect=front_rect)
        self._backend = "screencapturekit"
        self._camera = _Camera()
        self._ids: dict[MonitorInfo, int] = {}  # which display we meant by each we handed out

    def _list_monitors(self) -> list[MonitorInfo]:
        displays = _displays()
        self._ids.update({d.info: d.id for d in displays})
        return [d.info for d in displays]

    def _now(self, mon: MonitorInfo) -> _Display:
        """The display that ``mon`` described, as it is now: it may have moved or changed size.
        The main one if it was unplugged."""
        wanted = self._ids.get(mon)
        displays = _displays()
        if not displays:
            raise ScreenError("No screen is on.")
        display = (next((d for d in displays if d.id == wanted), None)
                   or next((d for d in displays if d.info == mon), None)
                   or next((d for d in displays if d.info.is_primary), displays[0]))
        self._ids[display.info] = display.id
        return display

    def _glance(self, mon: MonitorInfo) -> Image.Image:
        """A small picture: for comparing, and for thumbnails of the other displays."""
        display = self._now(mon)
        width, height = display.pixels
        k = min(1.0, _GLANCE_EDGE / max(width, height))
        return self._camera.shoot(display, (max(1, round(width * k)), max(1, round(height * k))))

    def _build_frame(self, g: _Grab, mon: MonitorInfo) -> Frame:
        """The frame for a glance. It keeps the glance's signature, so that signatures always
        compare pictures that were scaled down the same way."""
        display = self._now(mon)
        full = g.img if g.img.size == display.pixels else self._camera.shoot(display,
                                                                             display.pixels)
        signature = g.sig if g.sig is not None else signature_of(g.img)
        return super()._build_frame(_Grab(full, sig=signature), display.info)
