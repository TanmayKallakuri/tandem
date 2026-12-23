"""On a real Mac: list, raise, minimize, enlarge and close another program's windows, and open apps
by the names people say. Quits Calculator, Activity Monitor and System Settings at the end."""

from __future__ import annotations

import asyncio
import logging
import subprocess
import sys
import threading
import time
import traceback
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
OUT = ROOT / "out"

failed = False


def check(ok: object, what: str) -> None:
    global failed
    failed = failed or not ok
    print(f"{'ok' if ok else 'FAIL'} {what}", flush=True)


def until(reached: Callable[[], object], seconds: float = 6.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if reached():
            return True
        time.sleep(0.1)
    return False


def timed(fn: Callable[[], object]) -> tuple[object, str]:
    began = time.perf_counter()
    result = fn()
    return result, f"{(time.perf_counter() - began) * 1000:.0f} ms"


def show_windows(titles: list[str]) -> None:
    """The other program: windows that stay in memory once closed. All but "fixed" can grow."""
    import AppKit

    app = AppKit.NSApplication.sharedApplication()
    app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyRegular)
    style = (AppKit.NSWindowStyleMaskTitled | AppKit.NSWindowStyleMaskClosable
             | AppKit.NSWindowStyleMaskMiniaturizable)
    shown = []
    for i, title in enumerate(titles):
        w = AppKit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            ((200 + 80 * i, 300 + 80 * i), (500, 300)),
            style | (0 if title == "fixed" else AppKit.NSWindowStyleMaskResizable),
            AppKit.NSBackingStoreBuffered, False)
        w.setTitle_(title)
        w.setReleasedWhenClosed_(False)
        w.setCollectionBehavior_(AppKit.NSWindowCollectionBehaviorFullScreenPrimary)
        w.makeKeyAndOrderFront_(None)
        shown.append(w)
    print("shown", flush=True)
    app.run()


HELPERS: list[subprocess.Popen[str]] = []


def helper(*titles: str) -> int:
    """Start the other program and return its pid."""
    process = subprocess.Popen([sys.executable, __file__, "show", *titles],
                               stdout=subprocess.PIPE, text=True)
    HELPERS.append(process)
    assert process.stdout is not None
    check(process.stdout.readline().strip() == "shown", f"another program shows {titles}")
    return process.pid


def titled(title: str) -> Any:
    from tandem.mac import windows

    ours = {p.pid for p in HELPERS}
    return next((w for w in windows.list_windows() if w.pid in ours and w.title == title), None)


def of(process: str) -> Any:
    from tandem.mac import windows

    return next((w for w in windows.list_windows() if w.process == process), None)


def box_of(hwnd: int) -> Any:
    from tandem.mac import windows

    return windows._describe(hwnd).box


