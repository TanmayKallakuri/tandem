"""The whole of tandem on a real Mac, except Claude: a stand-in answers instead of the API.

The real App opens TextEdit the way Claude does, clicks, types, is paused by a pointer that
moves by itself, goes on after a click on Resume, and is stopped by Esc twice. Pictures of what
Claude was shown, and of the screen as a person sees it, are left in out/. Nothing is saved, no
key is read, nothing is sent anywhere.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import faulthandler
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
OUT = ROOT / "out"
TIME_LIMIT_S = 150.0
PAUSED_IN_S = 2.0  # after the first move
SENTENCE = "The quick brown fox jumps over 13 lazy dogs in Zürich, 你好 👋"
NEVER = "this must never appear"
TEXTEDIT = "com.apple.TextEdit"
ESCAPE = 53
CHANGED = 0.02  # this share of an area's pixels: something was drawn there

failed = False
moved: list[float] = []  # when the pointer moved by itself


def check(ok: Any, what: str, detail: object = "") -> bool:
    global failed
    failed |= not ok
    print(f"{'ok' if ok else 'FAIL'} {what} {detail}".rstrip(), flush=True)
    return bool(ok)


def skip(what: str, why: object) -> None:
    print(f"skip {what}: {why}", flush=True)


async def until(true: Callable[[], Any], seconds: float) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if true():
            return True
        await asyncio.sleep(0.05)
    return bool(true())


# --------------------------------------------------------------------------- the stand-in


@dataclass
class Reply:
    tool: str = ""  # none: the closing words
    args: dict[str, Any] | None = None
    text: str = ""
    delay_s: float = 0.0  # before it answers
    then: tuple[float, Callable[[], None]] | None = None  # so long after its steps began


class Claude:
    """What `anthropic.AsyncAnthropic` is to tandem. ``talk`` gives one reply after another."""

    def __init__(self, talk: AsyncIterator[Reply]) -> None:
        self.messages = self
        self.talk = talk
        self.said = ""  # the text that came with the latest request
        self.frame = 0
        self.pictures = 0

    async def create(self, **request: Any) -> Stream:
        blocks = list(request["messages"][-1]["content"])
        for block in list(blocks):
            blocks += block["content"] if isinstance(block.get("content"), list) else []
        self.said = "\n".join(b["text"] for b in blocks if b["type"] == "text")
        if numbers := re.findall(r"Frame (\d+)", self.said):
            self.frame = int(numbers[-1])
        for block in blocks:
            if block["type"] == "image":
                self.pictures += 1
                taken[f"whole_claude_{self.pictures}.jpg"] = base64.b64decode(
                    block["source"]["data"])
        reply = await anext(self.talk)
        await asyncio.sleep(reply.delay_s)
        return Stream(reply, self.frame)

    async def close(self) -> None:
        pass


class Stream:
    """One reply, in pieces like the API's."""

    def __init__(self, reply: Reply, frame: int) -> None:
        self.reply = reply
        if reply.tool:
            args = dict(reply.args or {})
            if reply.tool == "act":
                args = {"frame": frame, **args}
            raw = json.dumps(args)
            start = {"type": "tool_use", "id": f"toolu_{time.monotonic_ns()}",
                     "name": reply.tool, "input": {}}
            deltas = [{"type": "input_json_delta", "partial_json": raw[i:i + 9]}
                      for i in range(0, len(raw), 9)]
        else:
            start = {"type": "text", "text": ""}
            deltas = [{"type": "text_delta", "text": reply.text}]
        self.events: list[dict[str, Any]] = [
            {"type": "message_start", "message": {"usage": {"input_tokens": 1}}},
            {"type": "content_block_start", "index": 0, "content_block": start},
            *({"type": "content_block_delta", "index": 0, "delta": d} for d in deltas),
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "usage": {"output_tokens": 1}, "delta": {
                "stop_reason": "tool_use" if reply.tool else "end_turn", "stop_sequence": None}},
            {"type": "message_stop"}]

    async def __aiter__(self) -> AsyncIterator[dict[str, Any]]:
        for event in self.events:
            if event["type"] == "content_block_stop" and self.reply.then is not None:
                asyncio.get_running_loop().call_later(*self.reply.then)
            await asyncio.sleep(0)
            yield event

    async def close(self) -> None:
        pass


