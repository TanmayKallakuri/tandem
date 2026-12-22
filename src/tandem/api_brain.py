"""Claude's side, direct-API edition: the Messages API instead of the Claude Code CLI.

Why it exists: through the CLI each turn costs ~5 s to the first token and ~2.5 s to finish a
tool call, and the CLI hands over its stream events in one burst. Talking to the Messages
API directly removes that, and lets us do what the CLI cannot: **execute steps while the
model is still writing the batch** (fine-grained tool streaming, `eager_input_streaming`).
Step 1 starts moving the pointer before step 2 has been generated.

It is what tandem uses, billed to the person's own Claude Console account, which they reach
with a browser login (`tandem.login`) or an API key. `Brain` runs only for somebody
who set ``backend = "cli"`` themselves.
`ApiBrain` subclasses `Brain` and reuses every tool handler (`t_screenshot`, `t_act`, ...),
so Guardian, fences, frames, steering and the activity log behave identically.

Doc facts relied on (all from platform.claude.com/docs/en/…):
* streaming events: message_start, content_block_start/delta/stop (text_delta,
  input_json_delta, thinking_delta, signature_delta), message_delta (stop_reason, cumulative
  usage), message_stop, ping, error                      (build-with-claude/streaming)
* `eager_input_streaming: true` on a user-defined tool streams input fragments unbuffered
  and unvalidated, so the accumulated JSON may be partial/invalid
                                          (agents-and-tools/tool-use/fine-grained-tool-streaming)
* prompt caching: tools -> system -> messages prefix; max 4 breakpoints; 20-block lookback;
  min prefix 512 tokens on 5.5 models; ttl "1h" at 2x write       (build-with-claude/prompt-caching)
* computer use: one breakpoint after system+tools, up to three on the last tool_result of the
  most recent turns; keep ~3 screenshots and prune in batches, never one per turn
                                          (agents-and-tools/tool-use/computer-use-tool)
* thinking: Haiku 5.5 accepts {"type": "disabled"} at effort <= high; Sonnet 5.5 rejects
  "disabled" but accepts {"type": "between_tools"} (no other field); Opus 5.5 is adaptive
  only. Effort lives in output_config.effort.   (build-with-claude/thinking/reference/configuration)
* a thinking block is only valid while everything before it is unchanged, so removing a
  screenshot means removing every later thinking block too. That includes the progress notes
  "between_tools" returns, and `drop_block` can't do it for us there (it needs "adaptive").
                      (build-with-claude/preserved-thinking/fix-bound-to-a-different-conversation)
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import logging
import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from . import actions as act
from . import executor as executor_mod
from . import sdk
from .brain import (
    FINISHED_MSG,
    REMEMBER_HELP,
    STOPPED,
    TOOL_NAMES,
    Brain,
    FrameMeta,
    TaskResult,
    _error,
    _log_desc,
    _text,
    _why_failed,
    quiet_after,
)
from .config import Config, preferences_path
from .contracts import (
    Action,
    ActionError,
    BatchOutcome,
    InputWatch,
    Inspector,
    Reviewer,
    ScreenSource,
    SessionState,
    StepResult,
    Surface,
)
from .control import Control
from .executor import Executor
from .login import Login
from .prompt import build_system_prompt
from .win import integrity

if TYPE_CHECKING:
    import anthropic

log = logging.getLogger(__name__)

KEEP_IMAGES = 3  # screenshots kept in full; older ones become a text placeholder
PRUNE_BATCH = 10  # prune only once this many images are beyond the kept ones (cache-friendly)
IMAGE_PLACEHOLDER = "[earlier screenshot removed to save space]"
MAX_TURNS = 60
MAX_RETRIES = 2  # for overloaded / transient server errors
RETRYABLE_STATUS = frozenset({500, 502, 503, 504, 529})
RETRY_DELAYS_S = (0.5, 1.5)
# A new Claude Console account has low limits per minute, which a task can reach. Waiting is
# better than giving up half-way, as long as someone watching would still wait too.
LIMIT_WAIT_S = 60.0  # at most this long in all for one request
LIMIT_DEFAULT_WAIT_S = 5.0  # when the reply doesn't say how long
NOTED_S = 3.0  # the countdown leaves the answer to their words up this long
SPEND_CAP = "enforced_spend_limit_reached"  # a 429 that lasts until next month
STATIC_CACHE_TTL = "1h"  # tools + system rarely change; a task gap can exceed 5 minutes
SERIAL_TOOLS = frozenset({"screenshot", "act", "wait_for_user", "remember"})
DONE_WORD = "done"
CUT_OFF_PLACEHOLDER = "[reply cut off]"
CANCEL_GRACE_S = 10.0  # how long a step already under way may take to finish when cut off
TRANSIENT_ERRORS = frozenset({"overloaded_error", "api_error"})  # error types worth a retry
_FRAME_HEADER = re.compile(r"^Frame \d+ ·", re.MULTILINE)  # Brain._header, above a screenshot


# ============================================================================ tool definitions


def tool_definitions() -> list[dict[str, Any]]:
    """The seven tandem tools as Messages API tool definitions (mirrors Brain._server)."""
    frame_prop = {"type": "integer",
                  "description": "Frame number of the screenshot you are looking at"}
    point = {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2}
    return [
        {"name": "screenshot",
         "description": "See the screen now (waits until it stops changing). With several "
                        "monitors, pass `monitor` (its number from the header) to switch to "
                        "and work on that one.",
         "input_schema": {"type": "object",
                          "properties": {"monitor": {"type": "integer",
                                                     "description": "Monitor number to look at"}}}},
        {"name": "act",
         "description": "Run steps in order on the desktop, then return per-step results and "
                        "a fresh screenshot. Each step is a compact line ('click 640,400', "
                        "'type hello', 'key ctrl+s', 'scroll down 3 at 640,400', 'wait 0.5') "
                        "or a computer-use action object. 'type TEXT' is literal (no "
                        "escapes); for line breaks use the object form {\"action\": \"type\", "
                        "\"text\": \"a\\nb\"}. Coordinates are pixels of the cited frame. Use "
                        "the object form with \"review\": \"<what this does>\" for any step "
                        "that sends, submits, deletes, buys or shares.",
         # Fine-grained tool streaming: fragments arrive as written, so the first steps can
         # run while the rest of the batch is still being generated.
         "eager_input_streaming": True,
         "input_schema": {
             "type": "object",
             "properties": {
                 "frame": frame_prop,
                 "actions": act.ACTIONS_JSON_SCHEMA,
                 "done": {"type": "string",
                          "description": "Only when this batch completes the whole task and "
                                         "you are sure it will work: one short sentence for "
                                         "the user. The task then ends without another look."},
             },
             "required": ["frame", "actions"]}},
        {"name": "zoom",
         "description": "See part of a frame at full resolution to read small text.",
         "input_schema": {"type": "object",
                          "properties": {"frame": frame_prop,
                                         "region": {"type": "array", "items": {"type": "number"},
                                                    "minItems": 4, "maxItems": 4,
                                                    "description": "[x0, y0, x1, y1] in frame "
                                                                   "pixels"}},
                          "required": ["frame", "region"]}},
        {"name": "inspect",
         "description": "UI Automation: with a point, what is exactly there; without, a list "
                        "of the front window's interactive elements with centres in frame "
                        "pixels.",
         "input_schema": {"type": "object",
                          "properties": {"frame": frame_prop, "point": point},
                          "required": ["frame"]}},
        {"name": "annotate",
         "description": "Draw on the user's screen to show them something (teaching mode). "
                        "Shapes in frame pixels: {type:'circle',center:[x,y],radius:r}, "
                        "{type:'arrow',from:[x,y],to:[x,y]}, {type:'box',rect:[x0,y0,x1,y1]}, "
                        "{type:'label',at:[x,y],text:'...'}; any shape may carry a short "
                        "'note'.",
         "input_schema": {"type": "object",
                          "properties": {"frame": frame_prop,
                                         "shapes": {"type": "array",
                                                    "items": {"type": "object"}},
                                         "clear": {"type": "boolean",
                                                   "description": "Remove earlier marks first"}},
                          "required": []}},
        {"name": "wait_for_user",
         "description": "Let the user act (after you annotated what to do, or when a step is "
                        "theirs). Returns once they have acted and paused, press Done, or "
                        "time runs out, with a fresh screenshot.",
         "input_schema": {"type": "object",
                          "properties": {"message": {"type": "string",
                                                     "description": "One short line shown to "
                                                                    "them"},
                                         "timeout_s": {"type": "number"}},
                          "required": ["message"]}},
        {"name": "remember",
         "description": REMEMBER_HELP,
         "input_schema": {"type": "object", "properties": {"note": {"type": "string"}},
                          "required": ["note"]}},
    ]


def thinking_for(model: str, cfg: Config) -> dict[str, str] | None:
    """The `thinking` request field for this model, or None to omit it (adaptive default).

    Haiku 5.5 can switch thinking off; Sonnet 5.5 rejects "disabled" but accepts
    "between_tools" (no up-front thinking, accepted at effort <= high); Opus 5.5 is adaptive
    only, held down by low effort."""
    low_enough = cfg.effort in ("low", "medium", "high")
    if model.startswith("claude-haiku-5-5") and low_enough:
        return {"type": "disabled"}
    if model.startswith("claude-sonnet-5-5") and low_enough:
        return {"type": "between_tools"}
    return None


# ============================================================================ result conversion


def to_tool_result(tool_use_id: str, res: dict[str, Any]) -> dict[str, Any]:
    """MCP-shaped handler result -> Messages API `tool_result` block."""
    content: list[dict[str, Any]] = []
    for block in res.get("content", []):
        if block.get("type") == "image":
            content.append({"type": "image", "source": {
                "type": "base64", "media_type": block.get("mimeType", "image/jpeg"),
                "data": block["data"]}})
        else:
            content.append({"type": "text", "text": str(block.get("text", ""))})
    out: dict[str, Any] = {"type": "tool_result", "tool_use_id": tool_use_id, "content": content}
    if res.get("is_error"):
        out["is_error"] = True
    return out


def _invalid_json_result(tool_use_id: str, raw: str, note: str = "") -> dict[str, Any]:
    """The documented way to report unparseable streamed tool input back to Claude."""
    body = json.dumps({"INVALID_JSON": raw[:2000]})
    text = body if not note else f"{note}\n{body}"
    return {"type": "tool_result", "tool_use_id": tool_use_id, "is_error": True,
            "content": [{"type": "text", "text": text}]}


# ============================================================================ incremental JSON

_UNSET = object()
_WS = " \t\r\n"


def _skip(buf: str, i: int) -> int:
    while i < len(buf) and buf[i] in _WS:
        i += 1
    return i


def _value_end(buf: str, i: int) -> int | None:
    """Index just past the JSON value starting at ``buf[i]``, or None if it is still open.
    A bare scalar only counts as complete once a delimiter follows it (a number may grow)."""
    n = len(buf)
    c = buf[i]
    if c == '"':
        j = i + 1
        while j < n:
            if buf[j] == "\\":
                j += 2
                continue
            if buf[j] == '"':
                return j + 1
            j += 1
        return None
    if c in "{[":
        depth, in_str, j = 0, False, i
        while j < n:
            ch = buf[j]
            if in_str:
                if ch == "\\":
                    j += 1
                elif ch == '"':
                    in_str = False
            elif ch == '"':
                in_str = True
            elif ch in "{[":
                depth += 1
            elif ch in "}]":
                depth -= 1
                if depth == 0:
                    return j + 1
            j += 1
        return None
    j = i
    while j < n and buf[j] not in ",}] \t\r\n":
        j += 1
    return j if j < n else None


@dataclass
class ActScan:
    frame: Any = _UNSET  # the parsed `frame` value once complete
    items: list[str] = field(default_factory=list)  # raw JSON text of each complete step
    closed: bool = False  # the actions array has been closed


def scan_act_input(buf: str) -> ActScan:
    """Pull `frame` and the complete elements of `actions` out of a partial `act` input.
    Pure function of the buffer, so any chunking of the same text gives the same prefix."""
    res = ActScan()
    n = len(buf)
    i = _skip(buf, 0)
    if i >= n or buf[i] != "{":
        return res
    i += 1
    while True:
        i = _skip(buf, i)
        while i < n and buf[i] == ",":
            i = _skip(buf, i + 1)
        if i >= n or buf[i] != '"':
            return res
        ke = _value_end(buf, i)
        if ke is None:
            return res
        try:
            key = json.loads(buf[i:ke])
        except ValueError:
            return res
        i = _skip(buf, ke)
        if i >= n or buf[i] != ":":
            return res
        i = _skip(buf, i + 1)
        if i >= n:
            return res
        if key == "actions" and buf[i] == "[":
            j = i + 1
            while True:
                j = _skip(buf, j)
                while j < n and buf[j] == ",":
                    j = _skip(buf, j + 1)
                if j >= n:
                    return res
                if buf[j] == "]":
                    res.closed = True
                    i = j + 1
                    break
                e = _value_end(buf, j)
                if e is None:
                    return res
                res.items.append(buf[j:e])
                j = e
            continue
        e = _value_end(buf, i)
        if e is None:
            return res
        if key == "frame":
            with contextlib.suppress(ValueError):
                res.frame = json.loads(buf[i:e])
        i = e


# ============================================================================ streamed execution


class _Bad:
    """Queue marker: step ``index`` of the streamed batch was invalid."""

    def __init__(self, index: int, why: str) -> None:
        self.index, self.why = index, why


_END = object()
_CUT = object()  # wakes an idle runner so it sees it was cancelled
MAYBE_RAN = "cut off while it was running; it may have partly happened"


class StreamedAct:
    """Runs the steps of one `act` call while its input is still being generated.

    ``feed`` takes input_json fragments. As soon as `frame` and the first complete step are
    known (and the frame is the live one, the fence holds and the user is not driving) a
    runner task starts executing steps one by one through the Executor's per-step method,
    with the same Guardian gate, fail-fast and yield-to-user behaviour as ``Executor.run``.
    ``close_input`` receives the final parsed input and verifies it matches what ran.

    Whatever ends the batch early, a step already under way is allowed to finish, so
    ``done_steps`` is a true record of what happened on the desktop.
    """

    def __init__(self, brain: ApiBrain) -> None:
        self.brain = brain
        self.tid = ""  # the tool_use block these steps belong to
        self.buf = ""
        self.began = False
        self.disabled = False  # preconditions failed: let the normal t_act handle it
        self.raw_items: list[str] = []  # step texts handed to the runner, in order
        self.actions: list[Action] = []
        self.cited: FrameMeta | None = None
        self.done_steps: list[StepResult] = []
        self.under_way: tuple[int, Action] | None = None
        self.queue: asyncio.Queue[Any] = asyncio.Queue()
        self.task: asyncio.Task[BatchOutcome] | None = None
        self.problem: str | None = None  # input changed / invalid after steps had run
        self.bad_seen = False  # an invalid step was queued; nothing after it runs
        self.final_input: dict[str, Any] | None = None
        self.started_at = 0.0
        self.closed = False  # close_input was called: the block completed
        self.complete = False  # every step of the batch is in ``actions``
        self.cancelled = False  # nothing further may start or be queued

    async def feed(self, fragment: str) -> None:
        self.buf += fragment
        if self.disabled or self.cancelled or self.problem:
            return
        scan = scan_act_input(self.buf)
        if not self.began:
            if scan.frame is _UNSET or not scan.items:
                return
            if not await self._begin(scan.frame):
                self.disabled = True
                return
        for raw in scan.items[len(self.raw_items):]:
            self._enqueue(raw)

    def _enqueue(self, raw: str) -> None:
        index = len(self.raw_items)
        if self.problem or self.bad_seen:
            return
        try:
            if index >= act.MAX_STEPS:
                raise ActionError(index, f"at most {act.MAX_STEPS} steps per call; "
                                         "split the batch")
            step = act.parse_action(index, json.loads(raw))
        except (ActionError, ValueError) as exc:
            self.bad_seen = True
            self.queue.put_nowait(_Bad(index, str(exc)))
            self.raw_items.append(raw)
            return
        self.raw_items.append(raw)
        self.actions.append(step)
        self.queue.put_nowait(step)

    async def _begin(self, frame_id: Any) -> bool:
        b = self.brain
        ex = b.executor
        if not hasattr(ex, "_run_step") or not hasattr(ex, "check_fence"):
            return False
        if b.control.paused or b.control.stopped or b.control.halt.is_set() or b._finished:
            return False
        cited = b._cited(frame_id)
        if cited is None or cited.frame.id != b._s.latest_id:
            return False  # t_act will answer STALE with a fresh look
        if await ex.check_fence(cited.frame, cited.fg_hwnd or None):
            return False
        self.began = True
        self.cited = cited
        self.started_at = time.monotonic()
        b.surface.set_state(SessionState.ACTING)
        self.task = asyncio.ensure_future(self._run(cited))
        return True

    async def _run(self, cited: FrameMeta) -> BatchOutcome:
        ex = self.brain.executor
        control = self.brain.control
        done = self.done_steps
        epoch = control.epoch
        i = 0
        skipped: list[Action] = []
        try:
            while True:
                item = await self.queue.get()
                if self.cancelled:
                    return BatchOutcome("interrupted", "The batch was cut off.", done)
                if item is _END:
                    return executor_mod.completed(done, skipped)
                if isinstance(item, _Bad):
                    ran = (f"steps 0..{i - 1} had already run and the rest were skipped"
                           if i else "nothing was run")
                    return BatchOutcome(
                        "failed", f"Step {item.index} was invalid ({item.why}); {ran}.", done)
                if control.halt.is_set() or control.epoch != epoch:
                    return ex._halted(done, i, max(len(self.raw_items), i + 1))  # type: ignore[no-any-return]
                if item.name == "wait" and self._ends_after(i):
                    skipped.append(item)
                    continue
                self.under_way = (i, item)
                outcome = await ex._run_step(cited.frame, i, item, done,
                                             cut_off=lambda: self.cancelled,
                                             wait_over=functools.partial(self._ends_after, i))
                self.under_way = None
                if outcome is executor_mod._HALTED:
                    return ex._halted(done, i + 1, max(len(self.raw_items), i + 1))  # type: ignore[no-any-return]
                if outcome is not None:
                    return outcome  # type: ignore[no-any-return]
                i += 1
        except asyncio.CancelledError:
            ex._release()
            raise
        finally:
            if control.halt.is_set() or self.cancelled:
                ex._release()

    def _ends_after(self, index: int) -> bool:
        """Whether nothing but waits follows step ``index``. Waits at the end of a batch are
        dead time, as in Executor.run: tandem waits for the screen before Claude's next look.
        One that began while Claude was still writing ends once this turns true. A batch that
        only waits does wait. Also called from the worker thread."""
        return (index > 0 and self.complete and not self.bad_seen
                and all(a.name == "wait" for a in self.actions[index + 1:]))

    async def close_input(self, final: dict[str, Any] | None, raw: str) -> None:
        """The tool_use block is complete: verify what was streamed, then let the runner end."""
        self.closed = True
        self.final_input = final
        if not self.began or self.cancelled:
            return
        n = len(self.raw_items)
        if final is None:
            self.problem = ("the batch's JSON did not complete (cut off or malformed) after "
                            f"{n} step(s) had been started")
        else:
            finals = final.get("actions")
            if not isinstance(finals, list) or final.get("frame") != self._streamed_frame():
                self.problem = "the final input disagrees with the streamed frame or step list"
            else:
                for i, raw_item in enumerate(self.raw_items):
                    try:
                        same = i < len(finals) and json.loads(raw_item) == finals[i]
                    except ValueError:
                        same = False
                    if not same:
                        self.problem = (f"step {i} in the final input differs from the step "
                                        "that was executed")
                        break
        if self.problem:
            self._cut()  # nothing further may run (the runner releases held keys)
            return
        assert isinstance(final, dict)
        for raw_item in final["actions"][n:]:  # anything the scanner had not surfaced yet
            self._enqueue(json.dumps(raw_item))
        self.complete = True
        self.queue.put_nowait(_END)

    def _streamed_frame(self) -> Any:
        return self.cited.frame.id if self.cited else None

    async def result(self) -> BatchOutcome:
        assert self.task is not None
        try:
            # Not "await self.task": a cancellation aimed at us must not reach a step under way.
            await asyncio.wait({self.task})
        except asyncio.CancelledError:
            await self.cancel()
            raise
        if self.task.cancelled():
            return BatchOutcome("interrupted", "The run was cancelled.", self.done_steps)
        try:
            return self.task.result()
        except Exception as exc:
            log.exception("streamed act runner crashed")
            return BatchOutcome("failed", f"The step runner failed: {exc}", self.done_steps)

    def _cut(self) -> None:
        self.cancelled = True
        self.queue.put_nowait(_CUT)

    async def cancel(self) -> None:
        """Run nothing further and wait for the runner to end; it releases held input.
        Safe to call repeatedly, after it finished, or if it never started.

        A step under way is left to finish: cancelling the task would not stop its worker
        thread, only lose track of it. One that outlasts CANCEL_GRACE_S is recorded as
        MAYBE_RAN."""
        self._cut()
        task = self.task
        if task is None or task.done():
            return
        close_card = getattr(self.brain.reviewer, "cancel_pending", None)
        if callable(close_card):
            close_card()  # a step waiting for the user's OK must not run on a late yes
        interrupted = await _outlast(task, CANCEL_GRACE_S)
        if not task.done():
            task.cancel()
            interrupted |= await _outlast(task)
        if task.cancelled():
            if self.under_way is not None:
                self.done_steps.append(StepResult(*self.under_way, False, MAYBE_RAN))
                self.under_way = None
        elif task.exception() is not None:
            log.error("streamed act runner crashed", exc_info=task.exception())
        if interrupted:
            raise asyncio.CancelledError


async def _outlast(task: asyncio.Task[Any], timeout: float | None = None) -> bool:
    """Wait for ``task`` even if we are cancelled meanwhile (a second Stop, quitting): leaving
    early would lose track of a step that is still running. True if we were cancelled; the
    caller passes that on once it is done."""
    deadline = None if timeout is None else time.monotonic() + timeout
    interrupted = False
    while not task.done():
        left = None if deadline is None else deadline - time.monotonic()
        if left is not None and left <= 0:
            break
        try:
            await asyncio.wait({task}, timeout=left)
        except asyncio.CancelledError:
            interrupted = True
    return interrupted


# ============================================================================ the brain


@dataclass
class Turn:
    content: list[dict[str, Any]] = field(default_factory=list)  # assistant blocks, as stored
    stop_reason: str | None = None
    stop_details: Any = None
    usage: dict[str, int] = field(default_factory=dict)
    streamed: StreamedAct | None = None
    # tool_use id -> the raw JSON we could not parse
    invalid: dict[str, str] = field(default_factory=dict)
    first_token_ms: int | None = None


class ApiBrain(Brain):
    def __init__(
        self,
        *,
        cfg: Config,
        screen: ScreenSource,
        executor: Executor,
        inspector: Inspector,
        surface: Surface,
        reviewer: Reviewer,
        watch: InputWatch,
        control: Control,
        api_key: str = "",
        login: Login | None = None,
        client_factory: Callable[..., Any] | None = None,
        streamed_execution: bool = True,
        max_tokens: int | None = None,
        retry_delays_s: tuple[float, ...] = RETRY_DELAYS_S,
        event_log: Callable[[dict[str, Any]], None] | None = None,
        secure_desktop: Callable[[], bool] = integrity.secure_desktop_active,
        secure_poll_s: float = 0.25,
        secure_timeout_s: float = 120.0,
    ) -> None:
        super().__init__(
            cfg=cfg, screen=screen, executor=executor, inspector=inspector, surface=surface,
            reviewer=reviewer, watch=watch, control=control, event_log=event_log,
            secure_desktop=secure_desktop, secure_poll_s=secure_poll_s,
            secure_timeout_s=secure_timeout_s,
        )
        self._api_key = api_key
        self._login = login
        self._client_factory = client_factory
        self.streamed_execution = streamed_execution
        self._max_tokens_override = max_tokens
        self._retry_delays = retry_delays_s
        self._api: Any = None
        self._messages: list[dict[str, Any]] = []
        self._system_text = ""
        self._tools = tool_definitions()
        self._stream_task: asyncio.Future[Turn] | None = None
        self._usage_total: dict[str, int] = {}
        self._side_effects = False  # a streamed act has started running steps this request
        self._live: StreamedAct | None = None  # this request's, until its result is stored
        # What Claude must hear with the next request because history doesn't show it: steps
        # that ran before a reply was cut off, guidance a failed task never got to.
        self._notes: list[str] = []

    # ------------------------------------------------------------------ connection

    @property
    def max_tokens(self) -> int:
        if self._max_tokens_override:
            return self._max_tokens_override
        # adaptive thinking spends output tokens inside max_tokens; leave it room
        return 2048 if thinking_for(self._model, self.cfg) is not None else 4096

    def _build_system(self) -> str:
        prefs = preferences_path()
        monitors = self.screen.monitors()
        desc = "Monitors: " + "; ".join(
            f"{m.index}: {m.width}x{m.height}{' (primary)' if m.is_primary else ''}"
            for m in monitors
        ) + ". You see and control one of them; screenshots are scaled down."
        return build_system_prompt(
            monitor_desc=desc,
            preferences=prefs.read_text(encoding="utf-8") if prefs.exists() else "",
        )

    async def connect(self) -> Any:  # type: ignore[override]
        """The API client; also (re)builds the frozen system prompt when it went stale (new
        day or edited preferences), which starts a fresh conversation."""
        await sdk.load()  # first: friendly_error() needs it for whatever goes wrong below
        import anthropic

        async with self._connect_lock:
            if self._api is not None and self._stale():
                await self._close_unlocked()
                self._s = type(self._s)()
            if self._api is None:
                if self._login is None and not self._api_key:
                    raise MissingKeyError("no login and no API key")
                options = (self._login.client_options() if self._login is not None
                           else {"api_key": self._api_key})
                self._api = (self._client_factory or anthropic.AsyncAnthropic)(
                    **options, max_retries=0)
                self._system_text = self._build_system()
                self._messages = []
                self._connected_key = self._session_key()
            return self._api

    async def _close_unlocked(self) -> None:
        api, self._api = self._api, None
        self._messages = []
        if api is not None:
            closer = getattr(api, "close", None)
            if closer is not None:
                with contextlib.suppress(Exception):
                    res = closer()
                    if asyncio.iscoroutine(res):
                        await res

    async def close(self) -> None:
        async with self._connect_lock:
            await self._close_unlocked()

    async def new_conversation(self) -> None:
        async with self._connect_lock:
            self._messages = []
            self._notes = []
            self._s = type(self._s)()
            self._connected_key = None
            if self._api is not None:
                self._system_text = self._build_system()  # preferences may have changed
                self._connected_key = self._session_key()

    async def t_remember(self, args: dict[str, Any]) -> dict[str, Any]:
        res = await super().t_remember(args)
        if self._api is not None:
            self._connected_key = self._session_key()  # keep the frozen prompt and context
        return res

    # ------------------------------------------------------------------ history helpers

    def _attach_notes(self) -> None:
        """Pending notes, and steering that arrived while a tool ran, ride along as user text
        on the next request (Brain's frame replies already carry steering; this catches
        text-only tool results)."""
        said = [*self._notes, self._take_steers()]
        self._notes = []
        text = "\n\n".join(s for s in said if s)
        if not text:
            return
        block = {"type": "text", "text": text}
        if self._messages and self._messages[-1]["role"] == "user":
            self._messages[-1]["content"].append(block)
        else:
            self._messages.append({"role": "user", "content": [block]})

    def _note_ran(self, why: str) -> str:
        """Keep a record of streamed steps whose result never made it into history. Returns a
        sentence for the user, or "" if nothing ran."""
        sa, self._live = self._live, None
        ran = [r for r in sa.done_steps if r.detail != executor_mod.SKIPPED] if sa else []
        if not ran:
            return ""
        lines = [f"- {r.action.describe()}: {'ok' if r.ok else 'FAILED'} - {r.detail}"
                 for r in ran]
        self._notes.append("\n".join([
            f"(Note from tandem, not from the user: {why}. These steps had already run. Check "
            "the screen before repeating any of them.", *lines]) + ")")
        n = sum(r.ok or r.detail == MAYBE_RAN for r in ran)
        if not n:
            return ""
        return f" {n} step{'' if n == 1 else 's'} had already run, so check the screen first."

    def _keep_steers(self) -> None:
        """The task is ending without having read these: pass them on with the next one."""
        steer = self._take_steers()
        if steer:
            self._notes.append(steer)

    def _image_slots(self) -> list[tuple[list[dict[str, Any]], int, int]]:
        slots: list[tuple[list[dict[str, Any]], int, int]] = []
        for mi, msg in enumerate(self._messages):
            if msg["role"] != "user" or not isinstance(msg["content"], list):
                continue
            for bi, block in enumerate(msg["content"]):
                if block.get("type") == "image":
                    slots.append((msg["content"], bi, mi))
                elif block.get("type") == "tool_result" and isinstance(block.get("content"), list):
                    for ci, inner in enumerate(block["content"]):
                        if inner.get("type") == "image":
                            slots.append((block["content"], ci, mi))
        return slots

    def prune_images(self) -> bool:
        """Replace all but the last KEEP_IMAGES screenshots with a text placeholder, but only
        once PRUNE_BATCH extra ones have piled up: editing history invalidates the cache from
        the edit onward, so it must happen rarely and in bulk, not every turn. The newest
        full screenshot always stays, however many zooms or thumbnails came after it."""
        slots = self._image_slots()
        if len(slots) <= KEEP_IMAGES + PRUNE_BATCH:
            return False
        newest = next((n for n in range(len(slots) - 1, -1, -1) if _is_full_frame(slots[n])),
                      None)
        old = [slot for n, slot in enumerate(slots[:-KEEP_IMAGES]) if n != newest]
        for container, idx, _ in old:
            container[idx] = {"type": "text", "text": IMAGE_PLACEHOLDER}
        # Every thinking block after the first edit is now invalid, whatever the model and
        # even in the tool loop still in flight. Those before it are untouched and stay.
        first = min(mi for _, _, mi in old)
        kept = self._messages[:first + 1]
        for msg in self._messages[first + 1:]:
            if msg["role"] == "assistant":
                content = [b for b in msg["content"]
                           if b.get("type") not in ("thinking", "redacted_thinking")]
                if not content:
                    continue
                msg = {**msg, "content": content}
            kept.append(msg)
        self._messages = kept
        return True

    def _request_messages(self) -> list[dict[str, Any]]:
        """History with cache breakpoints on the last block of the last two user messages.
        Copies only what it marks, so the stored history stays marker-free."""
        out = list(self._messages)
        user_idx = [i for i, m in enumerate(out) if m["role"] == "user"][-2:]
        for i in user_idx:
            blocks = list(out[i]["content"])
            last = dict(blocks[-1])
            last["cache_control"] = {"type": "ephemeral"}
            blocks[-1] = last
            out[i] = {"role": "user", "content": blocks}
        return out

    def _request_params(self) -> dict[str, Any]:
        tools = [dict(t) for t in self._tools]
        tools[-1]["cache_control"] = {"type": "ephemeral", "ttl": STATIC_CACHE_TTL}
        params: dict[str, Any] = {
            "model": self._model,
            "max_tokens": self.max_tokens,
            "system": [{"type": "text", "text": self._system_text,
                        "cache_control": {"type": "ephemeral", "ttl": STATIC_CACHE_TTL}}],
            "tools": tools,
            "messages": self._request_messages(),
            "output_config": {"effort": self.cfg.effort},
            "stream": True,
        }
        thinking = thinking_for(self._model, self.cfg)
        if thinking is not None:
            params["thinking"] = thinking
        return params

    # ------------------------------------------------------------------ streaming a turn

    async def _consume(self, params: dict[str, Any]) -> Turn:
        turn = Turn()
        t0 = time.monotonic()
        stream = await self._api.messages.create(**params)
        blocks: dict[int, dict[str, Any]] = {}
        raw_json: dict[int, str] = {}
        narrated = ""
        first_tool_seen = False
        try:
            async for ev in stream:
                event = ev if isinstance(ev, dict) else ev.model_dump()
                kind = event.get("type")
                if kind == "message_start":
                    turn.usage.update(_usage_of(event.get("message", {}).get("usage")))
                elif kind == "content_block_start":
                    idx = event["index"]
                    # the SDK fills absent fields with None, which the API rejects as input
                    block = {k: v for k, v in event["content_block"].items() if v is not None}
                    blocks[idx] = block
                    if turn.first_token_ms is None:
                        turn.first_token_ms = round((time.monotonic() - t0) * 1000)
                    if block.get("type") == "tool_use":
                        raw_json[idx] = ""
                        block["input"] = {}
                        if (block.get("name") == "act" and self.streamed_execution
                                and not first_tool_seen and turn.streamed is None):
                            turn.streamed = self._live = StreamedAct(self)
                            turn.streamed.tid = block["id"]
                        first_tool_seen = True
                    elif block.get("type") == "text":
                        block.setdefault("text", "")
                        narrated = ""
                    elif block.get("type") == "thinking":
                        block.setdefault("thinking", "")
                        block.setdefault("signature", "")
                    narrated = self._on_stream(event, narrated)
                elif kind == "content_block_delta":
                    idx = event["index"]
                    delta = event["delta"]
                    cur = blocks.get(idx)
                    if cur is None:
                        continue
                    block = cur
                    dtype = delta.get("type")
                    if dtype == "text_delta":
                        block["text"] += delta.get("text", "")
                        narrated = self._on_stream(event, narrated)
                    elif dtype == "input_json_delta":
                        fragment = delta.get("partial_json", "")
                        raw_json[idx] += fragment
                        if (turn.streamed is not None and not turn.streamed.disabled
                                and block.get("id") == turn.streamed.tid):
                            await turn.streamed.feed(fragment)
                            self._side_effects = self._side_effects or turn.streamed.began
                    elif dtype == "thinking_delta":
                        block["thinking"] += delta.get("thinking", "")
                    elif dtype == "signature_delta":
                        block["signature"] = delta.get("signature", "")
                elif kind == "content_block_stop":
                    idx = event["index"]
                    cur = blocks.get(idx)
                    if cur is not None and cur.get("type") == "tool_use":
                        block = cur
                        raw = raw_json.get(idx, "")
                        parsed: dict[str, Any] | None
                        try:
                            value = json.loads(raw) if raw.strip() else {}
                            parsed = value if isinstance(value, dict) else None
                        except ValueError:
                            parsed = None
                        if parsed is None:
                            turn.invalid[block["id"]] = raw
                        block["input"] = parsed if parsed is not None else {}
                        if turn.streamed is not None and block["id"] == turn.streamed.tid:
                            await turn.streamed.close_input(parsed, raw)
                elif kind == "message_delta":
                    delta = event.get("delta", {})
                    turn.stop_reason = delta.get("stop_reason", turn.stop_reason)
                    turn.stop_details = delta.get("stop_details", turn.stop_details)
                    turn.usage.update(_usage_of(event.get("usage")))
                # an `error` event never gets here: the SDK raises it as an APIStatusError
            sa = turn.streamed
            if sa is not None and sa.began and not sa.closed:
                # the act block never completed: don't leave the runner waiting for more
                sa.problem = "the reply ended before the batch was complete"
                await sa.cancel()
        except BaseException:  # stream error, dropped connection, Stop: nothing more may run
            if turn.streamed is not None:
                await turn.streamed.cancel()
            raise
        finally:
            closer = getattr(stream, "close", None)
            if closer is not None:
                with contextlib.suppress(Exception):
                    res = closer()
                    if asyncio.iscoroutine(res):
                        await res
        turn.content = [blocks[i] for i in sorted(blocks)]
        return turn

    async def _request_turn(self) -> Turn:
        """One request/response with retries for overloaded and transient server errors.
        Retrying is only safe while nothing has been executed from the partial stream."""
        attempt = 0
        limit_wait = LIMIT_WAIT_S
        while True:
            params = self._request_params()
            self._side_effects = False
            self._live = None
            t0 = time.monotonic()
            task: asyncio.Future[Turn] = asyncio.ensure_future(self._consume(params))
            self._stream_task = task
            try:
                turn = await task
            except asyncio.CancelledError:
                me = asyncio.current_task()
                if me is not None and me.cancelling():
                    task.cancel()
                    raise
                raise _StoppedError from None
            except Exception as exc:
                wait = _limit_wait(exc)
                if wait is not None and wait <= limit_wait and not self._side_effects:
                    limit_wait -= wait
                    log.info("API rate limit; waiting %.1fs", wait)
                    await self._wait_out_limit(wait)
                    self._attach_notes()  # what they said meanwhile
                    continue
                if _retryable(exc) and attempt < MAX_RETRIES and not self._side_effects:
                    delay = self._retry_delays[min(attempt, len(self._retry_delays) - 1)]
                    attempt += 1
                    log.info("API %s; retry %d in %.1fs", type(exc).__name__, attempt, delay)
                    await asyncio.sleep(delay)
                    if self.control.stopped:
                        raise _StoppedError from None
                    continue
                raise
            finally:
                self._stream_task = None
            self._log_event({"event": "turn", "stop": turn.stop_reason,
                             "first_token_ms": turn.first_token_ms,
                             "ms": round((time.monotonic() - t0) * 1000),
                             "streamed_act": bool(turn.streamed and turn.streamed.began),
                             "usage": dict(turn.usage)})
            if log.isEnabledFor(logging.DEBUG):  # -v only: Claude's own words, never screens
                kinds = [b.get("type") for b in turn.content]
                text = " ".join(b.get("text", "") for b in turn.content
                                if b.get("type") == "text")
                log.debug("turn blocks=%s tools=%s text=%r", kinds,
                          [b.get("name") for b in turn.content if b.get("type") == "tool_use"],
                          text[:240])
            for k, v in turn.usage.items():
                self._usage_total[k] = self._usage_total.get(k, 0) + v
            return turn

    async def _wait_out_limit(self, seconds: float) -> None:
        """Wait until the account may ask again, counting down. Stop ends it at once."""
        self._log_event({"event": "limit_wait", "s": round(seconds, 1)})
        until = time.monotonic() + seconds
        shown, steers, hold = 0, len(self._steers), 0.0
        while (left := until - (now := time.monotonic())) > 0:
            if self.control.stopped:
                raise _StoppedError
            if len(self._steers) != steers:  # leave "Noted: ..." up for a moment
                steers, hold = len(self._steers), now + NOTED_S
            if math.ceil(left) != shown and now >= hold and not self.control.paused:
                shown = math.ceil(left)
                self.surface.narrate(f"Account limit reached. Going on in {shown} s")
            await asyncio.sleep(min(0.1, left))
        if self.control.stopped:
            raise _StoppedError
        if not self.control.paused:
            self.surface.narrate("Going on…")  # or the pill would still speak of the limit

    # ------------------------------------------------------------------ tools

    async def _dispatch(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if self._finished:
            return _error(FINISHED_MSG)
        handler = getattr(self, f"t_{name}", None) if name in TOOL_NAMES else None
        if handler is None:
            return _error(f"Unknown tool {name!r}")
        self._tool_calls[name] = self._tool_calls.get(name, 0) + 1
        if name in SERIAL_TOOLS:
            async with self._screen_lock:
                return await handler(args)  # type: ignore[no-any-return]
        return await handler(args)  # type: ignore[no-any-return]

    async def _run_tool(self, block: dict[str, Any], turn: Turn) -> dict[str, Any]:
        tid, name = block["id"], block["name"]
        sa = turn.streamed
        if sa is not None and tid == sa.tid and sa.began:
            if self._finished:
                return to_tool_result(tid, _error(FINISHED_MSG))
            self._tool_calls["act"] = self._tool_calls.get("act", 0) + 1
            try:
                res = await self._act_streamed(sa)
            except Exception as exc:  # same as below: the tool_use must still be answered
                log.exception("tool %s failed", name)
                await sa.cancel()
                res = _error("\n".join([f"{name} failed: {exc}", *_step_lines(sa.done_steps)]))
            return to_tool_result(tid, res)
        if tid in turn.invalid:
            return _invalid_json_result(tid, turn.invalid[tid])
        try:
            res = await self._dispatch(name, block.get("input") or {})
        except Exception as exc:  # a broken tool must not strand the conversation
            log.exception("tool %s failed", name)
            res = _error(f"{name} failed: {exc}")
        return to_tool_result(tid, res)

    async def _act_streamed(self, sa: StreamedAct) -> dict[str, Any]:
        """Finish an `act` whose steps were run while it streamed: same reply as t_act."""
        assert sa.cited is not None
        async with self._screen_lock:
            if sa.problem:
                await sa.cancel()
                outcome = BatchOutcome("failed", "", sa.done_steps)
                lines = [f"INPUT PROBLEM: {sa.problem}. {len(sa.done_steps)} step(s) had "
                         "already run before this was noticed; the rest were skipped. "
                         "Look at the new screenshot and re-plan."]
                lines += _step_lines(outcome.steps)
                self.surface.set_state(SessionState.THINKING)
                meta = await self._look()
                return self._frame_reply("\n".join(lines), meta, await self._thumbs(meta))
            outcome = await sa.result()
            return await self._act_tail(sa.final_input or {}, sa.cited, sa.actions, outcome,
                                        sa.started_at, streamed=True)

    async def _act_tail(self, args: dict[str, Any], cited: FrameMeta, steps: list[Action],
                        outcome: BatchOutcome, started: float, *,
                        streamed: bool) -> dict[str, Any]:
        """Everything t_act does after the executor returns (logging, hand-back, done,
        fresh look). Mirrors Brain.t_act; keep in sync until brain.py splits it out."""
        self._log_event({
            "event": "act", "frame": cited.frame.id, "status": outcome.status,
            "done": bool(args.get("done")), "streamed": streamed,
            "steps": [_log_desc(s.action) for s in outcome.steps],
            "ms": round((time.monotonic() - started) * 1000),
            **({"error": _why_failed(outcome.steps)}
               if outcome.status == "failed" else {}),
        })
        lead = f"{outcome.status.upper()}: {outcome.message}"
        if outcome.status == "interrupted" and self.control.paused:
            self.surface.set_state(SessionState.PAUSED)
            if not await self.control.wait_while_paused():
                return _stopped(outcome.steps)
            self.watch.arm()
            lead += " They have now handed control back; re-check the screen before acting."
        elif self.control.stopped:
            return _stopped(outcome.steps)
        elif outcome.status == "interrupted":
            lead += " They have handed control back already; re-check the screen before acting."

        lines = [lead, *_step_lines(outcome.steps)]
        done = args.get("done")
        if (outcome.status == "completed" and isinstance(done, str) and done.strip()
                and not self._steers):
            self._finished = " ".join(done.split())[:300]
            self.watch.disarm()
            self.surface.set_state(SessionState.DONE, self._finished)
            return {"content": [_text("\n".join(lines) + "\nTask finished. Reply with "
                                      "only the word: done")]}
        self.surface.set_state(SessionState.THINKING)
        meta = await self._look(quiet_after(steps, self.cfg.settle_quiet_s))
        return self._frame_reply("\n".join(lines), meta, await self._thumbs(meta))

    # ------------------------------------------------------------------ the task loop

    async def run_task(self, text: str) -> TaskResult:
        async with self._busy:
            t_submit = time.monotonic()
            if self.control.stopped:
                return TaskResult("", False, stopped=True)
            started = time.monotonic()
            # Anything left over belonged to the previous task. Reset before the first look,
            # which takes a moment: guidance given during it is for this task.
            self._finished = None
            self._steers = []
            self.surface.set_state(SessionState.THINKING)
            try:
                await self.connect()
            except Exception as exc:
                return self._fail(friendly_error(exc), started, 0)
            self._log_event({"event": "task", "chars": len(text), "model": self._model,
                             "backend": "api", "streamed": self.streamed_execution})

            meta = await self._look()
            if self.control.stopped:
                self.surface.set_state(SessionState.STOPPED, "Stopped")
                return TaskResult("", False, stopped=True)
            self.watch.arm()
            self._log_event({"event": "first_look",
                             "ms": round((time.monotonic() - t_submit) * 1000)})

            self._tool_calls = {}
            self._usage_total = {}
            thumbs = await self._thumbs(meta)
            content: list[dict[str, Any]] = []
            async for msg in self._first_message(text, meta, thumbs):
                content = list(msg["message"]["content"])
            self._messages.append({"role": "user", "content": content})

            turns = 0
            reply = ""
            ok = False
            try:
                while True:
                    if self.control.stopped:
                        break
                    if turns >= MAX_TURNS:
                        reply = f"I stopped after {MAX_TURNS} steps without finishing."
                        ok = False
                        self._keep_steers()
                        break
                    self._attach_notes()
                    self.prune_images()
                    turn = await self._request_turn()
                    turns += 1
                    stored = _history_content(turn)
                    if stored:
                        self._messages.append({"role": "assistant", "content": stored})
                    try:
                        if turn.stop_reason == "tool_use":
                            await self._run_tools(turn)
                            self._live = None  # its result is in history now
                            if self._finished or self.control.stopped:
                                break
                            continue
                    finally:
                        # whatever happened to the turn, its runner must not outlive it
                        if turn.streamed is not None:
                            await turn.streamed.cancel()
                    reply, ok = _final_reply(turn)
                    ran = self._note_ran("your previous reply was cut off")
                    if not ok:
                        reply += ran
                    # Guidance that arrived during the last reply, finished or cut off,
                    # becomes a follow-up (as in Brain.run_task) instead of being dropped.
                    if self._steers and not self.control.stopped:
                        self.surface.set_state(SessionState.THINKING)
                        continue
                    break
            except _StoppedError:
                self._note_ran("the user pressed Stop during their previous request")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                import anthropic

                if isinstance(exc, anthropic.BadRequestError):
                    # Something in the history may be what the API refused: start clean, but
                    # leave enough for "continue" to make sense.
                    self._messages = []
                    self._notes.append(
                        "(Note from tandem, not from the user: the conversation was reset after "
                        "an error. The user's previous request was: "
                        f"{' '.join(text.split())[:500]!r}. Parts of it may already be done; "
                        "check the screen before repeating anything.)")
                ran = self._note_ran("the connection to you failed during the previous request")
                self._keep_steers()
                await self.executor_release_safely()
                self.watch.disarm()
                return self._fail(friendly_error(exc) + ran, started, turns)
            finally:
                self.watch.disarm()

            stopped = self.control.stopped and not self._finished
            if self._finished:
                reply, ok = self._finished, True
                self._messages.append({"role": "assistant",
                                       "content": [{"type": "text", "text": DONE_WORD}]})
            if stopped:
                ok = False
            self._log_event({"event": "done", "ok": ok, "stopped": stopped,
                             "tools": dict(self._tool_calls), "turns": turns,
                             "s": round(time.monotonic() - started, 1), "backend": "api",
                             "usage": dict(self._usage_total)})
            if stopped:
                self.surface.set_state(SessionState.STOPPED, "Stopped")
            elif ok:
                self.surface.set_state(SessionState.DONE, reply or "Done")
            else:
                self.surface.set_state(SessionState.ERROR, reply or "Something went wrong")
            return TaskResult(reply, ok, stopped, turns, time.monotonic() - started)

    async def executor_release_safely(self) -> None:
        release = getattr(self.executor, "_release", None)
        if callable(release):
            with contextlib.suppress(Exception):
                release()

    def _fail(self, message: str, started: float, turns: int) -> TaskResult:
        self.surface.set_state(SessionState.ERROR, message)
        self._log_event({"event": "done", "ok": False, "stopped": False, "error": message[:160],
                         "turns": turns, "backend": "api",
                         "s": round(time.monotonic() - started, 1)})
        return TaskResult(message, False, False, turns, time.monotonic() - started)

    async def _run_tools(self, turn: Turn) -> None:
        results: list[dict[str, Any]] = []
        uses = [b for b in turn.content if b.get("type") == "tool_use"]
        try:
            for block in uses:
                if self.control.stopped:
                    ran: list[StepResult] = []
                    if turn.streamed is not None and block["id"] == turn.streamed.tid:
                        await turn.streamed.cancel()
                        ran = turn.streamed.done_steps
                    results.append(to_tool_result(block["id"], _stopped(ran)))
                    continue
                results.append(await self._run_tool(block, turn))
        finally:
            # every tool_use in history needs a tool_result, even if something escaped
            for block in uses[len(results):]:
                results.append(to_tool_result(
                    block["id"], _error(f"{block['name']} did not complete")))
            if results:
                self._messages.append({"role": "user", "content": results})

    # ------------------------------------------------------------------ stop

    async def stop(self) -> None:
        self.control.stop()
        cancel = getattr(self.reviewer, "cancel_pending", None)
        if callable(cancel):
            cancel()
        if self._finished:
            return
        task = self._stream_task
        if task is not None and not task.done():
            task.cancel()  # abandon the in-flight request; run_task sees control.stopped


# ============================================================================ helpers


class MissingKeyError(Exception):
    """ApiBrain was built with neither a login nor an API key."""


class _StoppedError(Exception):
    """The user pressed Stop while a request was streaming."""


def _is_full_frame(slot: tuple[list[dict[str, Any]], int, int]) -> bool:
    """A screenshot Claude can act on, as opposed to a zoom or another monitor's thumbnail."""
    container, idx, _ = slot
    return idx > 0 and bool(_FRAME_HEADER.search(container[idx - 1].get("text", "")))


