"""On a real Mac: does tandem notice a hand on the mouse and keyboard, tell it from its own input,
and hear its hotkeys? The "hand" is events without tandem's mark.

Opens a small window of its own, moves the pointer, clicks in that window and presses harmless
keys. Other programs with the same hotkey or a password box are this script again, started with
"hold", "share" or "password". Leaves out/watchdog.log.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

OUT = Path("out")
HOTKEY = "ctrl+shift+space"
SPACE, F18, ESC, CONTROL, SHIFT, LETTER = 0x31, 0x4F, 0x35, 0x3B, 0x38, 0x00
WINDOW = (200, 200, 300, 200)  # x, y, width, height in points
LIMIT_S = 55.0
failed = False


def say(result: str, what: str) -> None:
    global failed
    failed = failed or result == "FAIL"
    print(f"{result} {what}", flush=True)


def check(good: bool, what: str) -> None:
    say("ok" if good else "FAIL", what)


def give_up() -> None:
    say("FAIL", f"still running after {LIMIT_S:.0f} s")
    os._exit(1)


def qt_app() -> Any:
    import AppKit
    from PySide6.QtWidgets import QApplication

    app = QApplication([])
    AppKit.NSApplication.sharedApplication().setActivationPolicy_(
        AppKit.NSApplicationActivationPolicyAccessory)
    return app


def pump(seconds: float, until: Callable[[], bool] = lambda: False) -> bool:
    """Runs Qt's event loop, as the app does. True as soon as ``until`` is."""
    from PySide6.QtCore import QEventLoop, QTimer

    end = time.monotonic() + seconds
    while time.monotonic() < end and not until():
        loop = QEventLoop()
        QTimer.singleShot(20, loop.quit)
        loop.exec()
    return until()


def another_app_with_the_hotkey(exclusive: bool) -> None:
    _app = qt_app()
    from tandem.mac import watchdog

    _hotkeys = watchdog._Hotkeys(lambda _hid: print("heard", flush=True))
    options = watchdog._EXCLUSIVE if exclusive else watchdog._SHARED
    error, _ = watchdog._carbon_register(1, *watchdog.parse_hotkey(HOTKEY), options)
    print(f"error {error}" if error else "ready", flush=True)
    pump(LIMIT_S)


def another_app_with_a_password_box() -> None:
    """Says how much is in it, whenever that changes."""
    import AppKit
    from PyObjCTools import AppHelper

    app = AppKit.NSApplication.sharedApplication()
    app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyRegular)
    window = AppKit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        ((600, 300), (400, 120)), AppKit.NSWindowStyleMaskTitled, AppKit.NSBackingStoreBuffered,
        False)
    box = AppKit.NSSecureTextField.alloc().initWithFrame_(((20, 40), (360, 28)))
    window.contentView().addSubview_(box)
    window.makeKeyAndOrderFront_(None)
    app.activateIgnoringOtherApps_(True)
    window.makeFirstResponder_(box)

    def tell(before: int) -> None:
        length = len(box.stringValue())
        if length != before:
            print(length, flush=True)
        AppHelper.callLater(0.05, tell, length)

    tell(-1)
    AppHelper.callLater(LIMIT_S, lambda: os._exit(0))
    app.run()


class Other:
    """Another program, and what it says."""

    def __init__(self, part: str) -> None:
        self.said: list[str] = []
        self.process = subprocess.Popen([sys.executable, __file__, part], stdout=subprocess.PIPE,
                                        text=True)  # fmt: skip
        threading.Thread(target=self._listen, daemon=True).start()

    def _listen(self) -> None:
        assert self.process.stdout is not None
        self.said.extend(line.strip() for line in self.process.stdout)

    def says(self, what: str, seconds: float) -> bool:
        return pump(seconds, lambda: what in self.said)

    def close(self) -> None:
        self.process.kill()
        self.process.wait()


