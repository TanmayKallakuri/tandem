"""`tandem.mac.screen` against a pretend Mac: displays, windows and ScreenCaptureKit."""

from __future__ import annotations

import io
import os
import platform
import threading
from contextlib import nullcontext
from dataclasses import dataclass, field
from types import SimpleNamespace as NS
from typing import Any

import pytest
from PIL import Image, ImageChops, ImageDraw

from tandem.contracts import MonitorInfo

from .mac_fakes import load

ME = os.getpid()
BGRX = 8192 | 6  # kCGBitmapByteOrder32Little | kCGImageAlphaNoneSkipFirst
RETINA = {"id": 7, "at": (0, 0), "points": (1512, 982), "scale": 2.0}
SECOND = {"id": 9, "at": (-1920, -200), "points": (1920, 1080), "scale": 1.0}


@dataclass
class CGImage:
    img: Image.Image
    info: int = BGRX
    padding: int = 64  # macOS pads rows


class Data:
    def __init__(self, raw: bytes) -> None:
        self.raw = raw

    def bytes(self) -> memoryview:
        return memoryview(self.raw)


class Error:
    def __init__(self, code: int, text: str = "went wrong") -> None:
        self._code, self._text = code, text

    def code(self) -> int:
        return self._code

    def localizedDescription(self) -> str:
        return self._text


@dataclass
class Filter:
    display: int
    apps: list[int] | None = None  # process ids
    windows: list[int] | None = None


