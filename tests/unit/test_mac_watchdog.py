"""`tandem.mac.watchdog` against a pretend Mac: event taps, run loop, Esc key and Carbon."""

from __future__ import annotations

import ctypes
import itertools
import threading
import time
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, field
from types import SimpleNamespace as NS
from typing import Any

import pytest

from .mac_fakes import load

MARK = 0x7A4D
ESC, SHIFT, FN, CAPS, SPACE, KEY_A = 53, 56, 63, 57, 49, 0
CMD, SHIFTED, OPTION, CONTROL = 0x100, 0x200, 0x800, 0x1000  # Carbon's masks

# Values as in Apple's headers.
KINDS = {
    "LeftMouseDown": 1, "LeftMouseUp": 2, "RightMouseDown": 3, "RightMouseUp": 4,
    "MouseMoved": 5, "LeftMouseDragged": 6, "RightMouseDragged": 7, "KeyDown": 10, "KeyUp": 11,
    "FlagsChanged": 12, "ScrollWheel": 22, "OtherMouseDown": 25, "OtherMouseUp": 26,
    "OtherMouseDragged": 27, "TapDisabledByTimeout": 0xFFFFFFFE,
    "TapDisabledByUserInput": 0xFFFFFFFF,
}  # fmt: skip
CONSTANTS = {
    **{f"kCGEvent{name}": number for name, number in KINDS.items()},
    "kCGSessionEventTap": 1, "kCGHeadInsertEventTap": 0, "kCGHIDEventTap": 0,
    "kCGEventTapOptionListenOnly": 1, "kCGEventSourceStateHIDSystemState": 1,
    "kCGEventSourceUserData": 42, "kCGKeyboardEventKeycode": 9,
    "kCGScrollWheelEventDeltaAxis1": 11, "kCGScrollWheelEventDeltaAxis2": 12,
    "kCGScrollWheelEventPointDeltaAxis1": 96, "kCGScrollWheelEventPointDeltaAxis2": 97,
    "kCGScrollWheelEventMomentumPhase": 123,
    "kCGMouseButtonLeft": 0, "kCGMouseButtonRight": 1, "kCGMouseButtonCenter": 2,
    "kCGEventFlagMaskControl": 0x40000, "kCGEventFlagMaskShift": 0x20000,
    "kCGEventFlagMaskCommand": 0x100000, "kCGEventFlagMaskAlternate": 0x80000,
}  # fmt: skip


@dataclass
class Event:
    kind: int
    at: tuple[int, int] = (0, 0)
    fields: dict[int, int] = field(default_factory=dict)


def event(name: str, at: tuple[int, int] = (0, 0), *, key: int = 0, mine: bool = False,
          lines: int = 0, gliding: bool = False) -> Event:  # fmt: skip
    return Event(KINDS[name], at, {9: key, 42: MARK if mine else 0, 11: lines, 96: lines * 10,
                                   123: 2 if gliding else 0})


@dataclass
class Port:
    callback: Callable[..., Any]
    mask: int
    options: int
    on: bool = True
    valid: bool = True
    attached: bool = False


