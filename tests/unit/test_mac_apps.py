"""What an app is called for the Guardian's rules, whatever its folder looks like."""

from __future__ import annotations

from typing import Any

import pytest

from .mac_fakes import load


class Framework:
    """Any name in it, for a module that is only asked about names here."""

    def __getattr__(self, name: str) -> str:
        return name


@pytest.fixture
def apps(monkeypatch: pytest.MonkeyPatch) -> Any:
    return load(monkeypatch, "apps", AppKit=Framework(), Foundation=Framework(), objc=Framework())


@pytest.mark.parametrize(("path", "process"), [
    ("/Applications/Google Chrome.app", "google chrome"),
    ("/System/Applications/Mail.app/", "mail"),
    ("/System/Library/Frameworks/Security.framework/Versions/A/MachServices/SecurityAgent.bundle",
     "securityagent"),
    ("/System/Library/Frameworks/LocalAuthentication.framework/Support/coreautha.bundle",
     "coreautha"),
    ("/usr/local/bin/python3.13", "python3.13"),
    ("/Applications/\u200eWhatsApp.app", "whatsapp"),
])
def test_process_of(apps: Any, path: str, process: str) -> None:
    assert apps.process_of(path) == process
