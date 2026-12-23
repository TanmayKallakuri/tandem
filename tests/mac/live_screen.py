"""On a real Mac: capture the screen the way tandem does, with a window of tandem's own (magenta,
must never be seen) next to one of another program (green, must be seen in the right place).

Leaves its pictures in out/. Moves the mouse pointer once.
"""

from __future__ import annotations

import subprocess
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

OUT = Path("out")
OURS = (120, 160, 240, 180)  # x, y, width, height in points
THEIRS = (420, 160, 300, 200)
LATER = (120, 380, 240, 120)
MAGENTA, GREEN = (1.0, 0.0, 1.0), (0.0, 1.0, 0.0)
# A window from a program of macOS's own: capture leaves tandem out by its bundle id, and from
# source that is Python's, so the window of a second Python would be missing too.
WINDOW = """ObjC.import('Cocoa');
function run(argv) {
    const [x, y, width, height, red, green, blue, seconds] = argv.map(Number);
    $.NSApplication.sharedApplication.setActivationPolicy($.NSApplicationActivationPolicyAccessory);
    const bottom = $.NSScreen.screens.objectAtIndex(0).frame.size.height - y - height;
    const window = $.NSWindow.alloc.initWithContentRectStyleMaskBackingDefer(
        $.NSMakeRect(x, bottom, width, height), $.NSWindowStyleMaskBorderless,
        $.NSBackingStoreBuffered, false);
    window.setBackgroundColor($.NSColor.colorWithSRGBRedGreenBlueAlpha(red, green, blue, 1));
    window.orderFrontRegardless;
    $.NSRunLoop.currentRunLoop.runUntilDate($.NSDate.dateWithTimeIntervalSinceNow(seconds));
}"""
failed = False


def say(result: str, what: str) -> None:
    global failed
    failed = failed or result == "FAIL"
    print(f"{result} {what}", flush=True)


def check(good: bool, what: str) -> None:
    say("ok" if good else "FAIL", what)


def pump(seconds: float) -> None:
    """Let AppKit draw our windows."""
    import Foundation

    until = Foundation.NSDate.dateWithTimeIntervalSinceNow_(seconds)
    Foundation.NSRunLoop.currentRunLoop().runUntilDate_(until)


def show(area: tuple[int, int, int, int], colour: tuple[float, float, float]) -> Any:
    """A window of ours, above the others."""
    import AppKit

    AppKit.NSApplication.sharedApplication().setActivationPolicy_(
        AppKit.NSApplicationActivationPolicyAccessory)
    x, y, width, height = area
    bottom = AppKit.NSScreen.screens()[0].frame().size.height - y - height  # AppKit counts up
    window = AppKit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        ((x, bottom), (width, height)), AppKit.NSWindowStyleMaskBorderless,
        AppKit.NSBackingStoreBuffered, False)
    window.setReleasedWhenClosed_(False)
    window.setBackgroundColor_(AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(*colour, 1.0))
    window.setLevel_(AppKit.NSFloatingWindowLevel)
    window.orderFrontRegardless()
    pump(0.5)
    return window


def other_program() -> subprocess.Popen[bytes]:
    """Another program with an ordinary window, once that is on the screen."""
    import Quartz

    child = subprocess.Popen(["/usr/bin/osascript", "-l", "JavaScript", "-e", WINDOW,
                              *map(str, (*THEIRS, *GREEN, 55))])
    until = time.monotonic() + 10
    while time.monotonic() < until and child.poll() is None:
        windows = Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionOnScreenOnly,
                                                    Quartz.kCGNullWindowID) or []
        if any(w.get(Quartz.kCGWindowOwnerPID) == child.pid for w in windows):
            break
        pump(0.1)
    pump(0.5)
    return child


def middle(area: tuple[int, int, int, int]) -> tuple[int, int]:
    return area[0] + area[2] // 2, area[1] + area[3] // 2


def like(pixel: tuple[int, ...], colour: tuple[float, float, float]) -> bool:
    return all(abs(p - c * 255) < 60 for p, c in zip(pixel, colour, strict=True))