def act(*steps: str, **more: Any) -> Reply:
    return Reply("act", {"actions": list(steps)}, **more)


# --------------------------------------------------------------------------- the Mac


def physical(event: Any) -> None:
    """Post an event as the hardware would: without tandem's mark."""
    import Quartz

    Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)


def pointer() -> tuple[float, float]:
    import Quartz

    at = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
    return at.x, at.y


def move_physically() -> None:
    import Quartz

    x, y = pointer()
    moved.append(time.monotonic())
    for step in (15, 30, 45, 60):
        physical(Quartz.CGEventCreateMouseEvent(
            None, Quartz.kCGEventMouseMoved, (x + step, y + step), Quartz.kCGMouseButtonLeft))


async def click_physically(at: tuple[float, float]) -> None:
    import Quartz

    for kind in (Quartz.kCGEventMouseMoved, Quartz.kCGEventLeftMouseDown,
                 Quartz.kCGEventLeftMouseUp):
        physical(Quartz.CGEventCreateMouseEvent(None, kind, at, Quartz.kCGMouseButtonLeft))
        await asyncio.sleep(0.15)


def escape_physically() -> None:
    import Quartz

    for down in (True, False):
        physical(Quartz.CGEventCreateKeyboardEvent(None, ESCAPE, down))


def shift_is_down() -> bool:
    import Quartz

    flags = Quartz.CGEventSourceFlagsState(Quartz.kCGEventSourceStateCombinedSessionState)
    return bool(flags & Quartz.kCGEventFlagMaskShift)


def textedits() -> list[Any]:
    from AppKit import NSRunningApplication

    return list(NSRunningApplication.runningApplicationsWithBundleIdentifier_(TEXTEDIT))


def in_front() -> str:
    from AppKit import NSWorkspace

    app = NSWorkspace.sharedWorkspace().frontmostApplication()
    return str(app.bundleIdentifier()) if app is not None else ""


def document(new: str | None = None) -> str | None:
    """What macOS itself says is in the text box with the keyboard; ``new`` replaces it."""
    from ApplicationServices import (
        AXUIElementCopyAttributeValue,
        AXUIElementCreateApplication,
        AXUIElementSetAttributeValue,
        AXUIElementSetMessagingTimeout,
    )

    for app in textedits():
        element = AXUIElementCreateApplication(app.processIdentifier())
        AXUIElementSetMessagingTimeout(element, 0.5)
        error, box = AXUIElementCopyAttributeValue(element, "AXFocusedUIElement", None)
        if error or box is None:
            continue
        if new is not None:
            AXUIElementSetAttributeValue(box, "AXValue", new)
        error, value = AXUIElementCopyAttributeValue(box, "AXValue", None)
        if not error and isinstance(value, str):
            return str(value)
    return None


async def close_textedit() -> None:
    document(new="")  # then it has nothing to keep
    for app in textedits():
        app.terminate()
    if not await until(lambda: not textedits(), 3):
        for app in textedits():
            app.forceTerminate()


def own_windows() -> list[tuple[int, dict[str, float]]]:
    """Level and area of tandem's windows that are on the screen now."""
    import Quartz

    listed = Quartz.CGWindowListCopyWindowInfo(
        Quartz.kCGWindowListOptionOnScreenOnly, Quartz.kCGNullWindowID) or []
    return [(int(w[Quartz.kCGWindowLayer]), dict(w[Quartz.kCGWindowBounds])) for w in listed
            if w.get(Quartz.kCGWindowOwnerPID) == os.getpid()]


# --------------------------------------------------------------------------- pictures


Area = tuple[int, int, int, int]
taken: dict[str, Any] = {}


def save_pictures() -> None:
    """Only after the last one: a Finder window that shows out/ would change between two."""
    for name, picture in list(taken.items()):
        if isinstance(picture, bytes):
            (OUT / name).write_bytes(picture)
        else:
            picture.save(OUT / name)
        taken.pop(name, None)


def as_a_person_sees(name: str) -> Any:
    from PIL import Image

    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / name
        subprocess.run(["/usr/sbin/screencapture", "-x", "-m", str(path)], timeout=15, check=False)
        if not path.is_file():
            return None
        taken[name] = Image.open(path).convert("RGB")
    return taken[name]


