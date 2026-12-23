"""The Mac driver and its key names, against a small stand-in for Quartz."""

from __future__ import annotations

import sys
import threading
import time
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from .mac_fakes import load

# fmt: off
CONSTANTS = {  # values as in pyobjc's Quartz/CoreGraphics/_metadata.py
    "kCGEventLeftMouseDown": 1, "kCGEventLeftMouseUp": 2, "kCGEventRightMouseDown": 3,
    "kCGEventRightMouseUp": 4, "kCGEventMouseMoved": 5, "kCGEventLeftMouseDragged": 6,
    "kCGEventRightMouseDragged": 7, "kCGEventFlagsChanged": 12, "kCGEventOtherMouseDown": 25,
    "kCGEventOtherMouseUp": 26, "kCGEventOtherMouseDragged": 27,
    "kCGMouseButtonLeft": 0, "kCGMouseButtonRight": 1, "kCGMouseButtonCenter": 2,
    "kCGMouseEventClickState": 1, "kCGMouseEventDeltaX": 4, "kCGMouseEventDeltaY": 5,
    "kCGKeyboardEventAutorepeat": 8, "kCGEventSourceUserData": 42,
    "kCGEventSourceStateHIDSystemState": 1, "kCGHIDEventTap": 0, "kCGScrollEventUnitPixel": 0,
    "kCGEventFlagMaskShift": 0x20000, "kCGEventFlagMaskControl": 0x40000,
    "kCGEventFlagMaskAlternate": 0x80000, "kCGEventFlagMaskCommand": 0x100000,
    "kCGEventFlagMaskNumericPad": 0x200000, "kCGEventFlagMaskSecondaryFn": 0x800000,
    "kCGEventFilterMaskPermitLocalMouseEvents": 1,
    "kCGEventFilterMaskPermitLocalKeyboardEvents": 2,
    "kCGEventFilterMaskPermitSystemDefinedEvents": 4,
    "kCGEventSuppressionStateSuppressionInterval": 0,
    "kCGEventSuppressionStateRemoteMouseDrag": 1,
}
# fmt: on
SHIFT, CTRL, ALT, CMD = 0x20000, 0x40000, 0x80000, 0x100000
FN, PAD = 0x800000, 0x200000
MASKS = SHIFT | CTRL | ALT | CMD | FN | PAD
KEY_DOWN, KEY_UP, FLAGS_CHANGED, SCROLL = 10, 11, 12, 22


class Event(SimpleNamespace):
    """One event as an app would see it."""

    @property
    def mods(self) -> int:
        return int(self.flags & MASKS)


class FakeQuartz(ModuleType):
    def __init__(self) -> None:
        super().__init__("Quartz")
        for name, value in CONSTANTS.items():
            setattr(self, name, value)
        self.posted: list[Event] = []
        self.pointer = (10.0, 10.0)
        self.ignores_us = False
        self.fail_on: int | None = None  # posting this key code raises
        self.displays = {1: (0.0, 0.0, 1440.0, 900.0), 7: (-1920.0, -100.0, 1920.0, 1080.0)}
        self.permitted: dict[int, int] = {}
        self.suppression: float | None = None

    # events
    def CGEventCreate(self, _source: Any) -> Event:
        return Event(at=self.pointer)

    def CGEventCreateMouseEvent(self, _source: Any, kind: int, at: Any, button: int) -> Event:
        return Event(kind=kind, at=at, button=button, fields={}, flags=None)

    def CGEventCreateKeyboardEvent(self, _source: Any, code: int, down: bool) -> Event:
        return Event(kind=KEY_DOWN if down else KEY_UP, code=code, down=down, text=None,
                     fields={}, flags=None)

    def CGEventCreateScrollWheelEvent(self, _source: Any, unit: int, count: int,
                                      *wheels: int) -> Event:
        assert unit == 0 and count == len(wheels) == 2  # points, not lines
        return Event(kind=SCROLL, wheels=wheels, at=self.pointer, fields={}, flags=None)

    def CGEventKeyboardSetUnicodeString(self, event: Event, length: int, text: str) -> None:
        assert length == len(text.encode("utf-16-le")) // 2 <= 20
        event.text = text

    def CGEventSetFlags(self, event: Event, flags: int) -> None:
        event.flags = flags

    def CGEventSetType(self, event: Event, kind: int) -> None:
        event.kind = kind

    def CGEventSetLocation(self, event: Event, at: Any) -> None:
        event.at = at

    def CGEventGetLocation(self, event: Event) -> Any:
        return SimpleNamespace(x=event.at[0], y=event.at[1])

    def CGEventSetIntegerValueField(self, event: Event, field: int, value: int) -> None:
        assert type(value) is int
        event.fields[field] = value

    def CGEventPost(self, tap: int, event: Event) -> None:
        assert tap == 0
        if self.fail_on is not None and getattr(event, "code", None) == self.fail_on:
            raise OSError("no")
        self.posted.append(event)
        if hasattr(event, "button") and not self.ignores_us:
            self.pointer = (float(event.at[0]), float(event.at[1]))

    # sources and screens
    def CGEventSourceCreate(self, state: int) -> object:
        assert state == 1
        return object()

    def CGEventSourceSetLocalEventsFilterDuringSuppressionState(
            self, _source: Any, mask: int, state: int) -> None:
        self.permitted[state] = mask

    def CGEventSourceSetLocalEventsSuppressionInterval(self, _source: Any, s: float) -> None:
        self.suppression = s

    def CGGetActiveDisplayList(self, most: int, _ids: None, _n: None) -> tuple[int, Any, int]:
        return 0, tuple(self.displays), len(self.displays)

    def CGDisplayBounds(self, display: int) -> Any:
        x, y, w, h = self.displays[display]
        return SimpleNamespace(origin=SimpleNamespace(x=x, y=y),
                               size=SimpleNamespace(width=w, height=h))


