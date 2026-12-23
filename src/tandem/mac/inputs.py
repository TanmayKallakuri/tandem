"""Synthesized input on a Mac, with Quartz events. The twin of `tandem.inputs`.

Screen-space coordinates are points, origin top left of the main display. All methods block
and are meant for a worker thread; ``release_all`` is safe from any thread.

macOS never says whether it took an event: without the Accessibility permission, or while a
security prompt is up, it just drops them. So that is checked before anything is sent.
"""

from __future__ import annotations

import math
import re
import threading
import time
import unicodedata
from collections.abc import Callable, Iterator
from typing import Any, Literal

import Quartz
from ApplicationServices import AXIsProcessTrusted

from tandem.contracts import InputCancelled, InputRejected, Point, ScrollDirection

from . import keys
from .keys import parse_combo

MARK = 0x7A4D  # in every event we send: what the event tap tells ours from the person's by

NO_ACCESS = (
    "macOS did not accept the input: tandem isn't allowed to use the mouse and keyboard. "
    "That is switched on in System Settings > Privacy & Security > Accessibility"
)
PROMPT_OPEN = "macOS did not accept the input: a security prompt or the lock screen is up"
IGNORED = (
    "macOS ignored the input: the pointer didn't move. If it keeps happening, switch tandem off "
    "and on again in System Settings > Privacy & Security > Accessibility"
)

_BUTTONS = {  # button, down, up, moved while down
    "left": (Quartz.kCGMouseButtonLeft, Quartz.kCGEventLeftMouseDown,
             Quartz.kCGEventLeftMouseUp, Quartz.kCGEventLeftMouseDragged),
    "right": (Quartz.kCGMouseButtonRight, Quartz.kCGEventRightMouseDown,
              Quartz.kCGEventRightMouseUp, Quartz.kCGEventRightMouseDragged),
    "middle": (Quartz.kCGMouseButtonCenter, Quartz.kCGEventOtherMouseDown,
               Quartz.kCGEventOtherMouseUp, Quartz.kCGEventOtherMouseDragged),
}  # fmt: skip

# The low bits say which of the two keys it is (NX_DEVICE... in IOKit's IOLLEvent.h).
_HELD = {
    keys.CONTROL: Quartz.kCGEventFlagMaskControl | 0x0001,
    keys.SHIFT: Quartz.kCGEventFlagMaskShift | 0x0002,
    keys.RIGHT_SHIFT: Quartz.kCGEventFlagMaskShift | 0x0004,
    keys.COMMAND: Quartz.kCGEventFlagMaskCommand | 0x0008,
    keys.RIGHT_COMMAND: Quartz.kCGEventFlagMaskCommand | 0x0010,
    keys.OPTION: Quartz.kCGEventFlagMaskAlternate | 0x0020,
    keys.RIGHT_OPTION: Quartz.kCGEventFlagMaskAlternate | 0x0040,
    keys.RIGHT_CONTROL: Quartz.kCGEventFlagMaskControl | 0x2000,
}

_PRESS_S = 0.012  # between down and up: some apps miss a press that takes no time at all
_CLICK_GAP_S = 0.025  # between the clicks of a double click
_DRAG_HOLD_S = 0.06  # before and after a drag, for the app to pick up and to see the target
_DRAG_MIN_S = 0.25
# As on Windows, longer text goes in via the clipboard (exact and instant); shorter text is
# typed gently, because editors that check or complete as you type lose keys in a burst.
PASTE_MIN_CHARS = 12
_TYPE_BATCH = 4
_TYPE_PAUSE_S = 0.015
_RECHECK_S = 0.5  # how often long typing looks whether macOS still takes input
_EVENT_UNITS = 20  # UTF-16 units that fit in one key event
# Per step, about a notch of a Windows mouse wheel. Not in lines: those are 10 points in most
# apps, but 40 in Safari.
_SCROLL_POINTS = 100
_SCROLL_GAP_S = 0.01
_KEY_REPEAT_GAP_S = 0.012
_HOLD_REPEAT_AFTER_S = 0.4  # a held key starts repeating, as on a real keyboard
_HOLD_REPEAT_GAP_S = 0.035
_SHORT_HOP_PT = 900.0  # moves shorter than this get proportionally shorter animations
_MOVE_HZ = 120
_ARRIVE_S = 0.5  # how long the pointer may take to follow before we call it ignored


# --------------------------------------------------------------------------- pure helpers


def ease_out_cubic(t: float) -> float:
    t = min(max(t, 0.0), 1.0)
    return 1.0 - (1.0 - t) ** 3