class Hand:
    """Input as if from a person: without tandem's mark."""

    def __init__(self) -> None:
        import Quartz

        self.q = Quartz
        self.source = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStateHIDSystemState)

    def _post(self, event: Any) -> None:
        self.q.CGEventPost(self.q.kCGHIDEventTap, event)
        pump(0.03)

    def mouse(self, kind: int, x: int, y: int) -> None:
        self._post(self.q.CGEventCreateMouseEvent(self.source, kind, (x, y), 0))

    def click(self, x: int, y: int) -> None:
        self.mouse(self.q.kCGEventLeftMouseDown, x, y)
        self.mouse(self.q.kCGEventLeftMouseUp, x, y)

    def scroll(self) -> None:
        self._post(self.q.CGEventCreateScrollWheelEvent(
            self.source, self.q.kCGScrollEventUnitLine, 1, -2))

    def key(self, code: int, *, flags: int = 0, seconds: float = 0.08) -> None:
        for down in (True, False):
            event = self.q.CGEventCreateKeyboardEvent(self.source, code, down)
            self.q.CGEventSetFlags(event, flags)
            self._post(event)
            if down:
                pump(seconds)

    def hotkey(self) -> None:
        control, shift = self.q.kCGEventFlagMaskControl, self.q.kCGEventFlagMaskShift
        for code, down, flags in ((CONTROL, True, control), (SHIFT, True, control | shift)):
            self._post(self._modifier(code, down, flags))
        self.key(SPACE, flags=control | shift)
        for code, down, flags in ((SHIFT, False, control), (CONTROL, False, 0)):
            self._post(self._modifier(code, down, flags))

    def _modifier(self, code: int, down: bool, flags: int) -> Any:
        event = self.q.CGEventCreateKeyboardEvent(self.source, code, down)
        self.q.CGEventSetType(event, self.q.kCGEventFlagsChanged)
        self.q.CGEventSetFlags(event, flags)
        return event


def another_app_has_it(module: Any) -> None:
    other = Other("hold")
    try:
        check(other.says("ready", 10), f"another app takes {HOTKEY} for itself: {other.said}")
        check(not module.hotkey_free(HOTKEY), "then it isn't free for us")
    finally:
        other.close()
    check(pump(3, lambda: module.hotkey_free(HOTKEY)), "and it is once that app is gone")


def something_to_click_on() -> Any:
    """Not a Qt window: on a macOS 26 test machine Qt hung when one of its own became key."""
    import AppKit

    x, y, width, height = WINDOW
    top = AppKit.NSScreen.screens()[0].frame().size.height
    panel = AppKit.NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
        ((x, top - y - height), (width, height)),
        AppKit.NSWindowStyleMaskBorderless | AppKit.NSWindowStyleMaskNonactivatingPanel,
        AppKit.NSBackingStoreBuffered, False)
    panel.setLevel_(AppKit.NSFloatingWindowLevel)
    panel.orderFrontRegardless()
    return panel