class Mac:
    """The modules under test with everything around them faked."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.quartz = FakeQuartz()
        self.trusted = True
        self.prompt = False
        self.window = 5
        self.pasted: list[str] = []
        self.paste_works = True
        self.while_pasting = lambda: None
        services = ModuleType("ApplicationServices")
        services.AXIsProcessTrusted = lambda: self.trusted  # type: ignore[attr-defined]
        foundation = ModuleType("Foundation")
        foundation.NSOperationQueue = None  # type: ignore[attr-defined]
        self.inputs = load(monkeypatch, "inputs", Quartz=self.quartz,
                           ApplicationServices=services, Foundation=foundation)
        self.keys = sys.modules["tandem.mac.keys"]
        import tandem.mac

        for name, fake in {
            "integrity": SimpleNamespace(secure_desktop_active=lambda: self.prompt),
            "windows": SimpleNamespace(foreground_hwnd=lambda: self.window),
            "clipboard": SimpleNamespace(paste_text=self._paste),
        }.items():
            monkeypatch.setattr(tandem.mac, name, fake, raising=False)
        self.layout = self.keys.US
        monkeypatch.setattr(self.keys, "current_layout", lambda: self.layout)
        monkeypatch.setattr(self.inputs.time, "sleep", lambda _s: None)
        self.driver = self.inputs.MacInputDriver(move_s=0)

    def _paste(self, text: str, send_paste: Any) -> bool:
        if not self.paste_works:
            return False
        self.pasted.append(text)
        self.while_pasting()
        send_paste()
        return True

    @property
    def events(self) -> list[Event]:
        return self.quartz.posted

    def keystrokes(self) -> list[tuple[int, int]]:
        """(code, modifiers) of every key pressed, modifiers themselves left out."""
        return [(e.code, e.mods) for e in self.events if e.kind == KEY_DOWN]

    def typed(self) -> list[str]:
        return [e.text for e in self.events if e.kind == KEY_DOWN and e.text is not None]

    def kinds(self) -> list[int]:
        return [e.kind for e in self.events]


@pytest.fixture
def mac(monkeypatch: pytest.MonkeyPatch):
    made = Mac(monkeypatch)
    yield made
    assert made.driver.held == (frozenset(), frozenset())
    assert all(e.fields[42] == 0x7A4D and e.flags is not None for e in made.events)


def layout_of(keys: Any, plain: str, shifted: str, option: dict[int, str] | None = None,
              command: str | None = None, dead: str = "") -> Any:
    """A layout from two rows in key code order, like the US ones in keys.py."""
    def translate(code: int, held: int) -> tuple[str, bool]:
        if held == 8:
            return (option or {}).get(code, ""), False
        row = {0: plain, 2: shifted, 1: plain if command is None else command}.get(held, "")
        char = row[code : code + 1]
        return char, bool(char) and char in dead

    return keys.build_layout(translate)


def german(keys: Any) -> Any:
    return layout_of(
        keys, "asdfhgyxcv<bqwerzt123465´97ß80+ouüip\rljäkö#,-nm.\t ^",
        "ASDFHGYXCV>BQWERZT!\"§$&%`)/?(=*OUÜIP\rLJÄKÖ';_NM:\t °",
        option={0x25: "@", 0x17: "[", 0x16: "]"}, dead="´`^")


# ---------------------------------------------------------------------------- key names


@pytest.mark.parametrize(("combo", "codes"), [
    ("Return", [0x24]), ("enter", [0x24]), ("KP_Enter", [0x4C]), ("TAB", [0x30]),
    ("Escape", [0x35]), ("BackSpace", [0x33]), ("Delete", [0x75]), ("space", [0x31]),
    ("cmd+c", [0x37, 0x08]), ("super+c", [0x37, 0x08]), ("win+c", [0x37, 0x08]),
    ("meta+c", [0x37, 0x08]), ("command+c", [0x37, 0x08]), ("option+Left", [0x3A, 0x7B]),
    ("alt+Left", [0x3A, 0x7B]), ("ctrl+a", [0x3B, 0x00]), ("cmd+shift+T", [0x37, 0x38, 0x11]),
    ("Control_R+A", [0x3E, 0x00]), ("Shift_R+a", [0x3C, 0x00]), ("Super_R+a", [0x36, 0x00]),
    ("F1", [0x7A]), ("f12", [0x6F]), ("f20", [0x5A]), ("Page_Up", [0x74]), ("Next", [0x79]),
    ("Home", [0x73]), ("End", [0x77]), ("Up", [0x7E]), ("KP_0", [0x52]), ("KP_9", [0x5C]),
    ("minus", [0x1B]), ("cmd+equal", [0x37, 0x18]), ("cmd+plus", [0x37, 0x38, 0x18]),
    ("cmd++", [0x37, 0x38, 0x18]), ("+", [0x38, 0x18]), (",", [0x2B]), ("cmd+,", [0x37, 0x2B]),
    ("?", [0x38, 0x2C]), ("shift+?", [0x38, 0x2C]), ("cmd+grave", [0x37, 0x32]),
    (" ctrl + shift + Tab ", [0x3B, 0x38, 0x30]), ("cmd+1", [0x37, 0x12]),
    ("cmd+Delete", [0x37, 0x33]), ("cmd+BackSpace", [0x37, 0x33]), ("option+Delete", [0x3A, 0x75]),
])  # fmt: skip
def test_parse_combo(mac, combo, codes):
    assert mac.inputs.parse_combo(combo) == codes


@pytest.mark.parametrize("bad", ["", "   ", "Blorp", "ctrl+", "ctrl+Blorp", "+a", "€€", "f25", "é"])
def test_unknown_keys_are_refused(mac, bad):
    with pytest.raises(ValueError, match="unknown key name"):
        mac.inputs.parse_combo(bad)


def test_the_error_names_the_key(mac):
    with pytest.raises(ValueError, match="'Blorp'"):
        mac.inputs.parse_combo("ctrl+Blorp")


@pytest.mark.skipif(sys.platform != "win32", reason="the Windows driver only loads on Windows")
def test_knows_every_key_name_windows_knows(mac):
    from tandem.inputs import _NAMED_KEYS

    no_such_key = {"f21", "f22", "f23", "f24"}
    for name in _NAMED_KEYS.keys() - no_such_key:
        assert mac.inputs.parse_combo(name)
    for name in no_such_key:
        with pytest.raises(ValueError):
            mac.inputs.parse_combo(name)


def test_us_fallback_covers_ascii(mac):
    for code in range(0x21, 0x7F):
        assert mac.keys.US.to_type(chr(code)) is not None, chr(code)


def test_shortcuts_follow_the_layout(mac):
    mac.layout = german(mac.keys)
    parse = mac.inputs.parse_combo
    assert parse("cmd+z") == [0x37, 0x10]  # where a US keyboard has y
    assert parse("cmd+plus") == [0x37, 0x1E]  # no shift needed there
    assert parse("cmd+minus") == [0x37, 0x2C]
    assert parse("cmd+ö") == parse("cmd+Ö") == [0x37, 0x29]
    assert parse("cmd+[") == [0x37, 0x3A, 0x17]  # option+5
    assert parse("option+[") == [0x3A, 0x17]
    assert parse("^") == [0x32]
    assert parse("`") == [0x38, 0x18]


def test_the_next_window_of_an_app(mac):
    parse = mac.inputs.parse_combo
    assert parse("cmd+`") == [0x37, 0x32]
    us, shifted = mac.keys._US, mac.keys._US_SHIFT  # Spanish: ` starts an accent, right of p
    mac.layout = layout_of(mac.keys, us[:0x21] + "`" + us[0x22:0x32] + "<",
                           shifted[:0x21] + "^" + shifted[0x22:0x32] + ">", dead="`^")
    assert parse("cmd+`") == parse("cmd+grave") == [0x37, 0x21]
    mac.layout = german(mac.keys)  # there it takes shift, and the shortcut is cmd+<
    assert parse("cmd+`") == [0x37, 0x32]
    assert parse("cmd+shift+`") == [0x37, 0x38, 0x32]


def test_digits_on_a_french_keyboard(mac):
    row = "qsdfhgwxcv@bazeryt&é\"'§(-çè!à$"
    mac.layout = layout_of(mac.keys, row, "QSDFHGWXCV#BAZERYT123465_970*")
    assert mac.inputs.parse_combo("a") == [0x0C]
    assert mac.inputs.parse_combo("cmd+1") == [0x37, 0x12]
    assert mac.inputs.parse_combo("1") == [0x38, 0x12]


def test_latin_shortcuts_on_a_russian_keyboard(mac):
    mac.layout = layout_of(mac.keys, "фыварпячсм]ийцукне", "ФЫВАРПЯЧСМ[ИЙЦУКНЕ",
                           command="asdfhgzxcv]bqweryt")
    assert mac.inputs.parse_combo("cmd+c") == [0x37, 0x08]
    assert mac.inputs.parse_combo("ctrl+c") == [0x3B, 0x08]
    assert mac.inputs.parse_combo("cmd+,") == [0x37, 0x2B]  # not on it at all: the US place


def test_cmd_can_move_the_letters(mac):
    """"Dvorak - QWERTY ⌘": Dvorak for typing, QWERTY while cmd is held."""
    mac.layout = layout_of(mac.keys, "aoeudi;qjk", "AOEUDI:QJK", command="asdfhgzxcv")
    assert mac.inputs.parse_combo("cmd+d") == [0x37, 0x02]
    assert mac.inputs.parse_combo("ctrl+d") == [0x3B, 0x04]


def test_layout_is_read_on_the_main_thread(monkeypatch):
    waiting: list[Any] = []
    foundation = ModuleType("Foundation")
    foundation.NSOperationQueue = SimpleNamespace(  # type: ignore[attr-defined]
        mainQueue=lambda: SimpleNamespace(addOperationWithBlock_=waiting.append))
    keys = load(monkeypatch, "keys", Foundation=foundation)
    seen: list[Any] = []
    other = layout_of(keys, "x", "X")

    def read() -> Any:
        seen.append(threading.current_thread())
        return other

    monkeypatch.setattr(keys, "_read_layout", read)
    result: list[Any] = []
    worker = threading.Thread(target=lambda: result.append(keys.current_layout()))
    worker.start()
    for _ in range(500):
        if waiting:
            break
        time.sleep(0.002)
    waiting.pop()()
    worker.join(5)
    assert result == [other] and seen == [threading.main_thread()]
    # a main thread that is stuck: carry on with what we know
    monkeypatch.setattr(keys, "_MAIN_WAIT_S", 0.01)
    worker = threading.Thread(target=lambda: result.append(keys.current_layout()))
    worker.start()
    worker.join(5)
    assert result == [other, other]


def test_a_layout_that_cannot_be_read_is_not_the_end(monkeypatch):
    keys = load(monkeypatch, "keys", Foundation=SimpleNamespace(NSOperationQueue=None))

    def broken() -> Any:
        raise OSError("no Carbon")

    monkeypatch.setattr(keys, "_read_layout", broken)
    assert keys.current_layout() is keys.US


# ---------------------------------------------------------------------------- pointer


def test_click_moves_there_first(mac):
    mac.driver.click((200, 300), button="left", count=1, modifiers=None)
    assert mac.kinds() == [5, 1, 2]
    assert {e.at for e in mac.events} == {(200, 300)}
    assert mac.events[1].fields[1] == mac.events[2].fields[1] == 1


@pytest.mark.parametrize(("button", "number", "kinds"), [("right", 1, [3, 4]),
                                                         ("middle", 2, [25, 26])])
def test_other_buttons(mac, button, number, kinds):
    mac.driver.click(None, button=button, count=1, modifiers=None)
    assert mac.kinds() == kinds and {e.button for e in mac.events} == {number}
    assert {e.at for e in mac.events} == {(10, 10)}


def test_a_triple_click_counts(mac):
    mac.driver.click(None, button="left", count=3, modifiers=None)
    assert [e.fields[1] for e in mac.events] == [1, 1, 2, 2, 3, 3]


def test_click_with_cmd_held(mac):
    mac.driver.click((50, 60), button="left", count=1, modifiers="cmd+shift")
    _move, cmd, shift, down, up, shift_up, cmd_up = mac.events
    assert cmd.kind == shift.kind == shift_up.kind == cmd_up.kind == FLAGS_CHANGED
    assert (cmd.code, cmd.mods) == (0x37, CMD) and (shift.code, shift.mods) == (0x38, CMD | SHIFT)
    assert down.mods == up.mods == CMD | SHIFT
    assert (shift_up.code, shift_up.mods) == (0x38, CMD) and (cmd_up.code, cmd_up.mods) == (0x37, 0)
    assert cmd.flags & 0x8 and shift.flags & 0x2  # which side


def test_bad_names_touch_nothing(mac):
    with pytest.raises(ValueError):
        mac.driver.click((1, 1), button="left", count=1, modifiers="blorp")
    with pytest.raises(ValueError):
        mac.driver.click((1, 1), button="side", count=1, modifiers=None)
    with pytest.raises(ValueError):
        mac.driver.scroll((1, 1), direction="sideways", amount=1, modifiers=None)
    with pytest.raises(ValueError):
        mac.driver.key("cmd+blorp", repeat=1)
    assert mac.events == []


def test_drag_sends_drags(mac):
    mac.driver.drag((100, 100), (400, 200), modifiers="option", duration_s=0.05)
    mice = [e for e in mac.events if hasattr(e, "button")]
    assert mice[0].kind == 5 and mice[1].kind == 1 and mice[1].at == (100, 100)
    assert mice[-1].kind == 2 and mice[-1].at == (400, 200)
    middle = mice[2:-1]
    assert len(middle) >= 20 and {e.kind for e in middle} == {6}
    assert sum(e.fields[4] for e in middle) == 300 and sum(e.fields[5] for e in middle) == 100
    assert all(e.mods == ALT for e in mice[1:])


def test_mouse_down_move_up_is_a_drag(mac):
    mac.driver.button(down=True)
    mac.driver.move((90, 90), duration_s=0)
    mac.driver.button(down=False)
    assert mac.kinds() == [1, 6, 2] and mac.events[-1].at == (90, 90)


def test_move_glides_and_ends_exactly(mac):
    mac.driver.move((900, 700), duration_s=0.2)
    assert len(mac.events) > 10 and mac.events[-1].at == (900, 700)
    assert mac.driver.cursor_position() == (900, 700)


def test_points_off_the_screens_go_to_the_nearest_one(mac):
    mac.driver.move((5000, 5000), duration_s=0)
    assert mac.driver.cursor_position() == (1439, 899)
    mac.driver.move((-1000, 5000), duration_s=0)
    assert mac.driver.cursor_position() == (-1000, 979)
    mac.driver.move((-1920, -100), duration_s=0)
    assert mac.driver.cursor_position() == (-1920, -100)


@pytest.mark.parametrize(("direction", "wheels"), [
    ("down", (-100, 0)), ("up", (100, 0)), ("right", (0, -100)), ("left", (0, 100))])  # fmt: skip
def test_scroll(mac, direction, wheels):
    mac.driver.scroll((70, 80), direction=direction, amount=4, modifiers="ctrl")
    scrolls = [e for e in mac.events if e.kind == SCROLL]
    assert [e.wheels for e in scrolls] == [wheels] * 4
    assert all(e.at == (70, 80) and e.mods == CTRL for e in scrolls)


def test_the_person_can_always_break_in(mac):
    assert mac.quartz.suppression == 0.0 and mac.quartz.permitted == {0: 7, 1: 7}


# ---------------------------------------------------------------------------- keys


def test_key_with_modifiers(mac):
    mac.driver.key("cmd+shift+s", repeat=1)
    assert mac.keystrokes() == [(0x01, CMD | SHIFT)]
    assert [(e.kind, e.code) for e in mac.events] == [
        (12, 0x37), (12, 0x38), (10, 1), (11, 1), (12, 0x38), (12, 0x37)]  # fmt: skip
    assert mac.events[-1].mods == 0


def test_function_and_keypad_keys_are_marked(mac):
    mac.driver.key("ctrl+Left", repeat=1)
    mac.driver.key("f5", repeat=1)
    mac.driver.key("kp_5", repeat=1)
    assert mac.keystrokes() == [(0x7B, CTRL | FN | PAD), (0x60, FN), (0x57, PAD)]


def test_repeat(mac):
    mac.driver.key("Down", repeat=3)
    assert [e.kind for e in mac.events] == [10, 11] * 3


@pytest.mark.parametrize("combo", ["cmd+z", "x"])
def test_release_all_ends_a_repeat(mac, monkeypatch, combo):
    """Stop: nothing more may land in what the person has just clicked."""
    def sleep(_s: float) -> None:
        if len(mac.keystrokes()) == 3:
            mac.driver.release_all()

    monkeypatch.setattr(mac.inputs.time, "sleep", sleep)
    with pytest.raises(mac.inputs.InputCancelled, match="3 of 100"):
        mac.driver.key(combo, repeat=100)
    assert len(mac.keystrokes()) == 3
    monkeypatch.setattr(mac.inputs.time, "sleep", lambda _s: None)
    mac.driver.key(combo, repeat=2)  # the next one is a new request
    assert len(mac.keystrokes()) == 5


def test_taking_over_ends_a_repeat(mac, monkeypatch):
    monkeypatch.setattr(mac.inputs.time, "sleep", lambda _s: (
        mac.driver.taken_over() if len(mac.keystrokes()) == 3 else None))
    with pytest.raises(mac.inputs.InputCancelled, match="3 of 100"):
        mac.driver.key("BackSpace", repeat=100)


def test_taking_over_in_a_drag_doesnt_drop_the_file_half_way(mac, monkeypatch):
    moves = []

    def sleep(_s: float) -> None:
        moves.append(1)
        if len(moves) == 6:
            mac.driver.taken_over()

    monkeypatch.setattr(mac.inputs.time, "sleep", sleep)
    mac.driver.drag((100, 100), (400, 200), modifiers=None, duration_s=0.05)
    ups = [e for e in mac.events if e.kind == 2]
    assert [e.at for e in ups] == [(400, 200)]
    mac.driver.button(down=True)
    mac.driver.taken_over()  # no drag under way: nothing stays down
    assert mac.driver.held == (frozenset(), frozenset())


def test_a_single_character_is_written_as_it_is(mac):
    mac.driver.key("G", repeat=2)
    mac.driver.key("?", repeat=1)
    assert mac.typed() == ["G", "G", "?"]
    assert mac.keystrokes() == [(0x05, SHIFT), (0x05, SHIFT), (0x2C, SHIFT)]


def test_hold_key_repeats_until_cancelled(mac, monkeypatch):
    monkeypatch.setattr(mac.inputs, "_HOLD_REPEAT_AFTER_S", 0.01)
    monkeypatch.setattr(mac.inputs, "_HOLD_REPEAT_GAP_S", 0.01)
    mac.driver.hold_key("shift+Down", duration_s=0.1, cancel=threading.Event())
    downs = [e for e in mac.events if e.kind == KEY_DOWN]
    assert len(downs) >= 3 and {(e.code, e.mods) for e in downs} == {(0x7D, SHIFT | FN | PAD)}
    assert 8 not in downs[0].fields and all(e.fields[8] == 1 for e in downs[1:])
    assert mac.kinds()[-2:] == [KEY_UP, FLAGS_CHANGED]
    mac.events.clear()
    cancel = threading.Event()
    cancel.set()
    started = time.monotonic()
    mac.driver.hold_key("w", duration_s=30, cancel=cancel)
    assert time.monotonic() - started < 5 and mac.kinds() == [KEY_DOWN, KEY_UP]


def test_holding_only_a_modifier_does_not_repeat_it(mac, monkeypatch):
    monkeypatch.setattr(mac.inputs, "_HOLD_REPEAT_AFTER_S", 0.01)
    mac.driver.hold_key("option", duration_s=0.05, cancel=threading.Event())
    assert mac.kinds() == [FLAGS_CHANGED, FLAGS_CHANGED]


def test_nothing_stays_held_when_a_key_fails(mac):
    mac.quartz.fail_on = 0x08
    with pytest.raises(OSError):
        mac.driver.key("cmd+c", repeat=1)
    assert mac.driver.held == (frozenset(), frozenset())
    assert mac.events[-1].code == 0x37 and mac.events[-1].mods == 0


def test_release_all(mac):
    mac.driver._press([0x37, 0x08])
    mac.driver.button(down=True)
    mac.events.clear()
    mac.trusted, mac.prompt = False, True  # releasing never waits for a permission
    mac.driver.release_all()
    assert [(e.kind, getattr(e, "code", None)) for e in mac.events] == [
        (2, None), (11, 0x08), (12, 0x37)]  # fmt: skip
    mac.events.clear()
    mac.driver.release_all()
    assert mac.events == []


def test_release_all_never_raises(mac):
    mac.driver._press([0x37, 0x08])
    mac.quartz.fail_on = 0x08
    mac.driver.release_all()
    assert mac.driver.held == (frozenset(), frozenset())


# ---------------------------------------------------------------------------- typing


def test_types_text_as_unicode(mac):
    assert mac.driver.type_text("Hé 你😀") == "typed 5 characters"
    assert mac.typed() == ["H", "é", " ", "你", "😀"]
    # the right key where there is one, and shift with it
    assert mac.keystrokes() == [(0x04, SHIFT), (0, 0), (0x31, 0), (0, 0), (0, 0)]
    assert mac.kinds() == [KEY_DOWN, KEY_UP] * 5


def test_line_breaks_and_tabs_are_keys(mac):
    assert mac.driver.type_text("a\tb\r\n") == "typed 4 characters"
    assert [c for c, _ in mac.keystrokes()] == [0x00, 0x30, 0x0B, 0x24]
    assert mac.typed() == ["a", "b"]


def test_characters_stay_whole(mac):
    whole = ["👨‍👩‍👧‍👦", "👍🏽", "🇩🇪", "🇫🇷", "e\u0301", "❤️", "\n", "x"]
    assert list(mac.inputs.characters("".join(whole))) == whole
    piled = "a" + "\u0301" * 50
    parts = list(mac.inputs.characters(piled))
    assert "".join(parts) == piled and max(map(len, parts)) <= 20
    assert list(mac.inputs.characters("\u200d\n\u0301")) == ["\u200d", "\n", "\u0301"]
    assert list(mac.inputs.characters("")) == []


def test_accent_and_option_keys_are_not_pressed_for_typing(mac):
    mac.layout = german(mac.keys)
    mac.driver.type_text("z^@")
    assert mac.typed() == ["z", "^", "@"]
    assert mac.keystrokes() == [(0x10, 0), (0, 0), (0, 0)]


def test_long_text_is_pasted(mac):
    assert mac.driver.type_text("x" * 20) == "pasted 20 characters"
    assert mac.pasted == ["x" * 20] and mac.keystrokes() == [(0x09, CMD)]


def test_trailing_line_breaks_become_return(mac):
    assert mac.driver.type_text("youtube.com\n") == "pasted 11 characters, then pressed Return"
    assert mac.pasted == ["youtube.com"]
    assert mac.keystrokes() == [(0x09, CMD), (0x24, 0)]
    mac.driver.type_text("line one\nline two of the poem")  # inner breaks stay pasted text
    assert mac.pasted[-1] == "line one\nline two of the poem"


def test_short_text_is_pasted_past_an_input_method(mac):
    from dataclasses import replace

    mac.layout = replace(mac.keys.US, composes=True)
    assert mac.driver.type_text("ok") == "pasted 2 characters"
    mac.paste_works = False
    assert mac.driver.type_text("ok") == "typed 2 characters"


def test_types_when_the_clipboard_cannot_be_borrowed(mac):
    mac.paste_works = False
    text = "a longer text\n"
    assert mac.driver.type_text(text) == "typed 14 characters"
    assert "".join(mac.typed()) == "a longer text" and mac.keystrokes()[-1] == (0x24, 0)
    mac.paste_works = True
    mac.driver.paste_ok = False
    assert mac.driver.type_text(text) == "typed 14 characters" and mac.pasted == []


@pytest.mark.parametrize("text", ["Full name here\t\n", "\tDelete the account", "one field\ttwo"])
def test_a_tab_is_never_typed_unjudged(mac, text):
    mac.paste_works = False
    with pytest.raises(RuntimeError, match="a step of its own"):
        mac.driver.type_text(text)
    assert mac.keystrokes() == []


def test_return_does_not_land_in_another_window(mac):
    def dialog_pops_up() -> None:
        mac.window = 6

    mac.while_pasting = dialog_pops_up
    with pytest.raises(RuntimeError, match="Return was not pressed"):
        mac.driver.type_text("a message to send\n")
    assert mac.keystrokes() == [(0x09, CMD)]


def test_cancelled_typing_stops(mac):
    cancel = threading.Event()
    cancel.set()
    for text in ("short", "x" * 30):
        with pytest.raises(mac.inputs.InputCancelled):
            mac.driver.type_text(text, cancel=cancel)
    assert mac.events == [] and mac.pasted == []
    cancel.clear()
    mac.while_pasting = cancel.set  # the person grabs the mouse while we set up
    with pytest.raises(mac.inputs.InputCancelled):
        mac.driver.type_text("x" * 30, cancel=cancel)
    assert mac.events == []


def test_cancelled_part_way(mac, monkeypatch):
    cancel = threading.Event()
    monkeypatch.setattr(mac.inputs.time, "sleep", lambda _s: cancel.set())
    with pytest.raises(mac.inputs.InputCancelled, match="part-way"):
        mac.driver.type_text("abcdefgh", cancel=cancel)
    assert mac.typed() == list("abcd")


# ---------------------------------------------------------------------------- refused


def everything(driver: Any) -> list[Any]:
    return [
        lambda: driver.move((5, 5), duration_s=0),
        lambda: driver.click(None, button="left", count=1, modifiers=None),
        lambda: driver.button(down=True),
        lambda: driver.drag((1, 1), (50, 50), modifiers=None, duration_s=0.1),
        lambda: driver.scroll(None, direction="down", amount=1, modifiers=None),
        lambda: driver.type_text("hi"),
        lambda: driver.type_text("a longer text than that"),
        lambda: driver.key("Return", repeat=1),
        lambda: driver.hold_key("a", duration_s=1, cancel=threading.Event()),
    ]


def test_without_accessibility_nothing_is_sent(mac):
    mac.trusted = False
    for act in everything(mac.driver):
        with pytest.raises(mac.inputs.InputRejected, match="Accessibility"):
            act()
    assert mac.events == [] and mac.pasted == []


def test_behind_a_security_prompt_nothing_is_sent(mac):
    mac.prompt = True
    for act in everything(mac.driver):
        with pytest.raises(mac.inputs.InputRejected, match="security prompt"):
            act()
    assert mac.events == [] and mac.pasted == []


def test_a_prompt_that_comes_up_while_typing(mac, monkeypatch):
    monkeypatch.setattr(mac.inputs, "_RECHECK_S", 0.0)
    monkeypatch.setattr(mac.inputs.time, "sleep", lambda _s: setattr(mac, "prompt", True))
    with pytest.raises(mac.inputs.InputRejected):
        mac.driver.type_text("abcdefgh")
    assert mac.typed() == list("abcd")


def test_a_pointer_that_never_follows_means_our_events_are_dropped(mac, monkeypatch):
    monkeypatch.setattr(mac.inputs, "_ARRIVE_S", 0.02)
    mac.quartz.ignores_us = True
    with pytest.raises(mac.inputs.InputRejected, match="pointer didn't move"):
        mac.driver.click((500, 500), button="left", count=1, modifiers=None)
    assert mac.kinds() == [5]
    mac.driver.click((11, 11), button="left", count=1, modifiers=None)  # it was there already


def test_has_everything_the_windows_driver_has(mac):
    if sys.platform != "win32":
        pytest.skip("the Windows driver only loads on Windows")
    import inspect

    from tandem.inputs import WinInputDriver

    for name, method in inspect.getmembers(WinInputDriver):
        if name.startswith("_") and name != "__init__":
            continue
        ours = getattr(mac.inputs.MacInputDriver, name)
        if inspect.isfunction(method):
            assert (list(inspect.signature(ours).parameters)
                    == list(inspect.signature(method).parameters)), name
