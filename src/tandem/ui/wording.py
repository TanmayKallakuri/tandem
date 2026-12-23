"""Every user-facing string the pill and review card show, as pure functions.

Kept free of Qt so the state -> text mapping is unit-tested on its own.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Literal

from tandem.contracts import Review, SessionState, Verdict
from tandem.names import MAC

Owner = Literal["claude", "you", "nobody"]
Tone = Literal["claude", "you", "neutral", "danger"]

TITLES: dict[SessionState, str] = {
    SessionState.IDLE: "Ready",
    SessionState.THINKING: "Thinking",
    SessionState.ACTING: "Working",
    SessionState.REVIEWING: "Check this step",
    SessionState.PAUSED: "You have control",
    SessionState.WAITING: "Your turn",
    SessionState.LISTENING: "Listening",
    SessionState.DONE: "Done",
    SessionState.STOPPED: "Stopped",
    SessionState.ERROR: "Something went wrong",
}

# Shown when a state is entered without its own text.
DEFAULT_DETAIL: dict[SessionState, str] = {
    SessionState.THINKING: "Looking at your screen",
    SessionState.PAUSED: "Claude waits until you resume.",
    SessionState.WAITING: "Claude is waiting for you.",
    SessionState.LISTENING: "Say what you'd like done.",
    SessionState.STOPPED: "Claude won't touch anything else.",
    SessionState.ERROR: "Claude hit a problem and stopped.",
}

_CLAUDE_STATES = frozenset({SessionState.THINKING, SessionState.ACTING, SessionState.REVIEWING,
                            SessionState.LISTENING})
_YOUR_STATES = frozenset({SessionState.PAUSED, SessionState.WAITING})
_ENDED = frozenset({SessionState.IDLE, SessionState.DONE, SessionState.STOPPED,
                    SessionState.ERROR})


def owner_of(state: SessionState) -> Owner:
    """Who holds the controls right now: the heart of the tandem mark."""
    if state in _CLAUDE_STATES:
        return "claude"
    if state in _YOUR_STATES:
        return "you"
    return "nobody"


def tone_of(state: SessionState) -> Tone:
    if state is SessionState.ERROR:
        return "danger"
    owner = owner_of(state)
    if owner == "claude":
        return "claude"
    if owner == "you":
        return "you"
    return "neutral"


def baton(state: SessionState, verdict: Verdict | None = None) -> tuple[float, float]:
    """How filled (0..1) each dot of the tandem mark is: (Claude, you). A filled dot holds
    the controls. A review card that waits for you hands the baton over."""
    if verdict in (Verdict.APPROVE, Verdict.HANDOFF):
        return (0.0, 1.0)
    if state is SessionState.DONE:
        return (1.0, 1.0)
    if state is SessionState.IDLE:
        return (0.0, 0.0)
    return (1.0, 0.0) if owner_of(state) == "claude" else (0.0, 1.0)


def is_terminal(state: SessionState) -> bool:
    return state in (SessionState.DONE, SessionState.STOPPED, SessionState.ERROR)


def last_line(text: str) -> str:
    """The latest non-empty line of ``text`` with whitespace collapsed."""
    for line in reversed(text.splitlines()):
        line = re.sub(r"\s+", " ", line).strip()
        if line:
            return line
    return ""


def next_detail(prev: SessionState, new: SessionState, text: str, current: str) -> str:
    """The pill's second line after ``set_state(new, text)``.

    Explicit text always wins. Entering a state that has something better to say than the
    last narration (paused, stopped...) shows that instead. Starting a fresh task clears
    the previous task's narration.
    """
    if text.strip():
        return last_line(text)
    if new is prev:
        return current
    if new is SessionState.THINKING:
        return DEFAULT_DETAIL[new] if prev in _ENDED else current
    if new in DEFAULT_DETAIL:
        return DEFAULT_DETAIL[new]
    if new is SessionState.ACTING and prev in _ENDED:
        return ""
    return current


def shows_step(state: SessionState) -> bool:
    return state in (SessionState.ACTING, SessionState.REVIEWING)


@dataclass(frozen=True)
class StatusText:
    title: str
    detail: str
    step: str
    tone: Tone


def status_text(state: SessionState, *, detail: str, step: str) -> StatusText:
    return StatusText(
        title=TITLES[state],
        detail=detail,
        step=last_line(step) if shows_step(state) else "",
        tone=tone_of(state),
    )


# --------------------------------------------------------------------------- review card


@dataclass(frozen=True)
class ReviewCard:
    verdict: Verdict
    heading: str
    body: str
    step: str
    primary: str  # hands control (back) to Claude
    secondary: str  # keeps it with you
    waits: bool  # True: never proceeds without an answer
    waiting: str = "Waits for you"
    watched: bool = False  # touching the mouse or a key pauses Claude: nothing to click


def one_line(text: str) -> str:
    """All of ``text`` on one line. (Not its last line: a line break in a button's name
    must not hide what comes before it.)"""
    return re.sub(r"\s+", " ", text).strip()


# The two ways to work, in the setup window and the tray menu.
APPROVALS = {"ask": "Ask me first", "watch": "Go ahead, I\u2019m watching"}


def review_card(review: Review, step: str, *, hears: bool = False) -> ReviewCard:
    reason = one_line(review.reason)
    step_line = one_line(step)
    v = review.verdict
    if v is Verdict.HANDOFF:
        return ReviewCard(
            verdict=v,
            heading=f"Your turn: {reason}" if reason else "Your turn",
            body="Do this part yourself, then hand it back to Claude.",
            step=f"Paused before: {step_line}" if step_line else "",
            primary="Done \u2014 continue",
            secondary="Stop",
            waits=True,
        )
    if v is Verdict.APPROVE:
        return ReviewCard(
            verdict=v,
            heading="Claude needs your OK",
            body=reason or "This step needs your go-ahead.",
            step=f"Next: {step_line}" if step_line else "",
            primary="Approve",
            secondary="Cancel",
            waits=True,
            waiting="Or say \u201cHey Claude, yes\u201d" if hears else "Waits for you",
        )
    return ReviewCard(
        verdict=v,
        heading="Before Claude continues",
        body=reason or "Take a look at the next step.",
        step=f"Next: {step_line}" if step_line else "",
        primary="Go now",
        secondary="Stop",
        waits=False,
        watched=review.watched,
    )


def countdown_caption(card: ReviewCard, remaining_s: float | None, *, held: bool) -> str:
    if card.verdict is Verdict.HANDOFF:
        return ""
    if card.waits or remaining_s is None:
        return card.waiting
    if held:
        return "Held while you read"
    secs = math.ceil(max(remaining_s, 0.0))
    if secs <= 0:
        return "Continuing"
    return f"Continuing in {secs}s" + (". Touch the mouse to pause." if card.watched else "")


# What a Mac's keyboard calls the keys a hotkey is written with.
MAC_KEYS = {"ctrl": "Control", "control": "Control", "alt": "Option", "option": "Option",
            "cmd": "Command", "command": "Command", "win": "Command", "super": "Command",
            "meta": "Command"}


def hotkey_label(spec: str, *, mac: bool = MAC) -> str:
    """"ctrl+shift+space" as people read it."""
    names = MAC_KEYS if mac else {}
    parts = (part.strip() for part in spec.split("+"))
    return "+".join(names.get(part.lower(), part.capitalize()) for part in parts)


def blocked_notice(reason: str) -> tuple[str, str]:
    return ("Blocked", one_line(reason) or "Claude won't do that step.")