def nearest_on(p: Point, screens: list[tuple[float, float, float, float]]) -> Point:
    """``p`` itself, or the closest point that is on one of ``screens`` (x, y, width, height)."""
    best, best_d = p, math.inf
    for x, y, w, h in screens:
        q = (math.floor(min(max(p[0], x), x + w - 1)), math.floor(min(max(p[1], y), y + h - 1)))
        d = math.dist(p, q)
        if d < best_d:
            best, best_d = q, d
    return best


def _units(text: str) -> int:
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def _joins(char: str, before: str) -> bool:
    """Whether ``char`` belongs to the character in front of it: accents, emoji parts, flags."""
    if char in "\n\t":
        return False
    if unicodedata.category(char)[0] == "M" or char in "\u200d\u200c" or before[-1] == "\u200d":
        return True
    if "\U0001f3fb" <= char <= "\U0001f3ff" or "\U000e0020" <= char <= "\U000e007f":
        return True  # skin tones, and the letters inside the flag of Wales
    letters = ("\U0001f1e6", "\U0001f1ff")
    return letters[0] <= char <= letters[1] and len(before) == 1 and (
        letters[0] <= before <= letters[1])


def characters(text: str) -> Iterator[str]:
    """What people see as one character, one at a time, each small enough for one event."""
    part = ""
    for char in text:
        if part and part not in "\n\t" and _joins(char, part) and (
                _units(part + char) <= _EVENT_UNITS):
            part += char
            continue
        if part:
            yield part
        part = char
    if part:
        yield part


# --------------------------------------------------------------------------- driver