def checks() -> None:
    from AppKit import NSRunningApplication
    from ApplicationServices import AXIsProcessTrusted

    from tandem.mac import apps, windows

    found, took = timed(apps.scan)
    installed = {a.process: a for a in found}
    check({"finder", "safari", "textedit", "calculator", "system settings"} <= installed.keys(),
          f"{len(installed)} installed apps in {took}, e.g. "
          f"{[installed[p].names for p in ('safari', 'calculator') if p in installed]}")
    names, took = timed(apps.file_names)
    check(len(names) >= len(installed), f"{len(names)} names for voice in {took}")

    pid = helper("one", "two", "fixed")
    until(lambda: titled("one") and titled("two") and titled("fixed"))
    listed, took = timed(windows.list_windows)
    print(f"   {took}: {[(w.process, w.title, w.app, w.minimized) for w in listed]}")
    one, two, fixed = titled("one"), titled("two"), titled("fixed")
    check(one and two and fixed, "its windows are listed by title")
    if not one or not two or not fixed:
        return
    check(windows.exists(one.hwnd) and windows.window_pid(one.hwnd) == pid,
          "exists and window_pid")

    if not AXIsProcessTrusted():
        print("skip touching windows: no Accessibility permission", flush=True)
        return

    launched, took = timed(lambda: apps.launch(installed["calculator"]))
    check(launched, f"Calculator is open and in front after {took}")
    until(lambda: of("calculator"), 15)
    calculator = of("calculator")
    check(calculator and until(lambda: windows.foreground_hwnd() == calculator.hwnd),
          f"Calculator's window is the one in front: {calculator}")
    for w in (one, two, one):
        done, took = timed(lambda w=w: windows.activate(w.hwnd))
        check(done and windows.foreground_hwnd() == w.hwnd, f"activate {w.title} ({took})")
    if calculator:
        check(windows.activate(calculator.hwnd), "activate Calculator")
        check(windows.activate(two.hwnd), "and back")
        ask, windows._ask = windows._ask, lambda app: None
        frontmost, windows._make_frontmost = windows._make_frontmost, lambda app: None
        done, took = timed(lambda: windows.activate(calculator.hwnd))
        check(done, f"activate by opening the app again ({took})")
        windows._ask, windows._make_frontmost = ask, frontmost

    app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
    app.hide()
    until(app.isHidden, 3)
    check(titled("two"), "a hidden app's window is listed")
    done, took = timed(lambda: windows.activate(two.hwnd))
    check(done and not app.isHidden(), f"activate shows a hidden app ({took})")
    if not done:
        print(f"   in front: {windows._front_pid() == pid}, hidden: {app.isHidden()}, "
              f"on screen: {two.hwnd in shown(windows)}", flush=True)

    grows(windows, two, "maximize")
    windows._place(two.pid, windows._ax_window(windows._describe(two.hwnd)),
                   (0, 100, *box_of(two.hwnd)[2:]))
    until(lambda: box_of(two.hwnd)[1] == 100, 2)
    grows(windows, two, f"maximize a window that reaches behind the Dock, {box_of(two.hwnd)}")
    before = box_of(fixed.hwnd)
    done, took = timed(lambda: windows.maximize(fixed.hwnd))
    check(not done and until(lambda: box_of(fixed.hwnd) == before, 2),
          f"a window of one size stays where it was ({took}): {before}, {box_of(fixed.hwnd)}")

    numbered = windows._number_function
    check(numbered() is not None, "_AXUIElementGetWindow is there")
    windows._number_function = lambda: None
    check(windows.activate(one.hwnd) and windows.foreground_hwnd() == one.hwnd
          and windows.activate(two.hwnd) and windows.foreground_hwnd() == two.hwnd,
          "place and title find a window too")
    windows._number_function = numbered
    check(windows.close(one.hwnd) and until(lambda: not titled("one"), 3),
          "close closes that window, and it is no longer listed")
    check(titled("two"), "and leaves the other one")

    if calculator:
        helper("film")
        until(lambda: titled("film"))
        full_screen(windows, calculator, titled("film"))
        HELPERS[-1].kill()  # and its Space goes with it
        check(until(lambda: calculator.hwnd in shown(windows), 8),
              "back once that program has ended")
        apps.launch(installed["activity monitor"])
        if until(lambda: of("activity monitor"), 10):
            full_screen(windows, calculator, of("activity monitor"))
        else:
            print("skip an app of macOS in full screen: it shows no window", flush=True)
        subprocess.run(["/usr/bin/killall", "Activity Monitor"], check=False)
        until(lambda: calculator.hwnd in shown(windows), 8)
    spoken(windows, (("calculator", ("open calc", "switch to calculator", "close calculator")),
                     ("system settings", ("open settings", "maximize settings",
                                          "close system settings")),
                     ("finder", ("open the finder", "maximize finder", "close this folder")),
                     ("finder", ("open the finder", "switch to finder"))))
    into_the_dock(windows)


def grows(windows: ModuleType, w: Any, what: str) -> None:
    wanted = windows._screen(box_of(w.hwnd))
    done, took = timed(lambda: windows.maximize(w.hwnd))
    there = until(lambda: windows._near(box_of(w.hwnd), wanted, 2), 3)
    check(done and there, f"{what} ({took}): {box_of(w.hwnd)} of {wanted}")


def shown(windows: ModuleType) -> set[int]:
    return {w.id for w in windows._on_screen()}


def full_screen(windows: ModuleType, calculator: Any, film: Any) -> None:
    """A program whose only window is in full screen, on a Space of its own."""
    from ApplicationServices import AXUIElementSetAttributeValue

    element = windows._ax_window(windows._describe(film.hwnd))
    if not until(lambda: AXUIElementSetAttributeValue(element, "AXFullScreen", True) == 0, 5):
        print(f"skip {film.process} in full screen: it refuses", flush=True)
        return
    on = until(lambda: windows._get(element, "AXFullScreen"), 8)
    there = until(lambda: film.hwnd in shown(windows)
                  and windows._get(windows._ax_window(windows._describe(film.hwnd)),
                                   "AXFullScreen"), 6)
    known = [(windows._number(e), windows._box(e), *(windows._get(e, a) for a in (
        "AXTitle", "AXSubrole", "AXFullScreen"))) for e in windows._ax_windows(film.pid) or ()]
    seen = [(w.id, w.title, w.box) for w in windows._on_screen() if w.pid == film.pid]
    print(f"   full screen: says so {on}, in place {there}, {film.hwnd} at "
          f"{box_of(film.hwnd)}; Accessibility has {known}; on screen {seen}", flush=True)
    done, took = timed(lambda: windows.maximize(film.hwnd))
    check(done, f"a full-screen window counts as maximized ({took})")
    check(windows.minimize(film.hwnd) is False, "and is not minimized")
    check(windows.activate(calculator.hwnd), "back from a full-screen window")
    until(lambda: film.hwnd not in shown(windows), 5)
    check(film.hwnd in {w.hwnd for w in windows.list_windows()},
          "it is still listed from another Space")
    done, took = timed(lambda: windows.activate(film.hwnd))
    check(done and film.hwnd in shown(windows), f"activate goes to another Space ({took})")
    if not done:
        print(f"   in front: {windows._front_pid() == film.pid}, there later: "
              f"{until(lambda: film.hwnd in shown(windows), 5)}", flush=True)


