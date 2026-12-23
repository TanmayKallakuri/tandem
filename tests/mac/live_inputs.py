"""On a real Mac: click, drag, scroll and type into a window of our own and look at what arrives.

``live_inputs.py apps`` does the same in Safari, Chrome and Terminal instead; that takes longer.
Moves the mouse pointer, types, and borrows the clipboard. Leaves nothing behind.
"""

from __future__ import annotations

import contextlib
import ctypes
import json
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from socketserver import ThreadingTCPServer
from typing import Any, ClassVar

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

OUT = Path("out").resolve()
SHORT = "Hé 你😀ß?"
failed = False
pool = ThreadPoolExecutor(1)


def say(result: str, what: str) -> None:
    global failed
    failed = failed or result == "FAIL"
    print(f"{result} {what}", flush=True)


def check(good: bool, what: str) -> None:
    say("ok" if good else "FAIL", what)


def pump(seconds: float) -> None:
    """Be an app for a while: handle events and draw."""
    import AppKit
    import Foundation

    app = AppKit.NSApplication.sharedApplication()
    until = Foundation.NSDate.dateWithTimeIntervalSinceNow_(seconds)
    while (event := app.nextEventMatchingMask_untilDate_inMode_dequeue_(
            AppKit.NSEventMaskAny, until, Foundation.NSDefaultRunLoopMode, True)) is not None:
        app.sendEvent_(event)


def act[T](job: Callable[[], T], settle: float = 0.25) -> T:
    """Run it on a worker thread, as tandem does, with a living main thread."""
    doing = pool.submit(job)
    while not doing.done():
        pump(0.01)
    pump(settle)
    return doing.result()


def wait_for[T](look: Callable[[], T], seconds: float) -> T:
    until = time.monotonic() + seconds
    while not (found := look()) and time.monotonic() < until:
        pump(0.2)
    return found


def layout_sources(keys: Any) -> dict[str, int]:
    """Every keyboard layout macOS has, also those nobody switched on here."""
    carbon, cf = keys._libraries()
    carbon.TISCreateInputSourceList.argtypes = [ctypes.c_void_p, ctypes.c_uint8]
    carbon.TISCreateInputSourceList.restype = ctypes.c_void_p
    cf.CFArrayGetCount.argtypes = [ctypes.c_void_p]
    cf.CFArrayGetCount.restype = ctypes.c_long
    cf.CFArrayGetValueAtIndex.argtypes = [ctypes.c_void_p, ctypes.c_long]
    cf.CFArrayGetValueAtIndex.restype = ctypes.c_void_p
    sources = carbon.TISCreateInputSourceList(None, 1)
    found = {}
    for i in range(cf.CFArrayGetCount(sources)):
        source = cf.CFArrayGetValueAtIndex(sources, i)
        ident = keys._property(source, "kTISPropertyInputSourceID")
        name = ctypes.create_string_buffer(256)
        if not ident or not cf.CFStringGetCString(ident, name, len(name), keys._UTF8):
            continue
        found[name.value.decode().removeprefix("com.apple.keylayout.")] = source
    return found


def installed_layouts(keys: Any, wanted: set[str]) -> dict[str, Any]:
    """tandem's reading of them."""
    carbon, cf = keys._libraries()
    found = {}
    for name, source in layout_sources(keys).items():
        data = keys._property(source, "kTISPropertyUnicodeKeyLayoutData")
        if name in wanted and data:
            raw = ctypes.string_at(cf.CFDataGetBytePtr(data), cf.CFDataGetLength(data))
            found[name] = keys.build_layout(keys._translator(raw, carbon.LMGetKbdType()))
    return found


@contextlib.contextmanager
def layout_in_use(keys: Any, name: str) -> Iterator[bool]:
    """Type with that layout for a while. False if macOS doesn't switch to it."""
    carbon, cf = keys._libraries()
    for call in ("TISEnableInputSource", "TISDisableInputSource", "TISSelectInputSource"):
        getattr(carbon, call).argtypes = [ctypes.c_void_p]
        getattr(carbon, call).restype = ctypes.c_int32
    source = layout_sources(keys).get(name)
    before = carbon.TISCopyCurrentKeyboardInputSource()
    on = keys._property(source, "kTISPropertyInputSourceIsEnabled") if source else None
    enabled = bool(on and cf.CFBooleanGetValue(on))
    try:
        yield bool(source) and (carbon.TISEnableInputSource(source) == 0
                                and carbon.TISSelectInputSource(source) == 0)
    finally:
        carbon.TISSelectInputSource(before)
        if source and not enabled:
            carbon.TISDisableInputSource(source)