@dataclass
class Mac:
    accessibility: bool = True
    listening: bool = False
    refuses: bool = False  # CGEventTapCreate gives nothing
    broken: bool = False  # a tap that was switched off stays off
    ports: list[Port] = field(default_factory=list)
    keys_down: set[int] = field(default_factory=set)
    key_presses: int = 7  # as macOS counts them, whoever made them
    cursor: tuple[int, int] = (100, 100)
    queue: list[Event] = field(default_factory=list)
    woken: threading.Event = field(default_factory=threading.Event)

    def quartz(self) -> Any:
        def create(_where: int, _place: int, options: int, mask: int, callback: Any, _info: None):
            if self.refuses:
                return None
            self.ports.append(Port(callback, mask, options))
            return self.ports[-1]

        def enable(port: Port, on: bool) -> None:
            port.on = on and port.valid and not self.broken

        return NS(
            **CONSTANTS,
            CGEventTapCreate=create,
            CGEventTapEnable=enable,
            CGEventTapIsEnabled=lambda port: port.on and port.valid,
            CGPreflightListenEventAccess=lambda: self.listening,
            CGEventCreate=lambda _source: Event(0, self.cursor),
            CGEventGetLocation=lambda e: NS(x=e.at[0] + 0.25, y=float(e.at[1])),
            CGEventGetIntegerValueField=lambda e, number: e.fields.get(number, 0),
            CGEventSourceKeyState=lambda _state, key: key in self.keys_down,
            CGEventSourceCounterForEventType=lambda _state, kind: {10: self.key_presses}[kind],
        )

    def core_foundation(self) -> Any:
        def add(_loop: Any, port: Port, _mode: str) -> None:
            port.attached = True

        def remove(_loop: Any, port: Port, _mode: str) -> None:
            port.attached = False

        def invalidate(port: Port) -> None:
            port.valid = False

        def run(_mode: str, seconds: float, _once: bool) -> int:
            taps = [p for p in self.ports if p.attached and p.valid]
            if not taps:
                return 1
            self.woken.wait(min(seconds, 0.02))
            self.woken.clear()
            while self.queue:
                self.send(self.queue.pop(0))
            return 3

        return NS(
            kCFRunLoopDefaultMode="default", kCFRunLoopRunFinished=1,
            CFRunLoopGetCurrent=lambda: "loop", CFRunLoopStop=lambda _loop: self.woken.set(),
            CFMachPortCreateRunLoopSource=lambda _allocator, port, _order: port,
            CFMachPortInvalidate=invalidate, CFRunLoopAddSource=add, CFRunLoopRemoveSource=remove,
            CFRunLoopRunInMode=run,
        )  # fmt: skip

    def send(self, e: Event) -> None:
        for port in self.ports:
            if port.attached and port.valid and port.on and port.mask >> e.kind & 1:
                assert port.callback(None, e.kind, e, None) is e  # never swallowed


class Carbon:
    """Hotkeys as macOS keeps them: apps can share one, unless each wants it exclusively."""

    def __init__(self) -> None:
        self.taken: set[tuple[int, int]] = set()  # by other apps, exclusively
        self.held: dict[int, tuple[int, int, int]] = {}  # ref -> id, code, mods
        self.exclusive: set[int] = set()  # refs: other apps don't hear these any more
        self.options: list[int] = []
        self.handler: Any = None
        self._refs = itertools.count(1000)

    def GetApplicationEventTarget(self) -> int:
        return 1

    def InstallEventHandler(self, _target: int, proc: Any, count: int, kinds: Any, _data: None,
                            out: Any) -> int:  # fmt: skip
        assert (count, kinds._obj.eventClass, kinds._obj.eventKind) == (1, 0x6B657962, 5)
        self.handler = proc
        out._obj.value = 77
        return 0

    def RemoveEventHandler(self, handler: Any) -> int:
        assert handler.value == 77
        self.handler = None
        return 0

    def RegisterEventHotKey(self, code: int, mods: int, which: Any, _target: int, options: int,
                            out: Any) -> int:  # fmt: skip
        self.options.append(options)
        others = self.taken if options else set()
        if (code, mods) in others | {held[1:] for held in self.held.values()}:
            return -9878
        out._obj.value = next(self._refs)
        self.held[out._obj.value] = (which.id, code, mods)
        if options:
            self.exclusive.add(out._obj.value)
        return 0

    def UnregisterEventHotKey(self, ref: Any) -> int:
        del self.held[ref.value]
        self.exclusive.discard(ref.value)
        return 0

    def GetEventParameter(self, ref: int, name: int, kind: int, _actual: None, size: int,
                          _used: None, out: Any) -> int:  # fmt: skip
        assert (name, kind, size) == (0x2D2D2D2D, 0x686B6964, 8)
        out._obj.signature, out._obj.id = 0x746E646D, self.held[ref][0]
        return 0

    def press(self, code: int, mods: int) -> int:
        ref = next(r for r, held in self.held.items() if held[1:] == (code, mods))
        return self.handler(None, ref, None)


@pytest.fixture
def mac() -> Mac:
    return Mac()


@pytest.fixture
def carbon() -> Carbon:
    return Carbon()


