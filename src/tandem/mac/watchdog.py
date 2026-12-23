"""Notices *physical* input on a Mac (to yield control instantly), plus the global hotkeys.

``takeover.WatchLogic`` decides. ``InputWatchdog`` feeds it from an event tap on a thread of
its own, which needs Accessibility. The hotkeys come through Carbon, which needs nothing.

Threading: hotkey callbacks run on the main thread, all others on the tap's thread, and macOS
switches off a slow tap. Callbacks must stay tiny; callers marshal to their own thread. The
tap only listens: it never swallows or changes anything.
"""

from __future__ import annotations

import contextlib
import ctypes
import functools
import logging
import math
import threading
import time
from collections.abc import Callable
from typing import Any, NamedTuple

import CoreFoundation
import objc
import Quartz
from ApplicationServices import AXIsProcessTrusted

from tandem.contracts import InputWatch
from tandem.takeover import WatchLogic

from .inputs import MARK
from .keys import (
    CAPS_LOCK,
    COMMANDS,
    CONTROLS,
    ESCAPE,
    FN,
    FUNCTION_KEYS,
    MODIFIERS,
    OPTIONS,
    SHIFTS,
    parse_combo,
)

log = logging.getLogger(__name__)

_START_S = 5.0
_IDLE_TURN_S = 0.25  # how often the thread checks that its tap is still alive
_SESSION_TURN_S = 0.02  # and looks at the keys themselves while tandem works
_ESC_GRACE_S = 0.06  # how long the tap gets to report an Esc before the key itself counts
_HEARD_S = 0.5  # after a key the tap reported, macOS doesn't hide the keyboard from it
_HELD_S = 0.035  # held this long it is a finger: Claude presses a key for 12 ms
_RETRY_S = 1.0  # between attempts to replace a tap that macOS took away

NOT_ALLOWED = "macOS doesn't let tandem see the mouse and keyboard: Accessibility is off"

# --------------------------------------------------------------------------- hotkeys

MOD_CMD = 0x0100  # Carbon's masks (HIToolbox/Events.h)
MOD_SHIFT = 0x0200
MOD_OPTION = 0x0800
MOD_CONTROL = 0x1000
_MOD_FN = 0x20000
_MOD_MASKS = {
    **dict.fromkeys(COMMANDS, MOD_CMD), **dict.fromkeys(SHIFTS, MOD_SHIFT),
    **dict.fromkeys(OPTIONS, MOD_OPTION), **dict.fromkeys(CONTROLS, MOD_CONTROL),
}  # fmt: skip
_ALL_MODS = MOD_CMD | MOD_SHIFT | MOD_OPTION | MOD_CONTROL

_HOTKEY_ID = 1
_PROBE_ID = 0x7A11
_SIGNATURE = int.from_bytes(b"tndm", "big")
_KEYBOARD = int.from_bytes(b"keyb", "big")  # kEventClassKeyboard
_PRESSED = 5  # kEventHotKeyPressed
_DIRECT_OBJECT = int.from_bytes(b"----", "big")  # kEventParamDirectObject
_TYPE_HOTKEY_ID = int.from_bytes(b"hkid", "big")  # typeEventHotKeyID
# Asking exclusively fails if another app has it exclusively. If one has it the ordinary way it
# works, and that app no longer hears it: so this is only for asking, never for keeping.
_EXCLUSIVE = 1  # kEventHotKeyExclusive
_SHARED = 0
_NOT_HANDLED = -9874  # eventNotHandledErr


def parse_hotkey(spec: str) -> tuple[int, int]:
    """'ctrl+shift+space' -> (Carbon modifier mask, key code). ValueError if malformed."""
    if not spec.strip():
        raise ValueError(f"empty hotkey: {spec!r}")
    *held, key = parse_combo(spec)
    if key in MODIFIERS:
        raise ValueError(f"hotkey needs a non-modifier key: {spec!r}")
    if not MODIFIERS.issuperset(held):
        raise ValueError(f"hotkey has more than one key: {spec!r}")
    return functools.reduce(lambda mask, code: mask | _MOD_MASKS[code], held, 0), key


