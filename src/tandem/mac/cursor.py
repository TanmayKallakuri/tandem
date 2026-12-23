"""Hide the real mouse pointer while Claude drives, and always give it back.

The Mac's twin of `win/cursor.py`: see there for why. macOS counts, for each program, how often
it has hidden the pointer. The count ends with the program, so a crash can't leave anyone
without a pointer and there is nothing to repair at the next start.

Only the app in front may hide the pointer, and tandem hardly ever is. The window server lifts
that for a program that sets ``SetsCursorInBackground``, which Apple has never documented. If a
macOS doesn't have it any more, ``supported`` is False, ``hide()`` does nothing and says so, and
the app moves the visible pointer instead.

macOS brings the pointer back whenever another app comes to the front (seen on macOS 26), so
while it is hidden a thread looks out for that and hides it again.

Limit: over the Dock macOS may show the pointer all the same.
"""

from __future__ import annotations

import atexit
import ctypes
import logging
import threading
from functools import cached_property

import objc
from AppKit import NSWorkspace
from Quartz import CGCursorIsVisible, CGDisplayHideCursor, CGDisplayShowCursor, CGMainDisplayID

log = logging.getLogger(__name__)

_FOUNDATION = "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
# The same two functions under their old and their present names.
_WINDOW_SERVERS = (
    ("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics", "CGS"),
    ("/System/Library/PrivateFrameworks/SkyLight.framework/SkyLight", "SLS"),
)
_UTF8 = 0x08000100  # kCFStringEncodingUTF8
_LOOK_S = 0.15  # how often to look whether macOS brought the pointer back
_SETTLE_LOOKS = 6  # an app that comes to the front may do it a moment later


def reset_system_cursors() -> bool:
    """Nothing to undo on a Mac: what a crashed tandem had hidden is back already."""
    return True


def _set_in_background() -> bool:
    """Ask the window server to let this program hide the pointer without being in front."""
    cf = ctypes.CDLL(_FOUNDATION)
    cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
    cf.CFStringCreateWithCString.restype = ctypes.c_void_p
    cf.CFRelease.argtypes = [ctypes.c_void_p]
    cf.CFRelease.restype = None
    yes = ctypes.c_void_p.in_dll(cf, "kCFBooleanTrue")
    for library, prefix in _WINDOW_SERVERS:
        try:
            server = ctypes.CDLL(library)
            connection = getattr(server, f"{prefix}MainConnectionID")
            set_property = getattr(server, f"{prefix}SetConnectionProperty")
        except (OSError, AttributeError):
            continue
        connection.argtypes = []
        connection.restype = ctypes.c_int
        set_property.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p]
        set_property.restype = ctypes.c_int
        name = cf.CFStringCreateWithCString(None, b"SetsCursorInBackground", _UTF8)
        try:
            ours = connection()
            if ours and set_property(ours, ours, name, yes) == 0:
                return True
        finally:
            cf.CFRelease(name)
    return False


def _front_app() -> int:
    with objc.autorelease_pool():
        app = NSWorkspace.sharedWorkspace().frontmostApplication()
        return int(app.processIdentifier()) if app is not None else 0


class SystemCursorHider:
    """Hides and restores the pointer. All methods: any thread, idempotent."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hidden = False
        self._atexit = False
        self._back = threading.Event()  # ends the thread that keeps it hidden

    @cached_property
    def supported(self) -> bool:
        """Whether this macOS lets tandem hide the pointer while another app is in front."""
        try:
            if _set_in_background():
                return True
        except (OSError, AttributeError, ValueError):
            log.debug("couldn't ask the window server", exc_info=True)
        log.info("this macOS doesn't let tandem hide the pointer")
        return False

    @property
    def hidden(self) -> bool:
        with self._lock:
            return self._hidden

    def hide(self) -> bool:
        """True when the pointer is hidden."""
        with self._lock:
            if self._hidden:
                return True
            if not self.supported:
                return False
            if not self._atexit:
                atexit.register(self.restore)
                self._atexit = True
            if error := CGDisplayHideCursor(CGMainDisplayID()):
                log.warning("the pointer could not be hidden: error %d", error)
                return False
            self._hidden = True
            self._back = threading.Event()
            threading.Thread(target=self._keep_hidden, args=(self._back,),
                             name="tandem-pointer-hidden", daemon=True).start()
            return True

    def _keep_hidden(self, back: threading.Event) -> None:
        front, looks = _front_app(), 0
        while not back.wait(_LOOK_S):
            now = _front_app()
            if now != front:
                front, looks = now, _SETTLE_LOOKS
            if looks or CGCursorIsVisible():
                looks = max(0, looks - 1)
                with self._lock:
                    if back.is_set():
                        return
                    # In a pair, so that one restore() is enough however often this happens.
                    CGDisplayShowCursor(CGMainDisplayID())
                    CGDisplayHideCursor(CGMainDisplayID())

    def restore(self) -> bool:
        """Bring the pointer back. True when nothing is left hidden."""
        with self._lock:
            if not self._hidden:
                return True
            if error := CGDisplayShowCursor(CGMainDisplayID()):
                log.warning("the pointer could not be shown again: error %d", error)
                return False
            self._hidden = False
            self._back.set()
            return True
