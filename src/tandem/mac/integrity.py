"""Whether macOS itself is asking the person something, or the screen is locked.

While a password, Touch ID or login prompt is up, tandem's input is not for it: Claude waits.
The rest is what Windows has and a Mac doesn't: programs that run with more rights than
tandem and take no input from it, and starting again as administrator.
"""

from __future__ import annotations

from typing import Any

import objc
from AppKit import NSRunningApplication, NSWorkspace
from Quartz import (
    CGSessionCopyCurrentDictionary,
    CGWindowListCopyWindowInfo,
    kCGNullWindowID,
    kCGWindowAlpha,
    kCGWindowLayer,
    kCGWindowListOptionOnScreenOnly,
    kCGWindowOwnerName,
    kCGWindowOwnerPID,
)

RID_MEDIUM = 0x2000
RID_HIGH = 0x3000

LOGIN_WINDOW = "com.apple.loginwindow"
# Whether to shut down, restart or log out is asked this high up (kCGScreenSaverWindowLevel), and
# the lock screen is higher still.
ASKED_AT = 1000
# What asks for a password, and what asks for Touch ID.
PROMPTS = ("com.apple.SecurityAgent", "com.apple.LocalAuthentication.UIAgent")
PROMPT_NAMES = frozenset({"SecurityAgent", "coreautha"})


def secure_desktop_active() -> bool:
    """True while the screen is locked or somebody else's, or a security prompt or the login
    window is up."""
    with objc.autorelease_pool():
        session = CGSessionCopyCurrentDictionary()
        if session is None or session.get("CGSSessionScreenIsLocked"):
            return True
        if not session.get("kCGSSessionOnConsoleKey"):  # another user has switched to theirs
            return True
        front = NSWorkspace.sharedWorkspace().frontmostApplication()
        bundle = front.bundleIdentifier() if front is not None else None
        if bundle in PROMPTS:
            return True
        windows = CGWindowListCopyWindowInfo(kCGWindowListOptionOnScreenOnly, kCGNullWindowID)
        if bundle == LOGIN_WINDOW and not _nothing_of(front, windows):
            return True
        return _prompt_on_screen(windows)


def _nothing_of(login_window: Any, windows: Any) -> bool:
    """macOS also names the login window when the app in front has quit and none took its place.
    Then it has no window at all, not even one still fading in, and nobody is asked anything."""
    pid = login_window.processIdentifier()
    return bool(windows) and all(w.get(kCGWindowOwnerPID) != pid for w in windows)


def _prompt_on_screen(windows: Any) -> bool:
    """A prompt's window may be up without its program being the one in front. macOS 15 asks
    whether to shut down like that: Return would do it, whatever app is said to be in front."""
    login = {app.processIdentifier() for app in
             NSRunningApplication.runningApplicationsWithBundleIdentifier_(LOGIN_WINDOW)}
    prompts = {app.processIdentifier() for bundle in PROMPTS
               for app in NSRunningApplication.runningApplicationsWithBundleIdentifier_(bundle)}
    return any(w.get(kCGWindowAlpha, 1) > 0
               and (w.get(kCGWindowOwnerPID) in prompts
                    or (w.get(kCGWindowLayer, 0) >= ASKED_AT
                        and (w.get(kCGWindowOwnerPID) in login
                             or w.get(kCGWindowOwnerName) == "loginwindow"))
                    or w.get(kCGWindowOwnerName) in PROMPT_NAMES)
               for w in windows or ())


def own_integrity() -> int:
    return RID_MEDIUM


def is_above_us(pid: int) -> bool:
    """Never on a Mac: with Accessibility allowed, input reaches every program."""
    return False


def relaunch_as_admin(argv: list[str]) -> bool:
    """There is no such thing on a Mac."""
    return False