class _HotkeyId(ctypes.Structure):
    _fields_ = [("signature", ctypes.c_uint32), ("id", ctypes.c_uint32)]


class _EventType(ctypes.Structure):
    _fields_ = [("eventClass", ctypes.c_uint32), ("eventKind", ctypes.c_uint32)]


_HANDLER = ctypes.CFUNCTYPE(ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)


@functools.cache
def _carbon() -> Any:
    frameworks = "/System/Library/Frameworks/"
    lib = ctypes.CDLL(frameworks + "Carbon.framework/Carbon")
    ref, number, size = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_ulong
    lib.GetApplicationEventTarget.argtypes = []
    lib.GetApplicationEventTarget.restype = ref
    for name, argtypes in {
        "InstallEventHandler": [
            ref, _HANDLER, size, ctypes.POINTER(_EventType), ref, ctypes.POINTER(ref)],
        "RemoveEventHandler": [ref],
        "GetEventParameter": [ref, number, number, ref, size, ref, ref],
        "RegisterEventHotKey": [number, number, _HotkeyId, ref, number, ctypes.POINTER(ref)],
        "UnregisterEventHotKey": [ref],
        "CopySymbolicHotKeys": [ctypes.POINTER(ref)],
    }.items():  # fmt: skip
        getattr(lib, name).argtypes = argtypes
        getattr(lib, name).restype = ctypes.c_int32
    return lib


@functools.cache
def _cf_release() -> Any:
    release = ctypes.CDLL(
        "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation").CFRelease
    release.argtypes = [ctypes.c_void_p]
    release.restype = None
    return release


def _system_shortcuts() -> list[dict[str, Any]]:
    """What System Settings > Keyboard > Keyboard Shortcuts holds. Main thread only."""
    found = ctypes.c_void_p()
    if _carbon().CopySymbolicHotKeys(ctypes.byref(found)) or not found.value:
        return []
    try:
        return [dict(entry) for entry in objc.objc_object(c_void_p=found.value)]
    finally:
        _cf_release()(found)


def _used_by_macos(mods: int, code: int) -> bool:
    """macOS lets us register its own shortcuts, but then keeps them to itself."""
    # Arrows and F-keys always carry the fn mark; with any other key it is a different shortcut.
    mask = _ALL_MODS if code in FUNCTION_KEYS else _ALL_MODS | _MOD_FN
    try:
        return any(
            entry.get("kHISymbolicHotKeyEnabled")
            and entry.get("kHISymbolicHotKeyCode") == code
            and int(entry.get("kHISymbolicHotKeyModifiers") or 0) & mask == mods
            for entry in _system_shortcuts())
    except Exception:
        log.warning("could not read the system's keyboard shortcuts", exc_info=True)
        return False


def _carbon_register(hid: int, mods: int, code: int, options: int) -> tuple[int, ctypes.c_void_p]:
    """The error (0: none) and the hotkey."""
    lib = _carbon()
    hotkey = ctypes.c_void_p()
    error = lib.RegisterEventHotKey(code, mods, _HotkeyId(_SIGNATURE, hid),
                                    lib.GetApplicationEventTarget(), options,
                                    ctypes.byref(hotkey))
    return error, hotkey


def _problem(mods: int, code: int) -> str:
    """Why this hotkey can't be ours, or "". Main thread only."""
    if _used_by_macos(mods, code):
        return "macOS uses it for something else"
    error, hotkey = _carbon_register(_PROBE_ID, mods, code, _EXCLUSIVE)
    if error:
        return f"registration failed (error {error}); it may be taken by another app"
    _carbon().UnregisterEventHotKey(hotkey)
    return ""


def _register(hid: int, mods: int, code: int) -> tuple[ctypes.c_void_p | None, str]:
    """The registered hotkey, or None and why not. Another app that has the same one the
    ordinary way goes on hearing it. Main thread only."""
    problem = _problem(mods, code)
    if problem:
        return None, problem
    error, hotkey = _carbon_register(hid, mods, code, _SHARED)
    return (None, f"registration failed (error {error})") if error else (hotkey, "")


