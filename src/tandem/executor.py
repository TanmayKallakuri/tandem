"""Run one batch of actions against the desktop.

* **Fence**: a batch is tied to the frame Claude looked at. If the user touched the
  mouse or keyboard after that frame was taken, or another window came to the front,
  nothing runs and Claude gets a fresh look instead.
* **Per-step gate**: before every step, UI Automation says what is under the pointer
  (or has focus) and the Guardian decides: allow, pause for review, wait for approval,
  hand the step to the user, or refuse.
* **Fail-fast**: the first failing step stops the batch, held keys/buttons are released,
  and the outcome says exactly which steps ran.
* **Yield**: ``control.halt`` (user took over, or Stop) is checked between steps.
* **Claude's pointer**: before each pointer step the drawn pointer glides to the target
  (``surface.cursor_to``) while the step is being checked; once it has arrived, the real
  pointer (hidden meanwhile) moves there instantly and the input lands.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, replace

from . import actions as act
from .capture import _SETTLE_CHANGE
from .capture import difference as _signature_difference
from .config import Approvals
from .contracts import (
    Action,
    BatchOutcome,
    Frame,
    InputCancelled,
    InputDriver,
    InputRejected,
    InputWatch,
    Inspector,
    Point,
    Rect,
    Review,
    ReviewDecision,
    Reviewer,
    ScreenSource,
    SessionState,
    StepResult,
    Surface,
    TargetInfo,
    Verdict,
)
from .control import Control
from .dryrun import DryRunDriver
from .guardian import Guardian, needs_focus
from .host import PASTE_MIN_CHARS, integrity
from .names import MAC, SYSTEM, pick

log = logging.getLogger(__name__)

_CLICK_BUTTON = {
    "left_click": ("left", 1),
    "right_click": ("right", 1),
    "middle_click": ("middle", 1),
    "double_click": ("left", 2),
    "triple_click": ("left", 3),
}

# Returned by _run_step when the user took control part-way through a step.
_HALTED = BatchOutcome("interrupted", "")

_SECURITY_PROMPT = pick("A Windows security prompt", "A Mac security prompt")
SECURE_PROMPT_WAITING = f"{_SECURITY_PROMPT} is open. Answer it and I'll carry on."

# A physical input this close after a frame was captured is treated as "before" it:
# the hooks and the capture use the same monotonic clock but are not perfectly ordered.
FENCE_SLACK_S = 0.05

# Claude's pointer takes the full move_s only across this distance; shorter hops take
# proportionally less (never under ~2 frames), the same pacing the real pointer had.
SHORT_HOP_PX = 900.0
MIN_GLIDE_S = 0.017


NOTE_SHOWN_S = 4.0  # a note Claude wants to keep is always shown, however short reviews are
HOVER_S = 0.15  # for a page to react to the pointer being back
SPOTLIGHT_S = 2.0  # at most this long for Spotlight to come up
SPOTLIGHT_READY_S = 0.3  # once it is up, for it to take the keyboard
# What people have on cmd+space. Some of these names end in a version: "alfred 5".
LAUNCHERS = ("spotlight", "alfred", "raycast", "launchbar", "quicksilver")


async def ask_front[T](look: Callable[[], T]) -> T:
    """What the inspector says about the window in front. Windows knows in microseconds; a Mac
    asks the app itself, which may be slow to answer and must not hold up our own windows."""
    return await asyncio.to_thread(look) if MAC else look()


def _calls_spotlight(combo: str) -> bool:
    keys = [k.strip().lower() for k in combo.split("+")]
    return MAC and len(keys) == 2 and keys[0] in act.COMMAND_NAMES and keys[1] == "space"


def _identity(t: TargetInfo | None) -> tuple[str, ...]:
    return () if t is None else (t.name, t.control_type, t.automation_id, t.process_name)


@dataclass(frozen=True)
class ExecutorSettings:
    move_s: float = 0.12  # Claude's pointer glide (and the real one's, when not instant)
    review_countdown_s: float = 4.0
    approvals: Approvals = "ask"  # "watch": nothing waits for a yes (see _eased)
    # The drawn pointer does the gliding; the real one jumps once it has arrived. Pair with
    # WinInputDriver(move_s=0) so the driver's own pre-click/pre-scroll moves jump too.
    instant_real_cursor: bool = True
    # A `wait` step never lasts longer than this: tandem settles after every act anyway.
    max_wait_s: float = 1.5
    # With a screen to watch, a `wait` ends once the screen changed and then stayed still
    # this long.
    wait_quiet_s: float = 0.3


FOCUS_S = 0.05  # an app takes a moment to move the focus after Tab


def parts_of(step: Action, *, paste_ok: bool = True) -> list[Action]:
    """A tab in text that is typed, not pasted, is the Tab key: what follows lands in another
    field or on a button, so each part is a step that is judged where it lands."""
    text = step.text or ""
    if (step.name != "type" or not re.search(r"\t[^\t]", text)
            or (paste_ok and len(text) >= PASTE_MIN_CHARS)):
        return [step]
    parts = [Action("key", text="Tab", repeat=len(run)) if run[0] == "\t"
             else Action("type", text=run) for run in re.findall(r"\t+|[^\t]+", text)]
    return [replace(parts[0], review=step.review), *parts[1:]]


def _inside(p: Point, r: Rect) -> bool:
    return r[0] <= p[0] < r[2] and r[1] <= p[1] < r[3]


SKIPPED = "skipped: tandem waits for the screen to settle after every act"


def completed(done: list[StepResult], waits: list[Action]) -> BatchOutcome:
    """The outcome of a batch that ran, except for ``waits`` at its very end."""
    for step in waits:
        done.append(StepResult(len(done), step, True, SKIPPED))
    note = f" (the last {len(waits)} wait step(s) were skipped)" if waits else ""
    return BatchOutcome("completed", f"All {len(done)} steps ran.{note}", done)


class Executor:
    def __init__(
        self,
        *,
        driver: InputDriver,
        inspector: Inspector,
        guardian: Guardian,
        reviewer: Reviewer,
        surface: Surface,
        watch: InputWatch,
        control: Control,
        settings: ExecutorSettings,
        secure_desktop: Callable[[], bool] = integrity.secure_desktop_active,
        secure_poll_s: float = 0.25,
        secure_timeout_s: float = 120.0,
        screen: ScreenSource | None = None,
        probe: Callable[[], bytes] | None = None,
        wait_poll_s: float = 0.05,
    ) -> None:
        self.driver = driver
        self.inspector = inspector
        self.guardian = guardian
        self.reviewer = reviewer
        self.surface = surface
        self.watch = watch
        self.control = control
        self.settings = settings
        self.secure_desktop = secure_desktop
        self.secure_poll_s = secure_poll_s
        self.secure_timeout_s = secure_timeout_s
        self.screen = screen
        self.wait_poll_s = wait_poll_s
        self._tabbed = 0.0  # when a Tab was last pressed
        if probe is None and screen is not None and hasattr(screen, "signature_now"):
            probe = screen.signature_now  # cheap: no JPEG, no full-res copy, no frame id
        if probe is None and screen is not None:
            # capture() also assigns a frame id and updates ``latest``; harmless here.
            probe = lambda: screen.capture().signature  # noqa: E731
        self.probe = probe

    # ------------------------------------------------------------------ fence

    async def check_fence(self, frame: Frame, fg_hwnd_at_frame: int | None) -> str | None:
        """Reason the frame is stale, or None if it is still a fair picture of the screen."""
        if self.watch.last_physical_input > frame.captured_at + FENCE_SLACK_S:
            return (
                f"The user used the mouse or keyboard after frame {frame.id} was taken, "
                "so nothing was run."
            )
        if fg_hwnd_at_frame:
            now_fg = await asyncio.to_thread(self.inspector.foreground_hwnd)
            if now_fg and now_fg != fg_hwnd_at_frame:
                return (
                    f"A different window came to the front after frame {frame.id} was taken, "
                    "so nothing was run."
                )
        return None

    # ------------------------------------------------------------------ batch

    async def run(
        self, frame: Frame, steps: list[Action], *, fg_hwnd_at_frame: int | None = None
    ) -> BatchOutcome:
        if self.control.halt.is_set():
            return BatchOutcome("interrupted", "The user has control right now; nothing was run.")
        stale = await self.check_fence(frame, fg_hwnd_at_frame)
        if stale:
            return BatchOutcome("stale", stale)

        done: list[StepResult] = []
        epoch = self.control.epoch
        # Waits at the very end of a batch are dead time: tandem already waits for the
        # screen to settle before Claude's next look.
        last = len(steps)
        while last > 1 and steps[last - 1].name == "wait":
            last -= 1
        try:
            for i, step in enumerate(steps[:last]):
                if self.control.halt.is_set() or self.control.epoch != epoch:
                    return self._halted(done, i, len(steps))
                outcome = await self._run_step(frame, i, step, done)
                if outcome is _HALTED:
                    return self._halted(done, i + 1, len(steps))
                if outcome is not None:
                    return outcome
            return completed(done, steps[last:])
        except asyncio.CancelledError:
            self._release()
            raise
        finally:
            if self.control.halt.is_set():
                self._release()

    def _halted(self, done: list[StepResult], i: int, total: int) -> BatchOutcome:
        self._release()
        if self.control.stopped:
            return BatchOutcome("interrupted", "The user pressed Stop.", done)
        skipped = f" Steps {i}..{total - 1} were not run." if i < total else ""
        how = self.control.reason.removeprefix("takeover:") or "and handed it back"
        return BatchOutcome(
            "interrupted",
            f"The user took control ({how}) after step {i - 1 if i else 'none'}.{skipped}",
            done,
        )

    def _release(self) -> None:
        try:
            self.driver.release_all()
        except Exception:  # release must never mask the real outcome
            log.exception("release_all failed")

    async def _run_step(
        self, frame: Frame, i: int, step: Action, done: list[StepResult],
        *, cut_off: Callable[[], bool] = lambda: False,
        wait_over: Callable[[], bool] = lambda: False,
    ) -> BatchOutcome | None:
        """None = step done, carry on; _HALTED = the user took over mid-step; else the end.
        ``cut_off``: the batch this step came from has been withdrawn, so don't start it.
        ``wait_over``: polled during a wait step; true once waiting longer serves nothing."""
        parts = parts_of(step, paste_ok=getattr(self.driver, "paste_ok", True))
        if len(parts) == 1:
            return await self._run_part(frame, i, step, done, cut_off, wait_over)
        before, epoch = len(done), self.control.epoch
        for part in parts:
            if self.control.halt.is_set() or self.control.epoch != epoch:
                done.append(StepResult(i, part, False, "not run: the user took control"))
                return _HALTED
            outcome = await self._run_part(frame, i, part, done, cut_off, wait_over, whole=step)
            if outcome is not None:
                return outcome
        typed = len((step.text or "").replace("\t", ""))
        done[before:] = [StepResult(i, step, True, f"typed {typed} characters, pressing Tab where "
                                                   "the text has one")]
        return None

    async def _run_part(
        self, frame: Frame, i: int, step: Action, done: list[StepResult],
        cut_off: Callable[[], bool], wait_over: Callable[[], bool], *, whole: Action | None = None,
    ) -> BatchOutcome | None:
        desc = (whole or step).describe()  # a card shows all of the text they are asked about
        if step.name != "wait" and self.secure_desktop():
            wait_out = await self._wait_secure_desktop()
            if wait_out is not _HALTED:
                wait_out.steps = done
            return wait_out
        for field_name, pt in (("coordinate", step.coordinate),
                               ("start_coordinate", step.start_coordinate)):
            if pt is not None and not frame.contains(pt):
                return self._fail(done, i, step,
                                  f"{field_name} {pt} is outside the {frame.width}x{frame.height} "
                                  "screenshot")

        target_pt = act.pointer_target(step)
        screen_pt = frame.to_screen(target_pt) if target_pt else None
        start_pt = frame.to_screen(step.start_coordinate) if step.start_coordinate else None

        if not await self._out_of_the_way(start_pt, screen_pt):
            return self._fail(done, i, step, "that point is covered by tandem's own controls")

        # Claude's pointer sets off now: its glide overlaps the UI Automation lookup and the
        # Guardian, and if a review card opens it is already resting on the step in question.
        lead = start_pt if start_pt is not None else screen_pt
        glide_from: float | None = None
        glide_s = 0.0
        if lead is not None:
            glide_s = await self._glide_s(lead)
            self.surface.cursor_to(lead, duration_s=glide_s)
            glide_from = time.monotonic()

        if act.uses_keyboard_focus(step):
            left = self._tabbed + FOCUS_S - time.monotonic()
            if left > 0:  # or the step would be judged by the control that had the focus before
                await asyncio.sleep(left)
        in_front, target, foreground = await self._judged(step, screen_pt)
        judged = self.guardian.review_step(step, target, foreground)
        review = self._eased(judged)
        rest = (await self._pointer() if review.verdict is not Verdict.ALLOW
                and not act.uses_keyboard_focus(step) else None)
        if self.control.halt.is_set():  # don't ask about a step that won't run
            done.append(StepResult(i, step, False, "not run: the user took control"))
            return _HALTED
        if cut_off():
            return self._cut_off(done, i, step)
        # No await between the checks above and the card: a Stop must find it, or prevent it.
        gate = await self._gate(review, desc)
        if gate is not None:
            gate.steps = done
            return gate
        if review.verdict is not Verdict.ALLOW:
            changed = await self._changed_since(step, start_pt, screen_pt, rest,
                                                in_front, target, judged, review.watched)
            if self.control.halt.is_set():
                done.append(StepResult(i, step, False, "not run: the user took control"))
                return _HALTED
            if changed:
                done.append(StepResult(i, step, False, f"not run: {changed} during the review"))
                return BatchOutcome(
                    "stale", f"While the user was looking at step {i}, {changed}, so it and the "
                             "later steps were not run.", done)

        self.surface.set_state(SessionState.ACTING)
        self.surface.show_step(desc)
        if glide_from is not None and self.settings.instant_real_cursor:
            left = glide_s - (time.monotonic() - glide_from)
            if left > 0:
                await asyncio.sleep(left)  # let the drawn pointer arrive before the input
        # Always, drawn cursor or not: a takeover or Stop during the UI Automation lookup or
        # the Guardian must not be followed by the input.
        if self.control.halt.is_set():
            done.append(StepResult(i, step, False, "not run: the user took control"))
            return _HALTED
        if cut_off():
            return self._cut_off(done, i, step)
        if step.name == "left_click_drag" and screen_pt is not None:
            # From here the pointer carries the drag, in step with the real one.
            self.surface.cursor_to(screen_pt, duration_s=self._drag_s())
        if screen_pt is not None and step.name != "wait":
            kind = "scroll" if step.name == "scroll" else (
                "move" if step.name == "mouse_move" else "click")
            self.surface.pulse(screen_pt, kind)  # type: ignore[arg-type]
        elif act.uses_keyboard_focus(step) and target is not None and target.bounds:
            x0, y0, x1, y1 = target.bounds  # show where the keystrokes are going
            self.surface.pulse(((x0 + x1) // 2, (y0 + y1) // 2), "type")
        try:
            detail = await asyncio.to_thread(self._perform, step, screen_pt, start_pt, wait_over)
            if ("\t" if step.name == "type" else "tab") in (step.text or "").lower():
                self._tabbed = time.monotonic()
        except InputCancelled:
            self._release()
            done.append(StepResult(i, step, False, "cut short: the user took control"))
            return _HALTED
        except InputRejected as exc:
            self._release()
            return await self._rejected(done, i, step, desc, target, foreground, exc)
        except Exception as exc:
            self._release()
            return self._fail(done, i, step, str(exc) or type(exc).__name__)
        if target is not None and target.name and step.name in _CLICK_BUTTON:
            detail += f" on {target.label()}"
        done.append(StepResult(i, step, True, detail))
        return None

    @staticmethod
    def _cut_off(done: list[StepResult], i: int, step: Action) -> BatchOutcome:
        done.append(StepResult(i, step, False, "not run: the batch was cut off"))
        return BatchOutcome("interrupted", "The batch was cut off.", done)

    async def _wait_secure_desktop(self) -> BatchOutcome:
        """Wait for a secure desktop (UAC, sign-in) to close. Returns _HALTED if the user
        took over or pressed Stop meanwhile."""
        self.surface.set_state(SessionState.WAITING, SECURE_PROMPT_WAITING)
        if not MAC:
            return await self._until_answered()
        self.watch.disarm()  # a Mac shows us their hands here too: answering isn't taking over
        try:
            return await self._until_answered()
        finally:
            if not self.control.halt.is_set():
                self.watch.arm()

    async def _until_answered(self) -> BatchOutcome:
        polls = max(1, math.ceil(self.secure_timeout_s / max(self.secure_poll_s, 1e-6)))
        for _ in range(polls):
            if self.control.halt.is_set():
                return _HALTED
            if not self.secure_desktop():
                return BatchOutcome(
                    "handoff",
                    f"{_SECURITY_PROMPT} ({pick('UAC / sign-in', 'password / Touch ID / lock')}) "
                    "was open; it has closed now. "
                    "Look at the screen again before continuing.",
                )
            await asyncio.sleep(self.secure_poll_s)
        if self.control.halt.is_set():
            return _HALTED
        return BatchOutcome(
            "blocked",
            f"{_SECURITY_PROMPT} stayed open for 2 minutes; ask the user to deal with it.",
        )

    async def _rejected(
        self, done: list[StepResult], i: int, step: Action, desc: str,
        target: TargetInfo | None, foreground: TargetInfo, exc: InputRejected,
    ) -> BatchOutcome | None:
        """The input was refused: a secure desktop took over, or on Windows UIPI blocked us."""
        if self.secure_desktop():
            done.append(StepResult(i, step, False,
                                   f"{SYSTEM} rejected the input (security prompt)"))
            out = await self._wait_secure_desktop()
            if out is not _HALTED:
                out.steps = done
            return out
        hit = foreground if act.uses_keyboard_focus(step) else target
        if hit is not None and hit.elevated:
            done.append(StepResult(i, step, False, "Windows rejected the input (administrator)"))
            gate = await self._gate(Guardian.elevated_review(hit), desc)
            if gate is None:  # a gate that waves the step on can't happen for a hand-off
                gate = BatchOutcome("handoff", "Check the new screenshot before continuing.")
            gate.steps = done
            return gate
        return self._fail(done, i, step, str(exc) or type(exc).__name__)

    def _fail(self, done: list[StepResult], i: int, step: Action, why: str) -> BatchOutcome:
        done.append(StepResult(i, step, False, why))
        return BatchOutcome(
            "failed",
            f"Step {i} ({step.describe()}) failed: {why}. Later steps were skipped and any "
            "held keys or buttons were released.",
            done,
        )

    async def _out_of_the_way(self, *points: Point | None) -> bool:
        """Move tandem's own controls off the points a step needs. False if they won't."""
        for pt in points:
            if pt is not None and any(_inside(pt, r) for r in self.surface.protected_rects()):
                self.surface.step_aside(pt)
                await asyncio.sleep(0.2)
                if any(_inside(pt, r) for r in self.surface.protected_rects()):
                    return False
        return True

    async def _changed_since(
        self, step: Action, start_pt: Point | None, screen_pt: Point | None,
        rest: Point | None, in_front: int, target: TargetInfo | None, judged: Review,
        watched: bool,
    ) -> str:
        """What is different from when the card went up, or "". They agreed to this step on
        that control: not to whatever has taken its place since."""
        # Their hand may still be leaving the card, so the mouse moving means nothing yet. A
        # click or a key does: they changed their mind.
        if not watched:
            self.watch.arm(moves=False)
        try:
            if not await self._out_of_the_way(start_pt, screen_pt):  # the card is larger
                return "tandem's own controls came to cover that point"
            if (rest is not None and await self._pointer() != rest
                    and not self.control.halt.is_set()):
                # Some buttons only show while the pointer is on their row, and it went to
                # the card: put it back first.
                try:
                    await asyncio.to_thread(self.driver.move, rest, duration_s=0.0)
                except Exception as exc:
                    log.debug("couldn't put the pointer back: %s", exc)
                await asyncio.sleep(HOVER_S)
            now_front, now_target, now_foreground = await self._judged(step, screen_pt)
        finally:
            if self.control.halt.is_set():
                self.watch.disarm()
            elif not watched:
                self.watch.arm()
        if now_front != in_front:
            return "another window came to the front"
        now = self.guardian.review_step(step, now_target, now_foreground)
        if _identity(now_target) != _identity(target) or now.verdict is not judged.verdict:
            return "what this step acts on changed"
        return ""

    async def _pointer(self) -> Point | None:
        try:
            return await asyncio.to_thread(self.driver.cursor_position)
        except Exception:  # the lock screen has the input desktop
            return None

    async def _judged(
        self, step: Action, screen_pt: Point | None
    ) -> tuple[int, TargetInfo | None, TargetInfo]:
        """The window in front, and what the step would act on in it (not in one that was
        just replaced)."""
        for _ in range(2):
            in_front = await ask_front(self.inspector.foreground_hwnd)
            target, foreground = await self._context(step, screen_pt)
            if await ask_front(self.inspector.foreground_hwnd) == in_front:
                break
        return in_front, target, foreground

    async def confirm(self, review: Review, desc: str) -> str | None:
        """Ask about something other than a step on screen. None = go ahead; otherwise what
        to tell Claude."""
        if self.control.halt.is_set():
            return "The user has control right now; nothing was done."
        gate = await self._gate(self._eased(review), desc, at_least_s=NOTE_SHOWN_S)
        return None if gate is None else gate.message

    async def _context(
        self, step: Action, screen_pt: Point | None
    ) -> tuple[TargetInfo | None, TargetInfo]:
        if step.name == "wait":
            return None, TargetInfo()
        # On Windows the foreground is plain Win32 (microseconds); the UIA lookups cost ~25 ms
        # each, so only make them for steps the Guardian actually judges by their target.
        foreground = await ask_front(self.inspector.foreground)
        if act.uses_keyboard_focus(step):
            # Text into a field (password rules), a reviewed Enter/space (approve words
            # match the focused button), or anything while tandem itself has focus (the
            # own-window rule needs the focused element): ask UIA. Plain shortcuts into
            # someone else's app are judged by the foreground alone.
            # Enter/Space press whatever has focus (Tab to "Place order", then Return), and
            # a typed line break is an Enter: the Guardian needs the focused control's name.
            if needs_focus(step, foreground) or foreground.process_id == os.getpid():
                return await asyncio.to_thread(self.inspector.focused), foreground
            return None, foreground
        # Every pointer step lands on something: clicks, drags, moves, scrolls and bare
        # button presses all get the element under the pointer (blocked apps, our own UI).
        pt: Point = (screen_pt if screen_pt is not None
                     else await asyncio.to_thread(self.driver.cursor_position))
        return await asyncio.to_thread(self.inspector.target_at, pt), foreground

    def _eased(self, review: Review) -> Review:
        """For someone who chose to watch instead of approving: ordinary steps run, sending
        an email included, and big ones are only shown for a few seconds, which leaves time to
        say or press stop. What is theirs to do, and what is never done, stays as it is."""
        if self.settings.approvals == "watch":
            if review.verdict is Verdict.REVIEW or review.mail:
                return replace(review, verdict=Verdict.ALLOW)
            if review.verdict is Verdict.APPROVE:
                return replace(review, verdict=Verdict.REVIEW, watched=True)
        return review

    async def _gate(
        self, review: Review, desc: str, *, at_least_s: float = 0.0
    ) -> BatchOutcome | None:
        if review.verdict is Verdict.ALLOW:
            return None
        if review.verdict is Verdict.BLOCK:
            return BatchOutcome(
                "blocked",
                f"Refused: {review.reason}. This is a fixed rule; tell the user you can't do "
                "this part and why.",
            )
        # Review, approval and hand-off all need the user's mouse: stop treating it as a
        # takeover until they have answered. Someone who only watches has nothing to answer:
        # for them, touching the mouse or a key still means stop.
        if not review.watched:
            self.watch.disarm()
        state = (SessionState.WAITING if review.verdict is Verdict.HANDOFF
                 else SessionState.REVIEWING)
        self.surface.set_state(state, review.reason)
        try:
            countdown = (max(self.settings.review_countdown_s, at_least_s)
                         if review.verdict is Verdict.REVIEW else 0.0)
            decision = await self.reviewer.ask(review, desc, countdown_s=countdown)
        finally:
            if not review.watched and not self.control.halt.is_set():
                self.watch.arm()
        if self.control.stopped:
            return BatchOutcome("interrupted", "The user pressed Stop.")
        if self.control.halt.is_set():
            # They took the wheel while the review was open: whatever they clicked, the
            # step must not run under their hands.
            if review.watched:  # there is no other way for them to say no with the mouse
                return BatchOutcome(
                    "interrupted",
                    f"The user took control when this step was shown ({review.reason}). Take "
                    "that as a no: don't try it again unless they say so. If the task needs it, "
                    "ask them.")
            return BatchOutcome("interrupted",
                                "The user took control while this step was waiting for review.")
        if decision is ReviewDecision.CANCEL:
            return BatchOutcome(
                "cancelled",
                f"The user declined this step ({review.reason}). Don't retry it unless they "
                "ask; tell them what is left undone.",
            )
        if review.verdict is Verdict.HANDOFF:
            return BatchOutcome(
                "handoff",
                f"This step was for the user ({review.reason}) and they say they have done it. "
                "Check the new screenshot before continuing; never type it yourself.",
            )
        return None  # approved / countdown ran out: carry on with the step

    async def _glide_s(self, to: Point) -> float:
        """How long Claude's pointer takes to reach ``to``: move_s across the screen, less
        for short hops. Measured from the real pointer, which sits where Claude last acted."""
        move_s = self.settings.move_s
        if move_s <= 0:
            return 0.0
        here = await self._pointer()
        if here is None:  # take the full glide
            return move_s
        dist = math.hypot(to[0] - here[0], to[1] - here[1])
        if dist < 3:
            return 0.0
        return max(min(move_s, move_s * dist / SHORT_HOP_PX), MIN_GLIDE_S)

    def _drag_s(self) -> float:
        # Never below 0.15 s: drop targets need a stream of moves with the button down.
        return max(self.settings.move_s * 2, 0.25)

    # ------------------------------------------------------------------ worker thread

    def _perform(self, step: Action, p: Point | None, start: Point | None,
                 wait_over: Callable[[], bool] = lambda: False) -> str:
        d = self.driver
        name = step.name
        if name in _CLICK_BUTTON:
            button, count = _CLICK_BUTTON[name]
            d.click(p, button=button, count=count, modifiers=step.text)  # type: ignore[arg-type]
            return f"{name} at {step.coordinate or 'cursor'}"
        if name == "left_click_drag":
            assert p is not None and start is not None
            d.drag(start, p, modifiers=step.text, duration_s=self._drag_s())
            return f"dragged {step.start_coordinate} -> {step.coordinate}"
        if name == "mouse_move":
            assert p is not None
            d.move(p, duration_s=0.0 if self.settings.instant_real_cursor
                   else self.settings.move_s)
            return f"moved to {step.coordinate}"
        if name in ("left_mouse_down", "left_mouse_up"):
            d.button(down=name == "left_mouse_down")
            return name
        if name == "scroll":
            assert step.scroll_direction is not None and step.scroll_amount is not None
            d.scroll(p, direction=step.scroll_direction, amount=step.scroll_amount,
                     modifiers=step.text)
            return f"scrolled {step.scroll_direction} {step.scroll_amount}"
        if name == "type":
            assert step.text is not None
            how = d.type_text(step.text, cancel=self.control.halt)
            return how if isinstance(how, str) and how else f"typed {len(step.text)} characters"
        if name == "key":
            assert step.text is not None
            if (_calls_spotlight(step.text) and step.repeat == 1
                    and not isinstance(d, DryRunDriver)):
                return self._open_spotlight(step.text)
            d.key(step.text, repeat=step.repeat)
            return f"pressed {step.text}" + (f" x{step.repeat}" if step.repeat > 1 else "")
        if name == "hold_key":
            assert step.text is not None and step.duration is not None
            d.hold_key(step.text, duration_s=step.duration, cancel=self.control.halt)
            return f"held {step.text} for {step.duration}s"
        if name == "wait":
            assert step.duration is not None
            return self._wait(min(step.duration, max(self.settings.max_wait_s, 0.0)), wait_over)
        raise ValueError(f"unsupported action {name}")

    def _open_spotlight(self, combo: str) -> str:
        """Press cmd+space and see to it that Spotlight is up, or what they have in its place:
        the app's name comes next, and mustn't be typed into the app behind."""
        def is_launcher(t: TargetInfo) -> bool:
            return t.process_name.startswith(LAUNCHERS)

        before = self.inspector.foreground()
        self.driver.key(combo, repeat=1)
        if is_launcher(before):
            after = self._front_once(lambda t: t.process_id not in (0, before.process_id))
            if after is None:
                return f"pressed {combo}; {before.process_name} is still open"
            if not is_launcher(after):  # it was open, so that closed it
                before = after
                self.driver.key(combo, repeat=1)
        front = self._front_once(lambda t: is_launcher(t) or (
            before.process_id != 0
            and t.process_id not in (0, before.process_id, os.getpid())))
        if front is None:
            raise RuntimeError(
                "Spotlight didn't come up. If something else opened, type into that; otherwise "
                "open the app from the Dock or the Applications folder in Finder")
        self.control.halt.wait(SPOTLIGHT_READY_S)
        return f"pressed {combo}; {front.process_name or 'another app'} came up"

    def _front_once(self, fits: Callable[[TargetInfo], bool]) -> TargetInfo | None:
        """What is in front as soon as it ``fits``, or None if that takes too long."""
        deadline = time.monotonic() + SPOTLIGHT_S
        while not fits(front := self.inspector.foreground()):
            if self.control.halt.wait(self.wait_poll_s):
                raise InputCancelled
            if time.monotonic() >= deadline:
                return None
        return front

    def _wait(self, duration: float, over: Callable[[], bool] = lambda: False) -> str:
        """Sleep up to ``duration``; with a probe, end early once the screen changed and then
        stayed quiet for wait_quiet_s, or once ``over`` says so. Returns at once when
        control.halt is set."""
        halt = self.control.halt
        t0 = time.monotonic()
        probe = self.probe
        if probe is None:
            halt.wait(duration)
            return f"waited {duration:g}s"
        diff = self.screen.difference if self.screen is not None else _signature_difference
        deadline = t0 + duration
        settled = False
        try:
            last = probe()
            changed = False
            quiet_since = t0
            while not settled and not over():
                left = deadline - time.monotonic()
                if left <= 0 or halt.wait(min(self.wait_poll_s, left)):
                    break
                sig = probe()
                now = time.monotonic()
                if diff(last, sig) > _SETTLE_CHANGE:
                    changed = True
                    quiet_since = now
                elif changed and now - quiet_since >= self.settings.wait_quiet_s:
                    settled = True
                last = sig
        except Exception:  # a failed grab must not fail the step: just wait it out
            log.exception("wait probe failed")
            halt.wait(max(deadline - time.monotonic(), 0.0))
        took = time.monotonic() - t0
        note = " (screen settled)" if settled else (" (interrupted)" if halt.is_set() else "")
        return f"waited {took:.2f}s{note}"
