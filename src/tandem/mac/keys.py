"""Key names -> the Mac's virtual key codes (kVK_* in HIToolbox/Events.h).

A code names a place on the keyboard, not a character: "c" sits elsewhere on a Dvorak or a
Russian layout. So characters are looked up in the layout that is active right now.
"""

from __future__ import annotations

import ctypes
import functools
import logging
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from Foundation import NSOperationQueue

log = logging.getLogger(__name__)

RETURN = 0x24
TAB = 0x30
SPACE = 0x31
BACKSPACE = 0x33  # the key a Mac calls "delete"
ESCAPE = 0x35
RIGHT_COMMAND = 0x36
COMMAND = 0x37
SHIFT = 0x38
CAPS_LOCK = 0x39
OPTION = 0x3A
CONTROL = 0x3B
RIGHT_SHIFT = 0x3C
RIGHT_OPTION = 0x3D
RIGHT_CONTROL = 0x3E
FN = 0x3F
KP_ENTER = 0x4C
MENU = 0x6E
BESIDE_SHIFT = 0x32  # ` on a US keyboard, < on most European ones
HELP = 0x72  # where a PC keyboard has Insert
HOME = 0x73
PAGE_UP = 0x74
FORWARD_DELETE = 0x75
END = 0x77
PAGE_DOWN = 0x79
LEFT, RIGHT, DOWN, UP = 0x7B, 0x7C, 0x7D, 0x7E

_F_KEYS = (0x7A, 0x78, 0x63, 0x76, 0x60, 0x61, 0x62, 0x64, 0x65, 0x6D, 0x67, 0x6F,
           0x69, 0x6B, 0x71, 0x6A, 0x40, 0x4F, 0x50, 0x5A)  # F1 to F20: a Mac knows no others
_KP_DIGITS = (0x52, 0x53, 0x54, 0x55, 0x56, 0x57, 0x58, 0x59, 0x5B, 0x5C)

COMMANDS = frozenset({COMMAND, RIGHT_COMMAND})
SHIFTS = frozenset({SHIFT, RIGHT_SHIFT})
OPTIONS = frozenset({OPTION, RIGHT_OPTION})
CONTROLS = frozenset({CONTROL, RIGHT_CONTROL})
MODIFIERS = COMMANDS | SHIFTS | OPTIONS | CONTROLS
ARROWS = frozenset({LEFT, RIGHT, DOWN, UP})
KEYPAD = frozenset({*_KP_DIGITS, KP_ENTER})
# Keys that count as "function keys": macOS marks their events, and shortcuts such as
# ctrl+arrow (next Space) only match events with that mark.
FUNCTION_KEYS = ARROWS | {*_F_KEYS, HELP, HOME, END, PAGE_UP, PAGE_DOWN, FORWARD_DELETE}

_NAMED_KEYS: dict[str, int] = {
    "return": RETURN, "enter": RETURN, "kp_enter": KP_ENTER,
    "tab": TAB, "space": SPACE,
    "escape": ESCAPE, "esc": ESCAPE,
    "backspace": BACKSPACE,
    "delete": FORWARD_DELETE, "del": FORWARD_DELETE,
    "insert": HELP, "ins": HELP,
    "home": HOME, "end": END,
    "page_up": PAGE_UP, "prior": PAGE_UP, "pageup": PAGE_UP,
    "page_down": PAGE_DOWN, "next": PAGE_DOWN, "pagedown": PAGE_DOWN,
    "up": UP, "down": DOWN, "left": LEFT, "right": RIGHT,
    "print": _F_KEYS[12], "pause": _F_KEYS[14],  # what a PC keyboard's keys are to a Mac
    "menu": MENU,
    "caps_lock": CAPS_LOCK,
    "ctrl": CONTROL, "control": CONTROL, "ctrl_l": CONTROL, "control_l": CONTROL,
    "ctrl_r": RIGHT_CONTROL, "control_r": RIGHT_CONTROL,
    "alt": OPTION, "option": OPTION, "alt_l": OPTION, "alt_r": RIGHT_OPTION,
    "shift": SHIFT, "shift_l": SHIFT, "shift_r": RIGHT_SHIFT,
    "cmd": COMMAND, "command": COMMAND, "super": COMMAND, "win": COMMAND, "windows": COMMAND,
    "meta": COMMAND, "super_l": COMMAND, "super_r": RIGHT_COMMAND,
    **{f"kp_{i}": code for i, code in enumerate(_KP_DIGITS)},
    **{f"f{i}": code for i, code in enumerate(_F_KEYS, 1)},
}  # fmt: skip