def _usage_of(raw: Any) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    keys = ("input_tokens", "output_tokens", "cache_read_input_tokens",
            "cache_creation_input_tokens")
    return {k: int(raw[k]) for k in keys if isinstance(raw.get(k), (int, float))}


def _step_lines(steps: list[StepResult]) -> list[str]:
    return [f"  [{r.index}] {'ok' if r.ok else 'FAILED'} - {r.detail}" for r in steps]


def _stopped(steps: list[StepResult]) -> dict[str, Any]:
    """The reply to an `act` cut short by Stop: what had run by then stays in history."""
    return _error("\n".join([STOPPED, *_step_lines(steps)]))


def _retryable(exc: BaseException) -> bool:
    import anthropic

    if isinstance(exc, anthropic.APIStatusError):
        # An error in mid-stream arrives on a 200 response; only its type tells what it is.
        return exc.status_code in RETRYABLE_STATUS or exc.type in TRANSIENT_ERRORS
    if isinstance(exc, anthropic.WorkloadIdentityError) and exc.status_code is not None:
        return exc.status_code in RETRYABLE_STATUS  # renewing the login
    return isinstance(exc, anthropic.APIConnectionError)


def _limit_wait(exc: BaseException) -> float | None:
    """Seconds until a rate-limited request may be sent again. None if this isn't a rate
    limit, or is one that waiting doesn't lift (the account's monthly spending cap)."""
    import anthropic

    if not isinstance(exc, anthropic.APIStatusError):
        return None
    if exc.status_code != 429 and exc.type != "rate_limit_error":
        return None
    if exc.error_code == SPEND_CAP:
        return None
    try:
        wait = float(exc.response.headers.get("retry-after", ""))
    except ValueError:
        return LIMIT_DEFAULT_WAIT_S
    return max(1.0, wait) if math.isfinite(wait) else LIMIT_DEFAULT_WAIT_S


