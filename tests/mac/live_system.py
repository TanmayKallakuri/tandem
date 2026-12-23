"""On a real Mac: clipboard, Keychain, one instance, login item, security prompts and pointer.

For a throw-away Mac: it replaces the clipboard, opens TextEdit and a Finder window, moves the
pointer and brings up (and takes away) one macOS password prompt. The Keychain item it makes is
its own and made up. Leaves its pictures in out/.

``live_system.py slow`` gives TextEdit and the password prompt 90 s to appear, which GitHub's
Macs can need. ``live_system.py prompt`` and so on runs only that part; ``lock`` only runs by
name, because the Mac stays locked. Each part is a process of its own with a time limit, so that
one that hangs can't hold the Mac.
"""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any

SRC = str(Path(__file__).resolve().parents[2] / "src")
sys.path.insert(0, SRC)
OUT = Path("out")
SPOT = (420, 420)  # where the pointer is looked at, in points
MARK = 0x7A4D  # on every event tandem posts
patience_s = 12.0  # for another program to get going
failed = False


def say(result: str, what: str) -> None:
    global failed
    failed = failed or result == "FAIL"
    print(result, what, flush=True)


def check(ok: object, what: str) -> bool:
    say("ok" if ok else "FAIL", what)
    return bool(ok)


def until(look: Callable[[], Any], seconds: float) -> Any:
    end = time.monotonic() + seconds
    while not (found := look()) and time.monotonic() < end:
        pump(0.2)
    return found


def pump(seconds: float) -> None:
    """Let macOS tell this process what changed: who is in front, for one."""
    from Foundation import NSDate, NSRunLoop

    NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(seconds))


def windows_of(owner: str) -> list[Any]:
    """Its ordinary windows on the screen."""
    import Quartz

    return [w for w in Quartz.CGWindowListCopyWindowInfo(1, 0) or ()
            if w.get("kCGWindowOwnerName") == owner and w.get("kCGWindowLayer") == 0]


def child(code: str) -> subprocess.Popen[str]:
    """Another Python, which prints a line once it is ready and then waits."""
    process = subprocess.Popen([sys.executable, "-c", f"import sys; sys.path.insert(0, {SRC!r})\n"
                                + code], stdout=subprocess.PIPE, text=True)
    assert process.stdout is not None
    process.ready = process.stdout.readline().strip()  # type: ignore[attr-defined]
    return process


# ------------------------------------------------------------------ clipboard


def clipboard() -> None:
    from AppKit import NSPasteboard, NSPasteboardTypeString

    from tandem.mac import clipboard as cb

    pb = NSPasteboard.generalPasteboard()
    if hasattr(pb, "accessBehavior"):
        say("ok", f"clipboard access behavior: {pb.accessBehavior()}")
    theirs = [[(NSPasteboardTypeString, "theirs ü 🙂".encode()), ("public.html", b"<b>x</b>"),
               ("org.tandem.test", b"\0\1\2" * 50_000), ("org.tandem.empty", b"")],
              [("public.file-url", b"file:///etc/hosts")]]
    done, count = cb._put(pb, theirs)
    check(done and pb.changeCount() == count, f"write and own change count {count}")

    def there() -> list[list[tuple[str, bytes]]]:
        return [[(str(t), bytes(i.dataForType_(t))) for t in i.types() if t != cb.TRANSIENT]
                for i in pb.pasteboardItems()]

    cb._front_app = lambda: 0  # nobody pastes here, so whoever is in front needn't answer
    before = there()
    check(before == theirs, f"items and types as written: {[[t for t, _ in i] for i in before]}")
    seen: list[Any] = []

    def look() -> None:
        seen.append((pb.stringForType_(NSPasteboardTypeString), [str(t) for t in pb.types()]))

    began = time.monotonic()
    worked = cb.paste_text("tandem's\r\ntext ü 🙂", look, settle_s=0.1)
    took = time.monotonic() - began
    check(worked and seen and seen[0][0] == "tandem's\ntext ü 🙂", f"text is there ({took:.2f} s)")
    check(seen and {cb.CONCEALED, cb.TRANSIENT} <= set(seen[0][1]), "marked for clipboard managers")
    check(there() == before, "everything is back afterwards")

    def copies() -> None:
        pb.clearContents()
        pb.setString_forType_("copied meanwhile", NSPasteboardTypeString)

    cb.paste_text("x", copies, settle_s=0.1)
    check(pb.stringForType_(NSPasteboardTypeString) == "copied meanwhile", "a new copy stays")
    pb.clearContents()
    check(cb.paste_text("x", lambda: None, settle_s=0.1) and not pb.pasteboardItems(),
          "an empty clipboard is empty again")