# Named by the character they write, so that the layout decides where they are.
_NAMED_CHARACTERS = {
    "minus": "-", "equal": "=", "plus": "+", "comma": ",", "period": ".", "slash": "/",
    "semicolon": ";", "apostrophe": "'", "quote": "'", "bracketleft": "[", "bracketright": "]",
    "backslash": "\\", "grave": "`",
}  # fmt: skip


# --------------------------------------------------------------------------- layouts


@dataclass(frozen=True)
class Key:
    """How to write a character: which key, and what to hold with it."""

    code: int
    shift: bool = False
    option: bool = False
    dead: bool = False  # only starts an accent: the character follows with the next key


@dataclass(frozen=True)
class Layout:
    keys: Mapping[str, Key]
    # The unshifted keys while cmd is held. Russian and Greek write Latin letters then, and
    # "Dvorak - QWERTY ⌘" moves its letters.
    command: Mapping[str, int] = field(default_factory=dict)
    # An input method (Chinese, Japanese, Korean...) turns typed letters into something else.
    composes: bool = False

    def to_type(self, char: str) -> Key | None:
        """The key that writes ``char`` on its own or with shift."""
        key = self.keys.get(char)
        return None if key is None or key.option or key.dead else key

    def to_press(self, char: str, *, command: bool) -> Key | None:
        low = char.lower()
        if command and low in self.command:
            return Key(self.command[low])
        found = self.keys.get(low) or self.keys.get(char)
        if found is None and low in self.command:
            return Key(self.command[low])
        return found


# What UCKeyTranslate calls the held modifiers: Carbon's masks, shifted right by eight.
_COMMAND, _SHIFT, _OPTION = 0x01, 0x02, 0x08
_LEVELS = ((0, False, False), (_SHIFT, True, False), (_OPTION, False, True),
           (_SHIFT | _OPTION, True, True))
# Every key that can write something. Last the ones that only some keyboards have.
_WRITING = (*range(0x0A), *range(0x0B, RETURN), *range(RETURN + 1, TAB), 0x32, 0x0A, 0x5D, 0x5E)


def build_layout(translate: Callable[[int, int], tuple[str, bool]]) -> Layout:
    """``translate(code, held)`` says what a key writes and whether it only starts an accent."""
    keys = {" ": Key(SPACE)}
    for held, shift, option in _LEVELS:
        for code in _WRITING:
            char, dead = translate(code, held)
            if len(char) == 1 and char.isprintable():
                keys.setdefault(char, Key(code, shift, option, dead))
    command: dict[str, int] = {}
    for code in _WRITING:
        char, _ = translate(code, _COMMAND)
        if len(char) == 1 and char.isprintable():
            command.setdefault(char.lower(), code)
    return Layout(keys, command)


# The US keyboard, by key code: for when macOS won't say what the layout is.
_US = "asdfhgzxcv§bqweryt123465=97-80]ou[ip\rlj'k;\\,/nm.\t `"
_US_SHIFT = "ASDFHGZXCV±BQWERYT!@#$^%+(&_*)}OU{IP\rLJ\"K:|<?NM>\t ~"


def _translate_us(code: int, held: int) -> tuple[str, bool]:
    row = {0: _US, _COMMAND: _US, _SHIFT: _US_SHIFT}.get(held, "")
    return row[code : code + 1], False


US = build_layout(_translate_us)

