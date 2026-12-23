"""On a real Mac: the overlay, the pill, the composer and the speed card, with TextEdit in front.

Looks at what AppKit and the window server make of them. Moves the pointer, and types and clicks
if this process may. Pictures go to out/.
"""

from __future__ import annotations

import faulthandler
import subprocess
import sys
import time
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
OUT = ROOT / "out"
TIME_LIMIT_S = 55

failed = False


def check(ok: object, what: str) -> None:
    global failed
    failed = failed or not ok
    print(f"{'ok' if ok else 'FAIL'} {what}", flush=True)


def skip(what: str) -> None:
    print(f"skip {what}", flush=True)


def wait(seconds: float, reached: Callable[[], object] = lambda: False) -> bool:
    """Let Qt and AppKit work until ``reached``, at most ``seconds``."""
    from PySide6.QtCore import QCoreApplication

    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        QCoreApplication.processEvents()
        if reached():
            return True
        time.sleep(0.01)
    return bool(reached())


def picture(name: str) -> None:
    subprocess.run(["/usr/sbin/screencapture", "-x", str(OUT / f"{name}.png")],
                   check=False, timeout=10, capture_output=True)


def front() -> str:
    """The app in front, asked of the system rather than of this process."""
    said = subprocess.run(["/usr/bin/lsappinfo", "info", "-only", "name",
                           subprocess.run(["/usr/bin/lsappinfo", "front"], capture_output=True,
                                          text=True, timeout=5).stdout.strip()],
                          capture_output=True, text=True, timeout=5).stdout
    return said.strip().rpartition("=")[2].strip('"')


def move_pointer(x: float, y: float) -> None:
    import Quartz

    Quartz.CGWarpMouseCursorPosition((x, y))
    wait(0.15)


def click(x: float, y: float) -> None:
    import Quartz

    move_pointer(x, y)
    for kind in (Quartz.kCGEventLeftMouseDown, Quartz.kCGEventLeftMouseUp):
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, Quartz.CGEventCreateMouseEvent(
            None, kind, (x, y), Quartz.kCGMouseButtonLeft))
        wait(0.08)
    wait(0.3)


def type_text(text: str) -> None:
    import Quartz

    for char in text:
        for down in (True, False):
            event = Quartz.CGEventCreateKeyboardEvent(None, 0, down)
            Quartz.CGEventKeyboardSetUnicodeString(event, len(char), char)
            Quartz.CGEventSetFlags(event, 0)  # whatever somebody else left held down
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)
            wait(0.03)
    wait(0.3)


def in_textedit(pid: int) -> str:
    """What macOS says is in its text box. Asking TextEdit itself brings up a question."""
    from ApplicationServices import (
        AXUIElementCopyAttributeValue,
        AXUIElementCreateApplication,
        AXUIElementSetMessagingTimeout,
    )

    app = AXUIElementCreateApplication(pid)
    AXUIElementSetMessagingTimeout(app, 0.5)
    error, box = AXUIElementCopyAttributeValue(app, "AXFocusedUIElement", None)
    if error or box is None:
        return ""
    error, value = AXUIElementCopyAttributeValue(box, "AXValue", None)
    return "" if error or value is None else str(value)


def hit(x: float, y: float) -> int:
    """The number of the window a click at this point would go to."""
    import AppKit

    height = AppKit.NSScreen.screens()[0].frame().size.height
    return int(AppKit.NSWindow.windowNumberAtPoint_belowWindowWithWindowNumber_(
        (x, height - y), 0))


def described(number: int) -> Any:
    import Quartz

    listed = Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionOnScreenOnly, 0) or ()
    return next((w for w in listed if w[Quartz.kCGWindowNumber] == number), None)


def floats(name: str, window: Any, level: int) -> None:
    import AppKit
    import Quartz

    wants = (AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
             | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary
             | AppKit.NSWindowCollectionBehaviorStationary
             | AppKit.NSWindowCollectionBehaviorIgnoresCycle)
    check(window.collectionBehavior() == wants, f"{name}: on every Space, beside full screen")
    check(window.styleMask() & AppKit.NSWindowStyleMaskNonactivatingPanel
          and window.respondsToSelector_("_setPreventsActivation:"),
          f"{name}: usable without coming to the front")
    check(not window.hidesOnDeactivate() and not window.canHide(), f"{name}: never hides")
    check(window.sharingType() == AppKit.NSWindowSharingNone, f"{name}: not shared")
    seen = described(window.windowNumber())
    check(seen is not None and seen[Quartz.kCGWindowLayer] == level,
          f"{name}: on screen at level {seen and seen[Quartz.kCGWindowLayer]}, wanted {level}")


