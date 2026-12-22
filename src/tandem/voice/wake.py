"""Recognising the wake phrase at the start of a transcript."""

from __future__ import annotations

import re

# "Hey Claude" as Whisper tends to hear it: a greeting then the name or a near-miss.
# Near-misses ("cloud", "clod") need a greeting, and after "okay" a pause as well ("okay,
# cloud storage is full" is not a request). Without a greeting the exact name must be
# followed by a pause or stand alone, so "Claude Code is open" isn't one either.
_PAUSE_AFTER = r"(?=\s*[,.:;!?\u2014\u2013]|\s+-|\W*$)"
_NEAR = r"(?:claude|claud|klaud|cloud|clod|clawed|claudia|clyde)"
_WAKE = re.compile(
    r"^\W*(?:(?:hey|hi|hay|hei)\W+" + _NEAR + r"\b"
    r"|(?:okay|ok|yo)\W+(?:(?:claude|claud|klaud)\b|" + _NEAR + _PAUSE_AFTER + r")"
    r"|claude" + _PAUSE_AFTER + r")[\s,.:;!?\u2014\u2013-]*",
    re.IGNORECASE,
)


def strip_wake(text: str) -> tuple[bool, str]:
    """(said the wake phrase, the rest of the sentence)."""
    m = _WAKE.match(text)
    if not m:
        return False, text.strip()
    return True, text[m.end():].strip()