def check_layouts(keys: Any) -> None:
    here = keys.current_layout()
    check(here is not keys.US and len(here.keys) > 40,
          f"reads the keyboard layout ({len(here.keys)} characters, composes: {here.composes})")
    expected = {
        "US": {"cmd+c": [0x37, 0x08], "cmd+plus": [0x37, 0x38, 0x18], "?": [0x38, 0x2C]},
        "German": {"cmd+z": [0x37, 0x10], "cmd+plus": [0x37, 0x1E], "ö": [0x29]},
        "French": {"cmd+a": [0x37, 0x0C], "cmd+1": [0x37, 0x12], "1": [0x38, 0x12]},
        "Russian": {"cmd+c": [0x37, 0x08], "ctrl+c": [0x3B, 0x08]},
        "DVORAK-QWERTYCMD": {"cmd+c": [0x37, 0x08], "ctrl+c": [0x3B, 0x22]},
    }
    layouts = installed_layouts(keys, set(expected))
    current = keys.current_layout
    try:
        for name, combos in expected.items():
            if name not in layouts:
                say("skip", f"layout {name}: this macOS doesn't have it")
                continue
            keys.current_layout = lambda layout=layouts[name]: layout
            got = {combo: keys.parse_combo(combo) for combo in combos}
            check(got == combos, f"layout {name}: {got}")
    finally:
        keys.current_layout = current


@contextlib.contextmanager
def natural_scrolling(on: bool) -> Iterator[None]:
    """The setting "Natural scrolling", put back afterwards."""
    name = ["-g", "com.apple.swipescrolldirection"]
    apply = ("/System/Library/PrivateFrameworks/SystemAdministration.framework/Resources/"
             "activateSettings")

    def run(*command: str) -> str:
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            return subprocess.run(command, capture_output=True, text=True, check=False,
                                  timeout=10).stdout.strip()
        return ""

    def write(*what: str) -> None:
        run("/usr/bin/defaults", *what)
        run(apply, "-u")

    before = run("/usr/bin/defaults", "read", *name)
    write("write", *name, "-bool", "true" if on else "false")
    pump(1.0)
    try:
        yield
    finally:
        if before:
            write("write", *name, "-bool", "true" if before == "1" else "false")
        else:
            write("delete", *name)


PAGE = """<!doctype html><meta charset=utf-8><title>tandem input check</title>
<textarea id=t autocorrect=off autocapitalize=off spellcheck=false
 style="position:fixed;top:0;left:0;width:100vw;height:35vh;font:16px monospace"></textarea>
<div style="padding-top:36vh;width:6000px;font:40px/60px monospace" id=rows></div>
<script>
rows.innerHTML = Array.from({length: 400}, (_, i) => `alpha${i} bravo charlie delta`).join("<br>");
const clicks = [];
for (const kind of ["click", "dblclick"]) addEventListener(kind, e => clicks.push(
  kind + e.detail + (e.metaKey ? " cmd" : "") + (e.shiftKey ? " shift" : "")));
async function tell() {
  for (let asked = "0"; ; await new Promise(done => setTimeout(done, 50))) {
    const answer = await fetch(location.pathname, {method: "POST", body: JSON.stringify({
      asked, x: Math.round(scrollX), y: Math.round(scrollY), text: t.value,
      picked: String(getSelection()).slice(0, 60), clicks: clicks.slice(-1)})});
    asked = await answer.text();
  }
}
tell();
</script>"""


class Pages(BaseHTTPRequestHandler):
    """Serves the page to each browser and keeps the last thing it said."""

    asked = 0  # goes to the page and back: what comes with the new number isn't old
    said: ClassVar[dict[str, dict[str, Any]]] = {}

    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(PAGE.encode())

    def do_POST(self) -> None:
        self.said[self.path] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(str(Pages.asked).encode())

    def log_message(self, *_args: Any) -> None:
        pass


