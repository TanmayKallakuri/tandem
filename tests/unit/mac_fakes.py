"""Loads a `tandem.mac` module on any computer, with stand-ins for Apple's frameworks."""

from __future__ import annotations

import importlib
import sys
from types import ModuleType
from typing import Any

FRAMEWORKS = ("objc", "Foundation", "AppKit", "Quartz", "ApplicationServices", "HIServices",
              "CoreFoundation", "ScreenCaptureKit", "CoreMedia", "AVFoundation", "Security",
              "ServiceManagement")


def load(monkeypatch: Any, name: str, **frameworks: Any) -> ModuleType:
    """``load(monkeypatch, "inputs", Quartz=fake)``: a fresh `tandem.mac.inputs` that sees
    ``fake`` as Quartz. Frameworks that aren't given can't be imported, so that a test notices
    when the module needs one."""
    for framework in FRAMEWORKS:
        monkeypatch.setitem(sys.modules, framework, frameworks.pop(framework, None))
    assert not frameworks, f"unknown frameworks: {sorted(frameworks)}"
    for loaded in [m for m in sys.modules if m.startswith("tandem.mac.")]:
        monkeypatch.delitem(sys.modules, loaded)
    return importlib.import_module(f"tandem.mac.{name}")
