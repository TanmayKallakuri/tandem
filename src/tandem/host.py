"""The parts that work differently on Windows and on a Mac, under one name for each.

Everything outside `win/`, `mac/` and the Windows modules listed below gets them from here.
Both sides of the `if` offer the same names with the same behaviour.
"""

from __future__ import annotations

import sys

if sys.platform == "darwin":
    from .mac import autostart, clipboard, credentials, integrity, native, windows
    from .mac.credentials import load_api_key
    from .mac.cursor import SystemCursorHider, reset_system_cursors
    from .mac.inputs import PASTE_MIN_CHARS, parse_combo
    from .mac.inputs import MacInputDriver as RealInputDriver
    from .mac.inspect import AxInspector as ScreenInspector
    from .mac.native import prepare_process
    from .mac.screen import MacScreen as Screen
    from .mac.single import (
        HELLO,
        QUIT,
        SETUP,
        TrayServer,
        ask_running,
        say_ready,
    )
    from .mac.watchdog import InputWatchdog, hotkey_free
else:
    from .capture import MssScreen as Screen
    from .inputs import PASTE_MIN_CHARS, parse_combo
    from .inputs import WinInputDriver as RealInputDriver
    from .inspect import UiaInspector as ScreenInspector
    from .ui import native
    from .watchdog import InputWatchdog, hotkey_free
    from .win import autostart, clipboard, credentials, integrity, windows
    from .win.credentials import load_api_key
    from .win.cursor import SystemCursorHider, reset_system_cursors
    from .win.dpi import make_dpi_aware as prepare_process
    from .win.single import (
        HELLO,
        QUIT,
        SETUP,
        TrayServer,
        ask_running,
        say_ready,
    )

__all__ = [
    "HELLO",
    "PASTE_MIN_CHARS",
    "QUIT",
    "SETUP",
    "InputWatchdog",
    "RealInputDriver",
    "Screen",
    "ScreenInspector",
    "SystemCursorHider",
    "TrayServer",
    "ask_running",
    "autostart",
    "clipboard",
    "credentials",
    "hotkey_free",
    "integrity",
    "load_api_key",
    "native",
    "parse_combo",
    "prepare_process",
    "reset_system_cursors",
    "say_ready",
    "windows",
]