def windows_of(owner: str) -> list[Any]:
    import Quartz

    shown = Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionOnScreenOnly, 0) or ()
    return [w for w in shown
            if w.get("kCGWindowOwnerName") == owner and w.get("kCGWindowLayer") == 0]


def picture(name: str) -> None:
    subprocess.run(["/usr/sbin/screencapture", "-x", str(OUT / f"inputs-{name}.png")],
                   check=False, timeout=20)


def check_browser(owner: str, path: str, driver: Any, slow: Any) -> None:
    def state() -> dict[str, Any]:
        pump(0.3)
        Pages.asked += 1
        wait_for(lambda: Pages.said[path]["asked"] == str(Pages.asked), 15)
        return Pages.said[path]

    if not wait_for(lambda: path in Pages.said and windows_of(owner), 60):
        picture(owner)
        say("skip", f"{owner}: the page never came up")
        return
    pump(1.5)
    biggest = max((w["kCGWindowBounds"] for w in windows_of(owner)), key=lambda b: b["Height"])
    x, y, h = (int(biggest[k]) for k in ("X", "Y", "Height"))
    rows, box = (x + 300, y + int(h * 0.8)), (x + 200, y + int(h * 0.25))

    def click(at: tuple[int, int], count: int = 1, modifiers: str | None = None) -> None:
        act(lambda: driver.click(at, button="left", count=count, modifiers=modifiers))

    for _ in range(5):  # the first brings it to the front, or it is still busy starting
        click(rows)
        if state()["clicks"]:
            break
    click(rows)
    check(state()["clicks"] == ["click1"], f"{owner}: a click")
    went = {}
    for direction, amount in (("down", 1), ("down", 5), ("up", 2), ("right", 2), ("left", 1)):
        before = state()
        act(lambda d=direction, n=amount: driver.scroll(rows, direction=d, amount=n,
                                                        modifiers=None), 0.8)
        after = state()
        went[f"{direction} {amount}"] = (after["x"] - before["x"], after["y"] - before["y"])
    check(went == {"down 1": (0, 100), "down 5": (0, 500), "up 2": (0, -200),
                   "right 2": (200, 0), "left 1": (-100, 0)}, f"{owner}: scrolls {went}")
    click(rows, 2)
    double = state()
    check(double["clicks"] == ["dblclick2"] and len(double["picked"].split()) == 1,
          f"{owner}: a double click picks {double['picked']!r}")
    click(rows, 3)
    triple = state()
    check(triple["clicks"] == ["click3"] and len(triple["picked"].split()) == 4,
          f"{owner}: a triple click picks {triple['picked']!r}")
    click(rows)  # or it would drag the picked text somewhere
    check(not state()["picked"], f"{owner}: a click picks nothing")
    act(lambda: driver.drag((x + 100, rows[1]), (x + 600, rows[1]), modifiers=None,
                            duration_s=0.3))
    dragged = state()["picked"]
    check(5 < len(dragged) < len(triple["picked"]), f"{owner}: a drag picks {dragged!r}")
    click(rows, 1, "cmd+shift")
    check(state()["clicks"] == ["click1 cmd shift"], f"{owner}: a click with cmd+shift held")

    long = "It's \"5 < 6\", ñandú Привет 日本 👍🏽 @#€[]{}|~ OK iiii nnnn end"
    click(box)
    for how, typist, text in (("types", driver, SHORT), ("types", slow, long),
                              ("pastes", driver, long)):
        act(lambda: (driver.key("cmd+a", repeat=1), driver.key("BackSpace", repeat=1)))
        said = act(lambda typist=typist, text=text: typist.type_text(text), 0.5)
        got = state()["text"]
        check(got == text, f"{owner}: {how} {len(text)} characters ({said}): {got!r}")
    for what, press, text in (
            ("arrows and a single letter",
             lambda: (driver.key("Left", repeat=3), driver.key("G", repeat=2)),
             long[:-3] + "GGend"),
            ("option+delete", lambda: driver.key("option+BackSpace", repeat=1), long)):
        act(press)
        good = wait_for(lambda text=text: state()["text"] == text, 3)
        check(good, f"{owner}: {what}: {state()['text'][-12:]!r}")
    picture(owner)


