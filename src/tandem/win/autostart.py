"""Starting tandem when the person logs in to Windows.

An entry under their own Run key, so it needs no administrator and shows up in Task Manager
under "Startup apps". Only for the installed app (.msi): that is the one with a tandem.exe
that stays in the same place when it is updated. Removing tandem removes the entry
(launcher.cs, --forget-login).
"""

from __future__ import annotations

import logging
import sys
import winreg
from pathlib import Path

log = logging.getLogger(__name__)

RUN = r"Software\Microsoft\Windows\CurrentVersion\Run"
# Where Task Manager and Windows Settings note that someone switched an entry off.
SWITCHED = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"
NAME = "tandem-app"
ARG = "--at-login"


def installed_exe() -> Path | None:
    """tandem.exe, if this is the installed app: <folder>/runtime/pythonw.exe runs it."""
    home = Path(sys.executable).parent.parent
    exe = home / "tandem.exe"
    return exe if exe.is_file() and (home / "files.txt").is_file() else None


def available() -> bool:
    return installed_exe() is not None


def _read(key: str) -> object:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
            return winreg.QueryValueEx(k, NAME)[0]
    except OSError:
        return None


def _forget(key: str) -> None:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key, 0, winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, NAME)
    except FileNotFoundError:
        pass


def enabled() -> bool:
    if not _read(RUN):
        return False
    switched = _read(SWITCHED)  # an odd first byte: off
    return not (isinstance(switched, bytes) and switched[:1] and switched[0] & 1)


def set_enabled(on: bool) -> bool:
    """Returns whether it worked."""
    exe = installed_exe()
    try:
        if not on:
            _forget(RUN)
        elif exe is None:
            return False
        else:
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN) as k:
                winreg.SetValueEx(k, NAME, 0, winreg.REG_SZ, f'"{exe}" {ARG}')
        _forget(SWITCHED)  # what they choose here counts from now on
    except OSError:
        log.warning("couldn't change whether tandem starts at login", exc_info=True)
        return False
    return True
