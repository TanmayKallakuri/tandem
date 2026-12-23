"""On a real Mac: what tandem reads from a small program of its own, from Finder, from a question
macOS asks, and from a page in Chrome and in Safari.

Opens and closes windows; clicks and types nothing. Needs Accessibility.
"""

from __future__ import annotations

import json
import os
import plistlib
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

OUT = Path("out")
TITLE = "tandem try-out"
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
PAGE = """<!doctype html><meta charset="utf-8"><title>Try-out shop</title>
<body style="font: 20px sans-serif">
<p><label>Password <input type="password" autofocus></label>
<p><button style="padding: 20px"><span><b>Place</b> order</span></button>
<p><a href="#terms">Read the terms</a>"""
# Keeps the keyboard to itself from the background, as some password managers do.
HOLDS_KEYBOARD = """import ctypes, sys, AppKit
carbon = ctypes.CDLL("/System/Library/Frameworks/Carbon.framework/Carbon")
print(carbon.EnableSecureEventInput(), flush=True)
sys.stdin.readline()
carbon.DisableSecureEventInput()"""
NOTICE = """import CoreFoundation as cf
cf.CFUserNotificationDisplayNotice(15, cf.kCFUserNotificationNoteAlertLevel, None, None, None,
                                   "Try-out", "Nothing to worry about", "Fine")
import time
time.sleep(15)"""
failed = False


def say(result: str, what: str) -> None:
    global failed
    failed = failed or result == "FAIL"
    print(f"{result} {what}", flush=True)


def check(good: bool, what: str) -> None:
    say("ok" if good else "FAIL", what)


def pump(seconds: float) -> None:
    import Foundation

    until = Foundation.NSDate.dateWithTimeIntervalSinceNow_(seconds)
    Foundation.NSRunLoop.currentRunLoop().runUntilDate_(until)


# --------------------------------------------------------------------------- the other program


def other_program() -> None:
    """A window with a few controls. Says where they are, then does what it reads."""
    import AppKit
    from PyObjCTools import AppHelper

    app = AppKit.NSApplication.sharedApplication()
    app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyRegular)
    style = AppKit.NSWindowStyleMaskTitled | AppKit.NSWindowStyleMaskClosable
    top = AppKit.NSScreen.screens()[0].frame().size.height

    def new_window(area: Any, title: str) -> Any:
        window = AppKit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            area, style, AppKit.NSBackingStoreBuffered, False)
        window.setReleasedWhenClosed_(False)
        window.setTitle_(title)
        return window

    window = new_window(((200, top - 560), (420, 300)), TITLE)
    name = AppKit.NSTextField.alloc().initWithFrame_(((20, 240), (300, 24)))
    name.setPlaceholderString_("Your name")
    name.setStringValue_("typed before")
    secret = AppKit.NSSecureTextField.alloc().initWithFrame_(((20, 200), (300, 24)))
    secret.setPlaceholderString_("Password")
    order = AppKit.NSButton.buttonWithTitle_target_action_("Place order", None, None)
    order.setFrame_(((20, 140), (160, 32)))
    remember = AppKit.NSButton.checkboxWithTitle_target_action_("Remember me", None, None)
    remember.setFrame_(((20, 100), (160, 24)))
    colour = AppKit.NSPopUpButton.alloc().initWithFrame_pullsDown_(((20, 60), (160, 26)), False)
    colour.addItemsWithTitles_(["Blue", "Red"])
    controls = {"name": name, "secret": secret, "order": order, "remember": remember,
                "colour": colour}
    for control in controls.values():
        window.contentView().addSubview_(control)
    sheet = new_window(((0, 0), (300, 120)), "")
    where: dict[str, Any] = {}
    window.makeKeyAndOrderFront_(None)
    for key, control in controls.items():
        area = window.convertRectToScreen_(control.convertRect_toView_(control.bounds(), None))
        where[key] = (round(area.origin.x + area.size.width / 2),
                      round(top - area.origin.y - area.size.height / 2))
    where["number"] = int(window.windowNumber())

    def obey(order: str) -> None:
        if order == "sheet":
            window.beginSheet_completionHandler_(sheet, None)
        elif order == "end sheet":
            window.endSheet_(sheet)
        elif order == "front":
            app.activateIgnoringOtherApps_(True)
        else:
            window.makeFirstResponder_(controls[order])

    def listen() -> None:
        for line in sys.stdin:
            AppHelper.callAfter(obey, line.strip())
        os._exit(0)

    app.activateIgnoringOtherApps_(True)
    print(json.dumps(where), flush=True)
    threading.Thread(target=listen, daemon=True).start()
    app.run()


