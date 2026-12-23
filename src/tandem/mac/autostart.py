"""Starting tandem when the person logs in to their Mac.

macOS keeps the list (System Settings > General > Login Items) and starts the app itself. Only
for tandem.app in a place that lasts: not on the disk image it came on, nor in the temporary
copy macOS runs an app from until someone has moved it out of Downloads.
"""

from __future__ import annotations

import ctypes
import logging
import os
import pwd
import time

from Foundation import NSBundle
from ServiceManagement import (
    SMAppService,
    SMAppServiceStatusEnabled,
    SMAppServiceStatusRequiresApproval,
)

log = logging.getLogger(__name__)

BUNDLE = "app.tandem.desktop"
# macOS starts login items as the desktop comes up, which takes a slow Mac a while.
AT_LOGIN_S = 180.0


def available() -> bool:
    bundle = NSBundle.mainBundle()
    path = str(bundle.bundlePath() or "")
    if bundle.bundleIdentifier() != BUNDLE or not path.endswith(".app"):
        return False
    return "/AppTranslocation/" not in path and not _read_only(path)


def _read_only(path: str) -> bool:
    try:
        return bool(os.statvfs(path).f_flag & os.ST_RDONLY)  # type: ignore[attr-defined,unused-ignore]
    except OSError:
        return True


def enabled() -> bool:
    if not available():
        return False
    return bool(SMAppService.mainAppService().status() == SMAppServiceStatusEnabled)


def set_enabled(on: bool) -> bool:
    """Returns whether it worked."""
    if not available():
        return not on
    service = SMAppService.mainAppService()
    if on:
        _, error = service.registerAndReturnError_(None)
        if service.status() == SMAppServiceStatusRequiresApproval:
            # They switched it off in System Settings, and only there can it go on again.
            SMAppService.openSystemSettingsLoginItems()
    else:
        _, error = service.unregisterAndReturnError_(None)
    if enabled() == on:
        return True
    log.warning("couldn't change whether tandem starts at login: %s", error)
    return False


# ------------------------------------------------------------------ was it a login?


class _Utmpx(ctypes.Structure):
    """The start of struct utmpx, <utmpx.h>: one line of `who`."""

    _fields_ = [
        ("user", ctypes.c_char * 256),
        ("id", ctypes.c_char * 4),
        ("line", ctypes.c_char * 32),
        ("pid", ctypes.c_int),
        ("type", ctypes.c_short),
        ("seconds", ctypes.c_int64),
    ]


_USER_PROCESS = 7


def _logged_in_at() -> float | None:
    """When this person logged in at the Mac's own screen (time.time())."""
    user = pwd.getpwuid(os.getuid()).pw_name.encode()  # type: ignore[attr-defined,unused-ignore]
    libc = ctypes.CDLL(None)
    libc.getutxent.argtypes = []
    libc.getutxent.restype = ctypes.POINTER(_Utmpx)
    libc.setutxent()
    latest = None
    try:
        while entry := libc.getutxent():
            who = entry.contents
            if (who.type, who.line, who.user) == (_USER_PROCESS, b"console", user):
                latest = max(latest or 0.0, float(who.seconds))
    finally:
        libc.endutxent()
    return latest


def launched_at_login() -> bool:
    """Whether macOS started tandem because the person logged in, rather than they themselves.

    A login item gets no argument that says so, and the event that does only arrives once the
    app's loop runs, too late to decide what to show. But when tandem is a login item and the
    login was just now, then that is why it runs.
    """
    try:
        at = _logged_in_at()
        return at is not None and 0 <= time.time() - at < AT_LOGIN_S and enabled()
    except (OSError, AttributeError, KeyError):
        log.debug("couldn't tell when the login was", exc_info=True)
        return False