class _Hotkeys:
    """Our Carbon hotkeys, delivered by the app's main run loop. Main thread only."""

    def __init__(self, pressed: Callable[[int], None]) -> None:
        self._pressed = pressed
        self._held: list[ctypes.c_void_p] = []
        self._proc = _HANDLER(self._on_event)  # must live as long as the handler
        self._handler = ctypes.c_void_p()
        lib = _carbon()
        error = lib.InstallEventHandler(
            lib.GetApplicationEventTarget(), self._proc, 1,
            ctypes.byref(_EventType(_KEYBOARD, _PRESSED)), None, ctypes.byref(self._handler))
        if error:
            raise OSError(f"hotkeys can't be used (error {error})")

    def register(self, plan: list[tuple[int, str, str]], on_error: Callable[[str], None]) -> None:
        """Register each (id, label, spec). One that fails is named to ``on_error`` and never
        stops the others."""
        for hid, label, spec in plan:
            try:
                hotkey, problem = _register(hid, *parse_hotkey(spec))
            except ValueError as e:
                hotkey, problem = None, str(e)
            if hotkey is not None:
                self._held.append(hotkey)
            else:
                with contextlib.suppress(Exception):
                    on_error(f"{label}: {problem}")

    def close(self) -> None:
        for hotkey in self._held:
            _carbon().UnregisterEventHotKey(hotkey)
        self._held = []
        _carbon().RemoveEventHandler(self._handler)

    def _on_event(self, _next: int | None, event: int | None, _data: int | None) -> int:
        which = _HotkeyId()
        error = _carbon().GetEventParameter(
            event, _DIRECT_OBJECT, _TYPE_HOTKEY_ID, None, ctypes.sizeof(which), None,
            ctypes.byref(which))
        if error or which.signature != _SIGNATURE:
            return _NOT_HANDLED
        self._pressed(which.id)
        return 0


def hotkey_free(spec: str) -> bool:
    """True if ``spec`` can be registered right now (probe: register, then release). macOS
    doesn't tell when another app has it the ordinary way: then both react."""
    try:
        return not _problem(*parse_hotkey(spec))
    except ValueError:
        return False


# --------------------------------------------------------------------------- event tap

_MOVES = frozenset({Quartz.kCGEventMouseMoved, Quartz.kCGEventLeftMouseDragged,
                    Quartz.kCGEventRightMouseDragged, Quartz.kCGEventOtherMouseDragged})
_BUTTONS = frozenset({Quartz.kCGEventLeftMouseDown, Quartz.kCGEventRightMouseDown,
                      Quartz.kCGEventOtherMouseDown})
_KEYS = frozenset({Quartz.kCGEventKeyDown, Quartz.kCGEventFlagsChanged})
_WATCHED = _MOVES | _BUTTONS | _KEYS | {Quartz.kCGEventScrollWheel}
_TYPING_KEYS = tuple(sorted(  # caps lock counts as down for as long as it is on
    {*range(128)} - MODIFIERS - {FN, CAPS_LOCK, ESCAPE}))
_SWITCHED_OFF = frozenset({Quartz.kCGEventTapDisabledByTimeout,
                           Quartz.kCGEventTapDisabledByUserInput})
_SCROLL_DELTAS = (
    Quartz.kCGScrollWheelEventDeltaAxis1, Quartz.kCGScrollWheelEventDeltaAxis2,
    Quartz.kCGScrollWheelEventPointDeltaAxis1, Quartz.kCGScrollWheelEventPointDeltaAxis2,
)  # fmt: skip


class _Tap(NamedTuple):
    port: Any
    source: Any


def _may_listen() -> bool:
    """Asked first, because trying without the permission makes macOS put up a question."""
    return bool(AXIsProcessTrusted()) or bool(Quartz.CGPreflightListenEventAccess())


def _open_tap(callback: Callable[..., Any]) -> _Tap | None:
    """A tap on this thread's run loop, or None if macOS won't have it."""
    if not _may_listen():
        return None
    port = Quartz.CGEventTapCreate(
        Quartz.kCGSessionEventTap, Quartz.kCGHeadInsertEventTap,
        Quartz.kCGEventTapOptionListenOnly, sum(1 << kind for kind in _WATCHED), callback, None,
    )  # fmt: skip
    if port is None:
        return None
    source = CoreFoundation.CFMachPortCreateRunLoopSource(None, port, 0)
    tap = _Tap(port, source)
    CoreFoundation.CFRunLoopAddSource(CoreFoundation.CFRunLoopGetCurrent(), source,
                                      CoreFoundation.kCFRunLoopDefaultMode)
    if not _switch_on(tap):
        _close_tap(tap)
        return None
    return tap