def main() -> int:
    if sys.platform != "darwin":
        print("skip screen: needs a Mac")
        return 0
    import resource

    import AppKit
    import Quartz
    from PIL import Image

    from tandem.capture import signature_of
    from tandem.contracts import Frame
    from tandem.mac import screen as sc

    OUT.mkdir(exist_ok=True)
    scr = sc.MacScreen()
    pool = ThreadPoolExecutor(1)

    def work[T](job: Callable[[], T]) -> T:
        """Run it on a worker thread, as tandem does, with a living main thread."""
        doing = pool.submit(job)
        while not doing.done():
            pump(0.01)
        return doing.result()

    def at(frame: Frame, point: tuple[int, int]) -> tuple[int, ...]:
        """The colour at a point of the display, from the full-size picture."""
        m = frame.monitor
        size = frame.full_size or (m.width, m.height)
        x = int((point[0] - m.left) * size[0] / m.width)
        y = int((point[1] - m.top) * size[1] / m.height)
        raw = frame.full_rgb or b""
        return tuple(raw[(y * size[0] + x) * 3:][:3])

    # displays
    monitors = scr.monitors()
    screens = AppKit.NSScreen.screens()
    top = screens[0].frame().size.height
    theirs = {(round(f.origin.x), round(top - f.origin.y - f.size.height), round(f.size.width),
               round(f.size.height)) for f in (s.frame() for s in screens)}
    ours = {(m.left, m.top, m.width, m.height) for m in monitors}
    check(ours == theirs, f"displays: {sorted(ours)}, AppKit says {sorted(theirs)}")
    check([m.is_primary for m in monitors].count(True) == 1, "one main display")
    main_index = next(m.index for m in monitors if m.is_primary)

    if not Quartz.CGPreflightScreenCaptureAccess():
        began = time.monotonic()
        try:
            work(scr.capture)
            check(False, "capture without permission says so")
        except sc.ScreenNotAllowed as exc:
            check(time.monotonic() - began < 2, f"capture without permission says so: {exc}")
        say("skip", "pictures: this Mac doesn't allow Screen Recording here")
        return 1 if failed else 0

    child = other_program()
    try:
        x, y, width, height = THEIRS
        front = sc.front_rect()
        check(front == (x, y, x + width, y + height), f"front window, another program's: {front}")
        check(scr.select_monitor(0).index == main_index, "its display is chosen")

        # one picture
        own = show(OURS, MAGENTA)
        began = time.monotonic()
        frame = work(scr.capture)
        took = (time.monotonic() - began) * 1000
        (OUT / "screen.jpg").write_bytes(frame.jpeg)
        check(scr.capture().id == frame.id + 1, "and one from the main thread")
        scale = screens[0].backingScaleFactor()
        size = frame.full_size or (frame.monitor.width, frame.monitor.height)
        check(size == (round(frame.monitor.width * scale), round(frame.monitor.height * scale)),
              f"first picture: {size} pixels at scale {scale:g}, {took:.0f} ms")
        full = Image.frombytes("RGB", size, frame.full_rgb or b"")
        check(len(full.resize((64, 40)).getcolors(4096) or []) > 3, "it isn't blank")
        check(like(at(frame, middle(THEIRS)), GREEN),
              f"the other window is where it should be: {at(frame, middle(THEIRS))}")
        edges = [at(frame, (x + 3, y + 3)), at(frame, (x + width - 4, y + height - 4))]
        check(all(like(e, GREEN) for e in edges), f"up to its corners: {edges}")

        # tandem's own windows
        control = OUT / "screen-control.png"
        subprocess.run(["/usr/sbin/screencapture", "-x", str(control)], timeout=20, check=False)
        if control.exists():
            seen = Image.open(control).convert("RGB")
            k = seen.width / frame.monitor.width
            spot = seen.getpixel((int(middle(OURS)[0] * k), int(middle(OURS)[1] * k)))
            say("ok" if like(spot, MAGENTA) else "skip",
                f"our own window really is on the screen: {spot}")
        else:
            say("skip", "our own window on the screen: screencapture gave no picture")
        check(not like(at(frame, middle(OURS)), MAGENTA),
              f"our own window isn't in the picture: {at(frame, middle(OURS))}")
        later = show(LATER, MAGENTA)
        frame = work(scr.capture)
        check(not like(at(frame, middle(LATER)), MAGENTA),
              f"nor is one that opened later: {at(frame, middle(LATER))}")
        own.close()
        later.close()

        # no pointer
        Quartz.CGWarpMouseCursorPosition(middle(THEIRS))
        pump(0.3)
        frame = work(scr.capture)
        cx, cy = middle(THEIRS)
        around = [at(frame, (cx + dx, cy + dy)) for dx in range(-4, 16) for dy in range(-4, 20)]
        check(all(like(p, GREEN) for p in around), "the mouse pointer isn't in the picture")

        # zoom
        fx, fy = frame.to_frame((x + 10, y + 10))
        gx, gy = frame.to_frame((x + width - 10, y + height - 10))
        crop = scr.zoom(frame, (fx, fy, gx, gy), max_edge=800)
        (OUT / "screen-zoom.jpg").write_bytes(crop)
        shown = Image.open(OUT / "screen-zoom.jpg").convert("RGB")
        corners = [shown.getpixel(p) for p in ((4, 4), (shown.width - 5, shown.height - 5))]
        check(all(like(c, GREEN) for c in corners), f"zoom {shown.size}: {corners}")

        # polling
        off = scr.difference(work(scr.signature_now), signature_of(
            Image.frombytes("RGB", size, frame.full_rgb or b"")))
        check(off < 0.1, f"the small picture shows the same as the full one: {off:.1%} differs")

        def poll() -> int:
            until, looks = time.monotonic() + 3, 0
            while time.monotonic() < until:
                scr.signature_now()
                looks += 1
            return looks

        rate = work(poll) / 3
        check(rate >= 8, f"polling: {rate:.0f} looks a second")
        began = time.monotonic()
        frame, settled = work(lambda: scr.wait_settled(quiet_s=0.3, timeout_s=4.0))
        took = time.monotonic() - began
        check(took < 7, f"settled: {settled} after {took:.2f} s")
        before = work(scr.signature_now)
        child.kill()
        child.wait(5)
        pump(0.7)
        change = scr.difference(before, work(scr.signature_now))
        check(change > 0.002, f"closing the other window is noticed: {change:.1%} differs")

        # thumbnails, memory
        for m in monitors:
            picture = OUT / f"screen-thumb-{m.index}.jpg"
            picture.write_bytes(work(lambda index=m.index: scr.thumbnail(index)))
            check(max(Image.open(picture).size) == 384, f"thumbnail of display {m.index}")
        used = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss  # bytes on a Mac
        began = time.monotonic()
        for _ in range(20):
            work(scr.capture)
        each = (time.monotonic() - began) * 50
        grown = (resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - used) / 2**20
        check(grown < 10 * size[0] * size[1] * 4 / 2**20,
              f"20 pictures: {each:.0f} ms each, {grown:.0f} MB more memory")
    finally:
        child.kill()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