@pytest.fixture
def module(monkeypatch, mac, carbon) -> Any:
    loaded = load(
        monkeypatch, "watchdog", Quartz=mac.quartz(), CoreFoundation=mac.core_foundation(),
        objc=NS(autorelease_pool=nullcontext), Foundation=NS(NSOperationQueue=None),
        ApplicationServices=NS(AXIsProcessTrusted=lambda: mac.accessibility),
    )
    monkeypatch.setattr(loaded, "_carbon", lambda: carbon)
    monkeypatch.setattr(loaded, "_system_shortcuts", lambda: [])
    return loaded


@dataclass
class Heard:
    events: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


@pytest.fixture
def heard() -> Heard:
    return Heard()


@pytest.fixture
def watch(module, heard) -> Any:
    wd = module.InputWatchdog(
        hotkey="ctrl+shift+space", takeover_move_px=40, double_esc_s=0.5,
        on_takeover=lambda reason: heard.events.append(reason),
        on_esc_once=lambda: heard.events.append("esc"), on_stop=lambda: heard.events.append("stop"),
        on_hotkey=lambda: heard.events.append("hotkey"), on_hotkey_error=heard.errors.append,
        extra_hotkeys={"ctrl+alt+v": lambda: heard.events.append("voice")},
    )
    yield wd
    wd.stop()


def until(true: Callable[[], bool]) -> bool:
    for _ in range(300):
        if true():
            return True
        time.sleep(0.01)
    return False


# --------------------------------------------------------------------------- hotkeys


def test_the_same_key_names_as_everywhere_else(module):
    parse = module.parse_hotkey
    assert parse("ctrl+shift+space") == (CONTROL | SHIFTED, SPACE)
    assert parse("Cmd+Option+F5") == parse("super+alt+f5") == (CMD | OPTION, 0x60)
    assert parse("ctrl+alt+j") == (CONTROL | OPTION, 0x26)
    assert parse("f12") == (0, 0x6F)
    for bad in ("", " ", "ctrl+alt", "bogus+a", "ctrl+Blorp", "a+b", "ctrl+space+j"):
        with pytest.raises(ValueError):
            parse(bad)


def test_a_character_that_needs_shift_gets_it(module):
    assert module.parse_hotkey("ctrl+?") == (CONTROL | SHIFTED, 0x2C)


def test_hotkeys_reach_their_callbacks(watch, carbon, heard):
    watch.start()
    assert carbon.press(SPACE, CONTROL | SHIFTED) == 0
    assert carbon.press(9, CONTROL | OPTION) == 0
    assert heard.events == ["hotkey", "voice"] and not heard.errors


def test_a_hotkey_event_that_isnt_ours_is_passed_on(watch, carbon, heard, monkeypatch):
    watch.start()
    monkeypatch.setattr(carbon, "GetEventParameter", lambda *_: -9870)
    assert carbon.press(SPACE, CONTROL | SHIFTED) == -9874
    assert heard.events == []


def test_a_taken_hotkey_is_named_and_the_others_still_work(watch, carbon, heard):
    carbon.taken = {(SPACE, CONTROL | SHIFTED)}
    watch.start()
    assert len(heard.errors) == 1 and heard.errors[0].startswith("ctrl+shift+space: ")
    assert "another app" in heard.errors[0]
    carbon.press(9, CONTROL | OPTION)
    assert heard.events == ["voice"]


def test_an_app_with_the_same_hotkey_goes_on_hearing_it(watch, carbon, heard):
    watch.start()
    assert len(carbon.held) == 2 and not carbon.exclusive and not heard.errors


def test_a_misspelt_hotkey_is_named(module, heard, carbon):
    keys = module._Hotkeys(lambda _hid: None)
    keys.register([(1, "bogus+x", "bogus+x"), (2, "f9", "f9")], heard.errors.append)
    assert len(heard.errors) == 1 and heard.errors[0].startswith("bogus+x: ")
    assert [held[0] for held in carbon.held.values()] == [2]


def test_an_error_callback_that_fails_stops_nothing(module, carbon):
    def boom(_message: str) -> None:
        raise RuntimeError("x")

    module._Hotkeys(lambda _hid: None).register([(1, "", ""), (2, "f9", "f9")], boom)
    assert [held[0] for held in carbon.held.values()] == [2]