_UTF8 = 0x08000100  # kCFStringEncodingUTF8
_KEY_DOWN = 0  # kUCKeyActionDown
_NO_DEAD_KEYS = 1  # kUCKeyTranslateNoDeadKeysMask
_MAIN_WAIT_S = 0.5


@functools.cache
def _libraries() -> tuple[Any, Any]:
    """Carbon (its keyboard functions aren't in pyobjc) and CoreFoundation."""
    frameworks = "/System/Library/Frameworks/"
    carbon = ctypes.CDLL(frameworks + "Carbon.framework/Carbon")
    cf = ctypes.CDLL(frameworks + "CoreFoundation.framework/CoreFoundation")
    ref = ctypes.c_void_p
    for name in ("TISCopyCurrentKeyboardLayoutInputSource", "TISCopyCurrentKeyboardInputSource"):
        getattr(carbon, name).argtypes = []
        getattr(carbon, name).restype = ref
    carbon.TISGetInputSourceProperty.argtypes = [ref, ref]
    carbon.TISGetInputSourceProperty.restype = ref
    carbon.LMGetKbdType.argtypes = []
    carbon.LMGetKbdType.restype = ctypes.c_uint8
    carbon.UCKeyTranslate.argtypes = [
        ref, ctypes.c_uint16, ctypes.c_uint16, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32), ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong),
        ctypes.POINTER(ctypes.c_uint16),
    ]
    carbon.UCKeyTranslate.restype = ctypes.c_int32
    cf.CFDataGetBytePtr.argtypes = [ref]
    cf.CFDataGetBytePtr.restype = ref
    cf.CFDataGetLength.argtypes = [ref]
    cf.CFDataGetLength.restype = ctypes.c_long
    cf.CFStringGetCString.argtypes = [ref, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
    cf.CFStringGetCString.restype = ctypes.c_bool
    cf.CFBooleanGetValue.argtypes = [ref]
    cf.CFBooleanGetValue.restype = ctypes.c_bool
    cf.CFEqual.argtypes = [ref, ref]
    cf.CFEqual.restype = ctypes.c_bool
    cf.CFRelease.argtypes = [ref]
    cf.CFRelease.restype = None
    return carbon, cf


def _property(source: int, name: str) -> int | None:
    carbon, _ = _libraries()
    value: int | None = carbon.TISGetInputSourceProperty(
        source, ctypes.c_void_p.in_dll(carbon, name))
    return value


def _translator(data: bytes, keyboard: int) -> Callable[[int, int], tuple[str, bool]]:
    carbon, _ = _libraries()
    layout = ctypes.create_string_buffer(data, len(data))
    out = (ctypes.c_uint16 * 8)()

    def ask(code: int, held: int, options: int) -> tuple[str, bool]:
        started, length = ctypes.c_uint32(0), ctypes.c_ulong(0)
        failed = carbon.UCKeyTranslate(layout, code, _KEY_DOWN, held, keyboard, options,
                                       ctypes.byref(started), len(out), ctypes.byref(length), out)
        text = b"" if failed else bytes(out)[: length.value * 2]
        return text.decode("utf-16-le", "ignore"), started.value != 0

    def translate(code: int, held: int) -> tuple[str, bool]:
        text, dead = ask(code, held, 0)
        return (ask(code, held, _NO_DEAD_KEYS)[0], True) if dead and not text else (text, False)

    return translate


_layouts: dict[tuple[str, int], Layout] = {}


def _read_layout() -> Layout | None:
    """The layout in use. Main thread only: macOS can end a program that asks from another."""
    carbon, cf = _libraries()
    # Not "...KeyboardInputSource": an input method has no keys of its own, only a layout.
    source = carbon.TISCopyCurrentKeyboardLayoutInputSource()
    if not source:
        return None
    try:
        name = ctypes.create_string_buffer(512)
        ident = _property(source, "kTISPropertyInputSourceID")
        if ident:
            cf.CFStringGetCString(ident, name, len(name), _UTF8)
        known = (name.value.decode("utf-8", "replace"), carbon.LMGetKbdType())
        if known not in _layouts:
            data = _property(source, "kTISPropertyUnicodeKeyLayoutData")
            if not data:
                return None
            raw = ctypes.string_at(cf.CFDataGetBytePtr(data), cf.CFDataGetLength(data))
            _layouts[known] = build_layout(_translator(raw, known[1]))
        return replace(_layouts[known], composes=_composes())
    finally:
        cf.CFRelease(source)


def _composes() -> bool:
    carbon, cf = _libraries()
    source = carbon.TISCopyCurrentKeyboardInputSource()
    if not source:
        return False
    try:
        kind = _property(source, "kTISPropertyInputSourceType")
        plain = ctypes.c_void_p.in_dll(carbon, "kTISTypeKeyboardLayout")
        if not kind or cf.CFEqual(kind, plain):
            return False
        ascii_too = _property(source, "kTISPropertyInputSourceIsASCIICapable")
        return not (ascii_too and cf.CFBooleanGetValue(ascii_too))
    finally:
        cf.CFRelease(source)


def _on_main[T](work: Callable[[], T | None]) -> T | None:
    """Run ``work`` on the main thread. None if that is too busy to answer soon."""
    if threading.current_thread() is threading.main_thread():
        return work()
    done = threading.Event()
    result: list[T | None] = []

    def run() -> None:
        try:
            result.append(work())
        finally:
            done.set()

    NSOperationQueue.mainQueue().addOperationWithBlock_(run)
    done.wait(_MAIN_WAIT_S)
    return result[0] if result else None


def _try_read() -> Layout | None:
    try:
        return _read_layout()
    except Exception:
        log.warning("could not read the keyboard layout", exc_info=True)
        return None


_latest = US


def current_layout() -> Layout:
    """The keyboard layout in use, from any thread; the last known one if macOS won't say."""
    global _latest
    _latest = _on_main(_try_read) or _latest
    return _latest


# --------------------------------------------------------------------------- combos


def _split_combo(combo: str) -> list[str]:
    s = combo.strip()
    if s == "+":
        return ["plus"]
    if s.endswith("++"):
        return [*s[:-2].split("+"), "plus"]
    return s.split("+")


def parse_combo(combo: str) -> list[int]:
    """'cmd+shift+T' -> [COMMAND, SHIFT, the key that writes t]. Codes in the order written.

    Raises ValueError naming the first unknown key. A character that takes shift or option on
    this keyboard gets it inserted; a capital letter doesn't, "cmd+C" is cmd+c. A code can be 0.
    """
    if not combo or not combo.strip():
        raise ValueError(f"unknown key name: {combo!r}")
    names = _split_combo(combo)
    held = {_NAMED_KEYS.get(n.strip().lower()) for n in names} & MODIFIERS
    out: list[int] = []
    for name in names:
        out += _codes(name, held, out)
    return out


def _codes(name: str, held: set[int | None], before: list[int]) -> list[int]:
    raw = name.strip()
    low = raw.lower()
    command = bool(held & COMMANDS)
    if low in ("delete", "del") and command:
        return [BACKSPACE]  # what "cmd+delete" means on every Mac: ⌘⌫, move to the Bin
    if low in _NAMED_KEYS:
        return [_NAMED_KEYS[low]]
    char = _NAMED_CHARACTERS.get(low, raw)
    key = current_layout().to_press(char, command=command) if len(char) == 1 else None
    if key is None:
        key = US.to_press(char, command=command) if len(char) == 1 else None
    if key is None:
        raise ValueError(f"unknown key name: {name!r}")
    if char == "`" and command and key.shift:
        # The next window of an app. macOS looks for the key that writes `, but not with
        # shift: there (German, say) the shortcut people know is cmd+<.
        return [BESIDE_SHIFT]
    if char.isdigit() and held & (COMMANDS | CONTROLS | OPTIONS):
        return [key.code]  # French digits take shift, but cmd+1 is the bare key there too
    out = [SHIFT] if key.shift and not SHIFTS & {*before} else []
    if key.option and not OPTIONS & {*before}:
        out.append(OPTION)
    return [*out, key.code]