def _limit_error(exc: anthropic.APIStatusError) -> str:
    wait = _limit_wait(exc)
    if wait is None:
        return ("Your Claude Console account has reached its spending limit for this month. "
                "You can see it at platform.claude.com, under Spend limits.")
    when = (f"in about {math.ceil(wait / 60)} minutes" if wait > 90 else "in a minute")
    return ("Your Claude Console account has reached its limit per minute, which is low for new "
            f"accounts. Try again {when}.")


def _history_content(turn: Turn) -> list[dict[str, Any]]:
    """The assistant blocks to keep. Only a ``tool_use`` stop gets its tool calls answered,
    so every other stop must not leave any behind (they may also be truncated)."""
    if turn.stop_reason == "tool_use" or not turn.content:
        return turn.content
    if turn.stop_reason == "end_turn":
        kept = [b for b in turn.content if b.get("type") != "tool_use"]
    else:  # cut off or refused: a thinking block may be unsigned, keep only real text
        kept = [b for b in turn.content
                if b.get("type") == "text" and b.get("text", "").strip()]
    return kept or [{"type": "text", "text": CUT_OFF_PLACEHOLDER}]


def _final_reply(turn: Turn) -> tuple[str, bool]:
    text = "\n".join(b.get("text", "") for b in turn.content if b.get("type") == "text").strip()
    if turn.stop_reason == "end_turn":
        return text, True
    if turn.stop_reason == "max_tokens":
        return text or "My reply was cut off before I could finish.", False
    if turn.stop_reason == "refusal":
        why = getattr(turn.stop_details, "explanation", None) or (
            turn.stop_details.get("explanation") if isinstance(turn.stop_details, dict) else None)
        return f"Claude declined this request{': ' + why if why else '.'}", False
    return text or f"The reply ended unexpectedly ({turn.stop_reason}).", False


