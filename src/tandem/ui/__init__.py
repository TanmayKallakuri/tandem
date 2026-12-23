"""Everything tandem draws on screen.

Entry points:
    bridge.QtSurface     contracts.Surface: pill + one overlay per monitor, any-thread safe
    reviewer.QtReviewer  contracts.Reviewer: the review card's decisions
    composer.Composer    the task box that opens on the hotkey

All windows are excluded from screen capture, so Claude never sees its own UI (on a Mac the
screenshots leave the whole app out). Set TANDEM_UI_CAPTURABLE=1 only to take screenshots of
the UI itself.
"""