class MacInputDriver:
    """contracts.InputDriver on top of CGEventPost."""

    def __init__(self, move_s: float = 0.12, *, paste_ok: bool = True) -> None:
        self.move_s = move_s
        self.paste_ok = paste_ok  # long text via the clipboard (see PASTE_MIN_CHARS)
        self._lock = threading.Lock()
        self._held_keys: set[int] = set()
        self._held_buttons: set[str] = set()
        self._let_go = 0  # how often release_all ran
        self._dragging = False
        self._source = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStateHIDSystemState)
        if self._source is not None:
            _let_people_in(self._source)

    # ----- low-level, tracked

    def _check(self) -> None:
        if not AXIsProcessTrusted():
            raise InputRejected(NO_ACCESS)
        from . import integrity

        if integrity.secure_desktop_active():
            raise InputRejected(PROMPT_OPEN)

    def _post(self, event: Any, flags: int) -> None:
        # always set: otherwise a modifier the person happens to hold would join in
        Quartz.CGEventSetFlags(event, flags)
        Quartz.CGEventSetIntegerValueField(event, Quartz.kCGEventSourceUserData, MARK)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)

    def _flags(self) -> int:
        with self._lock:
            held = [_HELD.get(code, 0) for code in self._held_keys]
        flags = 0
        for bits in held:
            flags |= bits
        return flags

    def _key_event(self, code: int, *, down: bool, again: bool = False) -> None:
        event = _made(Quartz.CGEventCreateKeyboardEvent(self._source, code, down))
        flags = self._flags()
        if code in keys.MODIFIERS:
            Quartz.CGEventSetType(event, Quartz.kCGEventFlagsChanged)
        if code in keys.FUNCTION_KEYS:
            flags |= Quartz.kCGEventFlagMaskSecondaryFn
        if code in keys.KEYPAD or code in keys.ARROWS:
            flags |= Quartz.kCGEventFlagMaskNumericPad
        if again:
            Quartz.CGEventSetIntegerValueField(event, Quartz.kCGKeyboardEventAutorepeat, 1)
        self._post(event, flags)

    def _key_down(self, code: int) -> None:
        with self._lock:
            self._held_keys.add(code)
        self._key_event(code, down=True)

    def _key_up(self, code: int) -> None:
        with self._lock:
            self._held_keys.discard(code)  # first: the event tells what is held after it
        self._key_event(code, down=False)

    def _mouse_event(self, kind: int, at: Point, button: int, *, clicks: int = 0,
                     moved: Point = (0, 0)) -> None:  # fmt: skip
        event = _made(Quartz.CGEventCreateMouseEvent(self._source, kind, at, button))
        Quartz.CGEventSetIntegerValueField(event, Quartz.kCGMouseEventClickState, clicks)
        Quartz.CGEventSetIntegerValueField(event, Quartz.kCGMouseEventDeltaX, moved[0])
        Quartz.CGEventSetIntegerValueField(event, Quartz.kCGMouseEventDeltaY, moved[1])
        self._post(event, self._flags())

    def _button_down(self, button: str, at: Point, clicks: int = 1) -> None:
        number, down, _, _ = _BUTTONS[button]
        with self._lock:
            self._held_buttons.add(button)
        self._mouse_event(down, at, number, clicks=clicks)

    def _button_up(self, button: str, at: Point, clicks: int = 1) -> None:
        number, _, up, _ = _BUTTONS[button]
        with self._lock:
            self._held_buttons.discard(button)
        self._mouse_event(up, at, number, clicks=clicks)

    def _jump(self, p: Point, before: Point) -> None:
        moved = (p[0] - before[0], p[1] - before[1])
        with self._lock:
            held = next(iter(self._held_buttons), None)
        if held is None:
            self._mouse_event(Quartz.kCGEventMouseMoved, p, Quartz.kCGMouseButtonLeft, moved=moved)
        else:
            number, _, _, dragged = _BUTTONS[held]
            self._mouse_event(dragged, p, number, clicks=1, moved=moved)

    def _press(self, codes: list[int]) -> list[int]:
        """Press all, or none if one fails. Returns what to release."""
        pressed: list[int] = []
        try:
            for code in codes:
                pressed.append(code)
                self._key_down(code)
        except BaseException:
            self._release_codes(pressed)
            raise
        return pressed

    def _release_codes(self, codes: list[int]) -> None:
        err: BaseException | None = None
        for code in reversed(codes):
            try:
                self._key_up(code)
            except BaseException as e:  # keep releasing the rest
                err = err or e
        if err is not None:
            raise err

    # ----- InputDriver

    def move(self, p: Point, *, duration_s: float, scale: bool = True) -> None:
        self._check()
        self._move(nearest_on(p, _screens()), duration_s, scale=scale)

    def _move(self, p: Point, duration_s: float, *, scale: bool = True) -> None:
        start = self.cursor_position()
        dist = math.dist(start, p)
        if duration_s > 0 and scale:
            # Short hops get proportionally short animations, never below ~2 frames.
            duration_s = max(min(duration_s, duration_s * dist / _SHORT_HOP_PT), 0.017)
        if duration_s <= 0 or (scale and dist < 3):
            self._jump(p, start)
        else:
            self._glide(start, p, duration_s)
        self._arrive(start, p)

    def _glide(self, start: Point, p: Point, duration_s: float) -> None:
        steps = max(1, int(duration_s * _MOVE_HZ))
        t0 = time.perf_counter()
        at = start
        for i in range(1, steps + 1):
            e = ease_out_cubic(i / steps)
            to = (round(start[0] + (p[0] - start[0]) * e), round(start[1] + (p[1] - start[1]) * e))
            self._jump(to, at)
            at = to
            wait = t0 + duration_s * i / steps - time.perf_counter()
            if wait > 0:
                time.sleep(wait)

    def _arrive(self, start: Point, p: Point) -> None:
        """Wait for the pointer to follow. If it never even leaves, macOS drops our events."""
        deadline = time.monotonic() + _ARRIVE_S
        while math.dist(at := self.cursor_position(), p) > 1.5:
            if time.monotonic() >= deadline:
                if at == start and math.dist(start, p) >= 3:
                    raise InputRejected(IGNORED)
                return  # the person is moving it too: a click still lands on p
            time.sleep(0.002)

    def _go(self, p: Point | None) -> Point:
        """Move to ``p`` if there is one. Returns where the pointer is then."""
        self._check()
        if p is None:
            return self.cursor_position()
        p = nearest_on(p, _screens())
        self._move(p, self.move_s)
        return p

    def click(self, p: Point | None, *, button: Literal["left", "right", "middle"],
              count: int, modifiers: str | None) -> None:  # fmt: skip
        if button not in _BUTTONS:
            raise ValueError(f"unknown mouse button: {button!r}")
        held = parse_combo(modifiers) if modifiers else []
        at = self._go(p)
        mods = self._press(held)
        try:
            for n in range(1, max(1, count) + 1):
                if n > 1:
                    time.sleep(_CLICK_GAP_S)
                try:
                    self._button_down(button, at, n)
                    time.sleep(_PRESS_S)
                finally:
                    self._button_up(button, at, n)
        finally:
            self._release_codes(mods)

    def button(self, *, down: bool) -> None:
        if down:
            self._check()
            self._button_down("left", self.cursor_position())
        else:
            self._button_up("left", self.cursor_position())

    def drag(self, start: Point, end: Point, *, modifiers: str | None,
             duration_s: float) -> None:  # fmt: skip
        held = parse_combo(modifiers) if modifiers else []
        at = self._go(start)
        end = nearest_on(end, _screens())
        mods = self._press(held)
        self._dragging = True
        try:
            try:
                self._button_down("left", at)
                time.sleep(_DRAG_HOLD_S)
                # never scaled: drag targets need a stream of moves with the button down
                self._move(end, max(duration_s, _DRAG_MIN_S), scale=False)
                at = end
                time.sleep(_DRAG_HOLD_S)
            finally:
                self._button_up("left", at)
        finally:
            self._dragging = False
            self._release_codes(mods)

    def scroll(self, p: Point | None, *, direction: ScrollDirection, amount: int,
               modifiers: str | None) -> None:  # fmt: skip
        if direction not in ("up", "down", "left", "right"):
            raise ValueError(f"unknown scroll direction: {direction!r}")
        held = parse_combo(modifiers) if modifiers else []
        at = self._go(p)
        # Positive shows what is above or to the left. "Natural scrolling" turns around what
        # the person's own mouse sends, not events made here.
        points = _SCROLL_POINTS if direction in ("up", "left") else -_SCROLL_POINTS
        vertical, horizontal = (points, 0) if direction in ("up", "down") else (0, points)
        mods = self._press(held)
        try:
            for n in range(max(0, amount)):
                if n:
                    time.sleep(_SCROLL_GAP_S)
                event = _made(Quartz.CGEventCreateScrollWheelEvent(
                    self._source, Quartz.kCGScrollEventUnitPixel, 2, vertical, horizontal))
                Quartz.CGEventSetLocation(event, at)
                self._post(event, self._flags())
        finally:
            self._release_codes(mods)

    def type_text(self, text: str, *, cancel: threading.Event | None = None) -> str | None:
        def go_on(doing: str = "typing stopped") -> None:
            if cancel is not None and cancel.is_set():
                raise InputCancelled(f"{doing}: the user took control")

        go_on()
        self._check()
        n = len([c for c in text if c != "\r"])
        body = text.rstrip("\r\n")
        layout = keys.current_layout()
        # Mac text fields take our text as it is even while an input method is on. Not every
        # app is known to, so short text is pasted then too.
        if self.paste_ok and body and (len(text) >= PASTE_MIN_CHARS or layout.composes):
            pasted = self._paste(body, text[len(body):].count("\n"), go_on)
            if pasted:
                return pasted
            if re.search(r"\t[^\t]", text):
                raise RuntimeError("the clipboard is in use, and typed, a tab would move on to "
                                   "another field: type each field in a step of its own")
        checked = time.monotonic()
        for i, char in enumerate(characters(text.replace("\r", ""))):
            if i and i % _TYPE_BATCH == 0:
                time.sleep(_TYPE_PAUSE_S)
                go_on("typing stopped part-way")
                if time.monotonic() - checked >= _RECHECK_S:
                    self._check()
                    checked = time.monotonic()
            self._type(char, layout)
        return f"typed {n} characters"

    def _paste(self, body: str, enters: int, go_on: Callable[[str], None]) -> str | None:
        """Paste ``body`` and press Return ``enters`` times. None if the clipboard can't be
        borrowed. A pasted line break at the end is only text: an address bar drops it."""
        from . import clipboard, windows

        size = len(body) - body.count("\r")
        typing_into = windows.foreground_hwnd()

        def press_paste() -> None:
            # the user may have grabbed the mouse or keyboard while we set up
            go_on("paste stopped")
            self.key("cmd+v", repeat=1)

        if not clipboard.paste_text(body, press_paste):
            return None
        if not enters:
            return f"pasted {size} characters"
        go_on("typing stopped")
        # Pasting takes about half a second: long enough for a notification or a dialog to
        # take the focus, and Return must not land in that.
        if windows.foreground_hwnd() != typing_into:
            raise RuntimeError(f"pasted {size} characters, but another window came to the "
                               "front, so Return was not pressed")
        self.key("Return", repeat=enters)
        return f"pasted {size} characters, then pressed Return"

    def _type(self, char: str, layout: keys.Layout) -> None:
        """One character, whatever the keyboard layout: the event carries the text itself. It
        also names the right key if there is one, for apps that look at that instead."""
        if char in "\n\t":
            self._tap([keys.RETURN if char == "\n" else keys.TAB])
            return
        key = layout.to_type(char) or keys.Key(0)
        flags = self._flags() | (_HELD[keys.SHIFT] if key.shift else 0)
        for down in (True, False):
            event = _made(Quartz.CGEventCreateKeyboardEvent(self._source, key.code, down))
            Quartz.CGEventKeyboardSetUnicodeString(event, _units(char), char)
            self._post(event, flags)

    def key(self, combo: str, *, repeat: int) -> None:
        codes = parse_combo(combo)
        self._check()
        char = combo.strip()
        layout = keys.current_layout() if len(char) == 1 else None
        let_go = self._let_go
        for n in range(max(1, repeat)):
            if n:
                time.sleep(_KEY_REPEAT_GAP_S)
            if self._let_go != let_go:  # the rest could land in what the person just opened
                raise InputCancelled(f"stopped after {n} of {repeat} key presses")
            if layout is not None:
                self._type(char, layout)  # "G" and "?" mean what they say on any layout
            else:
                self._tap(codes)

    def _tap(self, codes: list[int]) -> None:
        pressed = self._press(codes)
        try:
            time.sleep(_PRESS_S)
        finally:
            self._release_codes(pressed)

    def hold_key(self, combo: str, *, duration_s: float, cancel: threading.Event) -> None:
        codes = parse_combo(combo)
        self._check()
        end = time.monotonic() + max(duration_s, 0.0)
        pressed = self._press(codes)
        try:
            pause = _HOLD_REPEAT_AFTER_S
            while (left := end - time.monotonic()) > 0 and not cancel.wait(min(pause, left)):
                pause = _HOLD_REPEAT_GAP_S
                with self._lock:
                    still = codes[-1] in self._held_keys
                if still and codes[-1] not in keys.MODIFIERS:
                    self._key_event(codes[-1], down=True, again=True)
        finally:
            self._release_codes(pressed)

    def cursor_position(self) -> Point:
        at = Quartz.CGEventGetLocation(_made(Quartz.CGEventCreate(None)))
        return (math.floor(at.x), math.floor(at.y))

    def taken_over(self) -> None:
        """The person took over: let go, and don't press a repeated key again. A drag under way
        still ends where it was going; let go of here, a file would drop on whatever the pointer
        happens to be over."""
        if self._dragging:
            with self._lock:
                self._let_go += 1
        else:
            self.release_all()

    def release_all(self) -> None:
        """Let go of everything. A key that is being repeated isn't pressed again."""
        with self._lock:
            self._let_go += 1
            codes = sorted(self._held_keys, key=lambda c: c in keys.MODIFIERS)
            buttons = list(self._held_buttons)
        for button in buttons:
            try:
                self._button_up(button, self.cursor_position())
            except Exception:
                with self._lock:
                    self._held_buttons.discard(button)
        for code in codes:
            try:
                self._key_up(code)
            except Exception:
                with self._lock:
                    self._held_keys.discard(code)

    @property
    def held(self) -> tuple[frozenset[int], frozenset[str]]:
        """Snapshot of (held key codes, held buttons); for tests and diagnostics."""
        with self._lock:
            return frozenset(self._held_keys), frozenset(self._held_buttons)