def as_claude_sees(app: Any, name: str) -> Any:
    from PIL import Image

    frame = app.screen.capture()
    size = frame.full_size or (frame.monitor.width, frame.monitor.height)
    taken[name] = Image.frombytes("RGB", size, frame.full_rgb)
    return taken[name]


def changed(a: Any, b: Any, area: Area, monitor: Any) -> float:
    """The share of the pixels in ``area`` (points) that differ clearly."""
    from PIL import ImageChops

    def part(picture: Any) -> Any:
        k = picture.width / monitor.width
        return picture.crop(tuple(round(v * k) for v in (
            area[0] - monitor.left, area[1] - monitor.top,
            area[2] - monitor.left, area[3] - monitor.top)))

    one, other = part(a), part(b)
    size = min(one.size, other.size)  # a Retina picture next to one that isn't
    difference = ImageChops.difference(one.resize(size), other.resize(size)).convert("L")
    return sum(difference.histogram()[25:]) / max(1, difference.width * difference.height)


def a_mark(screen: Area) -> tuple[dict[str, Any], Area]:
    """A box, small so that its line is a good part of the area, and the area with all of its
    ink: tandem draws around what it marks, and the note above."""
    x0, y0, x1, y1 = screen
    x, y = x0 + (x1 - x0) * 7 // 10, y0 + (y1 - y0) * 4 // 10
    box = (x - 120, y - 60, x + 120, y + 60)
    around = (box[0] - 40, box[1] - 40, box[2] + 40, box[3] + 40)
    return {"type": "box", "rect": list(box), "note": "Claude never sees this"}, around


def hide_the_others() -> None:
    """Whatever else is open could move behind tandem's windows from one picture to the next."""
    from AppKit import NSApplicationActivationPolicyRegular, NSWorkspace

    front = in_front()
    for app in NSWorkspace.sharedWorkspace().runningApplications():
        if (app.activationPolicy() == NSApplicationActivationPolicyRegular
                and app.processIdentifier() != os.getpid() and app.bundleIdentifier() != front):
            app.hide()


# --------------------------------------------------------------------------- the tasks