def main() -> int:
    if sys.platform != "darwin":
        print("skip watchdog: needs a Mac")
        return 0
    if sys.argv[1:] == ["password"]:
        another_app_with_a_password_box()
        return 0
    if sys.argv[1:]:
        another_app_with_the_hotkey(exclusive=sys.argv[1] == "hold")
        return 0
    OUT.mkdir(exist_ok=True)
    logging.basicConfig(filename=OUT / "watchdog.log", filemode="w", level=logging.DEBUG)
    timer = threading.Timer(LIMIT_S, give_up)
    timer.daemon = True
    timer.start()
    _app = qt_app()

    import Quartz
    from ApplicationServices import AXIsProcessTrusted

    from tandem.mac import watchdog as module
    from tandem.mac.inputs import MARK, MacInputDriver

    # hotkeys
    check(module.hotkey_free(HOTKEY), f"{HOTKEY} is free")
    system = [s for s in module._system_shortcuts() if s.get("kHISymbolicHotKeyEnabled")]
    check(bool(system), f"macOS names its own shortcuts: {len(system)} in use")
    spotlight = any(s.get("kHISymbolicHotKeyCode") == SPACE
                    and s.get("kHISymbolicHotKeyModifiers") == module.MOD_CMD for s in system)
    if spotlight:
        check(not module.hotkey_free("cmd+space"), "cmd+space belongs to macOS")
    else:
        say("skip", "cmd+space: macOS doesn't use it here")
    another_app_has_it(module)
    sharing = Other("share")
    check(sharing.says("ready", 10), f"another app has {HOTKEY} the ordinary way: {sharing.said}")

    heard: list[str] = []
    errors: list[str] = []
    seen: list[tuple[int, bool]] = []  # kind, ours

    class Watch(module.InputWatchdog):  # type: ignore[misc, name-defined]
        def _decide(self, kind: int, event: Any, now: float) -> list[str]:
            mark = Quartz.CGEventGetIntegerValueField(event, Quartz.kCGEventSourceUserData)
            seen.append((kind, mark == MARK))
            return super()._decide(kind, event, now)

    watch = Watch(
        hotkey=HOTKEY, takeover_move_px=40, double_esc_s=2.5,
        on_takeover=heard.append, on_esc_once=lambda: heard.append("esc"),
        on_stop=lambda: heard.append("stop"), on_hotkey=lambda: heard.append("hotkey"),
        on_hotkey_error=errors.append,
        extra_hotkeys={"ctrl+alt+v": lambda: heard.append("voice")},
    )

    def hears(what: list[str], name: str, seconds: float = 1.5) -> None:
        pump(seconds, lambda: bool(what) and heard == what)
        pump(0.15)  # nothing more may come
        check(heard == what, f"{name}: {heard}")
        heard.clear()

    allowed = AXIsProcessTrusted() or Quartz.CGPreflightListenEventAccess()
    began = time.monotonic()
    try:
        watch.start()
        check(bool(allowed), f"the tap is on after {(time.monotonic() - began) * 1000:.0f} ms")
    except OSError as exc:
        check(not allowed, f"no tap: {exc}")
    check(not errors, f"both hotkeys are registered {errors or ''}")
    if not allowed or not AXIsProcessTrusted():
        watch.stop()
        sharing.close()
        check(module.hotkey_free(HOTKEY), "stop gives the hotkey back")
        say("skip", "mouse and keyboard: this Mac doesn't allow Accessibility here")
        return 1 if failed else 0

    window = something_to_click_on()
    pump(0.5)
    x, y = WINDOW[0] + WINDOW[2] // 2, WINDOW[1] + WINDOW[3] // 2
    hand, driver = Hand(), MacInputDriver()
    try:
        # a hand
        hand.mouse(Quartz.kCGEventMouseMoved, x, y)
        pump(0.2)
        watch.arm()
        hand.mouse(Quartz.kCGEventMouseMoved, x + 20, y)
        hears([], "a nudge isn't taking over", 0.2)
        hand.mouse(Quartz.kCGEventMouseMoved, x + 60, y)
        hears(["mouse"], "moving the mouse")
        for name, act, reason in (("a click", lambda: hand.click(x, y), "click"),
                                  ("scrolling", hand.scroll, "click"),
                                  ("a key", lambda: hand.key(F18), "key")):
            watch.arm()
            act()
            hears([reason], name)
        watch.disarm()
        hand.hotkey()
        hears(["hotkey"], "the hotkey")
        # On macOS 15 the other app may get it only together with the next key: late, not lost.
        if not sharing.says("heard", 1):
            hand.hotkey()
            hears(["hotkey"], "the hotkey again")
            pump(1, lambda: sharing.said.count("heard") == 2)
            check(sharing.said.count("heard") == 2,
                  f"the other app hears both, late: {sharing.said}")
        else:
            check(True, f"the other app still hears it too: {sharing.said}")
        sharing.close()

        # tandem's own hands
        watch.set_session_active(True)
        pump(0.5)
        watch.arm()
        pump(0.3)
        seen.clear()
        before = watch.last_physical_input
        driver.move((x - 60, y - 30), duration_s=0.1)
        driver.click((x, y), button="left", count=2, modifiers=None)
        driver.drag((x - 50, y), (x + 50, y), modifiers=None, duration_s=0.2)
        driver.scroll((x, y), direction="down", amount=2, modifiers=None)
        driver.key("cmd+shift+f18", repeat=1)
        driver.key("escape", repeat=2)
        hears([], "tandem's own input isn't taking over", 0.6)
        foreign = sorted({kind for kind, ours in seen if not ours})
        check(any(ours for _, ours in seen) and not foreign,
              f"every one of its {len(seen)} events has the mark, without: {foreign}")
        check(watch.last_physical_input == before, "nor does it count as someone being there")
        watch.disarm()

        # stopping
        hand.key(ESC)
        hears(["esc"], "Esc once")
        hand.key(ESC)
        hears(["stop"], "Esc again")

        # staying alive
        old = watch._tap
        assert old is not None
        Quartz.CGEventTapEnable(old.port, False)
        check(pump(2, lambda: bool(Quartz.CGEventTapIsEnabled(old.port))),
              "a tap that is switched off comes back")
        watch.set_session_active(False)
        watch.set_session_active(True)
        check(pump(2, lambda: watch._tap is not None and watch._tap is not old),
              "a new task gets a new tap")
        hand.key(ESC)
        hears(["esc"], "which reports an Esc once")
        watch.set_session_active(False)
        watch.set_session_active(True)
        pump(0.6)
        password_box(module, watch, hand, driver, heard, seen)
    finally:
        driver.release_all()
        watch.stop()
        sharing.close()
        window.orderOut_(None)
    check(watch._thread is None and watch._loop is None, "stop ends the thread")
    check(module.hotkey_free(HOTKEY), "and gives the hotkey back")
    return 1 if failed else 0


