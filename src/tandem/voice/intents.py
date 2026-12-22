"""Instant local handling of short spoken control phrases; everything else is a TASK.

Only whole utterances match (after dropping polite filler like "please" / "now"), never a
phrase merely contained in a longer sentence: "stop the timer in Clock" is a TASK.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum


class IntentKind(StrEnum):
    STOP = "stop"
    PAUSE = "pause"
    RESUME = "resume"
    APPROVE = "approve"
    DECLINE = "decline"
    MUTE = "mute"
    TASK = "task"


@dataclass(frozen=True)
class Intent:
    kind: IntentKind
    text: str  # the original (stripped) transcript


_PHRASES: dict[IntentKind, tuple[str, ...]] = {
    IntentKind.MUTE: ("stop listening", "go to sleep", "mute", "mute yourself"),
    IntentKind.STOP: (
        "stop", "stop it", "stop that", "stop everything", "stop doing that",
        "stop right there", "cancel that", "abort", "abort it", "abort that", "halt",
    ),
    IntentKind.PAUSE: (
        "wait", "wait a second", "wait a sec", "wait a moment", "wait up", "hold on",
        "hold on a second", "hold on a sec", "hold up", "hang on", "pause", "pause it",
        "pause that", "one second", "one sec",
    ),
    IntentKind.RESUME: ("go on", "continue", "resume", "carry on", "keep going"),
    IntentKind.APPROVE: (
        "yes", "yeah", "yep", "yup", "sure", "okay go", "ok go", "okay do it", "ok do it",
        "go ahead", "do it", "send it", "approve", "approved", "yes do it", "yes go ahead",
        "sounds good", "confirm", "proceed", "yes go",
    ),
    IntentKind.DECLINE: (
        "no", "nope", "nah", "dont", "dont do it", "dont do that", "do not", "do not do that",
        "cancel", "never mind", "nevermind", "no dont", "no dont do it",
    ),
}

_LOOKUP: dict[str, IntentKind] = {p: k for k, ps in _PHRASES.items() for p in ps}

_LEADING_FILLER = re.compile(r"^(?:(?:hey|ok|okay)\s+)?(?:tandem\s+|please\s+)+")
_TRAILING_FILLER = re.compile(r"(?:\s+(?:please|now|thanks|thank you|tandem|right now|there))+$")


def _normalize(text: str) -> str:
    t = text.lower().replace("\u2019", "'")
    t = t.replace("'", "")
    t = re.sub(r"[^a-z0-9\s]", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    t = _LEADING_FILLER.sub("", t)
    t = _TRAILING_FILLER.sub("", t)
    return t.strip()


# Words people put around "stop" / "wait" without changing what they mean.
_AROUND_HALT = frozenset({
    "ok", "okay", "no", "nope", "hey", "claude", "tandem", "please", "now", "oh", "uh",
    "um", "just", "thanks",
})
_REVIEW_APPROVALS = frozenset({"yes", "go ahead", "yes go ahead", "approve", "confirm"})


def _halt_kind(normalized: str) -> IntentKind | None:
    """STOP, PAUSE or MUTE despite filler: "okay, stop", "no, stop!", "stop, Claude"."""
    words = [w for w in normalized.split() if w not in _AROUND_HALT]
    if words and all(w == "stop" for w in words):
        return IntentKind.STOP
    kind = _LOOKUP.get(" ".join(words))
    return kind if kind in (IntentKind.STOP, IntentKind.PAUSE, IntentKind.MUTE) else None


def is_review_approval(text: str) -> bool:
    """Whether ``text`` may approve a review card (stricter than a casual yes)."""
    return _normalize(text) in _REVIEW_APPROVALS


_REFUSALS = frozenset({"stop", "no", "nope", "dont", "not", "never", "wait", "cancel", "abort",
                       "halt", "hang", "hold", "wrong", "cant", "shouldnt",
                       "isnt", "doesnt", "wont"})


def is_refusal(text: str) -> bool:
    """Whether ``text``, said while a review card is up, sounds like "not that": "no no no",
    "wait wait", "don't buy it". Wrong now and then, but a step that doesn't run does no harm."""
    words = re.findall(r"[a-z]+", text.lower().replace("\u2019", "").replace("'", ""))
    return not _REFUSALS.isdisjoint(words)


def classify(text: str) -> Intent:
    stripped = text.strip()
    normalized = _normalize(stripped)
    kind = _LOOKUP.get(normalized) or _halt_kind(normalized)
    return Intent(kind or IntentKind.TASK, stripped)
