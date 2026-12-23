"""What macOS asks of a running app: to quit (Cmd+Q, log out, shut down) and to open again.

Qt answers a quit with "the user cancelled", which calls off a log out, and does nothing on
opening again. It asks a delegate that was there before QApplication first: this one.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from typing import Any

import AppKit
import objc


class TandemAppDelegate(AppKit.NSObject,  # type: ignore[call-arg,misc,unused-ignore]
                        protocols=[objc.protocolNamed("NSApplicationDelegate")]):
    # Set by the app once it exists. ``on_quit`` answers True if it may end at once; else it
    # calls ``reply`` when it is ready.
    on_quit: Callable[[], bool] | None = None
    on_reopen: Callable[[], None] | None = None

    def applicationShouldTerminate_(self, sender: Any) -> int:
        if self.on_quit is None or self.on_quit():
            return int(AppKit.NSTerminateNow)
        return int(AppKit.NSTerminateLater)

    def applicationShouldHandleReopen_hasVisibleWindows_(self, sender: Any,
                                                         visible: bool) -> bool:
        if self.on_reopen is not None:
            self.on_reopen()
        return True

    def applicationWillTerminate_(self, notification: Any) -> None:
        # AppKit now calls C's exit(), which crashes now and then under a running Python.
        # Everything is shut down by now, so leave here.
        logging.shutdown()
        os._exit(0)


_delegate: Any = None  # NSApplication doesn't keep its delegate alive


def install() -> Any:
    """Call it before QApplication."""
    global _delegate
    _delegate = TandemAppDelegate.alloc().init()
    AppKit.NSApplication.sharedApplication().setDelegate_(_delegate)
    return _delegate


def reply() -> None:
    """The quit that was put off may go ahead. The process ends here."""
    AppKit.NSApplication.sharedApplication().replyToApplicationShouldTerminate_(True)