def _made(event: Any) -> Any:
    if event is None:
        raise InputRejected("macOS could not make the input")
    return event


def _let_people_in(source: Any) -> None:
    """By default macOS ignores the real mouse and keyboard for a quarter of a second after
    every event we send, and during our drags. The person must be able to take over any time."""
    everything = (Quartz.kCGEventFilterMaskPermitLocalMouseEvents
                  | Quartz.kCGEventFilterMaskPermitLocalKeyboardEvents
                  | Quartz.kCGEventFilterMaskPermitSystemDefinedEvents)
    for state in (Quartz.kCGEventSuppressionStateSuppressionInterval,
                  Quartz.kCGEventSuppressionStateRemoteMouseDrag):
        Quartz.CGEventSourceSetLocalEventsFilterDuringSuppressionState(source, everything, state)
    Quartz.CGEventSourceSetLocalEventsSuppressionInterval(source, 0.0)


def _screens() -> list[tuple[float, float, float, float]]:
    err, displays, count = Quartz.CGGetActiveDisplayList(32, None, None)
    if err:
        return []
    bounds = [Quartz.CGDisplayBounds(d) for d in displays[:count]]
    return [(b.origin.x, b.origin.y, b.size.width, b.size.height) for b in bounds]


__all__ = [
    "MARK",
    "InputCancelled",
    "InputRejected",
    "MacInputDriver",
    "ease_out_cubic",
    "parse_combo",
]
