"""What things are called on this computer, for everything people and Claude read."""

from __future__ import annotations

import sys

MAC = sys.platform == "darwin"


def pick[T](windows: T, mac: T) -> T:
    """The one that fits this computer."""
    return mac if MAC else windows


COMPUTER = pick("PC", "Mac")  # "on this PC"
SYSTEM = pick("Windows", "macOS")  # "Windows didn't let tandem..."
KEY_STORE = pick("Windows Credential Manager", "your Mac's Keychain")
TRAY = pick("tray", "menu bar")  # where tandem's icon is
FILES = pick("File Explorer", "Finder")