# --------------------------------------------------------------------------- the checks


def _named(name: str, found: Any) -> bool:
    return found is not None and found.name == name


class Tryout:
    def __init__(self) -> None:
        from tandem.mac import inspect

        self.module = inspect
        self.inspector = inspect.AxInspector()
        self.pool = ThreadPoolExecutor(1)

    def work[T](self, job: Callable[[], T]) -> T:
        """Run it on a worker thread, as tandem does, with a living main thread."""
        doing = self.pool.submit(job)
        while not doing.done():
            pump(0.01)
        return doing.result()

    def until[T](self, look: Callable[[], T], good: Callable[[T], bool], seconds: float) -> T:
        end = time.monotonic() + seconds
        while not good(found := self.work(look)) and time.monotonic() < end:
            pump(0.1)
        return found

    def outline(self) -> str:
        return self.inspector.outline(max_nodes=60, to_frame=lambda p: p)

    # ---- its own program

    def program(self) -> None:
        insp = self.inspector
        process = subprocess.Popen([sys.executable, __file__, "window"], text=True,
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        assert process.stdin is not None and process.stdout is not None

        def tell(order: str) -> None:
            print(order, file=process.stdin, flush=True)

        try:
            where = json.loads(process.stdout.readline())
            front = self.until(insp.foreground, lambda f: f.window_title == TITLE, 10)
            check(front.window_title == TITLE and front.process_id == process.pid
                  and front.window_class == "", f"front window {front}")
            number = self.work(insp.foreground_hwnd)
            check(number == where["number"], f"its number {number}, wanted {where['number']}")
            self.ways()
            began = time.perf_counter()
            for _ in range(20):
                insp.foreground()
            say("ok", f"foreground takes {(time.perf_counter() - began) * 50:.1f} ms")

            for key, kind, name in (("order", "ButtonControl", "Place order"),
                                    ("remember", "CheckBoxControl", "Remember me"),
                                    ("colour", "ComboBoxControl", "Blue"),
                                    ("name", "EditControl", "Your name"),
                                    ("secret", "EditControl", "Password")):
                target = self.work(partial(insp.target_at, tuple(where[key])))
                check(target is not None and (target.control_type, target.name) == (kind, name)
                      and target.is_password == (key == "secret")
                      and target.window_title == TITLE, f"at {key}: {target}")

            for key, name in (("name", "Your name"), ("secret", "Password")):
                tell(key)
                focused = self.until(insp.focused, partial(_named, name), 5)
                check(focused is not None and focused.control_type == "EditControl"
                      and focused.name == name and focused.value is None
                      and focused.is_password == (key == "secret"), f"focus on {key}: {focused}")
            say("ok", f"secure input belongs to {self.module._secure_input_pid()}, "
                      f"the program is {process.pid}")

            began = time.perf_counter()
            outline = self.work(self.outline)
            (OUT / "outline-program.txt").write_text(outline, encoding="utf-8")
            check('Button "Place order"' in outline and 'CheckBox "Remember me"' in outline
                  and "typed before" not in outline,
                  f"outline in {(time.perf_counter() - began) * 1000:.0f} ms")

            self.overlay(tuple(where["order"]), front.process_name)

            tell("sheet")
            front = self.until(insp.foreground, lambda f: f.window_class == "AXSheet", 5)
            check(front.window_class == "AXSheet" and front.window_title == TITLE,
                  f"with a sheet: {front}")
            # It is there for Accessibility a moment before the window server has it.
            number = self.until(insp.foreground_hwnd, lambda n: n != where["number"], 3)
            check(number not in (0, where["number"]), f"a sheet has its own number: {number}")
            tell("end sheet")
            self.until(insp.foreground, lambda f: f.window_class == "", 5)

            # Without a turning run loop, as in `tandem check`.
            subprocess.run(["/usr/bin/open", "-a", "Finder"], check=False)
            time.sleep(1.5)
            front = insp.foreground()
            check(front.process_name == "finder", f"Finder came to the front: {front}")
            self.ways()
            tell("front")
        finally:
            process.stdin.close()
            process.wait(5)

    def ways(self) -> None:
        """What each way of asking for the front app says. Only to read, not a check."""
        import AppKit

        said = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
        serial = None
        try:
            _, serial = self.module.Ax.GetFrontProcess(None)
            _, old = self.module.Ax.GetProcessPID(serial, None)
        except Exception as exc:
            old = f"{type(exc).__name__}: {exc}"
        top = [w.pid for w in self.module._on_screen() if w.layer == 0][:3]
        say("ok", f"front app: NSWorkspace {said and said.processIdentifier()}, "
                  f"GetFrontProcess {old}, top windows of {top}")

    def overlay(self, at: tuple[int, int], process: str) -> None:
        """With a see-through window of ours over everything, as tandem has while it works."""
        import AppKit

        screen = AppKit.NSScreen.screens()[0].frame()
        window = AppKit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            screen, AppKit.NSWindowStyleMaskBorderless, AppKit.NSBackingStoreBuffered, False)
        window.setReleasedWhenClosed_(False)
        window.setOpaque_(False)
        window.setBackgroundColor_(AppKit.NSColor.clearColor())
        window.setIgnoresMouseEvents_(True)
        window.setLevel_(AppKit.NSScreenSaverWindowLevel)
        window.orderFrontRegardless()
        pump(0.5)
        target = self.work(lambda: self.inspector.target_at(at))
        check(target is not None and target.name == "Place order", f"below our overlay: {target}")
        front = self.work(self.inspector.foreground)
        check(front.process_name == process, f"our overlay isn't in front: {front.process_name}")
        window.setIgnoresMouseEvents_(False)
        window.setFrame_display_(((at[0] - 50, screen.size.height - at[1] - 50), (100, 100)), True)
        window.setBackgroundColor_(AppKit.NSColor.redColor())
        pump(0.5)
        target = self.work(lambda: self.inspector.target_at(at))
        check(target is not None and target.process_id == os.getpid(), f"our own window: {target}")
        window.orderOut_(None)
        pump(0.3)

    # ---- Finder, and what macOS itself asks

    def view(self, pid: int, digit: str) -> bool:
        """Choose "as List" (cmd+2) or "as Columns" (cmd+3) from Finder's menu."""
        ax, ask = self.module.Ax, self.module._maybe
        bar = ask(ax.AXUIElementCreateApplication(pid), "AXMenuBar")
        for title in ask(bar, "AXChildren") or ():
            for menu in ask(title, "AXChildren") or ():
                for item in ask(menu, "AXChildren") or ():
                    if ask(item, "AXMenuItemCmdChar") == digit and (
                            ask(item, "AXMenuItemCmdModifiers") == 0):
                        ax.AXUIElementPerformAction(item, "AXPress")
                        pump(1.0)
                        return True
        return False

    def parts(self, el: Any, role: str) -> list[Any]:
        """Everything of that role in ``el``."""
        found: list[Any] = []
        queue = [el]
        while queue and len(found) < 200:
            el = queue.pop(0)
            if self.module._maybe(el, "AXRole") == role:
                found.append(el)
            queue += self.module._elements(self.module._maybe(el, "AXChildren"))
        return found

    def middle(self, el: Any) -> tuple[int, int]:
        area = self.module._rect(self.module._read(el, ("AXPosition", "AXSize")))
        assert area is not None
        return (area[0] + area[2]) // 2, (area[1] + area[3]) // 2

    def finder(self) -> None:
        insp, module = self.inspector, self.module
        with tempfile.TemporaryDirectory() as folder:
            place = Path(folder, "try-out files")
            place.mkdir()
            (place / "setup.command").write_text("exit 0", encoding="utf-8")
            subprocess.run(["/usr/bin/open", str(place)], check=False)
            front = self.until(insp.foreground, lambda f: f.window_title == place.name, 10)
            if front.window_title != place.name:
                say("skip", f"Finder didn't show the folder: {front}")
                return
            app = module.Ax.AXUIElementCreateApplication(front.process_id)

            def files() -> list[Any]:
                return [el for el in self.parts(module._maybe(app, "AXFocusedWindow"),
                                                "AXTextField")
                        if module._maybe(el, "AXFilename") == "setup.command"]

            if self.view(front.process_id, "2") and (found := self.work(files)):
                cell = module._maybe(found[0], "AXParent")
                row = module._maybe(cell, "AXParent")
                for column in self.parts(row, "AXCell"):
                    at = self.middle(column)
                    target = self.work(partial(insp.target_at, at))
                    check(_named("setup.command", target), f"Finder's list, at {at}: {target}")
            else:
                say("FAIL", "no file in Finder's list")
            outline = self.work(self.outline)
            (OUT / "outline-finder.txt").write_text(outline, encoding="utf-8")
            rows = [x for x in outline.splitlines() if x.startswith("TreeItem")]
            check(all('"' in x for x in rows) and outline.count('"setup.command"') == 1
                  and outline.count('"Applications"') <= 1,
                  f"Finder's {len(rows)} rows have one line each: {rows[-1:]}")

            if self.view(front.process_id, "3") and (found := self.work(files)):
                target = self.work(partial(insp.target_at, self.middle(found[0])))
                check(_named("setup.command", target), f"Finder's columns: {target}")
            else:
                say("FAIL", "no file in Finder's columns")

            holder = subprocess.Popen([sys.executable, "-c", HOLDS_KEYBOARD], text=True,
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            assert holder.stdin is not None and holder.stdout is not None
            holder.stdout.readline()
            focused = self.work(insp.focused)
            check(module._secure_input_pid() == front.process_id and focused is not None
                  and not focused.is_password, f"while a program holds the keyboard: {focused}")
            holder.stdin.close()
            holder.wait(5)

            for window in module._elements(module._maybe(app, "AXWindows")):
                if module._maybe(window, "AXTitle") == place.name and (
                        button := module._maybe(window, "AXCloseButton")) is not None:
                    module.Ax.AXUIElementPerformAction(button, "AXPress")

    def questions(self) -> None:
        """An app from the internet that nobody signed, and a program without windows that has
        something to say."""
        with tempfile.TemporaryDirectory() as folder:
            app = Path(folder, "Try-out.app")
            program = app / "Contents" / "MacOS" / "Try-out"
            program.parent.mkdir(parents=True)
            program.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            program.chmod(0o755)
            (app / "Contents" / "Info.plist").write_bytes(plistlib.dumps({
                "CFBundleExecutable": "Try-out", "CFBundleIdentifier": "app.tandem.try-out",
                "CFBundlePackageType": "APPL"}))
            subprocess.run(["/usr/bin/xattr", "-w", "com.apple.quarantine",
                            "0083;00000000;Safari;", str(app)], check=False)
            self.question("CoreServicesUIAgent", "/usr/bin/open", str(app))
        self.question("UserNotificationCenter", sys.executable, "-c", NOTICE)

    def question(self, asker: str, *command: str) -> None:
        insp, name = self.inspector, asker.lower()
        before = self.work(insp.foreground_hwnd)
        asking = subprocess.Popen(command, stderr=subprocess.DEVNULL)
        try:
            focused = self.until(
                insp.focused, lambda f: f is not None and f.process_name == name, 5)
            if focused is None or focused.process_name != name:
                shown = [w for w in self.module._on_screen()
                         if self.module.process_name_for(w.pid) == name]
                say("skip", f"{asker} didn't take the keyboard: {focused}, its windows {shown}")
                return
            # While it opens, the window behind it may still count as the one in front.
            front = self.until(insp.foreground, lambda f: f.process_name == name, 2)
            number = self.work(insp.foreground_hwnd)
            check(front.process_name == name and number not in (0, before),
                  f"macOS asks: {front}, number {number}, before {before}")
            outline = self.work(self.outline)
            (OUT / f"outline-{name}.txt").write_text(outline, encoding="utf-8")
            check("Button" in outline and name in outline.splitlines()[0],
                  f"the question has {len(outline.splitlines())} lines")
        finally:
            subprocess.run(["/usr/bin/killall", asker], capture_output=True, check=False)
            asking.terminate()
            asking.wait(5)

    # ---- browsers

    def browser(self, name: str, start: Callable[[str], object]) -> None:
        insp = self.inspector
        with tempfile.TemporaryDirectory() as folder:
            page = Path(folder, "shop.html")
            page.write_text(PAGE, encoding="utf-8")
            began = time.monotonic()
            start(str(page))
            front = self.until(insp.foreground, lambda f: "Try-out shop" in f.window_title, 15)
            if front.process_name != name or "Try-out shop" not in front.window_title:
                say("skip", f"{name} didn't show the page: {front}")
                return
            outline = self.until(self.outline, lambda o: "Place order" in o, 8)
            (OUT / f"outline-{name.replace(' ', '-')}.txt").write_text(outline, encoding="utf-8")
            check('Button "Place order"' in outline and '"Read the terms"' in outline,
                  f"{name} describes the page {time.monotonic() - began:.1f} s after it started")
            line = next((x for x in outline.splitlines() if '"Place order"' in x), "")
            if line:
                x, y = line.split("@ (")[1].split(")")[0].split(", ")
                target = self.work(lambda: insp.target_at((int(x), int(y))))
                check(target is not None and target.name == "Place order"
                      and target.control_type == "ButtonControl" and target.process_name == name,
                      f"{name}, at the button: {target}")
            focused = self.until(insp.focused, lambda f: f is not None and f.is_password, 3)
            check(focused is not None and focused.is_password and focused.process_name == name,
                  f"{name}, focus on the password: {focused}")

    def chrome(self) -> None:
        if not Path(CHROME).exists():
            say("skip", "Chrome isn't here")
            return
        started: list[subprocess.Popen[bytes]] = []
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:
            try:
                self.browser("google chrome", lambda page: started.append(subprocess.Popen(
                    [CHROME, f"--user-data-dir={profile}", "--no-first-run",
                     "--no-default-browser-check", f"file://{page}"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)))
            finally:
                for process in started:
                    process.terminate()
                    process.wait(5)

    def safari(self) -> None:
        if subprocess.run(["/usr/bin/pgrep", "-x", "Safari"], capture_output=True,
                          check=False).returncode == 0:
            say("skip", "Safari is open already")
            return
        try:
            self.browser("safari", lambda page: subprocess.run(
                ["/usr/bin/open", "-a", "Safari", page], check=False))
        finally:
            subprocess.run(["/usr/bin/killall", "Safari"], capture_output=True, check=False)


def main() -> int:
    if sys.platform != "darwin":
        print("skip inspect: needs a Mac")
        return 0
    if sys.argv[1:] == ["window"]:
        other_program()
        return 0
    import AppKit
    import ApplicationServices

    OUT.mkdir(exist_ok=True)
    AppKit.NSApplication.sharedApplication().setActivationPolicy_(
        AppKit.NSApplicationActivationPolicyAccessory)
    tryout = Tryout()
    if not ApplicationServices.AXIsProcessTrusted():
        say("ok", f"without Accessibility the front app is {tryout.inspector.foreground()}")
        check(tryout.work(lambda: tryout.inspector.target_at((5, 5))) is None,
              "and nothing else is known")
        say("skip", "the rest: Accessibility isn't allowed for this program")
    else:
        for part in (tryout.program, tryout.finder, tryout.questions, tryout.chrome,
                     tryout.safari):
            try:
                part()
            except Exception as exc:
                say("FAIL", f"{part.__name__}: {type(exc).__name__}: {exc}")
    tryout.inspector.close()
    tryout.pool.shutdown(wait=False, cancel_futures=True)
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