@dataclass
class Mac:
    """What is on the pretend Mac, and what was asked of it."""

    displays: list[dict[str, Any]] = field(default_factory=lambda: [dict(RETINA), dict(SECOND)])
    windows: list[dict[str, Any]] = field(default_factory=list)
    listed: bool = True  # ScreenCaptureKit lists tandem among the applications
    allowed: bool = True
    answers: bool = True  # completion handlers are called
    info: int = BGRX
    errors: list[Error] = field(default_factory=list)  # for the next pictures
    contents: int = 0
    shots: list[tuple[Filter, Any]] = field(default_factory=list)
    redraws: int = 0

    def window(self, number: int, pid: int, rect: tuple[int, int, int, int] = (0, 0, 500, 400),
               *, layer: int = 0, alpha: float = 1.0) -> None:
        self.windows.append({"number": number, "pid": pid, "layer": layer, "alpha": alpha,
                             "bounds": dict(zip(("X", "Y", "Width", "Height"), rect,
                                                strict=True))})

    def by_id(self, display: int) -> dict[str, Any]:
        return next(d for d in self.displays if d["id"] == display)

    def paint(self, display: int, size: tuple[int, int]) -> Image.Image:
        """The display's own colour with a red square in its middle."""
        img = Image.new("RGB", size, (display * 10, 60, 120))
        w, h = size
        ImageDraw.Draw(img).rectangle((w * 0.45, h * 0.45, w * 0.55, h * 0.55), (250, 0, 0))
        return img

    # ---- frameworks

    def answer(self, done: Any, *result: Any) -> None:
        if self.answers:
            threading.Thread(target=done, args=result).start()

    def quartz(self) -> NS:
        def mode(display: int) -> dict[str, Any]:
            return self.by_id(display)

        def bounds(display: int) -> NS:
            d = self.by_id(display)
            return NS(origin=NS(x=float(d["at"][0]), y=float(d["at"][1])),
                      size=NS(width=float(d["points"][0]), height=float(d["points"][1])))

        def listed(displays: Any) -> tuple[int, tuple[int, ...], int]:
            ids = tuple(d["id"] for d in displays)
            return 0, ids, len(ids)

        def raw(image: CGImage) -> Data:
            line = image.img.width * 4
            pixels = image.img.convert("RGB").tobytes("raw", "BGRX")
            return Data(b"".join(pixels[y * line:(y + 1) * line] + b"\x55" * image.padding
                                 for y in range(image.img.height)))

        def draw(canvas: CGImage, rect: Any, image: CGImage) -> None:
            self.redraws += 1
            canvas.img.paste(image.img)

        return NS(
            kCGImageAlphaPremultipliedFirst=2, kCGImageAlphaFirst=4, kCGImageAlphaNoneSkipFirst=6,
            kCGBitmapByteOrderMask=28672, kCGBitmapAlphaInfoMask=31,
            kCGBitmapByteOrder32Little=8192, kCVPixelFormatType_32BGRA=1111970369,
            kCGColorSpaceSRGB="kCGColorSpaceSRGB", kCGNullDirectDisplay=0, kCGNullWindowID=0,
            kCGWindowListOptionOnScreenOnly=1, kCGWindowListExcludeDesktopElements=16,
            kCGWindowNumber="number", kCGWindowOwnerPID="pid", kCGWindowLayer="layer",
            kCGWindowAlpha="alpha", kCGWindowBounds="bounds",
            CGPreflightScreenCaptureAccess=lambda: self.allowed,
            CGRequestScreenCaptureAccess=lambda: pytest.fail("asked for the permission"),
            CGGetActiveDisplayList=lambda most, a, b: listed(
                d for d in self.displays if not d.get("asleep")),
            CGGetOnlineDisplayList=lambda most, a, b: listed(self.displays),
            CGMainDisplayID=lambda: next((d["id"] for d in self.displays if d["at"] == (0, 0)), 0),
            CGDisplayMirrorsDisplay=lambda display: self.by_id(display).get("mirrors", 0),
            CGDisplayBounds=bounds,
            CGDisplayCopyDisplayMode=mode,
            CGDisplayModeGetWidth=lambda m: m["points"][0],
            CGDisplayModeGetPixelWidth=lambda m: round(m["points"][0] * m["scale"]),
            CGWindowListCopyWindowInfo=lambda options, window: list(self.windows) or None,
            CGImageGetWidth=lambda i: i.img.width,
            CGImageGetHeight=lambda i: i.img.height,
            CGImageGetBytesPerRow=lambda i: i.img.width * 4 + i.padding,
            CGImageGetBitsPerPixel=lambda i: 32,
            CGImageGetBitsPerComponent=lambda i: 8,
            CGImageGetBitmapInfo=lambda i: i.info,
            CGImageGetDataProvider=lambda i: i,
            CGDataProviderCopyData=raw,
            CGColorSpaceCreateWithName=lambda name: name,
            CGBitmapContextCreate=lambda data, w, h, bits, row, space, info:
                CGImage(Image.new("RGB", (w, h)), info),
            CGBitmapContextCreateImage=lambda canvas: canvas,
            CGContextDrawImage=draw,
            CGRectMake=lambda *rect: rect,
        )

    def kit(self) -> NS:
        mac = self

        class Settings:
            @classmethod
            def alloc(cls) -> Settings:
                return cls()

            def init(self) -> Settings:
                return self

            def __getattr__(self, name: str) -> Any:
                assert name.startswith("set") and name.endswith("_"), name
                return lambda value: self.__dict__.__setitem__(name[3:-1], value)

        class Filters:
            @classmethod
            def alloc(cls) -> Filters:
                return cls()

            def initWithDisplay_excludingApplications_exceptingWindows_(
                self, display: Any, apps: list[Any], windows: list[Any]
            ) -> Filter:
                assert windows == []
                return Filter(display.displayID(), apps=[a.processID() for a in apps])

            def initWithDisplay_excludingWindows_(self, display: Any, windows: Any) -> Filter:
                return Filter(display.displayID(), windows=[w.windowID() for w in windows])

        def content(no_desktop: bool, on_screen: bool, done: Any) -> None:
            mac.contents += 1
            pids = {w["pid"] for w in mac.windows}
            if not mac.listed:
                pids.discard(ME)
            mac.answer(done, NS(
                displays=lambda: [NS(displayID=lambda i=d["id"]: i) for d in mac.displays],
                applications=lambda: [NS(processID=lambda p=p: p) for p in sorted(pids)],
                windows=lambda: [NS(windowID=lambda n=w["number"]: n) for w in mac.windows],
            ), None)

        def picture(what: Filter, settings: Any, done: Any) -> None:
            mac.shots.append((what, settings))
            if mac.errors:
                mac.answer(done, None, mac.errors.pop(0))
                return
            img = mac.paint(what.display, (settings.Width, settings.Height))
            mac.answer(done, CGImage(img, mac.info), None)

        name = "getShareableContentExcludingDesktopWindows_onScreenWindowsOnly_completionHandler_"
        return NS(
            SCStreamErrorUserDeclined=-3801,
            SCStreamConfiguration=Settings,
            SCContentFilter=Filters,
            SCShareableContent=NS(**{name: content}),
            SCScreenshotManager=NS(
                captureImageWithFilter_configuration_completionHandler_=picture),
        )


