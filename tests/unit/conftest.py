"""Unit tests never see the real settings, logs or Claude Code folders of whoever runs them."""

import os
import sys
from types import ModuleType

import pytest

from .mac_fakes import FRAMEWORKS

if sys.platform == "darwin":
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    # These are about parts that only exist on Windows (its input, clipboard, registry, events)
    # and the Guardian's rules for it.
    collect_ignore = [
        "test_autostart.py",
        "test_clipboard.py",
        "test_guardian.py",
        "test_inputs.py",
        "test_inspect.py",
        "test_single.py",
        "test_watchdog.py",
        "test_windows.py",
    ]


@pytest.fixture(autouse=True)
def _own_folders(tmp_path_factory, monkeypatch):
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("APPDATA", str(home / "roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(home / "local"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / "claude"))
    # A Mac's folders are below the home folder, on Windows whatever still looks there.
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))


@pytest.fixture(autouse=True)
def _real_mac_parts():
    """`mac_fakes.load` works on `sys.modules`, but `from . import keys` looks at the package
    first: there it would find the real one, or the one of an earlier test. On a Mac, what was
    loaded with stand-ins doesn't outlive its test either."""
    prefix = "tandem.mac."
    before = {n: m for n, m in sys.modules.items() if n.startswith(prefix)}
    _forget_parts()
    yield
    if all(sys.modules.get(f, True) for f in FRAMEWORKS):
        return  # no stand-ins were used
    for name in [n for n in sys.modules if n.startswith(prefix)]:
        del sys.modules[name]
    sys.modules.update(before)
    _forget_parts()


def _forget_parts():
    """Leaves only `sys.modules` to say what the modules of `tandem.mac` are."""
    package = sys.modules.get("tandem.mac")
    for name, value in list(vars(package).items()) if package is not None else []:
        if isinstance(value, ModuleType) and value.__name__ == f"tandem.mac.{name}":
            delattr(package, name)


@pytest.fixture(autouse=sys.platform == "darwin")
def _allowed(monkeypatch):
    """What this Mac lets the tests' Python do doesn't matter to them."""
    permissions = sys.modules.get("tandem.mac.permissions")
    if permissions is not None:
        monkeypatch.setattr(permissions, "granted", lambda _permission: True)
