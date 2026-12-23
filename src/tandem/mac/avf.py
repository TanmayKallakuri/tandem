"""The microphone permission, asked of AVFoundation itself: pyobjc's wrapper for it needs its
CoreMedia module, which macOS can't load (its library search path is missing)."""

from __future__ import annotations

from collections.abc import Callable
from functools import lru_cache
from typing import Any

import objc

NOT_ASKED, RESTRICTED, DENIED, ALLOWED = range(4)  # AVAuthorizationStatus
_AUDIO = "soun"  # AVMediaTypeAudio
_kept: list[Callable[[bool], None]] = []  # let go of, an answer crashes the process as it quits


@lru_cache(maxsize=1)
def _capture_device() -> Any:
    objc.loadBundle("AVFoundation", {}, scan_classes=False,
                    bundle_path="/System/Library/Frameworks/AVFoundation.framework")
    # void (^)(BOOL granted), as pyobjc's own wrapper describes it
    objc.registerMetaDataForSelector(
        b"AVCaptureDevice", b"requestAccessForMediaType:completionHandler:",
        {"arguments": {3: {"callable": {
            "retval": {"type": b"v"},
            "arguments": {0: {"type": b"^v"}, 1: {"type": b"Z"}}}}}})
    return objc.lookUpClass("AVCaptureDevice")


def microphone() -> int:
    """NOT_ASKED, RESTRICTED, DENIED or ALLOWED. Never asks."""
    return int(_capture_device().authorizationStatusForMediaType_(_AUDIO))


def ask_microphone(answered: Callable[[bool], None] = lambda allowed: None) -> None:
    """macOS asks the person, once ever; ``answered`` is called on a thread of its own."""
    def done(allowed: bool) -> None:
        answered(bool(allowed))

    _kept.append(done)
    _capture_device().requestAccessForMediaType_completionHandler_(_AUDIO, done)