@pytest.fixture
def mac() -> Mac:
    m = Mac()
    m.window(1, ME, layer=25)  # tandem's menu bar icon
    m.window(2, 4242)
    return m


@pytest.fixture
def screen(monkeypatch: pytest.MonkeyPatch, mac: Mac) -> Any:
    return load(monkeypatch, "screen", Quartz=mac.quartz(), ScreenCaptureKit=mac.kit(),
                objc=NS(autorelease_pool=nullcontext), AppKit=NS(NSWorkspace=None),
                Foundation=NS(NSURL=None, NSBundle=None),
                ApplicationServices=NS(AXIsProcessTrusted=None, AXIsProcessTrustedWithOptions=None,
                                       kAXTrustedCheckOptionPrompt=None))


def sizes(mac: Mac) -> list[tuple[int, int, int]]:
    return [(f.display, s.Width, s.Height) for f, s in mac.shots]


# --------------------------------------------------------------------------- monitors


def test_monitors_are_in_points(screen: Any) -> None:
    assert screen.MacScreen().monitors() == [
        MonitorInfo(1, 0, 0, 1512, 982, True), MonitorInfo(2, -1920, -200, 1920, 1080, False)]


def test_a_mirrored_display_is_not_a_second_one(screen: Any, mac: Mac) -> None:
    mac.displays.append({"id": 11, "at": (0, 0), "points": (1512, 982), "scale": 1.0,
                         "mirrors": 7})
    assert [m.index for m in screen.MacScreen().monitors()] == [1, 2]


def test_the_main_display_comes_first(screen: Any, mac: Mac) -> None:
    mac.displays.reverse()
    assert [(m.index, m.is_primary) for m in screen.MacScreen().monitors()] == [
        (1, True), (2, False)]


def test_a_display_outside_the_desktop_is_no_monitor(screen: Any, mac: Mac) -> None:
    mac.displays.append({"id": 12, "at": (0, 0), "points": (0, 0), "scale": 1.0})
    assert [m.index for m in screen.MacScreen().monitors()] == [1, 2]


def test_sleeping_displays_can_be_chosen_and_say_why_there_is_no_picture(
    screen: Any, mac: Mac
) -> None:
    for d in mac.displays:
        d["asleep"] = True
    scr = screen.MacScreen()
    assert len(scr.monitors()) == 2 and scr.select_monitor(0).is_primary
    mac.errors = [Error(-3815, "asleep"), Error(-3815, "asleep")]
    with pytest.raises(screen.ScreenError, match="asleep"):
        scr.capture()
    for d in mac.displays:
        d["asleep"] = False
    assert scr.capture().monitor.index == 1


def test_select_0_follows_the_window_in_front(screen: Any, mac: Mac) -> None:
    mac.windows.clear()
    mac.window(1, ME, (0, 0, 900, 700))  # tandem's own
    mac.window(2, 50, (0, 0, 1512, 30), layer=24)  # the menu bar
    mac.window(3, 51, (100, 100, 800, 600), alpha=0.0)
    mac.window(4, 52, (100, 100, 1, 1))
    mac.window(5, 53, (-1800, 0, 800, 600))
    mac.window(6, 54, (100, 100, 800, 600))
    assert screen.front_rect() == (-1800, 0, -1000, 600)
    assert screen.MacScreen().select_monitor(0).index == 2


def test_select_0_without_any_window_is_the_main_display(screen: Any, mac: Mac) -> None:
    mac.windows.clear()
    assert screen.front_rect() is None
    assert screen.MacScreen().select_monitor(0).is_primary
    with pytest.raises(ValueError):
        screen.MacScreen().select_monitor(3)


# --------------------------------------------------------------------------- pictures


