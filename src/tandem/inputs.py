"""Synthesized input via user32 SendInput, plus a no-op DryRunDriver.

Screen-space coordinates (physical pixels, per-monitor DPI aware process). All methods
block and are meant for a worker thread; ``release_all`` is safe from any thread.
"""

from __future__ import annotations

import ctypes
import threading
import time
from ctypes import wintypes
from typing import Literal

from tandem.contracts import Point, ScrollDirection
from tandem.win.dpi import virtual_screen

# --------------------------------------------------------------------------- constants

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

WHEEL_DELTA = 120
MAPVK_VK_TO_VSC = 0

VK_BACK = 0x08
VK_TAB = 0x09
VK_RETURN = 0x0D
VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_MENU = 0x12
VK_PAUSE = 0x13
VK_CAPITAL = 0x14
VK_ESCAPE = 0x1B
VK_SPACE = 0x20
VK_PRIOR = 0x21
VK_NEXT = 0x22
VK_END = 0x23
VK_HOME = 0x24
VK_LEFT = 0x25
VK_UP = 0x26
VK_RIGHT = 0x27
VK_DOWN = 0x28
VK_SNAPSHOT = 0x2C
VK_INSERT = 0x2D
VK_DELETE = 0x2E
VK_LWIN = 0x5B
VK_APPS = 0x5D
VK_NUMPAD0 = 0x60
VK_F1 = 0x70
VK_LSHIFT = 0xA0
VK_RSHIFT = 0xA1
VK_LCONTROL = 0xA2
VK_RCONTROL = 0xA3
VK_LMENU = 0xA4
VK_RMENU = 0xA5

# parse_combo() returns plain virtual-key codes with this bit OR'd in when the key must be
# sent with KEYEVENTF_EXTENDEDKEY (no real VK uses bit 8, so the encoding is unambiguous).
EXT = 0x100

_EXTENDED_VKS = frozenset(
    {
        VK_UP, VK_DOWN, VK_LEFT, VK_RIGHT, VK_INSERT, VK_DELETE, VK_HOME, VK_END,
        VK_PRIOR, VK_NEXT, VK_RCONTROL, VK_RMENU, VK_LWIN, 0x5C, VK_APPS, VK_SNAPSHOT,
    }
)  # fmt: skip

_NAMED_KEYS: dict[str, int] = {
    "return": VK_RETURN, "enter": VK_RETURN,
    "kp_enter": VK_RETURN | EXT,
    "tab": VK_TAB,
    "escape": VK_ESCAPE, "esc": VK_ESCAPE,
    "backspace": VK_BACK,
    "delete": VK_DELETE | EXT, "del": VK_DELETE | EXT,
    "insert": VK_INSERT | EXT,
    "home": VK_HOME | EXT,
    "end": VK_END | EXT,
    "page_up": VK_PRIOR | EXT, "prior": VK_PRIOR | EXT, "pageup": VK_PRIOR | EXT,
    "page_down": VK_NEXT | EXT, "next": VK_NEXT | EXT, "pagedown": VK_NEXT | EXT,
    "up": VK_UP | EXT, "down": VK_DOWN | EXT, "left": VK_LEFT | EXT, "right": VK_RIGHT | EXT,
    "space": VK_SPACE,
    "print": VK_SNAPSHOT | EXT,
    "menu": VK_APPS | EXT,
    "pause": VK_PAUSE,
    "caps_lock": VK_CAPITAL,
    "ctrl": VK_CONTROL, "control": VK_CONTROL, "control_l": VK_LCONTROL,
    "control_r": VK_RCONTROL | EXT, "ctrl_l": VK_LCONTROL, "ctrl_r": VK_RCONTROL | EXT,
    "alt": VK_MENU, "alt_l": VK_LMENU, "alt_r": VK_RMENU | EXT,
    "shift": VK_SHIFT, "shift_l": VK_LSHIFT, "shift_r": VK_RSHIFT,
    "super": VK_LWIN | EXT, "win": VK_LWIN | EXT, "cmd": VK_LWIN | EXT,
    "meta": VK_LWIN | EXT, "super_l": VK_LWIN | EXT, "super_r": 0x5C | EXT,
    "minus": 0xBD, "equal": 0xBB, "plus": 0xBB, "comma": 0xBC, "period": 0xBE,
    "slash": 0xBF, "semicolon": 0xBA, "apostrophe": 0xDE, "quote": 0xDE,
    "bracketleft": 0xDB, "bracketright": 0xDD, "backslash": 0xDC, "grave": 0xC0,
}  # fmt: skip
for _i in range(10):
    _NAMED_KEYS[f"kp_{_i}"] = VK_NUMPAD0 + _i
