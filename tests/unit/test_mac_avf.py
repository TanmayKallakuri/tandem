"""The microphone permission without pyobjc's AVFoundation wrapper."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, ClassVar

import pytest

from .mac_fakes import load


class Device:
    status = 0
    asked: ClassVar[list[str]] = []

    @classmethod
    def authorizationStatusForMediaType_(cls, kind: str) -> int:
        return cls.status if kind == "soun" else -1

    @classmethod
    def requestAccessForMediaType_completionHandler_(cls, kind: str, done: Any) -> None:
        cls.asked.append(kind)
        done(1)


@pytest.fixture
def avf(monkeypatch: pytest.MonkeyPatch) -> Any:
    loaded: list[str] = []
    objc = SimpleNamespace(
        loadBundle=lambda name, _globals, scan_classes, bundle_path: loaded.append(bundle_path),
        registerMetaDataForSelector=lambda *_a: loaded.append("described"),
        lookUpClass=lambda name: {"AVCaptureDevice": Device}[name])
    module = load(monkeypatch, "avf", objc=objc)
    assert loaded == []  # importing it loads nothing
    module.loaded = loaded
    return module


def test_the_status_is_read_without_asking(avf: Any) -> None:
    Device.asked.clear()
    for status in (avf.NOT_ASKED, avf.RESTRICTED, avf.DENIED, avf.ALLOWED):
        Device.status = status
        assert avf.microphone() == status
    assert Device.asked == []
    assert avf.loaded == ["/System/Library/Frameworks/AVFoundation.framework", "described"]


def test_asking_hands_on_the_answer(avf: Any) -> None:
    Device.asked.clear()
    answers: list[bool] = []
    avf.ask_microphone(answers.append)
    avf.ask_microphone()
    assert answers == [True]
    assert Device.asked == ["soun", "soun"]