def test_capture_is_retina_and_leaves_out_tandem_and_the_pointer(screen: Any, mac: Mac) -> None:
    f = screen.MacScreen().capture()
    assert sizes(mac) == [(7, 1280, 831), (7, 3024, 1964)]
    assert (f.width, f.height) == (1280, 831)
    assert f.full_size == (3024, 1964) and len(f.full_rgb) == 3024 * 1964 * 3
    assert f.monitor == MonitorInfo(1, 0, 0, 1512, 982, True)
    assert f.to_screen((640, 415)) == (756, 490)  # points, not pixels
    for what, settings in mac.shots:
        assert what.apps == [ME] and settings.ShowsCursor is False
        assert settings.ColorSpaceName == "kCGColorSpaceSRGB"
    assert Image.open(io.BytesIO(f.jpeg)).size == (1280, 831)
    middle = (982 * 3024 + 1512) * 3
    assert tuple(f.full_rgb[middle:middle + 3]) == (250, 0, 0)
    assert tuple(f.full_rgb[:3]) == (70, 60, 120)  # not blue and red swapped


def test_a_display_without_more_pixels_has_no_full_size(screen: Any, mac: Mac) -> None:
    mac.displays = [{"id": 7, "at": (0, 0), "points": (1024, 768), "scale": 1.0}]
    f = screen.MacScreen().capture()
    assert f.full_size is None and (f.width, f.height) == (1024, 768)
    assert len(mac.shots) == 1  # the small picture was the full one already


def test_zoom_uses_the_retina_pixels(screen: Any) -> None:
    scr = screen.MacScreen()
    f = scr.capture()
    out = Image.open(io.BytesIO(scr.zoom(f, (0, 0, f.width, f.height), max_edge=3024)))
    assert out.size == (3024, 1964)
    square = scr.zoom(f, (590, 380, 690, 450), max_edge=800)
    img = Image.open(io.BytesIO(square))
    assert img.size == (800, 558)
    red = img.getpixel((400, 279))
    assert red[0] > 230 and red[1] < 20


def test_other_pixel_formats_are_redrawn(screen: Any, mac: Mac) -> None:
    f = screen.MacScreen().capture()
    mac.info = 1  # kCGImageAlphaPremultipliedLast, byte order not given: RGBA
    g = screen.MacScreen().capture()
    assert mac.redraws == 2 and g.full_rgb == f.full_rgb


def test_thumbnail_of_another_display_is_cheap_and_changes_nothing(screen: Any, mac: Mac) -> None:
    scr = screen.MacScreen()
    scr.select_monitor(1)
    img = Image.open(io.BytesIO(scr.thumbnail(2, max_edge=384)))
    assert img.size == (384, 216) and img.getpixel((5, 5))[0] > 80  # display 9's colour
    assert sizes(mac) == [(9, 1280, 720)]
    assert scr.latest is None and scr.capture().monitor.index == 1


# --------------------------------------------------------------------------- polling


def test_settling_looks_at_small_pictures_and_asks_once_what_there_is(
    screen: Any, mac: Mac
) -> None:
    scr = screen.MacScreen()
    f, settled = scr.wait_settled(quiet_s=0.15, timeout_s=3.0)
    assert settled and f.full_size == (3024, 1964)
    assert [s[1] for s in sizes(mac)].count(3024) == 1 and sizes(mac)[-1][1] == 3024
    assert mac.contents == 1
    assert scr.difference(f.signature, scr.signature_now()) == 0.0
    assert mac.contents == 1 and sizes(mac)[-1] == (7, 1280, 831)


def test_settling_notices_changes(screen: Any, mac: Mac, monkeypatch: pytest.MonkeyPatch) -> None:
    busy = iter(range(1000))

    def moving(display: int, size: tuple[int, int]) -> Image.Image:
        return Image.new("RGB", size, (0, 0, 0) if next(busy) % 2 else (255, 255, 255))

    monkeypatch.setattr(mac, "paint", moving)
    _, settled = screen.MacScreen().wait_settled(quiet_s=0.2, timeout_s=0.5)
    assert not settled


# --------------------------------------------------------------------------- the filter


def test_windows_tandem_opens_later_need_no_new_filter(screen: Any, mac: Mac) -> None:
    scr = screen.MacScreen()
    scr.signature_now()
    mac.window(77, ME)
    scr.signature_now()
    assert mac.contents == 1 and mac.shots[-1][0].apps == [ME]


