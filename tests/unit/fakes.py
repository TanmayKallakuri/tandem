"""Shared test doubles for the executor and brain tests."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

from tandem.contracts import (
    BatchOutcome,
    Frame,
    MonitorInfo,
    Point,
    Rect,
    Review,
    ReviewDecision,
    TargetInfo,
    Verdict,
)

MONITOR = MonitorInfo(index=1, left=0, top=0, width=2560, height=1600, is_primary=True)


def make_frame(
    fid: int = 1,
    *,
    monitor: MonitorInfo = MONITOR,
    width: int = 1280,
    height: int = 800,
    captured_at: float | None = None,
    jpeg: bytes = b"\xff\xd8fakejpeg",
) -> Frame:
    return Frame(
        id=fid,
        jpeg=jpeg,
        width=width,
        height=height,
        monitor=monitor,
        captured_at=time.monotonic() if captured_at is None else captured_at,
        signature=b"\x00" * 16,
    )


class FakeDriver:
    """Records every call as (name, args, kwargs). ``raise_on`` maps a method name to an
    exception raised when that method is called; ``on_call`` is a hook run before recording."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.raise_on: dict[str, Exception] = {}
        self.on_call: Callable[[str], None] | None = None
        self.cursor: Point = (10, 20)
        self.release_calls = 0
        self.type_result: str | None = None

    def _rec(self, name: str, *args: Any, **kwargs: Any) -> None:
        if self.on_call:
            self.on_call(name)
        if name in self.raise_on:
            raise self.raise_on[name]
        self.calls.append((name, args, kwargs))

    def names(self) -> list[str]:
        return [c[0] for c in self.calls]

    def move(self, p: Point, *, duration_s: float) -> None:
        self._rec("move", p, duration_s=duration_s)

    def click(self, p: Point | None, *, button: str, count: int, modifiers: str | None) -> None:
        self._rec("click", p, button=button, count=count, modifiers=modifiers)

    def button(self, *, down: bool) -> None:
        self._rec("button", down=down)

    def drag(self, start: Point, end: Point, *, modifiers: str | None, duration_s: float) -> None:
        self._rec("drag", start, end, modifiers=modifiers, duration_s=duration_s)

    def scroll(self, p: Point | None, *, direction: str, amount: int,
               modifiers: str | None) -> None:
        self._rec("scroll", p, direction=direction, amount=amount, modifiers=modifiers)

    def type_text(self, text: str, *, cancel: threading.Event | None = None) -> str | None:
        self._rec("type_text", text)
        return self.type_result

    def key(self, combo: str, *, repeat: int) -> None:
        self._rec("key", combo, repeat=repeat)

    def hold_key(self, combo: str, *, duration_s: float, cancel: threading.Event) -> None:
        self._rec("hold_key", combo, duration_s=duration_s, cancel=cancel)

    def cursor_position(self) -> Point:
        return self.cursor

    def release_all(self) -> None:
        self.release_calls += 1


class FakeInspector:
    def __init__(self) -> None:
        self.targets: dict[Point, TargetInfo | None] = {}
        self.default_target: TargetInfo | None = TargetInfo()
        self.focused_info: TargetInfo | None = TargetInfo()
        self.foreground_info = TargetInfo(window_title="Notepad", process_name="notepad.exe")
        self.hwnd = 0
        self.target_at_calls: list[Point] = []
        self.focused_calls = 0
        self.outline_text = "outline"
        self.outline_calls: list[dict[str, Any]] = []

    def target_at(self, p: Point) -> TargetInfo | None:
        self.target_at_calls.append(p)
        return self.targets.get(p, self.default_target)

    def focused(self) -> TargetInfo | None:
        self.focused_calls += 1
        return self.focused_info

    def foreground(self) -> TargetInfo:
        return self.foreground_info

    def foreground_hwnd(self) -> int:
        return self.hwnd

    def outline(self, *, max_nodes: int, to_frame: Callable[[Point], Point]) -> str:
        self.outline_calls.append({"max_nodes": max_nodes, "to_frame": to_frame})
        return self.outline_text


class StubGuardian:
    """Returns scripted Reviews in order (the last one repeats); records what it was asked."""

    def __init__(self, *reviews: Review) -> None:
        self.reviews = list(reviews) or [Review(Verdict.ALLOW)]
        self.asked: list[tuple[Any, TargetInfo | None, TargetInfo]] = []

    def review_step(self, action: Any, target: TargetInfo | None, foreground: TargetInfo) -> Review:
        self.asked.append((action, target, foreground))
        i = min(len(self.asked) - 1, len(self.reviews) - 1)
        return self.reviews[i]


class FakeWatch:
    def __init__(self) -> None:
        self.last_physical_input = 0.0
        self.armed = True
        self.moves = True
        self.events: list[str] = []

    def arm(self, *, moves: bool = True) -> None:
        self.armed = True
        self.moves = moves
        self.events.append("arm")

    def disarm(self) -> None:
        self.armed = False
        self.events.append("disarm")


