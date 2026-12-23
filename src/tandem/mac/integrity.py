"""Whether macOS itself is asking the person something, or the screen is locked.

While a password, Touch ID or login prompt is up, tandem's input is not for it: Claude waits.
The rest is what Windows has and a Mac doesn't: programs that run with more rights than
tandem and take no input from it, and starting again as administrator.
"""

from __future__ import annotations

import objc
from AppKit import NSRunningApplication, NSWorkspace
from Quartz import (
    CGSessionCopyCurrentDictionary,
    CGWindowListCopyWindowInfo,
    kCGNullWindowID,
    kCGWindowAlpha,
    kCGWindowListOptionOnScreenOnly,
    kCGWindowOwnerName,
    kCGWindowOwnerPID,
)

RID_MEDIUM = 0x2000
RID_HIGH = 0x3000

LOGIN_WINDOW = "com.apple.loginwindow"
# What asks for a password, and what asks for Touch ID.
PROMPTS = ("com.apple.SecurityAgent", "com.apple.LocalAuthentication.UIAgent")
PROMPT_NAMES = frozenset({"SecurityAgent", "coreautha"})


def secure_desktop_active() -> bool:
    """True while the screen is locked, or a security prompt or the login window is up."""
    with objc.autorelease_pool():
        session = CGSessionCopyCurrentDictionary()
        if session is None or session.get("CGSSessionScreenIsLocked"):
            return True
        front = NSWorkspace.sharedWorkspace().frontmostApplication()
        bundle = front.bundleIdentifier() if front is not None else None
        if bundle in PROMPTS:
            return True
        # macOS also names the login window when the app in front has quit and none took its
        # place. Then it has nothing on the screen, and there is nothing to wait for.
        return _prompt_on_screen({front.processIdentifier()} if bundle == LOGIN_WINDOW else set())


def _prompt_on_screen(prompts: set[int]) -> bool:
    """A prompt's window may be up without its program being the one in front."""
    prompts = prompts | {
        app.processIdentifier() for bundle in PROMPTS
        for app in NSRunningApplication.runningApplicationsWithBundleIdentifier_(bundle)}
    windows = CGWindowListCopyWindowInfo(kCGWindowListOptionOnScreenOnly, kCGNullWindowID)
    return any(w.get(kCGWindowAlpha, 1) > 0
               and (w.get(kCGWindowOwnerPID) in prompts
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