def friendly_error(exc: BaseException) -> str:
    """A sentence the user can act on, never a stack trace."""
    if isinstance(exc, sdk.LoadError):
        log.error("%s", exc)
        return ("Part of tandem couldn't be loaded. Quit tandem and start it again. If that "
                "doesn't help, open its installer again to repair it.")
    import anthropic

    if isinstance(exc, anthropic.APIConnectionError):  # first: renewing a login raises both
        return "Couldn't reach the Anthropic API. Check the internet connection."
    if isinstance(exc, anthropic.WorkloadIdentityError):  # the login couldn't be renewed
        if exc.status_code == 429:
            return "Rate limited by the Anthropic API. Wait a moment and try again."
        if (exc.status_code or 0) >= 500:
            return f"Claude's service had a problem ({exc.status_code}). Try again shortly."
    if isinstance(exc, (anthropic.AuthenticationError, MissingKeyError,
                        anthropic.CredentialsError, anthropic.WorkloadIdentityError)):
        return ("Claude didn't accept tandem's login or API key; a login runs out after some "
                "weeks. Right-click tandem's icon next to the clock and choose Setup to "
                "renew it.")
    if isinstance(exc, anthropic.PermissionDeniedError):
        return "Your Anthropic account isn't allowed to use this model."
    if isinstance(exc, anthropic.APIStatusError):
        if exc.status_code == 429 or exc.type == "rate_limit_error":
            return _limit_error(exc)
        if exc.status_code == 402 or "credit balance" in str(exc.message).lower():
            return ("Your Claude Console account has no credit left. Add some at "
                    "platform.claude.com, under Billing.")
        if exc.status_code == 529 or exc.type == "overloaded_error":
            return "Claude is overloaded right now. Try again in a minute."
        if exc.status_code >= 500:
            return f"Claude's service had a problem ({exc.status_code}). Try again shortly."
        if exc.type in TRANSIENT_ERRORS:
            return "Claude's service had a problem. Try again shortly."
        return f"The API rejected the request: {str(exc.message)[:200]}"
    return f"Something went wrong talking to Claude: {exc}"
