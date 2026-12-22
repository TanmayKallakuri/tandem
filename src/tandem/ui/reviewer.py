"""The review card's decision logic: ``QtReviewer`` implements ``contracts.Reviewer``.

``ask()`` shows the card on the pill and awaits a future that resolves exactly once, from
whichever comes first:

* a button on the card (primary -> PROCEED, secondary -> CANCEL),
* the countdown running out (Verdict.REVIEW only -> PROCEED), though not over words that
  are still being heard: they may be "stop",
* ``cancel_pending()`` from any thread (the app calls it on a double-tap of Esc -> CANCEL),
* a newer ``ask()`` superseding it (-> CANCEL).

APPROVE and HANDOFF never proceed on their own. ALLOW proceeds without showing anything;
BLOCK never proceeds, whatever is clicked, and only shows a notice.

No Qt here: timing runs on the asyncio loop (``loop.call_later``), which under qasync is
the GUI thread, and the clock is injectable so tests drive it by hand.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal, Protocol

from tandem.contracts import Review, ReviewDecision, Verdict
from tandem.ui import wording
from tandem.ui.wording import ReviewCard

log = logging.getLogger(__name__)

Choice = Literal["primary", "secondary"]

# After the pointer leaves a held card, leave at least this long before proceeding.
MIN_AFTER_HOLD_S = 1.5
# A countdown that runs out while someone is talking waits this long for the words: turning
# "stop" into text takes a moment. No longer, or a noisy room would hold it for good.
HEAR_OUT_S = 8.0


@dataclass
class Countdown:
    """A countdown that can be held (while the user reads) and resumed. Pure; give it
    times from any monotonic clock."""

    total_s: float
    started_at: float
    _held_at: float | None = None
    _held_for: float = 0.0
    _extra: float = 0.0  # time added back on release so nothing fires the instant you look away

    def elapsed(self, now: float) -> float:
        held = self._held_for + ((now - self._held_at) if self._held_at is not None else 0.0)
        return max(0.0, now - self.started_at - held)

    def remaining(self, now: float) -> float:
        return max(0.0, self.total_s + self._extra - self.elapsed(now))

    def fraction(self, now: float) -> float:
        """1.0 when full, 0.0 when spent. Scaled to the (possibly extended) total."""
        total = self.total_s + self._extra
        return 0.0 if total <= 0 else min(1.0, self.remaining(now) / total)

    def expired(self, now: float) -> bool:
        return self.remaining(now) <= 0.0

    @property
    def held(self) -> bool:
        return self._held_at is not None

    def hold(self, now: float) -> None:
        if self._held_at is None and not self.expired(now):
            self._held_at = now

    def release(self, now: float, *, min_left: float = MIN_AFTER_HOLD_S) -> None:
        if self._held_at is None:
            return
        self._held_for += now - self._held_at
        self._held_at = None
        short = min_left - self.remaining(now)
        if short > 0:
            self._extra += short


def decision_for(choice: str) -> ReviewDecision:
    return ReviewDecision.PROCEED if choice == "primary" else ReviewDecision.CANCEL


def auto_decision(verdict: Verdict) -> ReviewDecision | None:
    """What happens when the countdown runs out, or None if nothing does."""
    return ReviewDecision.PROCEED if verdict is Verdict.REVIEW else None


class ReviewHost(Protocol):
    """What the reviewer needs from the pill. GUI thread."""

    def show_review(self, card: ReviewCard, countdown: Countdown | None) -> int: ...

    def hide_review(self, token: int) -> None: ...

    def show_notice(self, title: str, text: str, *, tone: str = "danger") -> None: ...


@dataclass(eq=False)
class _Pending:
    id: int
    future: asyncio.Future[ReviewDecision]
    loop: asyncio.AbstractEventLoop
    verdict: Verdict
    countdown: Countdown | None
    token: int = 0
    timer: asyncio.TimerHandle | None = field(default=None, repr=False)
    ran_out_at: float | None = None


class QtReviewer:
    def __init__(self, host: ReviewHost, *, clock: Callable[[], float] = time.monotonic,
                 tick_s: float = 0.05, auto_tick: bool = True,
                 hears: Callable[[], bool] = lambda: False,
                 hearing: Callable[[], bool] = lambda: False) -> None:
        self._host = host
        self._hears = hears  # voice is on, so the card can say how to approve by voice
        self.hearing = hearing  # someone is talking, or their words are being worked out
        self._clock = clock
        self._tick_s = tick_s
        self._auto_tick = auto_tick
        self._lock = threading.Lock()
        self._pending: _Pending | None = None
        self._ids = itertools.count(1)
        decided = getattr(host, "decided", None)
        if decided is not None and hasattr(decided, "connect"):
            decided.connect(self.press)

    # ------------------------------------------------------------------ contract

    async def ask(self, review: Review, step: str, *, countdown_s: float) -> ReviewDecision:
        verdict = review.verdict
        if verdict is Verdict.ALLOW:
            return ReviewDecision.PROCEED
        if verdict is Verdict.BLOCK:
            title, text = wording.blocked_notice(review.reason)
            self._host.show_notice(title, text, tone="danger")
            return ReviewDecision.CANCEL
        if verdict is Verdict.REVIEW and countdown_s <= 0:
            return ReviewDecision.PROCEED

        loop = asyncio.get_running_loop()
        countdown = Countdown(countdown_s, self._clock()) if verdict is Verdict.REVIEW else None
        pending = _Pending(next(self._ids), loop.create_future(), loop, verdict, countdown)
        with self._lock:
            previous, self._pending = self._pending, pending
        if previous is not None:
            self._resolve(previous, ReviewDecision.CANCEL)

        shown = False
        try:
            pending.token = self._host.show_review(
                wording.review_card(review, step, hears=self._hears()), countdown)
            shown = True
            if countdown is not None and self._auto_tick:
                pending.timer = loop.call_later(self._tick_s, self._tick_loop, pending)
            return await pending.future
        finally:
            if pending.timer is not None:
                pending.timer.cancel()
            with self._lock:
                if self._pending is pending:
                    self._pending = None
            if shown:
                self._host.hide_review(pending.token)

    # ------------------------------------------------------------------ inputs

    def press(self, choice: str) -> None:
        """A button on the card. Any thread."""
        with self._lock:
            pending = self._pending
        if pending is not None:
            self._resolve_threadsafe(pending, decision_for(choice))

    def cancel_pending(self) -> bool:
        """Cancel whatever is waiting (double-tap Esc). Any thread. True if something was."""
        with self._lock:
            pending = self._pending
        if pending is None:
            return False
        self._resolve_threadsafe(pending, ReviewDecision.CANCEL)
        return True

    def drop_countdown(self) -> bool:
        """Turn down a step that would go ahead by itself. True if there was one."""
        with self._lock:
            pending = self._pending
        if pending is None or pending.countdown is None:
            return False
        self._resolve_threadsafe(pending, ReviewDecision.CANCEL)
        return True

    def tick(self) -> ReviewDecision | None:
        """Check the countdown now. Loop thread. Returns the decision if this tick made one."""
        with self._lock:
            pending = self._pending
        if pending is None or pending.countdown is None or pending.future.done():
            return None
        now = self._clock()
        if pending.countdown.expired(now):
            if pending.ran_out_at is None:
                pending.ran_out_at = now
            if self.hearing() and now - pending.ran_out_at < HEAR_OUT_S:
                return None
            decision = auto_decision(pending.verdict)
            if decision is not None:
                self._resolve(pending, decision)
                return decision
        return None

    @property
    def pending(self) -> bool:
        with self._lock:
            return self._pending is not None and not self._pending.future.done()

    # ------------------------------------------------------------------ internals

    def _tick_loop(self, pending: _Pending) -> None:
        pending.timer = None
        if pending.future.done():
            return
        self.tick()
        if not pending.future.done():
            pending.timer = pending.loop.call_later(self._tick_s, self._tick_loop, pending)

    @staticmethod
    def _resolve(pending: _Pending, decision: ReviewDecision) -> None:
        if not pending.future.done():
            pending.future.set_result(decision)

    def _resolve_threadsafe(self, pending: _Pending, decision: ReviewDecision) -> None:
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is pending.loop:
            self._resolve(pending, decision)
        elif not pending.loop.is_closed():
            try:
                pending.loop.call_soon_threadsafe(self._resolve, pending, decision)
            except RuntimeError:  # loop closed between the check and the call (shutdown)
                log.debug("review %d: loop closed before it could be resolved", pending.id)