def password_box(module: Any, watch: Any, hand: Hand, driver: Any, heard: list[str],
                 seen: list[tuple[int, bool]]) -> None:  # fmt: skip
    """macOS hides the keyboard from everybody who listens while someone types a password."""
    from ctypes import c_bool

    hidden = module._carbon().IsSecureEventInputEnabled
    hidden.argtypes, hidden.restype = [], c_bool
    box = Other("password")
    try:
        if not pump(10, hidden):
            say("skip", f"password box: it doesn't have the keyboard {box.said}")
            return
        pump(0.5)
        seen.clear()
        heard.clear()
        idle = 0.0
        hand.key(LETTER)
        for _ in range(10):
            pump(0.2)
            hand.key(LETTER)
            idle = max(idle, time.monotonic() - watch.last_physical_input)
        check(box.says("11", 2) and not seen,
              f"someone types a password: {box.said[-1:]} letters, the tap saw {len(seen)}")
        check(idle < 1.0 and not heard, f"they never look idle: {idle:.2f} s at most, {heard}")

        pump(0.4)
        watch.arm()
        before = watch.last_physical_input
        for _ in range(3):
            driver.type_text("abc")
            driver.key("a", repeat=2)
        check(box.says("26", 2), f"tandem types there too: {box.said[-1:]} letters")
        hears_nothing = not pump(0.5, lambda: bool(heard))
        check(hears_nothing and watch.last_physical_input == before,
              f"which isn't the person taking over: {heard}")
        hand.key(LETTER)
        check(pump(1, lambda: heard == ["key"]), f"but their next letter is: {heard}")
        watch.disarm()

        heard.clear()
        hand.key(ESC, seconds=0.12)
        check(pump(1, lambda: heard == ["esc"]), f"their Esc there: {heard}")
        heard.clear()
        driver.key("escape", repeat=1)
        check(not pump(0.5, lambda: bool(heard)), f"tandem's own Esc there isn't theirs: {heard}")
        hand.hotkey()
        check(pump(1.5, lambda: heard == ["hotkey"]), f"the hotkey there: {heard}")
    finally:
        box.close()


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    os._exit(code)