for _i in range(1, 25):
    _NAMED_KEYS[f"f{_i}"] = VK_F1 + _i - 1

_MODIFIER_VKS = frozenset({VK_SHIFT, VK_CONTROL, VK_MENU, VK_LSHIFT, VK_RSHIFT, VK_LCONTROL,
                           VK_RCONTROL, VK_LMENU, VK_RMENU, VK_LWIN, 0x5C})  # fmt: skip

UIPI_MESSAGE = (
    "Windows did not accept the input — the target window may be running as "
    "administrator (UIPI)"
)


class InputCancelled(RuntimeError):
    """A long input (typing) stopped early because the user took control."""


class InputRejected(OSError):
    """SendInput injected fewer events than we sent (usually UIPI blocking us)."""


# --------------------------------------------------------------------------- structures

ULONG_PTR = ctypes.c_size_t


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
_user32.SendInput.restype = wintypes.UINT
_user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
_user32.GetCursorPos.restype = wintypes.BOOL
_user32.MapVirtualKeyW.argtypes = [wintypes.UINT, wintypes.UINT]
_user32.MapVirtualKeyW.restype = wintypes.UINT
_user32.VkKeyScanW.argtypes = [wintypes.WCHAR]
_user32.VkKeyScanW.restype = ctypes.c_short


# --------------------------------------------------------------------------- pure helpers