def _switch_on(tap: _Tap) -> bool:
    Quartz.CGEventTapEnable(tap.port, True)
    return bool(Quartz.CGEventTapIsEnabled(tap.port))


def _close_tap(tap: _Tap) -> None:
    CoreFoundation.CFMachPortInvalidate(tap.port)
    CoreFoundation.CFRunLoopRemoveSource(CoreFoundation.CFRunLoopGetCurrent(), tap.source,
                                         CoreFoundation.kCFRunLoopDefaultMode)


def _cursor() -> tuple[int, int] | None:
    event = Quartz.CGEventCreate(None)
    if event is None:
        return None
    at = Quartz.CGEventGetLocation(event)
    return (round(at.x), round(at.y))


class InputWatchdog(InputWatch):
    def __init__(
        self,
        *,
        hotkey: str,
        takeover_move_px: int,
        double_esc_s: float,
        on_takeover: Callable[[str], None],
        on_esc_once: Callable[[], None],
        on_stop: Callable[[], None],
        on_hotkey: Callable[[], None],
        on_hotkey_error: Callable[[str], None],
        extra_hotkeys: dict[str, Callable[[], None]] | None = None,
    ) -> None:
        self._hotkey = hotkey
        self._extra_hotkeys = dict(extra_hotkeys or {})
        self._logic = WatchLogic(takeover_move_px, double_esc_s,
                                 escape=ESCAPE, modifiers=MODIFIERS | {FN})
        self._lock = threading.Lock()
        self._on_takeover = on_takeover
        self._on_esc_once = on_esc_once
        self._on_stop = on_stop
        self._on_hotkey = on_hotkey
        self._on_hotkey_error = on_hotkey_error
        self._hotkeys: _Hotkeys | None = None
        self._thread: threading.Thread | None = None
        self._loop: Any = None  # the thread's CFRunLoop
        self._tap: _Tap | None = None
        self._renew = threading.Event()
        self._quit = threading.Event()
        self._startup_error: str | None = None
        self._retry_at = 0.0  # time.monotonic(); 0.0 while there is a working tap
        # The Esc key itself, see _look_at_esc. Times are time.monotonic().
        self._esc_seen = 0.0  # the tap's latest Esc, whoever pressed it
        self._esc_looks = 2  # how often in a row the key was down
        self._esc_looked = 0.0  # the latest look
        self._esc_since = 0.0  # the last look at which it was still up
        self._esc_due = 0.0  # when the press counts unless the tap reports it; 0.0: none
        # The other keys, see _look_at_hidden_keys.
        self._key_heard = -math.inf  # the tap's latest key press, whoever made it
        self._keys_counted: int | None = None  # macOS's own count of them at the latest look
        self._keys_held: dict[int, float] = {}  # since when each has been down; inf: not hidden

    # ----- InputWatch

    @property
    def last_physical_input(self) -> float:
        return self._logic.last_physical_input

    def arm(self, *, moves: bool = True) -> None:
        origin = _cursor()
        with self._lock:
            self._logic.arm(origin, moves=moves)

    def disarm(self) -> None:
        with self._lock:
            self._logic.disarm()
            self._keys_counted = None  # Claude's last keys are none of the person's

    def set_session_active(self, active: bool) -> None:
        with self._lock:
            starts = active and not self._logic.session_active
            self._logic.set_session_active(active)
        if starts:
            self._renew.set()
            self._wake()

    # ----- lifecycle

    def start(self) -> None:
        """On the main thread. Raises OSError while macOS doesn't let us listen; the hotkeys
        work all the same, and it can be called again once the permission is there."""
        self._start_hotkeys()
        if self._thread is not None:
            return
        ready, self._quit = threading.Event(), threading.Event()
        self._startup_error = None
        self._thread = threading.Thread(target=self._run, args=(ready, self._quit),
                                        name="tandem-watchdog", daemon=True)
        self._thread.start()
        if not ready.wait(_START_S):
            self._startup_error = "the event tap didn't start in time"
        if self._startup_error:
            self._quit.set()
            self._thread = None
            raise OSError(self._startup_error)

    def stop(self) -> None:
        if self._hotkeys is not None:
            self._hotkeys.close()
            self._hotkeys = None
        thread = self._thread
        if thread is None:
            return
        self._quit.set()
        self._wake()
        thread.join(timeout=3.0)
        self._thread = None

    def _wake(self) -> None:
        loop = self._loop
        if loop is not None:
            CoreFoundation.CFRunLoopStop(loop)

    # ----- hotkeys

    def _start_hotkeys(self) -> None:
        if self._hotkeys is not None:
            return
        try:
            self._hotkeys = _Hotkeys(self._hotkey_pressed)
        except OSError as e:
            self._safe(self._on_hotkey_error, f"{self._hotkey}: {e}")
            return
        self._hotkeys.register(self._hotkey_plan(), self._on_hotkey_error)

    def _hotkey_plan(self) -> list[tuple[int, str, str]]:
        names = [self._hotkey, *self._extra_hotkeys]
        return [(hid, name, name) for hid, name in enumerate(names, start=_HOTKEY_ID)]

    def _hotkey_pressed(self, hid: int) -> None:
        callbacks = [self._on_hotkey, *self._extra_hotkeys.values()]
        if 0 <= hid - _HOTKEY_ID < len(callbacks):
            self._safe(callbacks[hid - _HOTKEY_ID])

    # ----- the tap's thread

    def _run(self, ready: threading.Event, quit_: threading.Event) -> None:
        failing = False
        try:
            self._loop = CoreFoundation.CFRunLoopGetCurrent()
            self._tap = _open_tap(self._on_event)
            if self._tap is None:
                self._startup_error = (
                    "macOS refused the event tap" if _may_listen() else NOT_ALLOWED)
                return
            ready.set()
            while not quit_.is_set():
                try:
                    self._turn()
                except Exception:  # Esc has to go on working
                    if not failing:
                        log.exception("the input watch stumbled")
                    failing = True
                    time.sleep(_IDLE_TURN_S)
        except Exception as e:
            self._startup_error = f"watchdog failed to start: {e}"
        finally:
            self._loop = None
            if self._tap is not None:
                _close_tap(self._tap)
                self._tap = None
            ready.set()

    def _turn(self) -> None:
        with objc.autorelease_pool():
            length = _SESSION_TURN_S if self._logic.session_active else _IDLE_TURN_S
            ended = CoreFoundation.CFRunLoopRunInMode(
                CoreFoundation.kCFRunLoopDefaultMode, length, False)
            if ended == CoreFoundation.kCFRunLoopRunFinished:  # no tap left to wait for
                time.sleep(length)
            now = time.monotonic()
            self._keep_tap(now)
            self._look_at_esc(now)
            self._look_at_hidden_keys(now)

    def _keep_tap(self, now: float) -> None:
        """Esc and taking over must work in every task, so each one gets a fresh tap, and one
        that macOS switched off for good (sleep, another user's turn) is replaced."""
        old = self._tap
        if self._renew.is_set():
            self._renew.clear()
        elif now < self._retry_at or (old is not None and (
                Quartz.CGEventTapIsEnabled(old.port) or _switch_on(old))):
            return
        new = _open_tap(self._on_event)
        if new is None:
            if not self._retry_at:
                log.warning("could not renew the event tap")
            self._retry_at = now + _RETRY_S
            return
        self._retry_at = 0.0
        self._tap = new
        # Closed before the loop runs again, so nothing is ever seen by both.
        if old is not None:
            _close_tap(old)

    def _look_at_esc(self, now: float) -> None:
        """Password boxes and some terminals hide the keyboard from every tap. Stop must work
        there too, so the key itself is watched while tandem works, for what the tap misses.
        Down at two looks in a row: a finger takes that long, Claude's own Esc doesn't."""
        if not self._logic.session_active:
            self._esc_looks, self._esc_due = 2, 0.0  # a key that is already down doesn't count
            return
        down = bool(Quartz.CGEventSourceKeyState(
            Quartz.kCGEventSourceStateHIDSystemState, ESCAPE))
        self._esc_looks = self._esc_looks + 1 if down else 0
        if self._esc_looks == 1:
            self._esc_since = self._esc_looked
        elif self._esc_looks == 2:
            self._esc_due = now + _ESC_GRACE_S
        self._esc_looked = now
        if not self._esc_due or now < self._esc_due:
            return
        self._esc_due = 0.0
        if self._esc_seen < self._esc_since - _ESC_GRACE_S:
            with self._lock:
                events = self._logic.on_key_down(ESCAPE, False, now)
            self._dispatch(events)

    def _look_at_hidden_keys(self, now: float) -> None:
        """All other keys, where the tap misses them: someone who types a password isn't idle,
        and takes over as anywhere else. macOS counts hidden keys, but up to half a second late,
        when a letter is long up again: so who takes over is seen from the keys themselves. It
        doesn't say whose they are, but Claude lets go at once."""
        with self._lock:
            before = self._keys_counted
            self._keys_counted = count = Quartz.CGEventSourceCounterForEventType(
                Quartz.kCGEventSourceStateHIDSystemState, Quartz.kCGEventKeyDown)
            active, armed = self._logic.session_active, self._logic.armed
            hidden = now - self._key_heard >= _HEARD_S
            if active and hidden and not armed and before is not None and count != before:
                self._logic.last_physical_input = now  # Claude presses none while disarmed
        if not active or not armed:
            self._keys_held = {}
            return
        # One the tap told us about stays known until it is up, also if a look came before the tap:
        # Claude may be holding it.
        self._keys_held = {
            code: self._keys_held.get(code, now) if hidden else math.inf for code in _TYPING_KEYS
            if Quartz.CGEventSourceKeyState(Quartz.kCGEventSourceStateHIDSystemState, code)}
        held = [code for code, since in self._keys_held.items() if now - since >= _HELD_S]
        if held:
            with self._lock:
                events = self._logic.on_key_down(held[0], False, now)
            self._dispatch(events)

    def _on_event(self, _proxy: Any, kind: int, event: Any, _info: Any) -> Any:
        with contextlib.suppress(Exception):
            if kind in _SWITCHED_OFF:
                if self._tap is not None:
                    _switch_on(self._tap)
            else:
                self._dispatch(self._decide(kind, event, time.monotonic()))
        return event

    def _decide(self, kind: int, event: Any, now: float) -> list[str]:
        def field(number: int) -> int:
            return int(Quartz.CGEventGetIntegerValueField(event, number))

        ours = field(Quartz.kCGEventSourceUserData) == MARK
        with self._lock:
            if kind in _MOVES:
                at = Quartz.CGEventGetLocation(event)
                return self._logic.on_mouse_move(round(at.x), round(at.y), ours, now)
            if kind in _BUTTONS:
                return self._logic.on_mouse_button(ours, now)
            if kind in _KEYS:
                code = field(Quartz.kCGKeyboardEventKeycode)
                if code == ESCAPE:
                    self._esc_seen = now
                if kind == Quartz.kCGEventKeyDown:
                    self._key_heard = now
                return self._logic.on_key_down(code, ours, now)
            if field(Quartz.kCGScrollWheelEventMomentumPhase):
                # The page glides on although the fingers are gone: nobody takes over.
                if not ours:
                    self._logic.last_physical_input = now
                return []
            if not any(field(delta) for delta in _SCROLL_DELTAS):
                return []  # fingers resting on the trackpad
            return self._logic.on_mouse_button(ours, now)

    @staticmethod
    def _safe(fn: Callable[..., None], *args: object) -> None:
        with contextlib.suppress(Exception):
            fn(*args)

    def _dispatch(self, events: list[str]) -> None:
        for ev in events:
            if ev.startswith("takeover:"):
                self._safe(self._on_takeover, ev.split(":", 1)[1])
            elif ev == "esc_once":
                self._safe(self._on_esc_once)
            elif ev == "stop":
                self._safe(self._on_stop)