def checks() -> None:
    import AppKit
    import Quartz
    from ApplicationServices import AXIsProcessTrusted
    from PySide6.QtGui import QFontInfo, QFontMetricsF, QGuiApplication
    from PySide6.QtWidgets import QApplication

    from tandem.contracts import Review, SessionState, Verdict
    from tandem.host import native, prepare_process
    from tandem.ui import theme
    from tandem.ui.bridge import QtSurface
    from tandem.ui.composer import Composer
    from tandem.ui.dpi import qt_screen_maps
    from tandem.ui.speed_card import SpeedCard
    from tandem.ui.wording import review_card

    OUT.mkdir(exist_ok=True)
    note = OUT / "native.txt"
    note.write_text("")
    prepare_process()
    app = QApplication.instance() or QApplication([])
    assert isinstance(app, QApplication)
    ns = AppKit.NSApplication.sharedApplication()
    check(ns.activationPolicy() == AppKit.NSApplicationActivationPolicyAccessory,
          "no Dock icon, also after Qt has started")

    # where things are
    monitors = native.enum_monitors()
    bounds = [Quartz.CGDisplayBounds(int(m.device)) for m in monitors]
    check(monitors and all(m.rect == (b.origin.x, b.origin.y, b.origin.x + b.size.width,
                                      b.origin.y + b.size.height)
                           for m, b in zip(monitors, bounds, strict=True)),
          f"monitors {[m.rect for m in monitors]}, usable {[m.work for m in monitors]}")
    maps = qt_screen_maps()
    check([(m.phys, m.work, m.dpr) for m in maps] == [(m.rect, m.work, 1.0) for m in monitors],
          f"Qt agrees; sharpness {[s.devicePixelRatio() for s in QGuiApplication.screens()]}")
    move_pointer(300, 200)
    check(native.cursor_pos() == (300, 200), f"pointer at {native.cursor_pos()}")

    # how it looks
    plain, bold = theme.font(14), theme.font(14, weight=theme.QFont.Weight.DemiBold)
    wide = [round(QFontMetricsF(f).horizontalAdvance("What should Claude do?"), 1)
            for f in (plain, bold)]
    check("Segoe" not in QFontInfo(plain).family() and wide[0] < wide[1],
          f"font {QFontInfo(plain).family()!r}, plain and bold are {wide} wide")
    print(f"ok dark mode {theme.system_is_dark()}, animation {native.client_area_animation()}")

    subprocess.run(["/usr/bin/open", "-a", "TextEdit", str(note)], check=True, timeout=20)
    check(wait(15, lambda: front() == "TextEdit"), f"in front: {front()}")
    has_window = wait(15, native.foreground_window)
    wait(1.0)
    editor = native.foreground_window()
    check(0 < editor < 1 << 32 and native.is_window(editor)
          and native.monitor_of_window(editor) == monitors[0],
          f"TextEdit's window is {editor} at {native.window_rect(editor)}")
    if not has_window:
        skip("everything else: it needs a window of another app")
        return

    # overlay and pill
    composer = Composer(speed="auto")
    surface = QtSurface(composer=composer)
    surface.set_state(SessionState.ACTING, "Opening TextEdit")
    surface.annotate([{"type": "box", "rect": [200, 200, 500, 320], "note": "here"}])
    surface.pulse((400, 400), "click")
    surface.cursor_to((500, 420), duration_s=0.2)
    pill, overlay = surface.pill, surface.overlays[0]
    check(wait(3, lambda: pill.isVisible() and overlay.isVisible()), "pill and overlay show")
    wait(0.5)
    glass, capsule = native._own(int(overlay.winId())), native._own(int(pill.winId()))
    check(glass is not None and capsule is not None, "their NSWindows are found")
    floats("overlay", glass, 1000)
    floats("pill", capsule, 1000)
    check(native.window_rect(int(overlay.winId())) == monitors[0].rect, "overlay covers the screen")
    check(surface.capture_excluded, "all of them ask to be left out of screenshots")
    check(glass.ignoresMouseEvents(), "the overlay takes no clicks")
    check(not glass.canBecomeKeyWindow() and not capsule.canBecomeKeyWindow(),
          "neither can have the keyboard")
    check(front() == "TextEdit" and not ns.isActive(), f"still in front: {front()}")
    picture("native-1-overlay-pill")

    g, card = pill.geometry(), pill.card_rect(target=True)
    middle = (g.x() + card.center().x(), g.y() + card.center().y())
    beside = (g.x() + 4, g.y() + 4)
    pill_number = capsule.windowNumber()
    move_pointer(*beside)
    check(hit(*beside) != pill_number, "beside the pill's card clicks go to what is behind it")
    rect = pill.protected_rect()
    check(rect is not None and rect[0] <= middle[0] < rect[2] and rect[1] <= middle[1] < rect[3]
          and rect[3] <= monitors[0].rect[3], f"Claude keeps off {rect}")
    move_pointer(*middle)
    check(hit(*middle) == pill_number and pill._card_hovered, "on its card the pill takes them")
    may_post = Quartz.CGPreflightPostEventAccess()
    stopped: list[bool] = []
    pill.stop_clicked.connect(lambda: stopped.append(True))
    stop = next(b for b in pill._buttons if b.id == "stop").rect.center()
    if may_post:
        click(g.x() + card.x() + stop.x(), g.y() + card.y() + stop.y())
        check(stopped == [True], "a click on Stop stops")
        check(front() == "TextEdit" and not ns.isActive(), f"and leaves {front()} in front")
    else:
        skip("clicking Stop: this process may not click")
    surface.set_state(SessionState.IDLE)
    wait(0.6)

    # composer
    move_pointer(300, 200)
    composer.open()
    mine = int(composer.winId())
    check(wait(1, lambda: native.foreground_window() == mine and composer.isActiveWindow()),
          "the composer has the keyboard")
    # not ns.isActive(): on macOS 15 that is true while a panel of ours has the keyboard
    check(front() == "TextEdit", f"with {front()} still in front")
    check(composer.previous_foreground == editor, "and remembers TextEdit's window")
    wait(0.5)
    check(composer.isVisible(), "it stays")
    floats("composer", native._own(mine), 101)
    if may_post:
        type_text("hello")
        check(composer.editor.toPlainText() == "hello", f"typed {composer.editor.toPlainText()!r}")
    else:
        skip("typing into the composer: this process may not type")
        composer.editor.setPlainText("hello")
    wait(0.2)
    picture("native-2-composer")
    composer.dismiss()
    wait(0.3)
    check(not composer.isVisible() and native.foreground_window() == editor
          and not ns.isActive(),
          f"closed: the keyboard is with {native.foreground_window()} again, {front()} in front")
    if may_post and AXIsProcessTrusted():
        type_text("back")
        pid = described(editor)[Quartz.kCGWindowOwnerPID]
        check(wait(3, lambda: in_textedit(pid).lower() == "back"),
              f"TextEdit got {in_textedit(pid)!r}")
    else:
        skip("typing into TextEdit again: this process may not type or read it")

    composer.open()
    wait(0.6)
    check(composer.editor.toPlainText() == "hello", "the draft is still there")
    if may_post:
        type_text("!")
        check(composer.editor.toPlainText() == "hello!",
              f"typing goes on: {composer.editor.toPlainText()!r}")
        r = native.window_rect(editor)
        assert r is not None
        click(r[0] + 60, r[1] + 80)
        check(wait(1, lambda: not composer.isVisible()), "a click somewhere else closes it")
    composer.dismiss()
    composer.open()
    wait(0.6)
    subprocess.run(["/usr/bin/open", "-a", "Finder"], check=True, timeout=20)
    check(wait(5, lambda: not composer.isVisible()), f"so does another app: {front()} in front")
    composer.dismiss()
    subprocess.run(["/usr/bin/open", "-a", "TextEdit"], check=True, timeout=20)
    wait(5, lambda: front() == "TextEdit" and native.foreground_window() == editor)

    # the composer while a card is up
    pill.show_review(review_card(Review(Verdict.HANDOFF, "This page asks for a password"),
                                 "Sign in"), None)
    surface.set_state(SessionState.PAUSED, "Paused while you type")
    composer.open()
    wait(0.6)
    g, card = composer.geometry(), composer._card_rect()
    middle = (g.x() + card.center().x(), g.y() + card.center().y())
    g = pill.geometry()
    check(pill.card_rect(target=True).contains(middle[0] - g.x(), middle[1] - g.y()),
          "a card on the pill is where the composer opens")
    move_pointer(*middle)
    check(hit(*middle) == native._own(mine).windowNumber(), "the composer is in front of it")
    floats("pill under the composer", capsule, 100)
    composer.dismiss()
    wait(0.3)
    check(hit(*middle) == pill_number, "with the composer closed the card takes clicks")
    floats("pill afterwards", capsule, 1000)
    surface.set_state(SessionState.IDLE)
    wait(0.6)

    # speed card
    tip = SpeedCard("auto")
    tip.present()
    wait(0.6)
    ours = native._own(int(tip.winId()))
    check(ours is not None and ours.isVisible() and not ours.isKeyWindow()
          and front() == "TextEdit", "the speed card shows and leaves the keyboard alone")
    check(tip.frameGeometry().top() >= monitors[0].work[1], f"at {tip.frameGeometry()}")
    picture("native-3-speed-card")
    tip.close()
    wait(0.2)

    # a normal window, as Setup is
    from PySide6.QtWidgets import QWidget

    normal = QWidget()
    normal.resize(400, 200)
    normal.show()
    native.tint_title_bar(int(normal.winId()), (41, 37, 34), (242, 236, 229), dark=True)
    native.set_foreground(int(normal.winId()))
    came = wait(3, lambda: ns.isActive() and native.foreground_window() == int(normal.winId()))
    check(came, f"a normal window comes to the front: {front()}")
    picture("native-4-normal-window")
    check(native.set_foreground(editor) and wait(3, lambda: front() == "TextEdit"),
          f"and gives way again: {front()}")
    normal.close()
    surface.close()


def main() -> int:
    if sys.platform != "darwin":
        print("skip native: needs a Mac")
        return 0
    faulthandler.dump_traceback_later(TIME_LIMIT_S, exit=True)  # and say where it was stuck
    try:
        checks()
    except Exception:
        check(False, traceback.format_exc())
    finally:
        subprocess.run(["/usr/bin/pkill", "-x", "TextEdit"], check=False)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