def open_textedit(folder: Path) -> tuple[Any, str]:
    """TextEdit with an empty page, once it can take keys. Or None, and what was missing."""
    import ApplicationServices as Ax
    from AppKit import NSWorkspace

    page = folder / "live.txt"
    page.write_text("")
    began = time.monotonic()
    subprocess.run(["/usr/bin/open", "-a", "TextEdit", str(page)], check=False, timeout=60)

    def front() -> Any:
        app = NSWorkspace.sharedWorkspace().frontmostApplication()
        return app if app and app.bundleIdentifier() == "com.apple.TextEdit" else None

    def field() -> Any:
        app = front()
        return app and Ax.AXUIElementCopyAttributeValue(
            Ax.AXUIElementCreateApplication(app.processIdentifier()), "AXFocusedUIElement",
            None)[1]

    for look, missing in ((front, "it didn't come to the front"),
                          (lambda: windows_of("TextEdit"), "it has no window"),
                          (field, "it doesn't answer Accessibility")):
        if not until(look, patience_s - (time.monotonic() - began)):
            return None, f"{missing} after {time.monotonic() - began:.0f} s"
    pump(1)
    return front(), ""


def close_textedit() -> None:
    subprocess.run(["/usr/bin/killall", "-9", "TextEdit"], capture_output=True, check=False)


def textedit(folder: Path) -> None:
    import ApplicationServices as Ax
    import Quartz
    from AppKit import NSPasteboard, NSPasteboardTypeString

    from tandem.mac import clipboard as cb

    if not (Ax.AXIsProcessTrusted() and Quartz.CGPreflightPostEventAccess()):
        say("skip", "paste into TextEdit: no Accessibility permission")
        return

    def press_paste() -> None:
        for down in (True, False):
            event = Quartz.CGEventCreateKeyboardEvent(None, 9, down)
            Quartz.CGEventSetFlags(event, Quartz.kCGEventFlagMaskCommand)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)

    try:
        app, missing = open_textedit(folder)
        if app is None:
            say("skip", f"paste into TextEdit: {missing}")
            return
        pb = NSPasteboard.generalPasteboard()
        pb.clearContents()
        pb.setString_forType_("the person's own", NSPasteboardTypeString)
        text = "Dear Zoë,\nthis came through the clipboard. 🙂"
        check(cb.paste_text(text, press_paste), "paste into TextEdit")
        _, field = Ax.AXUIElementCopyAttributeValue(
            Ax.AXUIElementCreateApplication(app.processIdentifier()), "AXFocusedUIElement", None)
        _, value = Ax.AXUIElementCopyAttributeValue(field, "AXValue", None) if field else (0, None)
        check(value == text, f"TextEdit has exactly that text: {value!r}")
        check(pb.stringForType_(NSPasteboardTypeString) == "the person's own", "and theirs is back")
        pointer_over("TextEdit")
    finally:
        close_textedit()
        check(until(lambda: not cb.restore_pending(), 15), "nothing is left to put back")


# ------------------------------------------------------------------ Keychain


def keychain() -> None:
    from Security import kSecAttrService

    from tandem.mac import credentials as cred

    cred._ITEM[kSecAttrService] = "tandem-live-test"
    results: list[tuple[bool, str]] = []

    def work() -> None:
        cred.delete_key()
        results.append((cred.read_stored_key() is None, "no key at first"))
        results.append((cred.store_key("made-up-one"), "store"))
        results.append((cred.read_stored_key() == "made-up-one", "read"))
        cred._known = None
        results.append((cred.read_stored_key() == "made-up-one", "read again, uncached"))
        results.append((cred.store_key("made-up-two"), "replace"))
        cred._known = None
        results.append((cred.read_stored_key() == "made-up-two", "read the new one"))
        results.append((cred.delete_key() and cred.read_stored_key() is None, "delete"))

    thread = threading.Thread(target=work, daemon=True)  # a locked keychain asks, and waits
    thread.start()
    thread.join(15)
    for ok, what in results:
        check(ok, f"Keychain: {what}")
    if thread.is_alive():
        say("skip", "Keychain: macOS is asking for a password")


