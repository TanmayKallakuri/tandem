"""App-level glue that the pieces don't know about each other:

* ``SpokenReviewer``: in voice mode a review card is also read aloud, and can be answered
  by voice ("go" / "stop").
* ``route_utterance``: what a spoken sentence means right now (control word, an answer to
  a pending review, a new task, or extra guidance for the running one).
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .contracts import Review, ReviewDecision, Reviewer, Verdict
from .voice.intents import IntentKind, classify, is_review_approval
from .voice.wake import strip_wake

log = logging.getLogger(__name__)


class SpokenReviewer:
    """Reviewer proxy that also speaks the card when a voice session is active."""

    def __init__(self, inner: Reviewer, speak: Callable[[str], None],
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._inner = inner
        self._speak = speak
        self._clock = clock
        # When the latest answerable review went up, so words spoken before it can't
        # answer it.
        self.review_started_at: float | None = None
        self.review_verdict: Verdict | None = None

    async def ask(self, review: Review, step: str, *, countdown_s: float) -> ReviewDecision:
        # Never put control words ("stop", "go ahead", "no", "yes") in what tandem says:
        # the microphone can hear the speakers, and an echoed "stop" must not cancel.
        if review.verdict in (Verdict.REVIEW, Verdict.APPROVE, Verdict.HANDOFF):
            self.review_started_at = self._clock()
            self.review_verdict = review.verdict
        if review.verdict is Verdict.REVIEW:
            self._speak(f"{review.reason}. Continuing in a moment.")
        elif review.verdict is Verdict.APPROVE:
            self._speak(f"{review.reason}. Waiting for your okay.")
        elif review.verdict is Verdict.HANDOFF:
            self._speak(f"Your turn: {review.reason}")
        return await self._inner.ask(review, step, countdown_s=countdown_s)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


@dataclass(frozen=True)
class Route:
    """What to do with an utterance. ``kind`` is one of: stop, pause, resume, approve,
    decline, mute, steer, task, ignore."""

    kind: str
    text: str = ""


# Whisper's well-known inventions on music, video audio and room noise. Dropped unless
# they follow the wake phrase (nobody needs tandem for "thank you").
_PHANTOMS = frozenset({
    "thank you", "thank you very much", "thanks", "thanks for watching",
    "thank you for watching", "good morning", "good night", "bye", "bye bye", "you",
    "so", "okay", "oh", "uh", "um", "hmm", "music", "please subscribe",
    "see you next time", "i'll see you next time",
})


def is_phantom(text: str) -> bool:
    t = re.sub(r"[^a-z' ]+", " ", text.lower()).strip()
    t = re.sub(r"\s+", " ", t)
    return not t or t in _PHANTOMS


def route_utterance(text: str, *, running: bool, paused: bool, review_pending: bool,
                    awake: bool = True) -> Route:
    """``awake``: no wake word needed right now (wake word off, or within the follow-up
    window after tandem spoke or after "Hey Claude" on its own)."""
    woke, rest = strip_wake(text)
    if woke and (not rest or is_phantom(rest)):
        return Route("wake")
    if not woke and is_phantom(text):
        return Route("ignore")
    if woke:
        text = rest
    intent = classify(text)
    k = intent.kind
    if k is IntentKind.STOP:
        return Route("stop") if running else Route("ignore")
    if k is IntentKind.MUTE:
        return Route("mute")
    if k is IntentKind.APPROVE:
        # A card may be a payment or a delete: only the unmistakable words approve it.
        # While taken over, a casual "yeah" never hands control back (that's "continue").
        if review_pending and is_review_approval(text):
            return Route("approve")
        return Route("ignore")
    if k is IntentKind.DECLINE:
        if review_pending:
            return Route("decline")
        return Route("stop") if running else Route("ignore")
    if k is IntentKind.PAUSE:
        return Route("pause") if running and not paused else Route("ignore")
    if k is IntentKind.RESUME:
        return Route("resume") if paused else Route("ignore")
    # a real request: only when addressed (or in the follow-up window)
    if not (woke or awake):
        return Route("ignore")
    return Route("steer", intent.text) if running else Route("task", intent.text)