def check_terminal(driver: Any, slow: Any) -> None:
    if not wait_for(lambda: windows_of("Terminal"), 60):
        picture("Terminal")
        say("skip", "Terminal: no window came up")
        return
    pump(4.0)
    text = "Hé~|{}[]^`@ 'q ñ 日本 😀 iiii nnnn"
    with tempfile.TemporaryDirectory() as folder:
        for how, typist in (("types", slow), ("pastes", driver)):
            file = Path(folder) / how
            act(lambda typist=typist, file=file: typist.type_text(
                f"cat > {file} <<'E'\n{text}\nE\n"), 1.5)
            got = file.read_text(encoding="utf-8").strip() if file.exists() else None
            check(got == text, f"Terminal: {how} a command: {got!r}")
    picture("Terminal")


def check_apps(driver: Any, slow: Any) -> None:
    import AppKit

    def running(bundle: str) -> list[Any]:
        return list(AppKit.NSRunningApplication.runningApplicationsWithBundleIdentifier_(bundle))

    OUT.mkdir(exist_ok=True)
    # Not HTTPServer: that looks up its own name, and macOS asks about the local network.
    server = ThreadingTCPServer(("127.0.0.1", 0), Pages)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    page = f"http://127.0.0.1:{server.server_address[1]}"
    for app, bundle, what, test in (
            ("Safari", "com.apple.Safari", page + "/safari",
             lambda: check_browser("Safari", "/safari", driver, slow)),
            ("Terminal", "com.apple.Terminal", str(OUT), lambda: check_terminal(driver, slow))):
        ours = not running(bundle)
        try:
            subprocess.run(["/usr/bin/open", "-a", app, what], check=True, timeout=30)
            test()
        except Exception as exc:
            check(False, f"{app}: {type(exc).__name__}: {exc}")
        finally:
            for app_running in running(bundle) if ours else ():
                app_running.forceTerminate()
        pump(1.0)

    # Not with `open`: here that waited for Chrome for minutes.
    chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    if not chrome.exists():
        say("skip", "Chrome: not on this Mac")
        return
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:
        started = subprocess.Popen(
            [str(chrome), "--no-first-run", "--no-default-browser-check", "--use-mock-keychain",
             f"--user-data-dir={profile}", page + "/chrome"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            check_browser("Google Chrome", "/chrome", driver, slow)
        except Exception as exc:
            check(False, f"Chrome: {type(exc).__name__}: {exc}")
        finally:
            started.kill()
            started.wait()


def main() -> int:
    if sys.platform != "darwin":
        print("skip inputs: needs a Mac")
        return 0
    import AppKit
    import Foundation
    import Quartz
    from ApplicationServices import AXIsProcessTrusted

    from tandem.contracts import InputCancelled, InputRejected
    from tandem.mac import integrity, keys
    from tandem.mac.inputs import MARK, MacInputDriver

    app = AppKit.NSApplication.sharedApplication()
    app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyRegular)
    check_layouts(keys)
    driver = MacInputDriver(move_s=0.0)
    if not AXIsProcessTrusted():
        try:
            driver.click((100, 100), button="left", count=1, modifiers=None)
            check(False, "without Accessibility a click says so")
        except InputRejected as exc:
            check("Accessibility" in str(exc), f"without Accessibility a click says so: {exc}")
        say("skip", "input: this Mac doesn't allow Accessibility here")
        return 1 if failed else 0
    if integrity.secure_desktop_active():
        say("skip", "input: the screen is locked or a security prompt is up")
        return 1 if failed else 0
    slow = MacInputDriver(move_s=0.0, paste_ok=False)
    if "apps" in sys.argv[1:]:
        app.finishLaunching()
        check_apps(driver, slow)
        return 1 if failed else 0

    class Pad(AppKit.NSView):
        """Writes down what it gets."""

        def acceptsFirstResponder(self) -> bool:
            return True

        def acceptsFirstMouse_(self, _event: Any) -> bool:
            return True

        def isFlipped(self) -> bool:
            return True

        def drawRect_(self, _rect: Any) -> None:
            AppKit.NSColor.systemTealColor().setFill()
            AppKit.NSRectFill(self.bounds())

        def note_(self, event: Any) -> None:
            seen.append(event)

        mouseDown_ = mouseUp_ = mouseDragged_ = note_
        rightMouseDown_ = rightMouseUp_ = otherMouseDown_ = otherMouseUp_ = note_
        keyDown_ = keyUp_ = flagsChanged_ = note_

    seen: list[Any] = []
    height = AppKit.NSScreen.screens()[0].frame().size.height
    window = AppKit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        ((200, height - 700), (700, 500)), AppKit.NSWindowStyleMaskTitled,
        AppKit.NSBackingStoreBuffered, False)
    window.setReleasedWhenClosed_(False)
    window.setTitle_("tandem input check")
    window.setLevel_(AppKit.NSFloatingWindowLevel)
    pad = Pad.alloc().initWithFrame_(((0, 0), (340, 240)))
    rows = AppKit.NSScrollView.alloc().initWithFrame_(((360, 0), (340, 240)))
    rows.setHasVerticalScroller_(True)
    rows.setHasHorizontalScroller_(True)
    rows.setDocumentView_(Pad.alloc().initWithFrame_(((0, 0), (3000, 3000))))
    text = AppKit.NSTextView.alloc().initWithFrame_(((0, 260), (700, 180)))
    text.setAutomaticQuoteSubstitutionEnabled_(False)
    text.setAutomaticDashSubstitutionEnabled_(False)
    text.setAutomaticTextReplacementEnabled_(False)
    text.setAutomaticSpellingCorrectionEnabled_(False)
    text.setContinuousSpellCheckingEnabled_(False)
    secret = AppKit.NSSecureTextField.alloc().initWithFrame_(((10, 455), (300, 24)))
    for view in (pad, rows, text, secret):
        window.contentView().addSubview_(view)

    # cmd+a and cmd+v are the menu's
    bar, item, edit = AppKit.NSMenu.alloc().init(), AppKit.NSMenuItem.alloc().init(), (
        AppKit.NSMenu.alloc().initWithTitle_("Edit"))
    for title, action, key in (("Select All", "selectAll:", "a"), ("Paste", "paste:", "v")):
        edit.addItemWithTitle_action_keyEquivalent_(title, action, key)
    item.setSubmenu_(edit)
    bar.addItem_(item)
    app.setMainMenu_(bar)
    app.finishLaunching()
    window.makeKeyAndOrderFront_(None)
    app.activateIgnoringOtherApps_(True)
    pump(1.0)

    def point(view: Any, x: float, y: float) -> tuple[int, int]:
        """A place in a view, from its top left, as a point of the screen."""
        size = view.bounds().size
        local = (x, y if view.isFlipped() else size.height - y)
        at = window.convertPointToScreen_(view.convertPoint_toView_(local, None))
        return round(at.x), round(height - at.y)

    def got(kind: int) -> list[Any]:
        return [e for e in seen if e.type() == kind]

    held = (AppKit.NSEventModifierFlagCommand | AppKit.NSEventModifierFlagShift
            | AppKit.NSEventModifierFlagOption | AppKit.NSEventModifierFlagControl)
    middle = point(pad, 170, 120)

    # pointer
    act(lambda: driver.move((middle[0] - 100, middle[1] - 50), duration_s=0.2))
    act(lambda: driver.click(middle, button="left", count=1, modifiers=None))
    check(act(driver.cursor_position) == middle, f"the pointer is where it was sent: {middle}")
    if not app.isActive():
        app.activateIgnoringOtherApps_(True)
        pump(0.5)
    window.makeFirstResponder_(pad)
    check(app.isActive() and window.isKeyWindow(), "our window has the keyboard")
    seen.clear()
    for count in (1, 2, 3):
        act(lambda n=count: driver.click(middle, button="left", count=n, modifiers=None))
    counts = [e.clickCount() for e in got(AppKit.NSEventTypeLeftMouseDown)]
    check(counts == [1, 1, 2, 1, 2, 3], f"single, double and triple click: {counts}")
    marks = {Quartz.CGEventGetIntegerValueField(e.CGEvent(), Quartz.kCGEventSourceUserData)
             for e in seen}
    check(marks == {MARK}, f"every event carries our mark: {marks}")
    seen.clear()
    act(lambda: driver.click(middle, button="left", count=1, modifiers="cmd+shift"))
    downs = got(AppKit.NSEventTypeLeftMouseDown)
    check([e.modifierFlags() & held for e in downs]
          == [AppKit.NSEventModifierFlagCommand | AppKit.NSEventModifierFlagShift],
          "a click with cmd+shift held")
    check(len(got(AppKit.NSEventTypeFlagsChanged)) == 4, "the modifiers were pressed and let go")
    seen.clear()
    act(lambda: driver.click(None, button="right", count=1, modifiers=None))
    act(lambda: driver.click(None, button="middle", count=1, modifiers=None))
    check(len(got(AppKit.NSEventTypeRightMouseDown)) == 1
          and [e.buttonNumber() for e in got(AppKit.NSEventTypeOtherMouseDown)] == [2],
          "right and middle click")
    seen.clear()
    start, end = point(pad, 40, 40), point(pad, 300, 200)
    act(lambda: driver.drag(start, end, modifiers=None, duration_s=0.3))
    drags = got(AppKit.NSEventTypeLeftMouseDragged)
    moved = (sum(e.deltaX() for e in drags), sum(e.deltaY() for e in drags))
    check(len(drags) >= 5 and moved == (260, 160), f"a drag: {len(drags)} steps, {moved} points")

    # scrolling
    natural = Foundation.NSUserDefaults.standardUserDefaults().objectForKey_(
        "com.apple.swipescrolldirection")
    inside = point(rows, 100, 100)

    def scrolled(direction: str) -> tuple[float, float]:
        before = rows.documentVisibleRect().origin
        act(lambda: driver.scroll(inside, direction=direction, amount=3,  # type: ignore[arg-type]
                                  modifiers=None), 0.6)
        after = rows.documentVisibleRect().origin
        return after.x - before.x, after.y - before.y

    down, right, up, left = (scrolled(d) for d in ("down", "right", "up", "left"))
    check(down == (0, 300) and up == (0, -300),
          f"scroll down shows what is below: {down}, up {up} (natural scrolling: {natural})")
    check(right == (300, 0) and left == (-300, 0),
          f"scroll right shows what is to the right: {right}, left {left}")
    for on in (False, True):
        with natural_scrolling(on):
            down, up = scrolled("down"), scrolled("up")
        check(down == (0, 300) and up == (0, -300),
              f"natural scrolling {'on' if on else 'off'}: down {down}, up {up}")

    # keys
    window.makeFirstResponder_(pad)
    seen.clear()
    act(lambda: driver.hold_key("Down", duration_s=0.8, cancel=threading.Event()))
    repeats = [e.isARepeat() for e in got(AppKit.NSEventTypeKeyDown)]
    check(len(repeats) >= 4 and not repeats[0] and all(repeats[1:]),
          f"a held key repeats: {len(repeats)} times")
    check(len(got(AppKit.NSEventTypeKeyUp)) == 1, "and is let go once")

    seen.clear()

    def stopped() -> str:
        threading.Timer(0.3, driver.release_all).start()
        try:
            driver.key("Down", repeat=100)
        except InputCancelled as exc:
            return str(exc)
        return "finished"
    said_so = act(stopped)
    presses = len(got(AppKit.NSEventTypeKeyDown))
    check(0 < presses < 60 and f"after {presses} of 100" in said_so,
          f"Stop ends a repeated key: {said_so}")

    # the next window of an app
    second = AppKit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        ((950, height - 500), (300, 200)), AppKit.NSWindowStyleMaskTitled,
        AppKit.NSBackingStoreBuffered, False)
    second.setReleasedWhenClosed_(False)
    second.setTitle_("another window")
    for each in (window, second):
        each.setLevel_(AppKit.NSNormalWindowLevel)
        each.setCollectionBehavior_(AppKit.NSWindowCollectionBehaviorParticipatesInCycle)
    second.orderFront_(None)

    def switches(press: Callable[[], object]) -> bool:
        window.makeKeyAndOrderFront_(None)
        pump(0.3)
        act(press, 0.6)
        return bool(second.isKeyWindow())

    for layout in ("US", "French", "Spanish-ISO", "German"):
        with layout_in_use(keys, layout) as in_use:
            pump(1.0)
            codes = keys.parse_combo("cmd+`")
            what = f"cmd+` goes to the next window, layout {layout} ({codes})"
            if in_use and any(switches(lambda: driver.key("cmd+`", repeat=1)) for _ in range(2)):
                say("ok", what)
            elif in_use and layout != "German":
                say("FAIL", what)
            else:
                say("skip", f"{what}: no such shortcut on this Mac")
    second.close()
    window.setLevel_(AppKit.NSFloatingWindowLevel)
    window.makeKeyAndOrderFront_(None)
    pump(0.3)

    # typing
    def typed(write: Callable[[], object]) -> str:
        window.makeFirstResponder_(text)
        text.setString_("")
        act(write, 0.4)
        return str(text.string())

    result = typed(lambda: driver.type_text(SHORT))
    check(result == SHORT, f"types {SHORT!r}: {result!r}")
    long = ("It's \"5 < 6\", ñandú, Привет, 日本語, 👨‍👩‍👧 🇩🇪 👍🏽 e\u0301!\n"
            "\tNext line: @#€[]{}|~ OK ") * 3
    began = time.monotonic()
    result = typed(lambda: slow.type_text(long))
    check(result == long, f"types {len(long)} characters in {time.monotonic() - began:.1f} s"
                          + ("" if result == long else f": {result!r}"))
    board = AppKit.NSPasteboard.generalPasteboard()
    board.clearContents()
    board.setString_forType_("what was there", AppKit.NSPasteboardTypeString)
    said: list[str | None] = []
    result = typed(lambda: said.append(driver.type_text(long + "\n")))
    check(result == long + "\n", f"pastes long text ({said})"
                                 + ("" if result == long + "\n" else f": {result!r}"))
    pump(0.5)
    check(board.stringForType_(AppKit.NSPasteboardTypeString) == "what was there",
          "and gives the clipboard back")

    def edited() -> None:
        driver.type_text("abc def")
        driver.key("option+BackSpace", repeat=1)
        driver.key("Left", repeat=2)
        driver.key("G", repeat=2)
        driver.key("Delete", repeat=1)
    result = typed(edited)
    check(result == "abGG ", f"arrows, option+delete, a single letter: {result!r}")
    result = typed(lambda: (driver.type_text("gone"), driver.key("cmd+a", repeat=1),
                            driver.key("BackSpace", repeat=1)))
    check(result == "", f"cmd+a and delete: {result!r}")

    cancel = threading.Event()

    def cut_short() -> str:
        threading.Timer(0.1, cancel.set).start()
        try:
            slow.type_text("x" * 400, cancel=cancel)
        except InputCancelled:
            return "cancelled"
        return "finished"
    result = typed(lambda: said.append(cut_short()))
    check(said[-1] == "cancelled" and 0 < len(result) < 400,
          f"typing stops at once when cancelled: after {len(result)}")

    window.makeFirstResponder_(secret)
    act(lambda: driver.type_text("abc 1"))
    arrived = secret.stringValue() == "abc 1"
    say("ok" if arrived else "skip", "macOS lets us type while secure input is on" if arrived
        else f"with secure input on only {len(secret.stringValue())} of 5 characters arrive")

    # nothing stays behind
    act(lambda: driver.button(down=True))
    act(lambda: driver._press([keys.COMMAND, keys.SHIFT]))
    act(driver.release_all)
    state = Quartz.kCGEventSourceStateCombinedSessionState
    check(not Quartz.CGEventSourceFlagsState(state) & held
          and not Quartz.CGEventSourceButtonState(state, Quartz.kCGMouseButtonLeft),
          "nothing is held after release_all")
    act(lambda: driver.move((10**6, 10**6), duration_s=0))
    say("ok", f"a point off the screen ends at {driver.cursor_position()}")
    window.close()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