async def write_a_note(app: Any, claude: Callable[[], Claude]) -> AsyncIterator[Reply]:
    """Open TextEdit through Spotlight, look until it is there, type, hold a key for a while."""
    yield act("key cmd+space", "type TextEdit", "wait 1", "key Return")
    for _ in range(8):
        if "(textedit)" in claude().said:
            break
        yield Reply("screenshot", {}, delay_s=0.7)
    if "(textedit)" in claude().said:
        check(True, "Claude opens TextEdit with Spotlight")
    else:
        where = claude().said.partition("front window: ")[2][:60]
        if "(spotlight)" in where:  # its first page waits for a click, and it may be indexing
            skip("opening TextEdit with Spotlight", "Spotlight doesn't list programs yet")
            yield act("key Escape", "key Escape")
        else:
            check(False, "Claude opens TextEdit with Spotlight", where)
        subprocess.run(["/usr/bin/open", "-a", "TextEdit"], timeout=10, check=False)
        yield Reply("screenshot", {}, delay_s=4)
    if await until(lambda: document() is not None, 4):
        yield act("key cmd+n")
        front = await asyncio.to_thread(app.inspector.foreground)
        check(front.process_name == "textedit" and front.bounds, "the window in front is known",
              f"{front.process_name} {front.bounds}")
        x0, y0, x1, y1 = front.bounds or app.screen.latest.monitor.rect
        x, y = app.screen.latest.to_frame(((x0 + x1) // 2, (y0 + y1) // 2))
        yield act(f"click {x},{y}", f"type {SENTENCE}")
        held = act("hold shift 8", f"type {NEVER}", then=(1.0, move_physically))
    else:
        for frozen in textedits():
            frozen.forceTerminate()
        held = act("hold shift 8", then=(1.0, move_physically))
    yield held
    check("handed control back" in claude().said, "Claude hears that the person had the controls")
    yield Reply(text="I wrote it down.")


async def hold_a_key() -> AsyncIterator[Reply]:
    def twice() -> None:
        escape_physically()
        asyncio.get_running_loop().call_later(0.5, escape_physically)

    yield act("hold shift 8", f"type {NEVER}", then=(1.0, twice))
    yield Reply(text="I wasn't stopped.")


async def read_it_back(app: Any) -> None:
    await until(lambda: document() == SENTENCE, 5)
    check(document() == SENTENCE, "the sentence is in TextEdit", repr(document()))
    box = await asyncio.to_thread(app.inspector.focused)
    check(box is not None and box.process_name == "textedit"
          and box.control_type in ("EditControl", "DocumentControl") and not box.is_password,
          "tandem knows the text box", box and f"{box.control_type} in {box.process_name}")
    frame = app.screen.latest
    outline = await asyncio.to_thread(app.inspector.outline, max_nodes=150,
                                      to_frame=frame.to_frame)
    check(outline.count("\n") >= 3, "tandem lists what is in the window",
          f"{outline.count(chr(10)) + 1} lines")


def let_others_see(app: Any, yes: bool) -> None:
    """tandem's windows ask not to be in anybody's pictures: lift that, or put it back."""
    from tandem.host import native

    for window in (*app.qt_surface.overlays, app.qt_surface.pill):
        native.exclude_from_capture(int(window.winId()), exclude=not yes)


async def our_ui_is_invisible(app: Any) -> Callable[[], Any]:
    """Pictures with the pill and a mark up. Returns the second half: the same without them.
    What a person sees is taken with the windows open to pictures, to show they are there."""
    hide_the_others()
    monitor = app.screen.latest.monitor
    mark, around = a_mark(monitor.rect)
    app.surface.annotate([mark])
    await asyncio.sleep(0.8)
    pill = next(iter(app.surface.protected_rects()), None)
    check(pill is not None, "the pill is up", pill)
    areas = [("the mark", around), *([("the pill", pill)] if pill is not None else [])]
    windows = own_windows()
    check(len(windows) >= 2 and all(level > 0 for level, _ in windows),
          "tandem's windows float above the others", sorted({level for level, _ in windows}))
    with_ui = await asyncio.to_thread(as_claude_sees, app, "whole_with_ui_claude.png")
    let_others_see(app, True)
    await asyncio.sleep(0.3)
    person_with = await asyncio.to_thread(as_a_person_sees, "whole_with_ui_person.png")
    still = await asyncio.to_thread(as_claude_sees, app, "whole_with_ui_shared_claude.png")
    let_others_see(app, False)

    async def without() -> None:
        app.surface.clear_annotations()
        app.qt_surface.pill.hide()
        await asyncio.sleep(1.0)
        plain = await asyncio.to_thread(as_claude_sees, app, "whole_without_ui_claude.png")
        person = await asyncio.to_thread(as_a_person_sees, "whole_without_ui_person.png")
        for name, area in areas:
            share = changed(with_ui, plain, area, monitor)
            check(share < CHANGED, f"Claude doesn't see {name}", f"{share:.1%} differs")
            share = changed(still, plain, area, monitor)
            check(share < CHANGED, f"not even if {name} is open to pictures",
                  f"{share:.1%} differs")
            if person is None or person_with is None or not monitor.is_primary:
                skip(f"a person sees {name}", "no picture of this display")
            else:
                # Next to Claude's picture of the same moment, and to their own without it.
                share = min(changed(person_with, still, area, monitor),
                            changed(person_with, person, area, monitor))
                check(share >= CHANGED, f"a person sees {name}", f"{share:.1%} differs")
        await asyncio.to_thread(save_pictures)

    return without


async def resume_by_click(app: Any) -> None:
    from PySide6.QtCore import QPointF

    pill = app.qt_surface.pill
    card = pill.card_rect(target=True)
    button = next((b for b in pill._buttons if b.id == "resume"), None)
    check(button is not None, "the pill offers Resume")
    if button is not None:
        middle = pill.mapToGlobal(QPointF(card.x() + button.rect.center().x(),
                                          card.y() + button.rect.center().y()))
        front = in_front()
        await click_physically((middle.x(), middle.y()))
        check(await until(lambda: not app.control.paused, 3), "a click on Resume hands over again")
        check(in_front() == front, "the pill doesn't come to the front", in_front())
    if app.control.paused:
        app.on_resume()


async def whole(app: Any, connect: Callable[[AsyncIterator[Reply]], Claude]) -> None:
    app.start()
    if not check(app.hooks_ok, "tandem notices the mouse and keyboard"):
        return
    check(app.qt_surface.capture_excluded, "every window asks to be left out of pictures")

    claude = connect(write_a_note(app, lambda: claude))
    app.start_task("Write a sentence in TextEdit, but don't save it.", "fastest")
    task = app.task
    # Some Macs take long to open TextEdit, so the time counts from the first move.
    check(await until(lambda: moved or app.control.paused or task.done(), 90) and moved,
          "Claude gets as far as holding a key")
    paused = await until(lambda: app.control.paused or task.done(), PAUSED_IN_S)
    check(paused and app.control.paused, "moving the mouse pauses Claude",
          f"{app.qt_surface.pill.state.value}, "
          f"{time.monotonic() - moved[0] if moved else 0:.2f} s after the first move")
    without_ui = None
    wrote = bool(textedits())  # it was ended if it doesn't answer
    if not wrote:
        skip("typing", "TextEdit doesn't answer on this Mac")
    if app.control.paused:
        await asyncio.sleep(0.6)
        check(not shift_is_down(), "the key Claude held is let go")
        check(not app.qt_surface.real_cursor_hidden, "the real pointer is back")
        if wrote:
            await read_it_back(app)
        without_ui = await our_ui_is_invisible(app)
        await resume_by_click(app)
    result = await asyncio.wait_for(asyncio.shield(task), 12)
    check(result is not None and result.ok, "the task ends well", result and result.text)
    if wrote:
        check(document() == SENTENCE, "nothing was typed after the pause", repr(document()))
    if without_ui is not None:
        await without_ui()

    connect(hold_a_key())
    app.start_task("Hold a key.", "fastest")
    result = await asyncio.wait_for(asyncio.shield(app.task), 12)
    check(result is not None and result.stopped, "Esc twice stops Claude", result and result.text)
    check(await until(lambda: not shift_is_down(), 1), "and lets go of the key")
    if wrote:
        check(document() == SENTENCE, "nothing was typed after Stop", repr(document()))


def missing() -> list[str]:
    from tandem.mac import permissions

    return [str(p) for p in permissions.NEEDED if not permissions.granted(p)]


def main() -> int:
    if sys.platform != "darwin":
        skip("everything", "needs a Mac")
        return 0
    OUT.mkdir(exist_ok=True)
    faulthandler.dump_traceback_later(TIME_LIMIT_S, exit=True)
    late = threading.Timer(TIME_LIMIT_S - 3, save_pictures)  # to see where it was stuck
    late.daemon = True
    late.start()
    if names := missing():
        skip("everything", f"{' and '.join(names)} not allowed for this program")
        return 0
    if textedits():
        check(False, "TextEdit is open already", "quit it first, so nothing of yours is lost")
        return 1
    home = tempfile.mkdtemp(prefix="tandem-live-")
    os.environ["HOME"] = home  # settings and logs of its own

    import qasync
    from PySide6.QtWidgets import QApplication

    from tandem import app as app_module
    from tandem.config import Config
    from tandem.host import prepare_process

    now: list[Claude] = []

    class WithoutClaude(app_module.App):
        def _make_brain(self, cfg: Any, key: Any) -> Any:
            brain: Any = super()._make_brain(cfg, key)
            brain._client_factory = lambda **_: now[-1]
            return brain

    app_module._key_for = lambda _cfg: "not-a-key"
    prepare_process()
    qt = QApplication(sys.argv[:1])
    qt.setQuitOnLastWindowClosed(False)
    loop = qasync.QEventLoop(qt)
    asyncio.set_event_loop(loop)
    app = WithoutClaude(Config(speed="fastest"), loop=loop)

    def connect(talk: AsyncIterator[Reply]) -> Claude:
        now.append(Claude(talk))
        app.brain._api = None  # the next task asks for a client again
        return now[-1]

    async def run() -> None:
        try:
            connect(hold_a_key())
            app.build_tray(qt)
            await whole(app, connect)
        except Exception as exc:
            check(False, "an error", f"{type(exc).__name__}: {exc}")
            raise
        finally:
            with contextlib.suppress(Exception):
                await close_textedit()
            save_pictures()
            await app.shutdown()
            check(True, "tandem quits")

    try:
        with loop:
            loop.run_until_complete(run())
    finally:
        shutil.rmtree(home, ignore_errors=True)
    return int(failed)


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    os._exit(code)  # Qt and the frameworks have nothing left that is worth waiting for