def test_hotkey_free_asks_for_the_key_alone_and_gives_it_back(module, carbon):
    assert module.hotkey_free("ctrl+shift+space")
    assert carbon.held == {} and carbon.options == [1]
    watch = module._Hotkeys(lambda _hid: None)
    watch.register([(1, "f9", "f9")], print)
    assert not module.hotkey_free("f9")  # ours already
    carbon.taken = {(SPACE, CONTROL | SHIFTED)}
    assert not module.hotkey_free("ctrl+shift+space")
    assert not module.hotkey_free("bogus+x")


def shortcut(code: int, mods: int, enabled: bool = True) -> dict[str, Any]:
    return {"kHISymbolicHotKeyCode": code, "kHISymbolicHotKeyModifiers": mods,
            "kHISymbolicHotKeyEnabled": enabled}


def test_what_macos_uses_itself_isnt_free(module, monkeypatch):
    system = [shortcut(SPACE, CONTROL), shortcut(SPACE, CONTROL | OPTION, enabled=False),
              shortcut(3, CONTROL | 0x20000), shortcut(126, CONTROL | 0x20000), {}]
    monkeypatch.setattr(module, "_system_shortcuts", lambda: system)
    assert not module.hotkey_free("ctrl+space")
    assert module.hotkey_free("ctrl+alt+space")  # switched off in System Settings
    assert module.hotkey_free("ctrl+f")  # macOS has fn+ctrl+f, which is another shortcut
    assert not module.hotkey_free("ctrl+up")  # an arrow always carries the fn mark


def test_the_systems_shortcuts_are_read_and_released(monkeypatch, mac, carbon):
    module = load(
        monkeypatch, "watchdog", Quartz=mac.quartz(), CoreFoundation=mac.core_foundation(),
        objc=NS(objc_object=lambda c_void_p: {5: [shortcut(SPACE, CONTROL)]}[c_void_p]),
        Foundation=NS(NSOperationQueue=None),
        ApplicationServices=NS(AXIsProcessTrusted=lambda: True),
    )
    released: list[int | None] = []

    def copy(out: Any) -> int:
        out._obj.value = 5
        return 0

    monkeypatch.setattr(carbon, "CopySymbolicHotKeys", copy, raising=False)
    monkeypatch.setattr(module, "_carbon", lambda: carbon)
    monkeypatch.setattr(module, "_cf_release", lambda: lambda ref: released.append(ref.value))
    assert not module.hotkey_free("ctrl+space") and module.hotkey_free("ctrl+shift+space")
    assert released == [5, 5]
    monkeypatch.setattr(carbon, "CopySymbolicHotKeys", lambda _out: -108)
    assert module.hotkey_free("ctrl+space")  # better a hotkey that may not work than none


def test_the_id_travels_by_value(module):
    assert ctypes.sizeof(module._HotkeyId) == ctypes.sizeof(module._EventType) == 8


# --------------------------------------------------------------------------- permission


def test_without_the_permission_hotkeys_work_and_nothing_is_asked(watch, mac, carbon, heard):
    mac.accessibility = False
    with pytest.raises(OSError, match="Accessibility"):
        watch.start()
    assert mac.ports == []  # trying would make macOS ask
    carbon.press(SPACE, CONTROL | SHIFTED)
    assert heard.events == ["hotkey"]


def test_start_again_once_it_is_allowed(watch, mac, carbon, heard):
    mac.accessibility = False
    for _ in range(2):
        with pytest.raises(OSError):
            watch.start()
    mac.accessibility = True
    watch.start()
    watch.start()  # already on
    watch.arm()
    mac.queue.append(event("LeftMouseDown"))
    assert until(lambda: heard.events == ["click"])
    assert len(mac.ports) == 1 and len(carbon.held) == 2 and not heard.errors


def test_input_monitoring_alone_is_enough(watch, mac):
    mac.accessibility, mac.listening = False, True
    watch.start()
    assert len(mac.ports) == 1


@pytest.mark.parametrize("trouble", ["refuses", "broken"])
def test_a_tap_that_doesnt_come_up_is_an_error(watch, mac, trouble):
    setattr(mac, trouble, True)
    with pytest.raises(OSError, match="refused"):
        watch.start()
    assert not any(port.valid for port in mac.ports)
    setattr(mac, trouble, False)
    watch.start()