# ------------------------------------------------------------------ one tandem


def one_instance(folder: Path) -> None:
    from tandem.mac import single

    for name, data in (("", folder / "data"), (" with a long path", folder / ("ü" * 60))):
        single.config.data_dir = lambda data=data: data  # type: ignore[misc]
        there = ("from pathlib import Path; from tandem.mac import single;"
                 f"single.config.data_dir = lambda: Path({str(data)!r});")
        check(single.ask_running(single.HELLO) is False, f"one instance{name}: nobody at first")
        first = child(there + "import time; s = single.TrayServer();"
                      "print(s.claim(), flush=True); time.sleep(50)")
        try:
            second = single.TrayServer()
            check(first.ready == "True" and not second.claim(),  # type: ignore[attr-defined]
                  f"one instance{name}: a second one can't")
            check(single.ask_running(single.SETUP) is True, f"one instance{name}: but can ask")
        finally:
            first.kill()  # as in a crash: it cleans up nothing
            first.wait()
        check(single.ask_running(single.HELLO) is False, f"one instance{name}: gone after a crash")
        heard: list[str] = []
        check(second.claim(), f"one instance{name}: the next one can start")
        single.ask_running(single.HELLO)
        second.serve(heard.append)
        asked = subprocess.run(
            [sys.executable, "-c", f"import sys; sys.path.insert(0, {SRC!r})\n" + there
             + "print(single.ask_running(single.QUIT))"], capture_output=True, text=True,
            timeout=20, check=False).stdout.strip()
        until(lambda heard=heard: len(heard) == 2, 3)
        check(asked == "True" and heard == [single.HELLO, single.QUIT],
              f"one instance{name}: hears {heard} at {second._path and second._path.parent.name}")
        mode = second._path.stat().st_mode & 0o777 if second._path else 0
        check(mode == 0o600, f"one instance{name}: socket mode {mode:o}")
        second.close()
        check(single.ask_running(single.HELLO) is False, f"one instance{name}: gone when closed")


# ------------------------------------------------------------------ login item


def login_item() -> None:
    from ServiceManagement import SMAppService

    from tandem.mac import autostart

    check(not autostart.available() and not autostart.enabled(), "login item: not for a script")
    say("ok", f"login item: status here is {SMAppService.mainAppService().status()}")
    at = autostart._logged_in_at()
    who = subprocess.run(["/usr/bin/who"], capture_output=True, text=True, check=False).stdout
    console = [line for line in who.splitlines() if " console " in line]
    if console:
        check(at and time.strftime("%H:%M", time.localtime(at)) in " ".join(console),
              f"login time {at and time.strftime('%b %d %H:%M', time.localtime(at))}; {console}")
    else:
        say("skip", f"login time: nobody at the console ({at})")
    check(autostart.launched_at_login() is False, "this wasn't started by a login")


# ------------------------------------------------------------------ security prompts


def agent() -> tuple[bool, str]:
    """Whether macOS' own program for prompts has one up, by any other sign there is."""
    import ApplicationServices as Ax
    import Quartz

    pids = [int(pid) for pid in subprocess.run(
        ["/usr/bin/pgrep", "-x", "SecurityAgent"], capture_output=True, text=True,
        check=False).stdout.split()]
    windows = [(int(w.get("kCGWindowLayer", 0)), bool(w.get("kCGWindowIsOnscreen")))
               for w in Quartz.CGWindowListCopyWindowInfo(0, 0) or ()
               if w.get("kCGWindowOwnerPID") in pids]
    answers = [Ax.AXUIElementCopyAttributeValue(Ax.AXUIElementCreateApplication(pid), "AXWindows",
                                                None)[1] for pid in pids]
    session = Quartz.CGSessionCopyCurrentDictionary() or {}
    typing = session.get("kCGSSessionSecureInputPID") in pids
    up = typing or any(answers) or any(on_screen for _, on_screen in windows)
    return up, (f"SecurityAgent {pids}, windows (layer, on screen) {windows}, Accessibility sees "
                f"{[len(a or ()) for a in answers]}, takes the keys: {typing}")


