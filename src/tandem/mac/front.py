"""Whose turn it is in front once Setup is out of the way."""

from __future__ import annotations

import AppKit


def give_way() -> None:
    """Put the app that was in front before tandem there again, with the keyboard. macOS leaves
    a menu bar app in front after its last window has gone, and Claude's keys would then go to
    tandem. Our floating windows can't be hidden, so they stay. Does nothing when another app
    is in front already (or without real windows: then tandem never is)."""
    app = AppKit.NSApplication.sharedApplication()
    if app.isActive():
        app.hide_(None)