def test_stop_gives_everything_back_and_it_can_start_again(watch, mac, carbon):
    watch.start()
    watch.stop()
    assert carbon.held == {} and carbon.handler is None
    assert not any(port.valid or port.attached for port in mac.ports)
    watch.stop()
    watch.start()
    assert len(carbon.held) == 2 and mac.ports[-1].valid


# --------------------------------------------------------------------------- what counts


@pytest.fixture
def feed(watch) -> Callable[[Event], None]:
    """Hands events to the callback directly, without the thread."""
    def send(e: Event) -> None:
        assert watch._on_event(None, e.kind, e, None) is e
    return send


def test_the_tap_only_listens(watch, mac):
    watch.start()
    [port] = mac.ports
    assert port.options == 1
    assert {kind for kind in range(64) if port.mask >> kind & 1} == {1, 3, 5, 6, 7, 10, 12, 22,
                                                                    25, 27}


def test_our_own_events_are_not_the_person(watch, feed, heard):
    watch.set_session_active(True)
    watch.arm()
    for name in ("MouseMoved", "LeftMouseDown", "KeyDown", "FlagsChanged"):
        feed(event(name, (900, 900), key=KEY_A, mine=True))
    feed(event("ScrollWheel", lines=3, mine=True))
    feed(event("ScrollWheel", lines=3, mine=True, gliding=True))
    feed(event("KeyDown", key=ESC, mine=True))
    feed(event("KeyDown", key=ESC, mine=True))
    assert heard.events == [] and watch.last_physical_input == 0.0


@pytest.mark.parametrize("name", ["MouseMoved", "LeftMouseDragged", "RightMouseDragged",
                                  "OtherMouseDragged"])
def test_moving_beyond_the_threshold(watch, feed, heard, name):
    watch.arm()  # the pointer is at 100, 100
    feed(event(name, (140, 100)))
    assert heard.events == []
    assert watch.last_physical_input > 0
    feed(event(name, (141, 100)))
    feed(event(name, (300, 100)))
    assert heard.events == ["mouse"]


@pytest.mark.parametrize(("e", "reason"), [
    (event("LeftMouseDown"), "click"), (event("RightMouseDown"), "click"),
    (event("OtherMouseDown"), "click"), (event("ScrollWheel", lines=1), "click"),
    (event("KeyDown", key=KEY_A), "key"), (event("FlagsChanged", key=CAPS), "key"),
])  # fmt: skip
def test_clicks_scrolls_and_keys_take_over(watch, feed, heard, e, reason):
    feed(e)
    assert heard.events == []  # not armed
    watch.arm(moves=False)
    feed(event("MouseMoved", (900, 900)))
    feed(e)
    assert heard.events == [reason]


@pytest.mark.parametrize("key", [SHIFT, 60, 59, 62, 58, 61, 55, 54, FN])
def test_modifiers_alone_dont_take_over(watch, feed, heard, key):
    watch.arm()
    feed(event("FlagsChanged", key=key))
    assert heard.events == [] and watch.last_physical_input > 0


def test_a_page_that_glides_on_isnt_a_hand(watch, feed, heard):
    watch.arm()
    feed(event("ScrollWheel"))  # two fingers resting on the trackpad
    assert watch.last_physical_input == 0.0
    feed(event("ScrollWheel", lines=2, gliding=True))
    assert heard.events == [] and watch.last_physical_input > 0  # but the screen has moved


def test_double_esc_stops(watch, feed, heard):
    feed(event("KeyDown", key=ESC))
    assert heard.events == []  # nothing is running
    watch.set_session_active(True)
    feed(event("KeyDown", key=ESC))
    feed(event("KeyDown", key=ESC))
    assert heard.events == ["esc", "stop"]


def test_a_callback_that_fails_doesnt_reach_macos(watch, feed, monkeypatch):
    def boom(_reason: str) -> None:
        raise RuntimeError("x")

    monkeypatch.setattr(watch, "_on_takeover", boom)
    watch.arm()
    feed(event("LeftMouseDown"))


# --------------------------------------------------------------------------- staying alive