class FakeSurface:
    def __init__(self) -> None:
        self.rects: list[Rect] = []
        self.events: list[tuple[str, Any]] = []
        self.cursor_times: list[float] = []  # time.monotonic() of each cursor_to

    def set_state(self, state: Any, text: str = "") -> None:
        self.events.append(("set_state", (state, text)))

    def narrate(self, text: str) -> None:
        self.events.append(("narrate", text))

    def show_step(self, text: str) -> None:
        self.events.append(("show_step", text))

    def pulse(self, p: Point, kind: str) -> None:
        self.events.append(("pulse", (p, kind)))

    def annotate(self, shapes: list[dict[str, object]]) -> None:
        self.events.append(("annotate", shapes))

    def clear_annotations(self) -> None:
        self.events.append(("clear_annotations", None))

    def protected_rects(self) -> list[Rect]:
        return list(self.rects)

    def step_aside(self, p: Point) -> None:
        self.events.append(("step_aside", p))
        if not getattr(self, "stuck", False):
            self.rects = []  # the pill moves out of the way

    def cursor_to(self, p: Point, *, duration_s: float) -> None:
        self.events.append(("cursor_to", (p, duration_s)))
        self.cursor_times.append(time.monotonic())

    def cursor_hide(self) -> None:
        self.events.append(("cursor_hide", None))

    def of(self, kind: str) -> list[Any]:
        return [v for k, v in self.events if k == kind]

    def states(self) -> list[Any]:
        return [s for s, _ in self.of("set_state")]


class FakeReviewer:
    def __init__(self, decision: ReviewDecision = ReviewDecision.PROCEED) -> None:
        self.decision = decision
        self.calls: list[tuple[Review, str, float]] = []
        self.on_ask: Callable[[], None] | None = None
        self.watch: FakeWatch | None = None
        self.watch_armed_during: list[bool] = []

    async def ask(self, review: Review, step: str, *, countdown_s: float) -> ReviewDecision:
        self.calls.append((review, step, countdown_s))
        if self.watch is not None:
            self.watch_armed_during.append(self.watch.armed)
        if self.on_ask:
            self.on_ask()
        return self.decision


class HangingReviewer(FakeReviewer):
    """ask() resolves only when ``release`` is called (or never)."""

    def __init__(self) -> None:
        super().__init__()
        import asyncio

        self.future: asyncio.Future[ReviewDecision] | None = None

    async def ask(self, review: Review, step: str, *, countdown_s: float) -> ReviewDecision:
        import asyncio

        self.calls.append((review, step, countdown_s))
        self.future = asyncio.get_running_loop().create_future()
        return await self.future

    def release(self, decision: ReviewDecision = ReviewDecision.PROCEED) -> None:
        assert self.future is not None
        self.future.set_result(decision)


class FakeScreen:
    """wait_settled returns a new Frame each call with increasing ids."""

    def __init__(self, **frame_kw: Any) -> None:
        self.next_id = 1
        self.frame_kw = frame_kw
        self.wait_calls: list[dict[str, float]] = []
        self.zoom_calls: list[tuple[Frame, Rect, int]] = []
        self.zoom_error: Exception | None = None
        self.settled = True
        self.frames: list[Frame] = []
        self.latest: Frame | None = None

    def monitors(self):  # type: ignore[no-untyped-def]
        return [self.frame_kw.get("monitor", MONITOR)]

    def wait_settled(self, *, quiet_s: float, timeout_s: float) -> tuple[Frame, bool]:
        self.wait_calls.append({"quiet_s": quiet_s, "timeout_s": timeout_s})
        f = make_frame(self.next_id, **self.frame_kw)
        self.next_id += 1
        self.frames.append(f)
        self.latest = f
        return f, self.settled

    def zoom(self, frame: Frame, region: Rect, *, max_edge: int) -> bytes:
        self.zoom_calls.append((frame, region, max_edge))
        if self.zoom_error:
            raise self.zoom_error
        return b"zoomjpeg"


class FakeExecutor:
    def __init__(self, outcome: BatchOutcome | None = None) -> None:
        self.outcome = outcome or BatchOutcome("completed", "All steps ran.")
        self.confirmed: list[tuple[Review, str]] = []
        self.refuses: str | None = None  # what confirm() answers; None = go ahead
        self.calls: list[tuple[Frame, list[Any], int | None]] = []
        self.on_run: Callable[[], None] | None = None

    async def run(self, frame: Frame, steps: list[Any], *,
                  fg_hwnd_at_frame: int | None = None) -> BatchOutcome:
        self.calls.append((frame, steps, fg_hwnd_at_frame))
        if self.on_run:
            self.on_run()
        return self.outcome

    async def confirm(self, review: Review, desc: str) -> str | None:
        self.confirmed.append((review, desc))
        return self.refuses