def test_windows_are_left_out_one_by_one_while_tandem_is_not_listed(
    screen: Any, mac: Mac
) -> None:
    mac.windows = [w for w in mac.windows if w["pid"] != ME]
    scr = screen.MacScreen()
    scr.signature_now()
    scr.signature_now()
    assert mac.contents == 1 and mac.shots[-1][0].windows == []
    mac.listed = False
    mac.window(77, ME)
    scr.signature_now()
    assert mac.contents == 2 and mac.shots[-1][0].windows == [77]
    mac.listed = True
    mac.window(78, ME)
    scr.signature_now()
    assert mac.contents == 3 and mac.shots[-1][0].apps == [ME]


# --------------------------------------------------------------------------- displays change


def test_a_display_that_changes_size_or_place_is_followed(screen: Any, mac: Mac) -> None:
    scr = screen.MacScreen()
    scr.select_monitor(2)
    scr.capture()
    mac.displays[1].update(at=(1512, 0), points=(2560, 1440))
    f = scr.capture()
    assert f.monitor == MonitorInfo(2, 1512, 0, 2560, 1440, False)
    assert f.full_size is None and f.to_screen((0, 0)) == (1512, 0)
    assert mac.shots[-1][0].display == 9 and mac.contents == 2


def test_unplugging_the_display_falls_back_to_the_main_one_and_back(
    screen: Any, mac: Mac
) -> None:
    scr = screen.MacScreen()
    scr.select_monitor(2)
    unplugged = mac.displays.pop()
    assert scr.capture().monitor.is_primary
    mac.displays.append({**unplugged, "id": 21})  # macOS may give it another number
    assert scr.capture().monitor.index == 2 and mac.shots[-1][0].display == 21


def test_no_display_at_all_is_an_error(screen: Any, mac: Mac) -> None:
    scr = screen.MacScreen()
    scr.select_monitor(1)
    mac.displays.clear()
    with pytest.raises(screen.ScreenError, match="No screen is on"):
        scr.capture()


# --------------------------------------------------------------------------- when it fails


@pytest.mark.parametrize(("version", "switch"), [
    ("14.7.1", "Screen Recording"), ("26.1", "Screen & System Audio Recording")])
def test_without_permission_it_says_so_and_never_prompts(
    screen: Any, mac: Mac, monkeypatch: pytest.MonkeyPatch, version: str, switch: str
) -> None:
    monkeypatch.setattr(platform, "mac_ver", lambda: (version, ("", "", ""), "arm64"))
    mac.allowed = False
    scr = screen.MacScreen()
    assert scr.select_monitor(0).index == 1  # needs no permission
    with pytest.raises(screen.ScreenNotAllowed, match=f"allow {switch}\\."):
        scr.capture()
    assert mac.contents == 0 and not mac.shots
    mac.allowed = True
    assert scr.capture().id == 1


def test_permission_taken_away_meanwhile(screen: Any, mac: Mac) -> None:
    mac.errors = [Error(-3801)]
    with pytest.raises(screen.ScreenNotAllowed):
        screen.MacScreen().capture()
    assert len(mac.shots) == 1


def test_one_failure_is_tried_again_with_a_new_filter(screen: Any, mac: Mac) -> None:
    scr = screen.MacScreen()
    mac.errors = [Error(-3811)]
    assert scr.capture().id == 1
    assert mac.contents == 2
    mac.errors = [Error(-3811, "no luck"), Error(-3811, "no luck")]
    with pytest.raises(screen.ScreenError, match="no luck"):
        scr.capture()


def test_no_answer_ends_in_a_timeout(
    screen: Any, mac: Mac, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(screen, "_TIMEOUT_S", 0.05)
    mac.answers = False
    with pytest.raises(screen.ScreenTimeout):
        screen.MacScreen().capture()
    assert mac.contents == 1  # not asked a second time


def test_many_threads_share_one_filter(screen: Any, mac: Mac) -> None:
    scr = screen.MacScreen()
    looks: list[bytes] = []
    threads = [threading.Thread(target=lambda: looks.append(scr.signature_now()))
               for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(looks) == 8 and len(set(looks)) == 1 and mac.contents == 1


def test_the_jpeg_shows_what_was_captured(screen: Any, mac: Mac) -> None:
    f = screen.MacScreen().capture()
    shown = Image.open(io.BytesIO(f.jpeg)).convert("RGB")
    expected = mac.paint(7, shown.size)
    off = ImageChops.difference(shown, expected).convert("L").histogram()
    assert sum(off[40:]) < shown.width * shown.height * 0.005
