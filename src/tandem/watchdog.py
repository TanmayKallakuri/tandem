"""Detects *physical* user input (to yield control instantly) plus a global hotkey.

``WatchLogic`` is the pure decision core. ``InputWatchdog`` wraps it with low-level
mouse/keyboard hooks and RegisterHotKey on one daemon thread.

Threading: every callback runs on the hook thread, inside a hook procedure, and Windows
removes slow hooks. Callbacks must stay tiny; callers marshal to their own thread (the
app uses ``loop.call_soon_threadsafe``). Hooks never swallow input.
"""

from __future__ import annotations

import contextlib
import ctypes
import logging
import math
import threading
import time
from collections.abc import Callable
from ctypes import wintypes

from tandem.contracts import InputWatch
from tandem.inputs import parse_combo, vk_of

log = logging.getLogger(__name__)

VK_ESCAPE = 0x1B
_MODIFIER_VKS = frozenset({0x10, 0x11, 0x12, 0x5B, 0x5C, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5})


# --------------------------------------------------------------------------- pure logic


class WatchLogic:
    """Win32-free decision logic. Events returned: takeover:mouse, takeover:click,
    takeover:key, esc_once, stop."""

    def __init__(self, takeover_move_px: int, double_esc_s: float) -> None:
        self.takeover_move_px = takeover_move_px
        self.double_esc_s = double_esc_s
        self.armed = False
        self.moves = True  # whether moving the mouse counts as taking over
        self.session_active = False
        self.origin: tuple[int, int] | None = None
        self.last_physical_input = 0.0
        self._taken = False
        self._last_esc: float | None = None

    def arm(self, origin: tuple[int, int] | None = None, *, moves: bool = True) -> None:
        self.armed = True
        self.moves = moves
        self._taken = False
        self.origin = origin

    def disarm(self) -> None:
        self.armed = False

    def set_session_active(self, active: bool) -> None:
        if active != self.session_active:  # a request that becomes a task keeps the first Esc
            self._last_esc = None
        self.session_active = active

    def _can_take_over(self) -> bool:
        return self.armed and not self._taken

    def on_mouse_move(self, x: int, y: int, injected: bool, now: float) -> list[str]:
        if injected:
            return []
        self.last_physical_input = now
        if not self._can_take_over() or not self.moves:
            return []
        if self.origin is None:
            self.origin = (x, y)
            return []
        if math.hypot(x - self.origin[0], y - self.origin[1]) > self.takeover_move_px:
            self._taken = True
            return ["takeover:mouse"]
        return []

    def on_mouse_button(self, injected: bool, now: float) -> list[str]:
        if injected:
            return []
        self.last_physical_input = now
        if self._can_take_over():
            self._taken = True
            return ["takeover:click"]
        return []

    def on_key_down(self, vk: int, injected: bool, now: float) -> list[str]:
        if injected:
            return []
        self.last_physical_input = now
        if vk == VK_ESCAPE:
            if not self.session_active:
                return []
            if self._last_esc is not None and now - self._last_esc <= self.double_esc_s:
                self._last_esc = None
                return ["stop"]
            self._last_esc = now
            return ["esc_once"]
        if vk in _MODIFIER_VKS:
            return []
        if self._can_take_over():
            self._taken = True
            return ["takeover:key"]
        return []


# --------------------------------------------------------------------------- hotkey parse

MOD_ALT = 0x1
MOD_CONTROL = 0x2
MOD_SHIFT = 0x4
MOD_WIN = 0x8
MOD_NOREPEAT = 0x4000

_MOD_NAMES = {
    "ctrl": MOD_CONTROL, "control": MOD_CONTROL, "alt": MOD_ALT, "shift": MOD_SHIFT,
    "super": MOD_WIN, "win": MOD_WIN, "cmd": MOD_WIN, "meta": MOD_WIN,
}  # fmt: skip


def parse_hotkey(spec: str) -> tuple[int, int]:
    """'ctrl+alt+space' -> (modifier mask, virtual-key). ValueError if malformed."""
    tokens = [t.strip() for t in spec.split("+") if t.strip()]
    if not tokens:
        raise ValueError(f"empty hotkey: {spec!r}")
    mods = 0
    for t in tokens[:-1]:
        if t.lower() not in _MOD_NAMES:
            raise ValueError(f"unknown hotkey modifier: {t!r}")
        mods |= _MOD_NAMES[t.lower()]
    if tokens[-1].lower() in _MOD_NAMES:
        raise ValueError(f"hotkey needs a non-modifier key: {spec!r}")
    codes = parse_combo(tokens[-1])
    return mods, vk_of(codes[-1])


# --------------------------------------------------------------------------- win32

WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14
WM_QUIT = 0x0012
WM_HOTKEY = 0x0312
WM_RENEW_HOOKS = 0x8001  # WM_APP + 1, ours
WM_KEYDOWN = 0x0100
WM_SYSKEYDOWN = 0x0104
WM_MOUSEMOVE = 0x0200
_BUTTON_DOWN_MSGS = frozenset({0x0201, 0x0204, 0x0207, 0x020B, 0x020A, 0x020E})  # L R M X wheels
LLMHF_INJECTED = 0x01
LLKHF_INJECTED = 0x10
PM_NOREMOVE = 0
_HOTKEY_ID = 0x7A4D

LRESULT = ctypes.c_ssize_t
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("pt", wintypes.POINT),
        ("mouseData", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("message", wintypes.UINT),
        ("wParam", wintypes.WPARAM),
        ("lParam", wintypes.LPARAM),
        ("time", wintypes.DWORD),
        ("pt", wintypes.POINT),
    ]


_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HMODULE, wintypes.DWORD]
_user32.SetWindowsHookExW.restype = ctypes.c_void_p
_user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
_user32.UnhookWindowsHookEx.restype = wintypes.BOOL
_user32.CallNextHookEx.argtypes = [
    ctypes.c_void_p, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM,
]  # fmt: skip
_user32.CallNextHookEx.restype = LRESULT
_user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
_user32.RegisterHotKey.restype = wintypes.BOOL
_user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.UnregisterHotKey.restype = wintypes.BOOL
_user32.GetMessageW.argtypes = [
    ctypes.POINTER(_MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT,
]  # fmt: skip
_user32.GetMessageW.restype = ctypes.c_int
_user32.PeekMessageW.argtypes = [
    ctypes.POINTER(_MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT,
]  # fmt: skip
_user32.PeekMessageW.restype = wintypes.BOOL
_user32.PostThreadMessageW.argtypes = [
    wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
]  # fmt: skip
_user32.PostThreadMessageW.restype = wintypes.BOOL
_user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
_user32.GetCursorPos.restype = wintypes.BOOL
_kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
_kernel32.GetModuleHandleW.restype = wintypes.HMODULE
_kernel32.GetCurrentThreadId.argtypes = []
_kernel32.GetCurrentThreadId.restype = wintypes.DWORD


def _cursor() -> tuple[int, int]:
    pt = wintypes.POINT()
    _user32.GetCursorPos(ctypes.byref(pt))
    return (pt.x, pt.y)


def register_hotkeys(
    plan: list[tuple[int, str, str]],
    register: Callable[[int, int, int], bool],
    on_error: Callable[[str], None],
) -> list[int]:
    """Register each (id, label, spec) via ``register(id, mods|NOREPEAT, vk)``.

    A failure (bad spec or taken combo) calls ``on_error`` naming the hotkey and never
    stops the others. Returns the ids that registered. Pure apart from the callables.
    """
    ok: list[int] = []
    for hid, label, spec in plan:
        try:
            mods, vk = parse_hotkey(spec)
        except ValueError as e:
            with contextlib.suppress(Exception):
                on_error(f"{label}: {e}")
            continue
        if register(hid, mods | MOD_NOREPEAT, vk):
            ok.append(hid)
        else:
            err = ctypes.get_last_error()
            with contextlib.suppress(Exception):
                on_error(
                    f"{label}: registration failed (error {err}); it may be taken by another app"
                )
    return ok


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
        # name -> (spec, callback); ids assigned in registration order after _HOTKEY_ID
        self._extra_hotkeys = dict(extra_hotkeys or {})
        self._logic = WatchLogic(takeover_move_px, double_esc_s)
        self._lock = threading.Lock()
        self._on_takeover = on_takeover
        self._on_esc_once = on_esc_once
        self._on_stop = on_stop
        self._on_hotkey = on_hotkey
        self._on_hotkey_error = on_hotkey_error
        self._thread: threading.Thread | None = None
        self._thread_id = 0
        self._registered_ids: list[int] = []
        self._ready = threading.Event()
        self._startup_error: str | None = None
        # Keep the ctypes callbacks alive for as long as the hooks are installed.
        self._mouse_proc = HOOKPROC(self._mouse_hook)
        self._kbd_proc = HOOKPROC(self._kbd_hook)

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

    def set_session_active(self, active: bool) -> None:
        with self._lock:
            starts = active and not self._logic.session_active
            self._logic.set_session_active(active)
        if starts and self._thread_id:
            _user32.PostThreadMessageW(self._thread_id, WM_RENEW_HOOKS, 0, 0)

    # ----- lifecycle

    def start(self) -> None:
        if self._thread is not None:
            return
        self._ready.clear()
        self._thread = threading.Thread(target=self._run, name="tandem-watchdog", daemon=True)
        self._thread.start()
        self._ready.wait(5.0)
        if self._startup_error:
            raise OSError(self._startup_error)

    def stop(self) -> None:
        t = self._thread
        if t is None:
            return
        if self._thread_id:
            _user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
        t.join(timeout=3.0)
        self._thread = None
        self._thread_id = 0

    # ----- hotkeys

    def _hotkey_plan(self) -> list[tuple[int, str, str]]:
        plan = [(_HOTKEY_ID, self._hotkey, self._hotkey)]
        for i, name in enumerate(self._extra_hotkeys, start=1):
            plan.append((_HOTKEY_ID + i, name, name))
        return plan

    def _hotkey_callbacks(self) -> dict[int, Callable[[], None]]:
        cbs: dict[int, Callable[[], None]] = {_HOTKEY_ID: self._on_hotkey}
        for i, cb in enumerate(self._extra_hotkeys.values(), start=1):
            cbs[_HOTKEY_ID + i] = cb
        return cbs

    # ----- hook thread

    def _run(self) -> None:
        hooks: list[int] = []
        try:
            msg = _MSG()
            _user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_NOREMOVE)  # make a queue
            self._thread_id = _kernel32.GetCurrentThreadId()
            hooks = self._install_hooks()
            if len(hooks) < 2:
                self._startup_error = (
                    f"could not install input hooks (error {ctypes.get_last_error()})"
                )
                return
            registered = register_hotkeys(
                self._hotkey_plan(),
                lambda hid, mods, vk: bool(_user32.RegisterHotKey(None, hid, mods, vk)),
                self._on_hotkey_error,
            )
            self._registered_ids = registered
            self._ready.set()
            while _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_HOTKEY:
                    cb = self._hotkey_callbacks().get(int(msg.wParam))
                    if cb is not None:
                        self._safe(cb)
                elif msg.message == WM_RENEW_HOOKS:
                    hooks = self._renew_hooks(hooks)
        except Exception as e:
            if not self._startup_error and not self._ready.is_set():
                self._startup_error = f"watchdog failed to start: {e}"
        finally:
            for hid in self._registered_ids:
                _user32.UnregisterHotKey(None, hid)
            self._registered_ids = []
            for hook in hooks:
                _user32.UnhookWindowsHookEx(hook)
            self._ready.set()

    def _install_hooks(self) -> list[int]:
        hmod = _kernel32.GetModuleHandleW(None)
        found = [_user32.SetWindowsHookExW(kind, proc, hmod, 0) for kind, proc in
                 ((WH_MOUSE_LL, self._mouse_proc), (WH_KEYBOARD_LL, self._kbd_proc))]
        return [hook for hook in found if hook]

    def _renew_hooks(self, old: list[int]) -> list[int]:
        """Windows drops a hook that answered too slowly once too often (a busy PC) and tells
        nobody. Esc and taking over must work in every task, so each one gets fresh hooks."""
        new = self._install_hooks()
        failed = len(new) < 2
        if failed:
            log.warning("could not renew the input hooks (error %s)", ctypes.get_last_error())
        # Hooks are only called from the message loop, so nothing is ever seen by both sets.
        for hook in new if failed else old:
            _user32.UnhookWindowsHookEx(hook)
        return old if failed else new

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

    def _mouse_hook(self, n_code: int, w_param: int, l_param: int) -> int:
        try:
            if n_code >= 0:
                info = ctypes.cast(l_param, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                injected = bool(info.flags & LLMHF_INJECTED)
                now = time.monotonic()
                events: list[str] = []
                with self._lock:
                    if w_param == WM_MOUSEMOVE:
                        events = self._logic.on_mouse_move(info.pt.x, info.pt.y, injected, now)
                    elif w_param in _BUTTON_DOWN_MSGS:
                        events = self._logic.on_mouse_button(injected, now)
                self._dispatch(events)
        except Exception:
            pass
        return _user32.CallNextHookEx(None, n_code, w_param, l_param)

    def _kbd_hook(self, n_code: int, w_param: int, l_param: int) -> int:
        try:
            if n_code >= 0 and w_param in (WM_KEYDOWN, WM_SYSKEYDOWN):
                info = ctypes.cast(l_param, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                injected = bool(info.flags & LLKHF_INJECTED)
                with self._lock:
                    events = self._logic.on_key_down(int(info.vkCode), injected, time.monotonic())
                self._dispatch(events)
        except Exception:
            pass
        return _user32.CallNextHookEx(None, n_code, w_param, l_param)


def hotkey_free(spec: str) -> bool:
    """True if ``spec`` can be registered right now (probe: register, then release)."""
    try:
        mods, vk = parse_hotkey(spec)
    except ValueError:
        return False
    probe_id = 0x7A11
    if _user32.RegisterHotKey(None, probe_id, mods | MOD_NOREPEAT, vk):
        _user32.UnregisterHotKey(None, probe_id)
        return True
    return False