def normalize_absolute(
    p: Point, screen: tuple[int, int, int, int]
) -> tuple[int, int]:
    """Screen pixel -> 0..65535 absolute coordinates over the virtual desktop.

    Windows maps a normalized value ``n`` back to pixel ``floor(n * size / 65536)``, so we
    use the ceiling of the inverse; that makes the round trip exact for every pixel.
    Points outside the desktop are clamped to its edge.
    """
    left, top, width, height = screen
    width, height = max(width, 1), max(height, 1)
    x = min(max(p[0] - left, 0), width - 1)
    y = min(max(p[1] - top, 0), height - 1)
    return (
        min((x * 65536 + width - 1) // width, 65535),
        min((y * 65536 + height - 1) // height, 65535),
    )


def ease_out_cubic(t: float) -> float:
    t = min(max(t, 0.0), 1.0)
    return 1.0 - (1.0 - t) ** 3


def is_extended(code: int) -> bool:
    """True when a parse_combo() code must be sent with KEYEVENTF_EXTENDEDKEY."""
    return bool(code & EXT)


def vk_of(code: int) -> int:
    return code & 0xFF


def _split_combo(combo: str) -> list[str]:
    s = combo.strip()
    if s == "+":
        return ["plus"]
    if s.endswith("++"):
        return [*s[:-2].split("+"), "plus"]
    return s.split("+")


def _key_code(name: str) -> int:
    raw = name.strip()
    if not raw:
        raise ValueError(f"unknown key name: {name!r}")
    low = raw.lower()
    if low in _NAMED_KEYS:
        return _NAMED_KEYS[low]
    if len(raw) == 1:
        if "a" <= low <= "z" or "0" <= low <= "9":
            return ord(low.upper())
        scan = _user32.VkKeyScanW(raw)
        if scan != -1:
            return scan & 0xFF
    raise ValueError(f"unknown key name: {name!r}")


def parse_combo(combo: str) -> list[int]:
    """'ctrl+shift+T' -> [VK_CONTROL, VK_SHIFT, ord('T')]. Pure for every named key.

    Entries carry the EXT bit (see ``is_extended`` / ``vk_of``) where the key needs
    KEYEVENTF_EXTENDEDKEY. Raises ValueError naming the first unknown key.
    A lone punctuation char not in the name table is resolved through VkKeyScanW (layout
    dependent); if it needs Shift, Shift is inserted before it.
    """
    if not combo or not combo.strip():
        raise ValueError(f"unknown key name: {combo!r}")
    out: list[int] = []
    for tok in _split_combo(combo):
        low = tok.strip().lower()
        if low not in _NAMED_KEYS and len(tok.strip()) == 1 and not low.isalnum():
            scan = _user32.VkKeyScanW(tok.strip())
            if scan != -1:
                state = (scan >> 8) & 0xFF
                if state & 1:
                    out.append(VK_SHIFT)
                if state & 2:
                    out.append(VK_CONTROL)
                if state & 4:
                    out.append(VK_MENU)
                out.append(scan & 0xFF)
                continue
        out.append(_key_code(tok))
    return out


# --------------------------------------------------------------------------- driver

_BUTTON_FLAGS = {
    "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
    "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
    "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
}
_CLICK_GAP_S = 0.025  # down/up pairs of a double click, well inside the double-click time
# Typing. Windows 11 Notepad's editor dropped and repeated characters at 32 chars / 3 ms
# and still at 16 / 8 ms ("iiiiiiiiies"), so text of PASTE_MIN_CHARS or more goes in via
# the clipboard (exact and instant); shorter text is typed gently, a few chars at a time.
PASTE_MIN_CHARS = 12
_TYPE_BATCH = 4
_TYPE_PAUSE_S = 0.012
_SCROLL_GAP_S = 0.004
_KEY_REPEAT_GAP_S = 0.008
_SHORT_HOP_PX = 900.0  # moves shorter than this get proportionally shorter animations
_MOVE_HZ = 120


def _key_input(code: int, *, up: bool) -> INPUT:
    vk = vk_of(code)
    flags = (KEYEVENTF_EXTENDEDKEY if is_extended(code) else 0) | (KEYEVENTF_KEYUP if up else 0)
    scan = _user32.MapVirtualKeyW(vk, MAPVK_VK_TO_VSC)
    i = INPUT(type=INPUT_KEYBOARD)
    i.ki = KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags, time=0, dwExtraInfo=0)
    return i


def _unit_input(unit: int, *, up: bool) -> INPUT:
    i = INPUT(type=INPUT_KEYBOARD)
    i.ki = KEYBDINPUT(
        wVk=0,
        wScan=unit,
        dwFlags=KEYEVENTF_UNICODE | (KEYEVENTF_KEYUP if up else 0),
        time=0,
        dwExtraInfo=0,
    )
    return i


def _mouse_input(flags: int, dx: int = 0, dy: int = 0, data: int = 0) -> INPUT:
    i = INPUT(type=INPUT_MOUSE)
    i.mi = MOUSEINPUT(dx=dx, dy=dy, mouseData=data & 0xFFFFFFFF, dwFlags=flags, time=0,
                      dwExtraInfo=0)  # fmt: skip
    return i


def _send(events: list[INPUT]) -> None:
    if not events:
        return
    arr = (INPUT * len(events))(*events)
    sent = _user32.SendInput(len(events), arr, ctypes.sizeof(INPUT))
    if sent < len(events):
        raise InputRejected(UIPI_MESSAGE)


class WinInputDriver:
    """contracts.InputDriver on top of SendInput."""

    def __init__(self, move_s: float = 0.12, *, paste_ok: bool = True) -> None:
        self.move_s = move_s
        self.paste_ok = paste_ok  # long text via the clipboard (see PASTE_MIN_CHARS)
        self._lock = threading.Lock()
        self._held_keys: set[int] = set()  # parse_combo codes (with EXT bit)
        self._held_buttons: set[str] = set()

    # ----- low-level, tracked

    def _key_down(self, code: int) -> None:
        with self._lock:
            self._held_keys.add(code)
        _send([_key_input(code, up=False)])

    def _key_up(self, code: int) -> None:
        try:
            _send([_key_input(code, up=True)])
        finally:
            with self._lock:
                self._held_keys.discard(code)

    def _button_down(self, button: str) -> None:
        with self._lock:
            self._held_buttons.add(button)
        _send([_mouse_input(_BUTTON_FLAGS[button][0])])

    def _button_up(self, button: str) -> None:
        try:
            _send([_mouse_input(_BUTTON_FLAGS[button][1])])
        finally:
            with self._lock:
                self._held_buttons.discard(button)

    def _jump(self, p: Point) -> None:
        nx, ny = normalize_absolute(p, virtual_screen())
        _send([_mouse_input(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
                            nx, ny)])  # fmt: skip

    def _press_mods(self, modifiers: str | None) -> list[int]:
        pressed: list[int] = []
        if not modifiers:
            return pressed
        codes = parse_combo(modifiers)
        try:
            for c in codes:
                self._key_down(c)
                pressed.append(c)
        except BaseException:
            self._release_codes(pressed)
            raise
        return pressed

    def _release_codes(self, codes: list[int]) -> None:
        err: BaseException | None = None
        for c in reversed(codes):
            try:
                self._key_up(c)
            except BaseException as e:  # keep releasing the rest
                err = err or e
        if err is not None:
            raise err

    # ----- InputDriver

    def move(self, p: Point, *, duration_s: float, scale: bool = True) -> None:
        if duration_s <= 0:
            self._jump(p)
            return
        sx, sy = self.cursor_position()
        dist = ((p[0] - sx) ** 2 + (p[1] - sy) ** 2) ** 0.5
        if scale:
            # Short hops get proportionally short animations (a 90 px move shouldn't take
            # as long as crossing the screen), never below ~2 frames.
            duration_s = max(min(duration_s, duration_s * dist / _SHORT_HOP_PX), 0.017)
            if dist < 3:
                self._jump(p)
                return
        steps = max(1, int(duration_s * _MOVE_HZ))
        t0 = time.perf_counter()
        for i in range(1, steps + 1):
            e = ease_out_cubic(i / steps)
            self._jump((round(sx + (p[0] - sx) * e), round(sy + (p[1] - sy) * e)))
            wait = t0 + duration_s * i / steps - time.perf_counter()
            if wait > 0:
                time.sleep(wait)

    def click(self, p: Point | None, *, button: Literal["left", "right", "middle"],
              count: int, modifiers: str | None) -> None:  # fmt: skip
        if button not in _BUTTON_FLAGS:
            raise ValueError(f"unknown mouse button: {button!r}")
        if p is not None:
            self.move(p, duration_s=self.move_s)
        mods = self._press_mods(modifiers)
        try:
            for n in range(max(1, count)):
                if n:
                    time.sleep(_CLICK_GAP_S)
                try:
                    self._button_down(button)
                finally:
                    self._button_up(button)
        finally:
            self._release_codes(mods)

    def button(self, *, down: bool) -> None:
        if down:
            self._button_down("left")
        else:
            self._button_up("left")

    def drag(self, start: Point, end: Point, *, modifiers: str | None,
             duration_s: float) -> None:  # fmt: skip
        self.move(start, duration_s=self.move_s)
        mods = self._press_mods(modifiers)
        try:
            time.sleep(0.015)
            self._button_down("left")
            try:
                time.sleep(0.02)
                # never scaled: drag targets need a stream of moves with the button down
                self.move(end, duration_s=max(duration_s, 0.15), scale=False)
                time.sleep(0.02)
            finally:
                self._button_up("left")
        finally:
            self._release_codes(mods)

    def scroll(self, p: Point | None, *, direction: ScrollDirection, amount: int,
               modifiers: str | None) -> None:  # fmt: skip
        if direction not in ("up", "down", "left", "right"):
            raise ValueError(f"unknown scroll direction: {direction!r}")
        if p is not None:
            self.move(p, duration_s=self.move_s)
        flag = MOUSEEVENTF_WHEEL if direction in ("up", "down") else MOUSEEVENTF_HWHEEL
        delta = WHEEL_DELTA if direction in ("up", "right") else -WHEEL_DELTA
        mods = self._press_mods(modifiers)
        try:
            for n in range(max(0, amount)):
                if n:
                    time.sleep(_SCROLL_GAP_S)
                _send([_mouse_input(flag, data=delta)])
        finally:
            self._release_codes(mods)

    def type_text(self, text: str, *, cancel: threading.Event | None = None) -> str | None:
        n = len([c for c in text if c != "\r"])
        if len(text) >= PASTE_MIN_CHARS and self.paste_ok:
            if cancel is not None and cancel.is_set():
                raise InputCancelled("typing stopped: the user took control")
            from .win import windows
            from .win.clipboard import paste_text

            typing_into = windows.foreground_hwnd()

            def press_paste() -> None:
                # the user may have grabbed the mouse or keyboard while we set up
                if cancel is not None and cancel.is_set():
                    raise InputCancelled("paste stopped: the user took control")
                self.key("ctrl+v", repeat=1)

            # A trailing line break means "press Enter" ("youtube.com\n"). Pasted, it is
            # just text: Chrome's address bar drops it and never navigates. So paste the
            # body and press real Return keys for the trailing breaks.
            body = text.rstrip("\r\n")
            enters = text[len(body):].count("\n")
            if body and paste_text(body, press_paste):
                if enters:
                    if cancel is not None and cancel.is_set():
                        raise InputCancelled("typing stopped: the user took control")
                    # Pasting takes about half a second: long enough for a notification or
                    # a dialog to take the focus, and Enter must not land in that.
                    if windows.foreground_hwnd() != typing_into:
                        raise RuntimeError(
                            f"pasted {len(body)} characters, but another window came to the "
                            "front, so Enter was not pressed")
                    self.key("Return", repeat=enters)
                    return f"pasted {len(body)} characters, then pressed Enter"
                return f"pasted {n} characters"
        batch: list[INPUT] = []
        chars_in_batch = 0

        def flush() -> None:
            nonlocal batch, chars_in_batch
            if cancel is not None and cancel.is_set():
                raise InputCancelled("typing stopped part-way: the user took control")
            if batch:
                _send(batch)
                time.sleep(_TYPE_PAUSE_S)
            batch, chars_in_batch = [], 0

        for ch in text:
            if ch == "\r":
                continue
            if ch == "\n":
                batch += [_key_input(VK_RETURN, up=False), _key_input(VK_RETURN, up=True)]
            elif ch == "\t":
                batch += [_key_input(VK_TAB, up=False), _key_input(VK_TAB, up=True)]
            else:
                data = ch.encode("utf-16-le")
                for k in range(0, len(data), 2):
                    unit = int.from_bytes(data[k : k + 2], "little")
                    batch += [_unit_input(unit, up=False), _unit_input(unit, up=True)]
            chars_in_batch += 1
            if chars_in_batch >= _TYPE_BATCH:
                flush()
        flush()
        return f"typed {n} characters"

    def key(self, combo: str, *, repeat: int) -> None:
        codes = parse_combo(combo)
        for n in range(max(1, repeat)):
            if n:
                time.sleep(_KEY_REPEAT_GAP_S)
            self._tap(codes)

    def _tap(self, codes: list[int]) -> None:
        pressed: list[int] = []
        try:
            for c in codes:
                self._key_down(c)
                pressed.append(c)
        finally:
            self._release_codes(pressed)

    def hold_key(self, combo: str, *, duration_s: float, cancel: threading.Event) -> None:
        codes = parse_combo(combo)
        pressed: list[int] = []
        try:
            for c in codes:
                self._key_down(c)
                pressed.append(c)
            cancel.wait(max(duration_s, 0.0))
        finally:
            self._release_codes(pressed)

    def cursor_position(self) -> Point:
        pt = wintypes.POINT()
        if not _user32.GetCursorPos(ctypes.byref(pt)):
            raise ctypes.WinError(ctypes.get_last_error())
        return (pt.x, pt.y)

    def release_all(self) -> None:
        with self._lock:
            keys = list(self._held_keys)
            buttons = list(self._held_buttons)
        for b in buttons:
            try:
                self._button_up(b)
            except BaseException:
                with self._lock:
                    self._held_buttons.discard(b)
        for c in keys:
            try:
                self._key_up(c)
            except BaseException:
                with self._lock:
                    self._held_keys.discard(c)

    @property
    def held(self) -> tuple[frozenset[int], frozenset[str]]:
        """Snapshot of (held key codes, held buttons); for tests and diagnostics."""
        with self._lock:
            return frozenset(self._held_keys), frozenset(self._held_buttons)


# --------------------------------------------------------------------------- dry run


class DryRunDriver:
    """Same interface as WinInputDriver; does nothing but record what it was asked."""

    def __init__(self, start: Point = (0, 0)) -> None:
        self.calls: list[str] = []
        self._pos: Point = start

    def move(self, p: Point, *, duration_s: float) -> None:
        self.calls.append(f"move {p} over {duration_s:g}s")
        self._pos = p

    def click(self, p: Point | None, *, button: Literal["left", "right", "middle"],
              count: int, modifiers: str | None) -> None:  # fmt: skip
        self.calls.append(f"click {button} x{count} at {p if p is not None else 'cursor'}"
                          + (f" with {modifiers}" if modifiers else ""))  # fmt: skip
        if p is not None:
            self._pos = p

    def button(self, *, down: bool) -> None:
        self.calls.append(f"left button {'down' if down else 'up'} at {self._pos}")

    def drag(self, start: Point, end: Point, *, modifiers: str | None,
             duration_s: float) -> None:  # fmt: skip
        self.calls.append(f"drag {start} -> {end} over {duration_s:g}s"
                          + (f" with {modifiers}" if modifiers else ""))  # fmt: skip
        self._pos = end

    def scroll(self, p: Point | None, *, direction: ScrollDirection, amount: int,
               modifiers: str | None) -> None:  # fmt: skip
        self.calls.append(f"scroll {direction} x{amount} at {p if p is not None else 'cursor'}"
                          + (f" with {modifiers}" if modifiers else ""))  # fmt: skip
        if p is not None:
            self._pos = p

    def type_text(self, text: str, *, cancel: threading.Event | None = None) -> str | None:
        self.calls.append(f"type {text!r}")
        return f"typed {len(text)} characters"

    def key(self, combo: str, *, repeat: int) -> None:
        self.calls.append(f"key {combo} x{repeat}")

    def hold_key(self, combo: str, *, duration_s: float, cancel: threading.Event) -> None:
        self.calls.append(f"hold_key {combo} for {duration_s:g}s")

    def cursor_position(self) -> Point:
        return self._pos

    def release_all(self) -> None:
        self.calls.append("release_all")


__all__ = [
    "EXT",
    "DryRunDriver",
    "InputCancelled",
    "InputRejected",
    "WinInputDriver",
    "ease_out_cubic",
    "is_extended",
    "normalize_absolute",
    "parse_combo",
    "vk_of",
]