@pytest.mark.parametrize("name", ["TapDisabledByTimeout", "TapDisabledByUserInput"])
def test_a_tap_that_was_switched_off_is_switched_on_at_once(watch, mac, name):
    watch.start()
    [port] = mac.ports
    port.on = False
    port.callback(None, KINDS[name], None, None)
    assert port.on


def test_a_tap_that_went_off_silently_is_noticed(watch, mac):
    watch.start()
    mac.ports[0].on = False
    assert until(lambda: mac.ports[0].on)
    mac.ports[0].valid = False  # gone for good
    assert until(lambda: len(mac.ports) == 2 and mac.ports[1].attached)


def test_every_task_gets_a_fresh_tap(watch, mac, heard):
    watch.start()
    watch.set_session_active(True)
    watch.set_session_active(True)  # the same task
    assert until(lambda: len(mac.ports) == 2 and not mac.ports[0].attached)
    mac.queue.append(event("KeyDown", key=ESC))
    assert until(lambda: bool(heard.events))
    time.sleep(0.05)
    assert heard.events == ["esc"]  # seen by one tap only
    assert len(mac.ports) == 2 and not mac.ports[0].valid


def test_when_macos_refuses_a_fresh_tap_the_old_one_stays(watch, mac, heard, caplog):
    watch.start()
    mac.refuses = True
    watch.set_session_active(True)
    assert until(lambda: "could not renew" in caplog.text)
    mac.queue.append(event("KeyDown", key=ESC))
    assert until(lambda: heard.events == ["esc"])
    assert caplog.text.count("could not renew") == 1


def test_a_stumble_doesnt_end_the_watch(watch, mac, heard, monkeypatch, caplog):
    watch.start()
    keep = watch._keep_tap
    stumbles = iter([True, True])

    def shaky(now: float) -> None:
        if next(stumbles, False):
            raise RuntimeError("x")
        keep(now)

    monkeypatch.setattr(watch, "_keep_tap", shaky)
    assert until(lambda: next(stumbles, None) is None)
    watch.set_session_active(True)
    mac.queue.append(event("KeyDown", key=ESC))
    assert until(lambda: heard.events == ["esc"])
    assert caplog.text.count("stumbled") <= 1


# --------------------------------------------------------------------------- Esc in password boxes


class Looks:
    """The thread's looks at the keys, 20 ms apart."""

    def __init__(self, watch: Any, mac: Mac) -> None:
        self.watch, self.mac, self.now = watch, mac, 1000.0

    def look(self, times: int = 1) -> None:
        for _ in range(times):
            self.now += 0.02
            self.watch._look_at_esc(self.now)
            self.watch._look_at_hidden_keys(self.now)

    def press(self, looks: int = 4) -> None:
        self.key(ESC, looks)
        self.look(4)

    def key(self, code: int, looks: int = 4) -> None:
        """A key that is down for that many looks, as macOS sees it. The tap hears nothing."""
        self.mac.keys_down = {code}
        self.mac.key_presses += 1
        self.look(looks)
        self.mac.keys_down = set()
        self.look()


@pytest.fixture
def looks(watch, mac) -> Looks:
    watch.set_session_active(True)
    looks = Looks(watch, mac)
    looks.look()
    return looks


def test_esc_works_where_the_tap_sees_no_keys(watch, looks, heard):
    looks.press()
    assert heard.events == ["esc"]
    looks.press(looks=2)
    assert heard.events == ["esc", "stop"]


def test_holding_esc_there_is_one_press(looks, heard):
    looks.press(looks=30)
    assert heard.events == ["esc"]


def test_an_esc_the_tap_reported_counts_once(watch, looks, mac, heard, monkeypatch, module):
    monkeypatch.setattr(module.time, "monotonic", lambda: looks.now + 0.005)
    mac.keys_down = {ESC}
    watch._on_event(None, 10, event("KeyDown", key=ESC), None)
    looks.press()
    assert heard.events == ["esc"]


def test_an_esc_the_tap_reports_a_little_later_counts_once(watch, looks, mac, heard, monkeypatch,
                                                           module):  # fmt: skip
    monkeypatch.setattr(module.time, "monotonic", lambda: looks.now + 0.005)
    mac.keys_down = {ESC}
    looks.look(2)
    watch._on_event(None, 10, event("KeyDown", key=ESC), None)
    looks.look(6)
    assert heard.events == ["esc"]