def into_the_dock(windows: ModuleType) -> None:
    """Last: on a macOS 26 test Mac an app that minimized a window answered nobody any more."""
    helper("dock")
    until(lambda: titled("dock"))
    dock = titled("dock")
    done, took = timed(lambda: windows.minimize(dock.hwnd))
    check(done, f"minimize ({took})")
    if not until(lambda: (w := titled("dock")) and w.minimized, 5):
        silent = windows._ax_windows(dock.pid) is None
        gone = dock.hwnd not in shown(windows)
        print(f"skip out of the Dock: after 5 s the app {'is silent' if silent else 'answers'}, "
              f"its window is {'off' if gone else 'on'} the screen", flush=True)
        return
    check(True, "it is still listed, as minimized")
    done, took = timed(lambda: windows.activate(dock.hwnd))
    check(done and (w := titled("dock")) and not w.minimized, f"activate brings it back ({took})")
    done = windows.minimize(dock.hwnd) and windows.maximize(dock.hwnd)
    check(done and (w := titled("dock")) and not w.minimized, "and so does maximize")


def spoken(windows: ModuleType, requests: tuple[tuple[str, tuple[str, ...]], ...]) -> None:
    """The fast lane with the real parts, except for keys. The first request opens the app, the
    others need its window: on a macOS 26 test Mac System Settings may open without one."""
    from tandem.fastlane import FastLane

    async def no_keys(actions: list[dict[str, object]]) -> None:
        raise AssertionError(actions)

    lane = FastLane(run_actions=no_keys, list_windows=windows.list_windows,
                    activate=windows.activate, minimize=windows.minimize,
                    maximize=windows.maximize, close=windows.close,
                    foreground=windows.foreground_hwnd)

    async def say() -> None:
        for process, texts in requests:
            for text in texts:
                if text != texts[0] and not until(lambda p=process: of(p), 10):
                    print(f'skip "{text}": {process} shows no window', flush=True)
                    break
                began = time.perf_counter()
                result = await lane.try_handle(text)
                check(result and result.ok, f'"{text}": {result and result.summary} '
                      f"({(time.perf_counter() - began) * 1000:.0f} ms)")
                await asyncio.sleep(1)
        for text in ("open 1password", "open frobnicator"):
            check(await lane.try_handle(text) is None, f'"{text}" is left to Claude')

    asyncio.run(say())


def main() -> int:
    if sys.platform != "darwin":
        print("skip windows: needs a Mac")
        return 0
    if sys.argv[1:2] == ["show"]:
        show_windows(sys.argv[2:])
        return 0
    from Foundation import NSDate, NSRunLoop
    from PySide6.QtGui import QGuiApplication

    qt = QGuiApplication([])  # `tandem.mac.native` knows the screens only in a real app
    OUT.mkdir(exist_ok=True)
    logging.basicConfig(format="   %(message)s", stream=sys.stdout)
    logging.getLogger("tandem.mac.windows").setLevel(logging.DEBUG)  # which way it came forward

    def run() -> None:
        try:
            checks()
        except Exception:
            check(False, traceback.format_exc())

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    deadline = time.monotonic() + 80
    while worker.is_alive() and time.monotonic() < deadline:
        NSRunLoop.mainRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(0.02))
    check(not worker.is_alive(), "finished in time")
    subprocess.run(["/usr/sbin/screencapture", "-x", str(OUT / "windows.png")], check=False)
    for process in HELPERS:
        process.kill()
    qt.quit()
    subprocess.run(["/usr/bin/killall", "Calculator", "System Settings", "Activity Monitor"],
                   check=False, stderr=subprocess.DEVNULL)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
