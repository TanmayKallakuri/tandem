"""Shared types and interfaces. Every module builds against this file and nothing else
of its siblings, so the pieces can be built, tested and replaced independently.

Coordinate spaces
-----------------
* **frame space**: pixels of the (downscaled) screenshot Claude was shown. Every
  coordinate Claude sends is in frame space, origin top-left of that screenshot.
* **screen space**: physical pixels on the Windows virtual desktop (the process is
  per-monitor DPI aware v2, so no logical/physical mixing). A monitor's ``left``/``top``
  can be negative.

``Frame.to_screen`` / ``Frame.to_frame`` are the only conversions anyone should use.

Threading
---------
The asyncio loop runs on the Qt main thread (qasync). Anything that blocks (SendInput
pacing, mss capture, UI Automation COM calls) runs on worker threads. Interfaces marked
"any thread" must be safe to call from any thread; implementations marshal internally.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import Literal, Protocol, runtime_checkable

Point = tuple[int, int]
Rect = tuple[int, int, int, int]  # (x0, y0, x1, y1), x1/y1 exclusive


# --------------------------------------------------------------------------- screen


@dataclass(frozen=True)
class MonitorInfo:
    index: int  # 1-based, as mss numbers monitors; 0 is never used here
    left: int  # screen space, physical pixels
    top: int
    width: int
    height: int
    is_primary: bool

    @property
    def rect(self) -> Rect:
        return (self.left, self.top, self.left + self.width, self.top + self.height)


@dataclass(frozen=True, eq=False)
class Frame:
    """One screenshot as Claude saw it."""

    id: int
    jpeg: bytes = field(repr=False)  # the downscaled image sent to the model
    width: int  # downscaled size == frame space
    height: int
    monitor: MonitorInfo
    captured_at: float  # time.monotonic()
    # tiny grayscale thumbnail (see capture.signature_of) for change detection
    signature: bytes = field(repr=False)
    # Full-resolution capture as raw RGB (full_size x 3 bytes), kept so zoom
    # can crop it. Raw on purpose: encoding a 4K PNG every frame costs hundreds of ms.
    full_rgb: bytes | None = field(default=None, repr=False)
    # Width and height of full_rgb where it isn't the monitor's: a Retina Mac has more pixels
    # than the points the monitor is measured in. None: the monitor's size.
    full_size: tuple[int, int] | None = None

    @property
    def scale_x(self) -> float:
        return self.monitor.width / self.width

    @property
    def scale_y(self) -> float:
        return self.monitor.height / self.height

    def to_screen(self, p: Point) -> Point:
        x = min(max(p[0], 0), self.width - 1)
        y = min(max(p[1], 0), self.height - 1)
        return (
            self.monitor.left + round((x + 0.5) * self.scale_x - 0.5),
            self.monitor.top + round((y + 0.5) * self.scale_y - 0.5),
        )

    def to_frame(self, p: Point) -> Point:
        return (
            round((p[0] - self.monitor.left + 0.5) / self.scale_x - 0.5),
            round((p[1] - self.monitor.top + 0.5) / self.scale_y - 0.5),
        )

    def contains(self, p: Point) -> bool:
        return 0 <= p[0] < self.width and 0 <= p[1] < self.height


class ScreenSource(Protocol):
    """Captures the monitor Claude is working on. Blocking methods: call via to_thread."""

    def monitors(self) -> list[MonitorInfo]: ...

    def select_monitor(self, index: int) -> MonitorInfo: ...

    def capture(self) -> Frame:
        """Capture now, assign the next frame id, remember it as ``latest``."""
        ...

    @property
    def latest(self) -> Frame | None: ...

    def wait_settled(self, *, quiet_s: float, timeout_s: float) -> tuple[Frame, bool]:
        """Poll until the screen stops changing for ``quiet_s`` (or ``timeout_s`` passes),
        then capture. Returns (frame, settled) where settled is False on timeout."""
        ...

    def difference(self, a: bytes, b: bytes) -> float:
        """0.0 (identical) .. 1.0 (every thumbnail pixel changed) between two signatures."""
        ...

    def zoom(self, frame: Frame, region: Rect, *, max_edge: int) -> bytes:
        """JPEG of ``region`` (frame space) cropped from the full-resolution capture."""
        ...


# --------------------------------------------------------------------------- actions

ClickName = Literal["left_click", "right_click", "middle_click", "double_click", "triple_click"]
ActionName = Literal[
    "left_click",
    "right_click",
    "middle_click",
    "double_click",
    "triple_click",
    "left_click_drag",
    "mouse_move",
    "left_mouse_down",
    "left_mouse_up",
    "scroll",
    "type",
    "key",
    "hold_key",
    "wait",
]
CLICK_NAMES: frozenset[str] = frozenset(
    {"left_click", "right_click", "middle_click", "double_click", "triple_click"}
)
ScrollDirection = Literal["up", "down", "left", "right"]


@dataclass(frozen=True)
class Action:
    """One step, in the computer-use toolset vocabulary Claude is trained on.

    ``text`` is overloaded exactly like the toolset: literal text for ``type``, a key or
    ``+``-joined combo for ``key``/``hold_key``, held modifiers for clicks/scroll/drag.
    ``review`` is Claude's own request to pause for the user before this step.
    """

    name: ActionName
    coordinate: Point | None = None  # frame space
    start_coordinate: Point | None = None  # frame space, drag only
    text: str | None = None
    scroll_direction: ScrollDirection | None = None
    scroll_amount: int | None = None
    repeat: int = 1
    duration: float | None = None
    review: str | None = None

    def describe(self) -> str:
        parts: list[str] = [self.name]
        if self.start_coordinate:
            parts.append(f"from {self.start_coordinate}")
        if self.coordinate:
            parts.append(f"at {self.coordinate}")
        if self.text is not None:
            shown = self.text if len(self.text) <= 40 else self.text[:37] + "..."
            parts.append(repr(shown))
        if self.scroll_direction:
            parts.append(f"{self.scroll_direction} x{self.scroll_amount}")
        if self.repeat > 1:
            parts.append(f"x{self.repeat}")
        if self.duration is not None:
            parts.append(f"{self.duration}s")
        return " ".join(parts)


class ActionError(ValueError):
    """An action list Claude sent is malformed. ``index`` is the offending step."""

    def __init__(self, index: int, message: str) -> None:
        super().__init__(f"step {index}: {message}")
        self.index = index


@dataclass(frozen=True)
class StepResult:
    index: int
    action: Action
    ok: bool
    detail: str


BatchStatus = Literal[
    "completed", "failed", "stale", "interrupted", "cancelled", "blocked", "handoff"
]


@dataclass
class BatchOutcome:
    status: BatchStatus
    message: str
    steps: list[StepResult] = field(default_factory=list)


class InputCancelled(RuntimeError):
    """A long input (typing) stopped early because the user took control."""


class InputRejected(OSError):
    """The system didn't take the input: a security prompt is up, or the window in front
    belongs to a program that runs with more rights than tandem."""


class InputDriver(Protocol):
    """Synthesizes input. Screen-space coordinates. Blocking; call from a worker thread.

    Implementations must leave no key or button held when any method raises, and
    ``release_all`` must be safe to call at any time from any thread.
    """

    def move(self, p: Point, *, duration_s: float) -> None: ...

    def click(self, p: Point | None, *, button: Literal["left", "right", "middle"],
              count: int, modifiers: str | None) -> None: ...

    def button(self, *, down: bool) -> None: ...  # left button at the current position

    def drag(
        self, start: Point, end: Point, *, modifiers: str | None, duration_s: float
    ) -> None: ...

    def scroll(self, p: Point | None, *, direction: ScrollDirection, amount: int,
               modifiers: str | None) -> None: ...

    def type_text(self, text: str, *, cancel: threading.Event | None = None) -> str | None:
        """Type literally. Stops between small batches once ``cancel`` is set. Returns a
        short description of how it went ("pasted N characters"), or None."""
        ...

    def key(self, combo: str, *, repeat: int) -> None: ...

    def hold_key(self, combo: str, *, duration_s: float, cancel: threading.Event) -> None: ...

    def cursor_position(self) -> Point: ...

    def release_all(self) -> None: ...


# --------------------------------------------------------------------------- inspection


@dataclass(frozen=True)
class TargetInfo:
    """What UI Automation says is at a point (or has focus). Empty strings when unknown."""

    name: str = ""
    control_type: str = ""  # e.g. "ButtonControl", "EditControl"
    automation_id: str = ""
    is_password: bool = False
    process_name: str = ""  # lowercase exe name, e.g. "outlook.exe"
    process_id: int = 0
    window_title: str = ""
    bounds: Rect | None = None  # screen space
    elevated: bool = False  # runs at a higher integrity level than tandem (UIPI blocks us)
    window_class: str = ""  # of the foreground window only, e.g. "#32770" for a dialog
    # What is in a focused text box, only where Enter can run it (Start, Explorer, dialogs).
    # None: not looked up, or unreadable. Never shown by repr(), so it can't end up in a log.
    value: str | None = field(default=None, repr=False)

    def label(self) -> str:
        kind = self.control_type.removesuffix("Control") or "element"
        bits = [kind]
        if self.name:
            bits.append(repr(self.name[:60]))
        if self.process_name:
            bits.append(f"in {self.process_name}")
        return " ".join(bits)


class Inspector(Protocol):
    """UI Automation queries. Blocking COM calls; implementations own their thread."""

    def target_at(self, p: Point) -> TargetInfo | None: ...  # screen space

    def focused(self) -> TargetInfo | None: ...  # the element with keyboard focus

    def foreground(self) -> TargetInfo: ...  # the foreground window itself

    def foreground_hwnd(self) -> int: ...

    def outline(self, *, max_nodes: int, to_frame: Callable[[Point], Point]) -> str:
        """Compact text tree of the foreground window's interactive elements with their
        bounds converted to frame space by ``to_frame``."""
        ...


# --------------------------------------------------------------------------- safety


class Verdict(Enum):
    ALLOW = "allow"
    REVIEW = "review"  # pause with a countdown; proceeds unless the user stops it
    APPROVE = "approve"  # waits for an explicit go-ahead
    HANDOFF = "handoff"  # the user must do this step themselves (passwords, logins)
    BLOCK = "block"  # never, whatever the user says


@dataclass(frozen=True)
class Review:
    verdict: Verdict
    reason: str = ""
    watched: bool = False  # only shown, to someone who is watching: touching the mouse stops it
    mail: bool = False  # waits because it sends an email: runs unasked for someone watching


class ReviewDecision(Enum):
    PROCEED = "proceed"
    CANCEL = "cancel"


class Reviewer(Protocol):
    """Shows a pending step to the user and waits. Implemented by the UI."""

    async def ask(self, review: Review, step: str, *, countdown_s: float) -> ReviewDecision: ...


# --------------------------------------------------------------------------- overlay / UI

Shape = dict[str, object]  # {"type": "circle"|"arrow"|"box"|"label", ...} in screen space


class SessionState(Enum):
    IDLE = "idle"
    THINKING = "thinking"
    ACTING = "acting"
    REVIEWING = "reviewing"
    PAUSED = "paused"  # the user took over
    WAITING = "waiting"  # waiting for the user (handoff / question / teach mode)
    LISTENING = "listening"  # voice: woken by "Hey Claude", waiting for the request
    DONE = "done"
    STOPPED = "stopped"
    ERROR = "error"


class Surface(Protocol):
    """Everything drawn on screen. All methods: any thread, never block, never steal focus."""

    def set_state(self, state: SessionState, text: str = "") -> None: ...

    def narrate(self, text: str) -> None: ...  # Claude's running commentary (latest line wins)

    def show_step(self, text: str) -> None: ...  # the step being executed right now

    def pulse(self, p: Point, kind: Literal["click", "move", "type", "scroll"]) -> None: ...

    def annotate(self, shapes: list[Shape]) -> None: ...  # replaces current annotations

    def clear_annotations(self) -> None: ...

    def protected_rects(self) -> list[Rect]: ...  # screen rects of our own clickable UI

    def step_aside(self, p: Point) -> None: ...  # get our UI out from under p for a moment

    def cursor_to(self, p: Point, *, duration_s: float) -> None:
        """Glide Claude's drawn pointer to ``p`` (screen space) over ``duration_s``; 0 jumps.
        The executor calls this before each pointer step so the drawn pointer arrives first
        and the real one, hidden meanwhile, then moves there instantly."""
        ...

    def cursor_hide(self) -> None: ...  # Claude's drawn pointer fades out


# --------------------------------------------------------------------------- watchdog


@runtime_checkable
class InputWatch(Protocol):
    """Tracks *physical* (non-injected) user input."""

    @property
    def last_physical_input(self) -> float: ...  # time.monotonic() of the latest one, 0.0 if none

    # Start reporting takeovers. moves=False: only clicks and keys count, not the mouse moving.
    def arm(self, *, moves: bool = True) -> None: ...

    def disarm(self) -> None: ...