def test_claudes_own_esc_is_too_short_to_count(looks, heard):
    looks.press(looks=1)
    assert heard.events == []


def test_an_esc_from_before_the_task_doesnt_count(watch, mac, heard):
    looks = Looks(watch, mac)
    mac.keys_down = {ESC}
    looks.look(3)
    watch.set_session_active(True)
    looks.look(10)
    assert heard.events == []
    looks.press()  # still held
    looks.press()
    assert heard.events == ["esc"]


def test_the_key_itself_is_watched_by_the_thread(watch, mac, heard):
    watch.start()
    watch.set_session_active(True)
    assert until(lambda: len(mac.ports) == 2)
    time.sleep(0.05)
    mac.keys_down = {ESC}
    assert until(lambda: heard.events == ["esc"])


# --------------------------------------------------------------------------- other keys there


def test_someone_who_types_a_password_isnt_idle(watch, looks, heard):
    for code in (KEY_A, SPACE, 36):
        looks.key(code, looks=2)
        assert looks.now - watch.last_physical_input < 0.1
    typed = watch.last_physical_input
    looks.look(200)
    assert watch.last_physical_input == typed and heard.events == []  # done; nothing was running


def test_typing_a_password_takes_over(watch, looks, heard):
    watch.arm()
    looks.look(50)
    assert heard.events == []
    looks.key(KEY_A)
    looks.key(SPACE)
    assert heard.events == ["key"] and watch.last_physical_input > 0


def test_claudes_own_keys_there_are_not_the_person(watch, looks, heard):
    watch.arm()
    for looks_down in (0, 1, 1, 0, 2, 1):  # 12 ms, now and then a little late
        looks.key(KEY_A, looks=looks_down)
    watch.disarm()
    looks.look(20)
    assert heard.events == [] and watch.last_physical_input == 0.0


def test_claudes_last_key_before_the_persons_turn_isnt_theirs(watch, looks, mac):
    watch.arm()
    looks.look()
    mac.key_presses += 1
    watch.disarm()
    looks.look(20)
    assert watch.last_physical_input == 0.0


def test_a_key_the_tap_reports_is_judged_there(watch, looks, heard, monkeypatch, module):
    """Claude holds a key down in an ordinary window."""
    monkeypatch.setattr(module.time, "monotonic", lambda: looks.now + 0.005)
    watch.arm()
    watch._on_event(None, 10, event("KeyDown", key=KEY_A, mine=True), None)
    looks.key(KEY_A, looks=100)
    assert heard.events == [] and watch.last_physical_input == 0.0


def test_a_letter_takes_over_although_macos_counts_it_late(watch, looks, mac, heard):
    """On a real Mac the count came up to 0.5 s after the key, when it was up again."""
    watch.arm()
    mac.keys_down = {KEY_A}
    looks.look(4)
    mac.keys_down = set()
    looks.look(10)
    mac.key_presses += 1
    looks.look(10)
    assert heard.events == ["key"]


@pytest.mark.parametrize("key", [SHIFT, 55, FN, CAPS])
def test_keys_that_may_stay_down_are_not_typing(watch, looks, mac, heard, key):
    watch.arm()
    mac.keys_down = {key}
    mac.key_presses += 1  # Claude's own key, already up again
    looks.look(10)
    assert heard.events == []


def test_hidden_typing_is_noticed_by_the_thread(watch, mac, heard):
    watch.start()
    watch.set_session_active(True)
    watch.arm()
    assert until(lambda: len(mac.ports) == 2)
    time.sleep(0.05)
    mac.keys_down, mac.key_presses = {KEY_A}, mac.key_presses + 1
    assert until(lambda: heard.events == ["key"])


def test_a_key_seen_just_before_the_tap_reports_it_is_not_the_person(watch, looks, mac, heard,
                                                                      monkeypatch, module):
    """Claude holds a key: one look can come between the key and the tap."""
    watch.arm()
    looks.look(50)
    mac.keys_down = {KEY_A}
    looks.look()
    monkeypatch.setattr(module.time, "monotonic", lambda: looks.now + 0.005)
    watch._on_event(None, 10, event("KeyDown", key=KEY_A, mine=True), None)
    looks.look(100)
    assert heard.events == []