def security_prompt() -> None:
    import Quartz
    from AppKit import NSWorkspace

    from tandem.mac import integrity

    def front() -> str:
        app = NSWorkspace.sharedWorkspace().frontmostApplication()
        return f"{app.bundleIdentifier()}" if app else "nobody"

    pump(0.3)
    began = time.perf_counter()
    active = integrity.secure_desktop_active()
    took = (time.perf_counter() - began) * 1000
    session = dict(Quartz.CGSessionCopyCurrentDictionary() or {})
    locked = session.get("CGSSessionScreenIsLocked")
    if not check(not active, f"no security prompt now ({took:.0f} ms; {front()} in front, "
                             f"locked: {locked})"):
        return
    began = time.monotonic()
    asking = subprocess.Popen(
        ["/usr/bin/osascript", "-e", 'do shell script "true" with administrator privileges'],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        noticed = until(integrity.secure_desktop_active, patience_s)
        up, signs = agent()
        what = f"after {time.monotonic() - began:.1f} s; {front()} in front; {signs}"
        subprocess.run(["/usr/sbin/screencapture", "-x", str(OUT / "prompt.png")], check=False)
        if not noticed and not up:
            say("skip", f"password prompt: macOS didn't show one {what} ({asking.poll()})")
            return
        check(noticed, f"password prompt noticed: {what}")
    finally:
        asking.kill()
        asking.wait()
    check(until(lambda: not integrity.secure_desktop_active(), 6), "and noticed that it is gone")


def lock() -> None:
    import ctypes

    from tandem.mac import integrity

    check(not integrity.secure_desktop_active(), "not locked at first")
    ctypes.CDLL("/System/Library/PrivateFrameworks/login.framework/Versions/Current/login"
                ).SACLockScreenImmediate()
    began = time.monotonic()
    check(until(integrity.secure_desktop_active, 20),
          f"locked screen noticed after {time.monotonic() - began:.1f} s")
    pump(8)
    check(integrity.secure_desktop_active(), "and still, once macOS shows its login window")


# ------------------------------------------------------------------ pointer


def pointer() -> None:
    import Quartz
    from PIL import Image, ImageChops

    from tandem.mac.cursor import SystemCursorHider

    def shot(name: str, *, with_pointer: bool = True) -> Image.Image:
        path = OUT / f"pointer-{name}.png"
        subprocess.run(["/usr/sbin/screencapture", "-x", *(["-C"] if with_pointer else []),
                        "-R", f"{SPOT[0] - 30},{SPOT[1] - 30},60,60", str(path)], check=False,
                       timeout=15)
        with Image.open(path) as im:
            return im.convert("RGB")

    def same(a: Image.Image, b: Image.Image) -> bool:
        return a.size == b.size and ImageChops.difference(a, b).getbbox() is None

    Quartz.CGWarpMouseCursorPosition(SPOT)
    pump(0.5)
    hider = SystemCursorHider()
    check(hider.supported, "pointer: may be hidden from the background")
    try:
        bare, shown = shot("none", with_pointer=False), shot("shown")
    except OSError:
        say("skip", "pointer: no Screen Recording permission")
        return
    visible = not same(bare, shown)
    began = time.perf_counter()
    check(hider.hide(), f"pointer: hide() ({(time.perf_counter() - began) * 1000:.0f} ms)")
    say("ok", f"pointer: CGCursorIsVisible says {Quartz.CGCursorIsVisible()} while hidden")
    pump(0.3)
    hidden = shot("hidden")
    check(hider.restore(), "pointer: restore()")
    pump(0.3)
    back = shot("back")
    crashing = child("import time; from tandem.mac.cursor import SystemCursorHider;"
                     "print(SystemCursorHider().hide(), flush=True); time.sleep(30)")
    pump(0.3)
    other = shot("hidden-by-other")
    crashing.kill()
    crashing.wait()
    pump(0.5)
    after = shot("after-crash")
    if not visible:
        say("skip", "pointer: screenshots here don't show it, so nothing can be seen")
        return
    check(same(hidden, bare), "pointer: gone from the screen while hidden")
    check(same(back, shown), "pointer: back afterwards")
    check(same(other, bare), "pointer: hidden by another process")
    check(same(after, shown), "pointer: back after that one crashed")


def pointer_over(owner: str) -> None:
    """The same over a window that sets its own pointer, while it moves and after a switch."""
    import Quartz
    from PIL import Image, ImageChops

    from tandem.mac.cursor import SystemCursorHider

    def seen(tag: str, x: float, y: float) -> bool:
        for step in range(12, -1, -1):  # programs set their pointer when it moves
            event = Quartz.CGEventCreateMouseEvent(None, Quartz.kCGEventMouseMoved,
                                                   (x - 5 * step, y - step), 0)
            Quartz.CGEventSetIntegerValueField(event, Quartz.kCGEventSourceUserData, MARK)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)
            pump(0.02)
        pump(0.3)
        pictures = []
        for name, flags in (("bare", ()), ("with", ("-C",))):
            path = OUT / f"pointer-{owner}-{tag}-{name}.png"
            subprocess.run(["/usr/sbin/screencapture", "-x", *flags, "-R",
                            f"{x - 25:.0f},{y - 25:.0f},50,50", str(path)], check=False,
                           timeout=15)
            with Image.open(path) as im:
                pictures.append(im.convert("RGB"))
        return ImageChops.difference(*pictures).getbbox() is not None

    if not until(lambda: windows_of(owner), patience_s):
        say("skip", f"pointer over {owner}: it has no window")
        return
    pump(0.5)
    box = windows_of(owner)[0]["kCGWindowBounds"]
    x, y = box["X"] + box["Width"] * 0.6, box["Y"] + box["Height"] * 0.7
    hider = SystemCursorHider()
    pictures = seen("before", x, y)
    if not pictures:
        say("ok", f"pointer over {owner}: screenshots here don't show it, so this asks macOS")

    def visible(tag: str) -> bool:
        in_picture = seen(tag, x, y)
        return in_picture if pictures else bool(Quartz.CGCursorIsVisible())

    try:
        check(hider.hide() and not visible("hidden"), f"pointer over {owner}: gone, and moving")
        other = "Finder" if owner == "TextEdit" else "System Settings"
        subprocess.run(["/usr/bin/open", "-a", other], check=False, timeout=60)
        pump(2)
        check(not visible("switched"), f"pointer over {owner}: still gone with {other} in front")
        check(hider.restore() and visible("back"), f"pointer over {owner}: back afterwards")
    finally:
        hider.restore()


