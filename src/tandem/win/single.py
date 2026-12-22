"""One tandem in the tray. A second start hands its request to the first and ends: two would
both react to the hotkey, to your hand on the mouse and to "Hey Claude".

Each request is a named Windows event, which exists for as long as the first tandem does.
``Local\\`` names belong to one sign-in, so two people on one PC each have their own.
"""

from __future__ import annotations

import ctypes
import logging
import os
import threading
from collections.abc import Callable
from ctypes import wintypes

log = logging.getLogger(__name__)

SETUP, HELLO = "setup", "hello"  # what a second start can ask for
QUIT = "quit"  # asked by the installer, before it replaces or removes tandem
_REQUESTS = (SETUP, HELLO, QUIT)
_NAME = "tandem-tray"
_EVENT_MODIFY_STATE = 0x0002
_ERROR_ACCESS_DENIED = 5
_ERROR_ALREADY_EXISTS = 183
_INFINITE = 0xFFFFFFFF
_ANY_PROCESS = 0xFFFFFFFF

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
_k32.CreateEventW.restype = wintypes.HANDLE
_k32.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
_k32.OpenEventW.restype = wintypes.HANDLE
_k32.SetEvent.argtypes = [wintypes.HANDLE]
_k32.CloseHandle.argtypes = [wintypes.HANDLE]
_k32.WaitForMultipleObjects.argtypes = [
    wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE), wintypes.BOOL, wintypes.DWORD]
_k32.WaitForMultipleObjects.restype = wintypes.DWORD


def ask_running(request: str, name: str = _NAME) -> bool | None:
    """Pass ``request`` to the tandem that is already in the tray. False if there is none,
    None if there is one that can't be asked: it runs as administrator and we don't."""
    event = _k32.OpenEventW(_EVENT_MODIFY_STATE, False, f"Local\\{name}-{request}")
    if not event:
        return None if ctypes.get_last_error() == _ERROR_ACCESS_DENIED else False
    # We were just started by the person, so Windows lets us pass on the right to come forward.
    ctypes.WinDLL("user32").AllowSetForegroundWindow(wintypes.DWORD(_ANY_PROCESS))
    _k32.SetEvent(event)
    _k32.CloseHandle(event)
    return True


def say_ready() -> None:
    """Tell tandem.exe that tandem is on screen, so that it takes its "Starting" card away
    (packaging/windows/msi/launcher.cs). Without tandem.exe this does nothing."""
    name = os.environ.pop("TANDEM_READY", "")  # not for the programs tandem starts
    event = _k32.OpenEventW(_EVENT_MODIFY_STATE, False, name) if name else None
    if event:
        _k32.SetEvent(event)
        _k32.CloseHandle(event)


class TrayServer:
    """The first tandem's side of it."""

    def __init__(self, name: str = _NAME) -> None:
        self._name = name
        self._on_request: Callable[[str], None] = lambda _request: None
        self._thread: threading.Thread | None = None
        self._events: list[int] = []  # the private "stop" first, then one for each request

    def claim(self) -> bool:
        """Become the one in the tray. False if there is one already. Requests that come in
        before serve() are kept."""
        for name in (None, *(f"Local\\{self._name}-{r}" for r in _REQUESTS)):
            ctypes.set_last_error(0)
            self._events.append(_k32.CreateEventW(None, False, False, name) or 0)
            error = ctypes.get_last_error()
            if error in (_ERROR_ALREADY_EXISTS, _ERROR_ACCESS_DENIED):
                self._release()
                return False
            if error:
                log.warning("a second start may not find this one (error %d)", error)
        return True

    def serve(self, on_request: Callable[[str], None]) -> None:
        """Answer second starts from now on, on a thread of its own."""
        if self._thread is None and self._events and all(self._events):
            self._on_request = on_request
            self._thread = threading.Thread(target=self._wait, name="tandem-tray-server",
                                            daemon=True)
            self._thread.start()

    def close(self) -> None:
        """From here on a new start finds nobody."""
        if self._thread is not None:
            _k32.SetEvent(self._events[0])
            self._thread.join(timeout=3.0)
            self._thread = None
        self._release()

    def _release(self) -> None:
        for event in self._events:
            if event:
                _k32.CloseHandle(event)
        self._events = []

    def _wait(self) -> None:
        events = (wintypes.HANDLE * len(self._events))(*self._events)
        while 0 < (n := _k32.WaitForMultipleObjects(len(events), events, False, _INFINITE)) \
                < len(events):
            try:
                self._on_request(_REQUESTS[n - 1])
            except Exception:
                log.exception("a second start's request failed")