def finder(folder: Path) -> None:
    subprocess.run(["/usr/bin/open", str(folder)], check=False, timeout=30)
    pointer_over("Finder")
    subprocess.run(["/usr/bin/killall", "System Settings"], capture_output=True, check=False)


PARTS: dict[str, tuple[Callable[[Path], None], float]] = {  # and how long each may take
    "clipboard": (lambda _: clipboard(), 20),
    "keychain": (lambda _: keychain(), 25),
    "single": (one_instance, 40),
    "login": (lambda _: login_item(), 15),
    "pointer": (lambda _: pointer(), 30),
    "finder": (finder, 30),
    "textedit": (textedit, 50),
    "prompt": (lambda _: security_prompt(), 40),
    "lock": (lambda _: lock(), 40),
}


def run_part(name: str) -> int:
    # Unix sockets need a short path, and macOS' own temporary folder has a long one.
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        try:
            PARTS[name][0](Path(tmp))
        except Exception as exc:
            say("FAIL", f"{name}: {type(exc).__name__}: {exc}")
            traceback.print_exc()
    with contextlib.suppress(OSError):
        sys.stdout.flush()
    os._exit(1 if failed else 0)  # a thread may still wait for the Keychain


def main() -> int:
    global patience_s, failed
    if sys.platform != "darwin":
        say("skip", "system: needs a Mac")
        return 0
    OUT.mkdir(exist_ok=True)
    words = sys.argv[1:]
    slow = "slow" in words
    if slow:
        patience_s = 90.0
    names = [name for name in words if name != "slow"]
    if names[:1] == ["only"]:
        return run_part(names[1])
    for name in names or [name for name in PARTS if name != "lock"]:
        limit = PARTS[name][1] + (90 if slow else 0)
        try:
            done = subprocess.run([sys.executable, __file__, "only", name,
                                   *(["slow"] if slow else [])], check=False, timeout=limit)
            failed = failed or done.returncode != 0
            if done.returncode not in (0, 1):
                say("FAIL", f"{name}: ended with {done.returncode}")
        except subprocess.TimeoutExpired:
            say("FAIL", f"{name}: still running after {limit:.0f} s")
            close_textedit()
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
